"""
Power calibration tab for the power panel (power at objective, qt3power model).

Calibrates one photodiode against a Thorlabs PM100D power meter (S121C sensor)
placed at the objective, on either setup:

1. Pick the detector (TQLM: PDA50B2 or PDA100A2). The laser it sees, its gain
   and the optics come from the power panel; on the VQLM the laser follows M5.
2. Connect the meter (USB). It is set to the calibration wavelength by itself.
3. Measure dark: laser off (or blocked before the sampler), room lights as in
   use. Stored as a 0 mW point at each wavelength, so every fit has an offset.
4. Points: change only the power (filter wheel, SuperK setpoint, ...), then
   Read + Add. With the meter connected and the power box empty, it waits for
   the meter to settle and averages it over the photodiode reading.
5. Save writes a new file in ~/.qt3utils/qt3power_calibrations (named by
   detector, laser/optics and gain), and the panel loads it at once.

Points are kept for one detector, laser (optics) and gain at a time. When one of
those changes, Read + Add waits until it is switched back, or the points are
saved or cleared. The file format is qt3power's, so the standalone qt3power
reads these files too.
"""

import copy
import datetime
import logging
import time
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import StatusLine, ToolTip

logger = logging.getLogger(__name__)

TAB_TEXT = "  Power calibration  "

READ_BURSTS = 10  # photodiode bursts averaged per point
METER_POLL_MS = 200
SETTLE_MIN_S = 1.0  # after a power change, wait at least this long
SETTLE_WINDOW_S = 0.5  # then compare the meter's mean over two windows this long
SETTLE_TOL = 0.01  # within this fraction
SETTLE_ABS_TOL_MW = 0.0005  # or this much (for near-dark readings)
SETTLE_TIMEOUT_S = 20.0
METER_DARK_WARN_MW = 0.02
SUPERK_SETTLE_MS = 2000  # emission on -> shutter open (as the SuperK section turns on)
METER_WL_TOLERANCE_NM = 0.6
COMPARE_LOG_DIR = Path.home() / ".qt3utils" / "qt3power_compare"
COMPARE_LOG_S = 1.0  # one log line per second


class _Label(ttk.Label):
    """ttk.Label (themed background in light and dark) that also takes tk's fg=."""

    def __init__(self, parent, **kw):
        if "fg" in kw:
            kw["foreground"] = kw.pop("fg")
        super().__init__(parent, **kw)

    def configure(self, cnf=None, **kw):
        if "fg" in kw:
            kw["foreground"] = kw.pop("fg")
        return super().configure(cnf, **kw)

    config = configure

    def cget(self, key):
        return str(super().cget("foreground" if key == "fg" else key))


class CalibrationFilesDialog:
    """The saved calibrations for one detector, newest first. Flag one as
    outdated (e.g. after an alignment change): it still loads, but the power
    panel shows its readings in red as not to be trusted until a newer
    calibration is saved. The flag can be cleared again."""

    COLS = ("saved", "optics", "gain", "state")

    def __init__(self, tab):
        self.tab = tab
        self.panel = tab.panel
        self.cal = tab.cal
        self.name = tab.name()
        px = tab.px
        self.win = tk.Toplevel(tab.win)
        self.win.title(f"{self.name} calibrations")
        self.win.configure(bg=C.bg)
        self.win.transient(tab.win.winfo_toplevel())
        _Label(self.win, text=f"{self.name} calibrations, newest first. The power panel uses the newest one that "
                              "matches the laser, optics and gain. Flag one outdated after an alignment change: its "
                              "readings show in red, not to be trusted, until you save a new calibration.",
               wraplength=px(620), justify="left").pack(fill="x", padx=10, pady=(8, 4))
        box = ttk.Frame(self.win)
        box.pack(fill="both", expand=True, padx=10)
        self.tree = ttk.Treeview(box, columns=self.COLS, show="headings", height=12, selectmode="browse")
        for c, title, w in zip(self.COLS, ("Saved", "Laser / optics", "Gain", "State"), (140, 260, 70, 220)):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=px(w), anchor="w")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.tag_configure("outdated", foreground=C.faint)
        self.tree.tag_configure("inuse", foreground=C.green)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._buttons())
        row = ttk.Frame(self.win)
        row.pack(fill="x", padx=10, pady=8)
        ttk.Label(row, text="Note").pack(side="left")
        self.ent_note = ttk.Entry(row, width=30)
        self.ent_note.pack(side="left", padx=4)
        ToolTip(self.ent_note, "Why it is outdated (optional), e.g. 'objective re-centered'. Saved in the file.")
        self.btn_flag = ttk.Button(row, text="Flag outdated", command=lambda: self._set(True))
        self.btn_flag.pack(side="left", padx=4)
        self.btn_clear = ttk.Button(row, text="Clear flag", command=lambda: self._set(False))
        self.btn_clear.pack(side="left")
        ttk.Button(row, text="Close", command=self.win.destroy).pack(side="right")
        self.files = {}
        self.fill()

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        self.files = {}
        in_use = self.panel.cal_paths.get(self.name)
        for info in self.panel._library():
            if self.name not in info.optics:
                continue
            gains = info.gains.get(self.name) or []
            gain = ", ".join(f"{g} dB" for g in gains) or "unknown"
            if info.outdated:
                note = info.outdated.get("note") or ""
                state = "outdated" + (f": {note}" if note else "")
                tag = "outdated"
            elif in_use is not None and Path(in_use).resolve() == info.path.resolve():
                state, tag = "in use now", "inuse"
            else:
                state, tag = "", ""
            iid = self.tree.insert("", "end", values=(info.saved.strftime("%Y-%m-%d %H:%M"),
                                                      "; ".join(info.optics[self.name]), gain, state),
                                   tags=(tag,) if tag else ())
            self.files[iid] = info
        self._buttons()

    def _selected(self):
        sel = self.tree.selection()
        return self.files.get(sel[0]) if sel else None

    def _buttons(self):
        info = self._selected()
        self.btn_flag.configure(state="normal" if (info is not None and not info.outdated) else "disabled")
        self.btn_clear.configure(state="normal" if (info is not None and info.outdated) else "disabled")

    def _set(self, outdated):
        info = self._selected()
        if info is None:
            return
        try:
            self.cal.set_outdated(info.path, outdated, self.ent_note.get().strip())
        except Exception as e:
            messagebox.showerror("Calibration files", f"Could not change {info.path.name}: {e}", parent=self.win)
            return
        logger.info("%s %s as outdated", "flagged" if outdated else "cleared", info.path)
        self.tab._msg.set(f"{info.path.name} {'flagged outdated' if outdated else 'no longer flagged'}")
        self.panel._load_newest()
        self.panel._refresh_status()
        if not self.tab.dirty:
            self.tab._start_points()  # follow the calibration now in use
        self.fill()


class CalibrateTab:
    """Closable tab after XYZ Optimization (a window of its own when there is no tab bar)."""

    def __init__(self, panel):
        self.panel = panel
        self.cal = panel.cal
        root = panel.section.body.winfo_toplevel()
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        hub = getattr(panel, "hub", None)
        self.notebook = getattr(hub, "notebook", None)
        if self.notebook is not None:
            self.win = ttk.Frame(self.notebook)
            pages = getattr(hub, "tab_pages", {}) or {}
            after = pages.get("XYZ Optimization") or pages.get("Line scan")
            index = "end"
            if after is not None:
                try:
                    i = self.notebook.index(after) + 1
                    if i < self.notebook.index("end"):
                        index = i
                except tk.TclError:
                    pass
            self.notebook.insert(index, self.win, text=TAB_TEXT)
            self.notebook.select(self.win)
            self._middle = self.notebook.bind("<Button-2>", self._middle_click, add="+")
        else:
            self.win = tk.Toplevel(root)
            self.win.title("Power calibration")
            self.win.configure(bg=C.bg)
            self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.meter = None
        self.points = None  # DetectorCalibration being built
        self.key = None  # (detector, optics label, gain) the points belong to
        self.base_path = None  # file the points started from, if any
        self.dirty = False
        self.dark = {}  # key -> (photodiode V, meter mW or None)
        self._busy = None  # "dark" or "add" while waiting for the meter / DAQ
        self._sweep = None  # running SuperK sweep state
        self._sweep_starting = False  # Start pressed: taking the dark / turning the SuperK on
        self._closed = False
        self._build()
        self._pick_detector()
        self.win.after(300, self._tick)

    # -- state from the panel ------------------------------------------------
    def name(self):
        return self.var_det.get()

    def _wl_blocked(self):
        """True (and says so) while the white light mirror is in: the lasers are
        blocked and the white light reaches the detector, so no dark or point."""
        wl_in = getattr(self.panel, "_wl_in", None)
        if wl_in is None or not wl_in(self.name()):
            return False
        self._msg.set("White light is in: flip it out (flip mirrors) before calibrating.")
        return True

    def wavelength(self):
        return self.panel.wavelengths[self.name()]

    def gain(self):
        return self.panel.gains.get(self.name())

    def installed(self):
        return dict(self.panel.path_model.installed)

    def current_key(self):
        return (self.name(), self.cal.optics_label(self.installed()), self.gain())

    def describe_key(self, key):
        name, optics, gain = key
        return f"{name}, {optics}, " + (f"{gain} dB" if gain is not None else "gain not set")

    # -- GUI -----------------------------------------------------------------
    def px(self, v):
        return int(round(v * self.scale))

    def _middle_click(self, event):
        """Middle-click on the tab closes it, as in a web browser."""
        try:
            index = self.notebook.index(f"@{event.x},{event.y}")
            if self.notebook.tabs()[index] == str(self.win):
                self.close()
        except (tk.TclError, IndexError):
            pass

    def _build(self):
        pad = {"padx": 10, "pady": 4}
        head = ttk.Frame(self.win)
        head.pack(fill="x", padx=10, pady=(8, 2))
        _Label(head, text="Calibrate power at the objective", font=("TkDefaultFont", 11, "bold")).pack(side="left")
        close_btn = ttk.Button(head, text="Close tab", command=self.close)
        close_btn.pack(side="right")
        ToolTip(close_btn, "Closes this tab (also: middle-click the tab). Calibrate in the power section opens it again.")
        ttk.Separator(self.win).pack(fill="x", padx=10, pady=(2, 4))

        body = ttk.Frame(self.win)
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        left.pack(side="left", fill="y", padx=(0, 4))
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True)
        self._left = left

        top = ttk.Frame(left)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="Detector").pack(side="left")
        names = [d["name"] for d in self.panel.detectors]
        self.var_det = tk.StringVar(value=names[0])
        det_box = ttk.Combobox(top, textvariable=self.var_det, values=names, state="readonly", width=10)
        det_box.pack(side="left", padx=(4, 12))
        det_box.bind("<<ComboboxSelected>>", lambda _e: self._pick_detector())
        if len(names) == 1:
            det_box.configure(state="disabled")
        self.lbl_setup = _Label(left, text="", justify="left", anchor="w", wraplength=self.px(380))
        self.lbl_setup.pack(fill="x", padx=10, pady=(0, 4))
        _no_grow(self.lbl_setup, self.px(120))

        wl_row = ttk.Frame(left)
        wl_row.pack(fill="x", **pad)
        ttk.Label(wl_row, text="Wavelength (nm)").pack(side="left")
        self.ent_wl = ttk.Entry(wl_row, width=8)
        self.ent_wl.pack(side="left", padx=4)
        self.ent_wl.bind("<Return>", lambda _e: self._typed_wavelength())
        self.ent_wl.bind("<KP_Enter>", lambda _e: self._typed_wavelength())
        self.ent_wl.bind("<FocusOut>", lambda _e: self._typed_wavelength())
        self.lbl_wl = _Label(wl_row, text="", fg=C.muted, anchor="w")
        self.lbl_wl.pack(side="left", padx=4, fill="x", expand=True)
        _no_grow(self.lbl_wl, self.px(60))
        ToolTip(self.ent_wl, "The power panel's wavelength for this detector (the same box). "
                             "The meter is set to it automatically.")

        meter = ttk.LabelFrame(left, text="Power meter (PM100D, USB)")
        meter.pack(fill="x", **pad)
        mrow = ttk.Frame(meter)
        mrow.pack(fill="x", padx=6, pady=4)
        self.btn_meter = ttk.Button(mrow, text="Connect", command=self.toggle_meter)
        self.btn_meter.pack(side="left")
        # Fixed widths: the reading and status change every poll and must not resize the column.
        self.lbl_meter = _Label(mrow, text="--", font=("TkDefaultFont", 14, "bold"), fg=C.reading,
                                width=9, anchor="e")
        self.lbl_meter.pack(side="right", padx=(12, 0))
        self.lbl_meter_status = _Label(mrow, text="not connected", fg=C.muted, anchor="w", justify="left")
        self.lbl_meter_status.pack(side="left", padx=6, fill="x", expand=True)
        _no_grow(self.lbl_meter_status, self.px(60))
        crow = ttk.Frame(meter)
        crow.pack(fill="x", padx=6, pady=(0, 4))
        # Fixed width: the text changes every reading and must not resize the column.
        self.lbl_compare = _Label(crow, text="", fg=C.muted, justify="left", anchor="nw")
        self.lbl_compare.pack(side="top", fill="x")
        _no_grow(self.lbl_compare, self.px(120))
        # Room for two lines, always: the frame neither grows nor shrinks with the text.
        from tkinter import font as tkfont
        crow.configure(height=2 * tkfont.nametofont("TkDefaultFont").metrics("linespace") + 4)
        crow.pack_propagate(False)
        lrow = ttk.Frame(meter)
        lrow.pack(fill="x", padx=6, pady=(0, 4))
        self.var_log = tk.BooleanVar(value=False)
        ttk.Checkbutton(lrow, text="Log to file (1/s)", variable=self.var_log,
                        command=self._toggle_compare_log).pack(side="left")
        self.lbl_log = _Label(lrow, text="", fg=C.muted, anchor="w", justify="left")
        self.lbl_log.pack(side="left", padx=6, fill="x", expand=True)
        _no_grow(self.lbl_log, self.px(60))
        ToolTip(crow, "The power panel's reading against the meter (minus the meter's dark, when measured), "
                      "for the detector, laser, optics and gain set now. A drift here with nothing touched means "
                      "the share of light reaching the photodiode changed (polarization, pointing), "
                      "not the power at the objective.")
        self._log_file = None
        self._log_last = 0.0

        # Dark: one button and its value; the details are in the tooltips (2026-12-02).
        dark = ttk.Frame(left)
        dark.pack(fill="x", **pad)
        self._dark_frame = dark
        self.btn_dark = ttk.Button(dark, text="Take dark", command=self.measure_dark)
        self.btn_dark.pack(side="left")
        self.lbl_dark = _Label(dark, text="not measured", fg=C.muted, justify="left", anchor="w")
        self.lbl_dark.pack(side="left", padx=6, fill="x", expand=True)
        _no_grow(self.lbl_dark, self.px(60))
        self._dark_tip = ""
        ToolTip(self.lbl_dark, lambda: self._dark_tip or "Dark: once per laser and gain.")
        ToolTip(self.btn_dark, lambda: (
            "Dark, once per laser and gain. Turns the laser off with the laser panel, reads the dark "
            "(photodiode and meter), and turns it back on. Read + Add does this by itself the first time."
            if self._dark_laser() is not None else
            "Dark, once per laser and gain. Laser off or blocked before the beam sampler, room lights as "
            "during use (not the sensor covered). Waits for the meter to settle."))

        pts = ttk.LabelFrame(right, text="Points")
        pts.pack(fill="both", expand=True, padx=(4, 10), pady=4)
        # The hint is no longer shown as text: it is the Read + Add tooltip, and
        # the status bar shows it while something blocks or is running.
        self.lbl_hint = _Label(pts, text="", fg=C.muted, justify="left", anchor="w", wraplength=self.px(560))
        self._msg = StatusLine(getattr(self.panel, "hub", None), "Power calibration")
        self._last_hint = ""
        add = ttk.Frame(pts)
        add.pack(fill="x", padx=6, pady=4)
        ttk.Label(add, text="Power at objective (mW)").pack(side="left")
        self.ent_power = ttk.Entry(add, width=10)
        self.ent_power.pack(side="left", padx=4)
        self.ent_power.bind("<Return>", lambda _e: self.add_point())
        ToolTip(self.ent_power, "Leave empty to use the power meter (it waits for the meter to settle).")
        self.btn_add = tk.Button(add, text="Read + Add", bg=C.go, fg="white", activebackground=C.go,
                                 activeforeground="white", disabledforeground=C.faint, command=self.add_point)
        self.btn_add.pack(side="left", padx=4)
        ToolTip(self.btn_add, lambda: self.lbl_hint.cget("text") or "Read the meter and the photodiode, and add a point.")
        self.btn_delete = ttk.Button(add, text="Delete Selected", command=self.delete_selected)
        self.btn_delete.pack(side="left", padx=4)
        self.lbl_last = _Label(add, text="", fg=C.muted)
        self.lbl_last.pack(side="left", padx=6)

        cols = ("power", "voltage", "k")
        tree_box = ttk.Frame(pts)
        tree_box.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.tree = ttk.Treeview(tree_box, columns=cols, show="tree headings", height=10)
        self.tree.heading("#0", text="Wavelength / fit")
        self.tree.column("#0", width=self.px(280), minwidth=self.px(160), anchor="w")
        for c, title, w in zip(cols, ("Power (mW)", "Voltage (V)", "Slope (V/mW)"), (100, 100, 110)):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=self.px(w), minwidth=self.px(70), anchor="center")
        scroll = ttk.Scrollbar(tree_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        if self.panel.superk is not None:
            self._build_sweep()

        bottom = ttk.Frame(pts)
        bottom.pack(fill="x", padx=6, pady=(0, 6))
        self.btn_save = ttk.Button(bottom, text="Save", width=8, command=self.save)
        self.btn_save.pack(side="right")
        self.btn_new = ttk.Button(bottom, text="New (clear points)", command=self.new_points)
        self.btn_new.pack(side="right", padx=6)
        files_btn = ttk.Button(bottom, text="Files...", command=self.open_files)
        files_btn.pack(side="right")
        ToolTip(files_btn, "This detector's saved calibrations: flag one as outdated (its readings show in "
                           "red until you recalibrate) or clear the flag.")
        self.lbl_status = _Label(bottom, text="", fg=C.muted, anchor="w", justify="left")
        self.lbl_status.pack(side="left", fill="x")
        self._status_tip = ""
        ToolTip(self.lbl_status, lambda: self._status_tip)

    # -- detector and points ---------------------------------------------------
    def _pick_detector(self):
        if self.dirty and self.key and self.key[0] != self.name():
            if not messagebox.askyesno("Calibrate", f"Discard the unsaved {self.key[0]} points?", parent=self.win):
                self.var_det.set(self.key[0])
                return
        self._start_points()

    def _start_points(self, fresh=False):
        """Start from the panel's calibration when it matches the laser/optics and gain, else empty."""
        name = self.name()
        self.key = self.current_key()
        loaded = self.panel.cals[name]
        matches = (not fresh and loaded.points
                   and self.cal.calibration_optics(loaded) == [self.key[1]]
                   and self.cal.calibration_gains(loaded) in ([], [self.key[2]]))
        if matches:
            self.points = copy.deepcopy(loaded)
            self.base_path = self.panel.cal_paths.get(name)
        else:
            self.points = self.cal.DetectorCalibration(name)
            self.base_path = None
        self._wire(self.points)
        self.dirty = False
        self.lbl_last.config(text="")
        self.refresh()

    def _wire(self, det):
        name = det.name
        model = self.panel.path_model
        det.point_transmission = lambda p: (model.transmission(name, p.wavelength_nm, p.path, p.linewidth_nm)
                                            if p.path else 1.0)

    def open_files(self):
        CalibrationFilesDialog(self)

    def new_points(self):
        if self.dirty and not messagebox.askyesno("Calibrate", "Clear the unsaved points?", parent=self.win):
            return
        self._start_points(fresh=True)

    def _typed_wavelength(self):
        r = next(r for r in self.panel.rows if r["key"] == self.name())
        if str(r["wl_entry"].cget("state")) == "disabled":
            return
        text = self.ent_wl.get().strip()
        if text == r["wl_entry"].get().strip():
            return
        r["wl_entry"].delete(0, "end")
        r["wl_entry"].insert(0, text)
        self.panel._typed_wavelength(r)
        self.refresh()

    # -- periodic --------------------------------------------------------------
    def _tick(self):
        if self._closed or not self.win.winfo_exists():
            return
        if self.meter is not None:
            self._show_meter()
        self._show_compare()
        self.refresh(light=True)
        self.win.after(METER_POLL_MS, self._tick)

    def refresh(self, light=False):
        name = self.name()
        r = next(r for r in self.panel.rows if r["key"] == name)
        laser = self.panel.laser_of(name)
        gain = self.gain()
        bits = [f"Laser: {laser}" if laser else None,
                f"Optics: {self.panel.path_model.label()}" if not laser and self.panel.path_model.slots else None,
                f"Gain: {gain} dB" if gain is not None else "Gain: not set (set it in the power panel)"]
        others = [d["name"] for d in self.panel.detectors if d["name"] != name]
        if others:
            bits.append("Only this detector's laser may reach the meter.")
        self.lbl_setup.config(text="   ".join(b for b in bits if b))
        locked = str(r["wl_entry"].cget("state")) == "disabled"
        if self.win.focus_get() is not self.ent_wl:
            want = f"{self.wavelength():g}"
            if self.ent_wl.get() != want or str(self.ent_wl.cget("state")) != ("disabled" if locked else "normal"):
                self.ent_wl.configure(state="normal")
                self.ent_wl.delete(0, "end")
                self.ent_wl.insert(0, want)
                self.ent_wl.configure(state="disabled" if locked else "normal")
        self.lbl_wl.config(text=r["wl_src"].cget("text"))
        if self.meter is not None and self.meter.state.connected:
            s = self.meter.state
            if s.wavelength_nm is None or abs(s.wavelength_nm - self.wavelength()) > METER_WL_TOLERANCE_NM:
                if getattr(self, "_sent_wl", None) != self.wavelength():
                    self._sent_wl = self.wavelength()
                    self.meter.set_wavelength(self.wavelength())
        self._show_dark()
        self._update_state()
        if not light:
            self._fill_tree()

    def _update_state(self):
        key = self.current_key()
        blocked = None
        if key[2] is None:
            blocked = f"Set the {key[0]} gain in the power panel first."
        elif self.points is not None and self.dirty and key != self.key:
            blocked = (f"These points are for {self.describe_key(self.key)}, but now it is "
                       f"{self.describe_key(key)}. Switch back, or Save or clear them (New) first.")
        elif key != self.key and self._busy is None:
            self._start_points()  # nothing collected yet: follow the change
            return
        elif key not in self.dark and self._dark_laser() is None:
            blocked = "Measure the dark first (laser off)."
        elif self.meter is None or not self.meter.state.connected:
            if not self.ent_power.get().strip():
                blocked = "Type the meter reading, or connect the meter."
        if self._sweep is not None:
            self.btn_add.configure(state="disabled")
            self.btn_dark.configure(state="disabled")
            self.btn_save.configure(state="disabled")
            self.btn_new.configure(state="disabled")
            self.lbl_hint.config(text="Sweep running.", fg=C.muted)
            self._update_sweep_buttons()
            self._show_sweep_section()
            return
        self.btn_new.configure(state="normal")
        self._update_sweep_buttons(blocked)
        can_add = blocked is None and self._busy is None
        self.btn_add.configure(state="normal" if can_add else "disabled")
        self.btn_dark.configure(state="normal" if self._busy is None and key[2] is not None else "disabled")
        self.btn_save.configure(state="normal" if (self.dirty and self._busy is None) else "disabled")
        if self._busy == "dark":
            hint = "Measuring the dark: waiting for the meter to settle..."
        elif self._busy == "add":
            hint = "Reading: waiting for the meter to settle, then the photodiode..."
        elif blocked:
            hint = blocked
        else:
            hint = ("Change only the power (e.g. the filter wheel), then Read + Add. 3-5 levels per wavelength.")
        self.lbl_hint.config(text=hint, fg=C.red if blocked and "points are for" in blocked else C.muted)
        self._post_hint(hint, important=bool(blocked and "points are for" in blocked) or self._busy is not None)
        source = f"adding to {self.base_path.name}" if self.base_path else "new calibration"
        self._status_tip = f"{len(self.points.points)} points, {source}" + (" (unsaved)" if self.dirty else "")
        self.lbl_status.config(text=f"{len(self.points.points)} points" + (", unsaved" if self.dirty else ""),
                               fg=C.orange if self.dirty else C.muted)
        self._show_sweep_section()

    def _post_hint(self, hint, important):
        """Send a hint to the status bar once (not every tick), when it matters."""
        if hint != self._last_hint:
            self._last_hint = hint
            if important:
                self._msg.set(hint)

    def _show_sweep_section(self):
        """The SuperK sweep only shows while the detector sees the SuperK."""
        frm = getattr(self, "_sweep_frame", None)
        if frm is None:
            return
        want = self._sweep is not None or self.panel._superk_follows(self.name())
        if want and not frm.winfo_ismapped() and frm.winfo_manager() == "":
            frm.pack(fill="x", padx=10, pady=4, after=self._dark_frame)
        elif not want and frm.winfo_manager() != "":
            frm.pack_forget()

    def _show_dark(self):
        d = self.dark.get(self.current_key())
        if d is None:
            self.lbl_dark.config(text="not measured")
            self._dark_tip = ""
            return
        v, m = d
        self.lbl_dark.config(text=f"{v * 1000:+.2f} mV")
        self._dark_tip = (f"Photodiode dark {v * 1000:+.2f} mV" +
                          (f", meter dark {m * 1000:+.3g} µW (subtracted from meter readings)" if m is not None
                           else "") + f" for {self.describe_key(self.current_key())}.")

    def _fill_tree(self):
        self.tree.delete(*self.tree.get_children())
        det = self.points
        fits = {wl: (k, off, n) for wl, k, off, n in det.fit_by_wavelength()} if det.points else {}
        newest_wl = det.points[-1].wavelength_nm if det.points else None
        for wl in sorted({p.wavelength_nm for p in det.points}):
            fit = fits.get(wl)
            label = f"{wl:g} nm" + (f": {fit[0]:.4g} V/mW, offset {fit[1] * 1000:+.1f} mV" if fit else "")
            parent = self.tree.insert("", "end", iid=f"w{wl}", text=label, open=(wl == newest_wl),
                                      values=("", "", f"{fit[0]:.4g}" if fit else ""))
            for i, p in enumerate(det.points):
                if p.wavelength_nm != wl:
                    continue
                k = (p.voltage_v - fit[1]) / p.power_mw if (fit and p.power_mw > 0) else None
                self.tree.insert(parent, "end", iid=f"p{i}", text="dark" if p.power_mw == 0 else "",
                                 values=(f"{p.power_mw:.5g}", f"{p.voltage_v:.5f}", f"{k:.4g}" if k else ""))
        if det.points:
            last = f"p{len(det.points) - 1}"
            if self.tree.exists(last):
                self.tree.see(last)

    # -- meter -----------------------------------------------------------------
    def toggle_meter(self):
        from qt3utils.applications.qt3power.pm100d import MeterWorker, PM100D, SimulatedPM100D
        if self.meter is not None:
            self.meter.close()
            self.meter = None
            self.btn_meter.config(text="Connect")
            self.lbl_meter_status.config(text="not connected", fg=C.muted)
            self.lbl_meter.config(text="--")
            return
        resource = self.cal.load_settings().get("pm100d_resource", "")
        factory = SimulatedPM100D if resource == "SIM" else (lambda: PM100D(resource or None))
        self.meter = MeterWorker(factory)
        self._sent_wl = None
        self.btn_meter.config(text="Disconnect")
        self.lbl_meter_status.config(text="connecting...", fg=C.muted)

    def _show_meter(self):
        s = self.meter.state
        if not s.connected:
            if s.error:
                self.lbl_meter_status.config(text=f"error: {s.error}", fg=C.red)
                self.meter = None
                self.btn_meter.config(text="Connect")
            return
        wl_ok = s.wavelength_nm is not None and abs(s.wavelength_nm - self.wavelength()) <= METER_WL_TOLERANCE_NM
        model = s.idn.split(",")[1] if "," in s.idn else s.idn
        text = f"{model}, set to " + (f"{s.wavelength_nm:g} nm" if s.wavelength_nm is not None else "? nm")
        self.lbl_meter_status.config(text=text + (f"; {s.error}" if s.error else ""),
                                     fg=C.red if s.error else (C.green if wl_ok else C.orange))
        self.lbl_meter.config(text="--" if s.power_mw is None else _fmt_mw(s.power_mw))

    def _compare_values(self):
        """(panel mW, meter mW minus its dark, photodiode V, dark subtracted?) or None."""
        s = self.meter.state if self.meter is not None else None
        name = self.name()
        if s is None or not s.connected or s.power_mw is None or name not in self.panel.last:
            return None
        v = self.panel.last[name][0]
        try:
            panel_mw = self.panel.to_mw(name, v)
        except Exception:
            return None
        meter_dark = (self.dark.get(self.current_key()) or (None, None))[1]
        meter = s.power_mw - (meter_dark or 0.0)
        return panel_mw, meter, v, meter_dark is not None

    def _show_compare(self):
        vals = self._compare_values()
        if vals is None:
            self.lbl_compare.config(text="Panel vs meter: connect the meter" if self.meter is None else "")
            return
        panel_mw, meter, v, dark = vals
        diff = (panel_mw / meter - 1) * 100 if abs(meter) > 1e-9 else float("nan")
        big = abs(diff) >= 2
        self.lbl_compare.config(
            text=f"Panel {_fmt_mw(panel_mw)} vs meter {_fmt_mw(meter)}{' (dark subtracted)' if dark else ''}: "
                 f"{diff:+.1f}%", fg=C.orange if big else C.muted)
        now = time.time()
        if self._log_file is not None and now - self._log_last >= COMPARE_LOG_S:
            self._log_last = now
            name = self.name()
            try:
                with open(self._log_file, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')},{name},"
                            f"\"{self.describe_key(self.current_key())}\",{self.wavelength():g},"
                            f"{v:.6f},{panel_mw:.6g},{meter:.6g},{diff:.3f}\n")
            except OSError as e:
                self.lbl_log.config(text=f"log error: {e}", fg=C.red)
                self._log_file = None
                self.var_log.set(False)

    def _toggle_compare_log(self):
        if not self.var_log.get():
            if self._log_file is not None:
                self.lbl_log.config(text=f"saved {self._log_file.name}", fg=C.muted)
            self._log_file = None
            return
        try:
            COMPARE_LOG_DIR.mkdir(parents=True, exist_ok=True)
            path = COMPARE_LOG_DIR / f"qt3power_compare_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            with open(path, "w", encoding="utf-8") as f:
                f.write("time,detector,setup,wavelength_nm,photodiode_V,panel_mW,meter_mW,panel_vs_meter_pct\n")
        except OSError as e:
            self.lbl_log.config(text=f"log error: {e}", fg=C.red)
            self.var_log.set(False)
            return
        self._log_file = path
        self._log_last = 0.0
        self.lbl_log.config(text=f"logging to {path.name}", fg=C.muted)
        logger.info("panel vs meter log: %s", path)

    def _meter_ready(self):
        s = self.meter.state if self.meter is not None else None
        return (s is not None and s.connected and s.wavelength_nm is not None
                and abs(s.wavelength_nm - self.wavelength()) <= METER_WL_TOLERANCE_NM)

    def _wait_settled(self, then, near_zero=False):
        """Call then(readings of the last window) once the meter's two last windows agree."""
        if not self._meter_ready():
            then(None)
            return
        self.meter.clear_history()
        t0 = time.monotonic()

        def poll():
            if self._closed:
                return
            waited = time.monotonic() - t0
            both = self.meter.recent(2 * SETTLE_WINDOW_S)
            last = self.meter.recent(SETTLE_WINDOW_S)
            prev = both[: len(both) - len(last)]
            if waited >= SETTLE_MIN_S and len(prev) >= 2 and len(last) >= 2:
                a, b = sum(prev) / len(prev), sum(last) / len(last)
                if abs(b - a) <= max(SETTLE_TOL * abs(b), SETTLE_ABS_TOL_MW if near_zero else 0.0):
                    then(last)
                    return
            if waited > SETTLE_TIMEOUT_S:
                if messagebox.askyesno("Calibrate", f"The meter is still changing after {SETTLE_TIMEOUT_S:g} s. "
                                       "Use its last readings anyway?", parent=self.win):
                    then(last)
                else:
                    self._done_busy()
                return
            self.win.after(100, poll)
        poll()

    # -- reading the photodiode --------------------------------------------------
    def _read(self, then):
        """Average READ_BURSTS bursts of this detector on the DAQ worker; then(volts, peak) or then(None, error)."""
        from qt3utils.applications.qt3microscope.panels.power_cal import read_burst
        p = self.panel
        name = self.name()
        channels = [d["channel"] for d in p.detectors]
        idx = [d["name"] for d in p.detectors].index(name)

        def job():
            vals, peak = [], 0.0
            for _ in range(READ_BURSTS):
                means, peaks = read_burst(p.device, channels, p.samples, p.rate_hz)
                vals.append(means[idx])
                peak = max(peak, peaks[idx])
            return sum(vals) / len(vals), peak

        def done(ok, result):
            if self._closed:
                return
            if not ok:
                then(None, result)
            else:
                then(*result)
        p.worker.submit("calibration read", job, done)

    def _done_busy(self):
        self._busy = None
        if self.meter is not None:
            self.meter.stop_capture()
        self._update_state()

    # -- dark --------------------------------------------------------------------
    def _dark_laser(self):
        """What switches the laser this detector sees now, else None: the laser panel (VQLM: 532 nm),
        or the SuperK (its shutter) when the detector follows a connected SuperK."""
        name = self.name()
        sk = self.panel.superk
        if sk is not None and sk.connected and self.panel._superk_follows(name):
            return _SuperKSwitch(sk, self.win)
        want = next((d.get("dark_laser") for d in self.panel.detectors if d["name"] == name), None)
        laser = getattr(self.panel.hub, "laser", None)
        if not want or laser is None or self.panel.laser_of(name) != str(want):
            return None
        return laser

    def measure_dark(self, then=None):
        """Dark reading for this detector, laser and gain. When the laser panel switches this laser,
        the laser is turned off for it and back on after (unless it was known to be off); otherwise the user turns it off.
        then(ok) runs after."""
        if self._busy:
            return
        if self._wl_blocked():
            if then is not None:
                then(False)
            return
        self._busy = "dark"
        key = self.current_key()
        laser = self._dark_laser()
        was_on = laser.laser_state if laser is not None else None
        self._update_state()

        def end(ok):
            self._busy = None
            self.refresh()
            if then is not None:
                then(ok)

        def restore(ok):
            # Back on unless it was known to be off: the laser panel often doesn't know the
            # state (after a restart it says "unknown"), and points need the laser on anyway.
            if laser is not None and was_on is not False:
                self.lbl_hint.config(text="Turning the laser back on...", fg=C.muted)
                def back(ok2, err):
                    if not ok2:
                        messagebox.showerror("Measure Dark", f"Could not turn the laser back on: {err}",
                                             parent=self.win)
                    end(ok and ok2)
                laser.switch(True, back)
            else:
                end(ok)

        def settled(readings):
            if self.meter is not None and self._meter_ready():
                self.meter.start_capture()
            self._read(lambda v, peak: finish(v, peak, readings))

        def finish(v, peak, readings):
            captured = self.meter.stop_capture() if self.meter is not None else []
            if self._closed:
                return
            if v is None:
                messagebox.showerror("Measure Dark", f"DAQ read failed: {peak}", parent=self.win)
                restore(False)
                return
            m = list(captured) + list(readings or [])
            meter_dark = sum(m) / len(m) if m else None
            if meter_dark is not None and meter_dark > METER_DARK_WARN_MW:
                if not messagebox.askyesno(
                        "Measure Dark",
                        f"The meter reads {meter_dark * 1000:.3g} µW with the laser supposedly off. Room light is "
                        "normally a few µW at most.\n\nYes: subtract it anyway. No: don't subtract a meter dark "
                        "(the photodiode dark is still kept).", parent=self.win):
                    meter_dark = None
            self.dark[key] = (v, meter_dark)
            logger.info("calibration dark %s: %.6f V, meter %s mW%s", key, v, meter_dark,
                        " (laser switched off automatically)" if laser is not None else "")
            restore(True)

        def wait_dark():
            if self._meter_ready():
                self._wait_settled(settled, near_zero=True)
            else:
                self.win.after(int(1000 * SETTLE_MIN_S), lambda: settled(None))

        if laser is None:
            wait_dark()
            return
        self.lbl_hint.config(text="Turning the laser off for the dark reading...", fg=C.muted)

        def off_done(ok, err):
            if not ok:
                messagebox.showerror("Measure Dark", f"Could not turn the laser off ({err}). Turn it off by "
                                     "hand and press Measure Dark again.", parent=self.win)
                end(False)
                return
            wait_dark()
        laser.switch(False, off_done)

    # -- points --------------------------------------------------------------------
    def add_point(self):
        if self._busy or self._sweep is not None or str(self.btn_add.cget("state")) == "disabled":
            return
        if self._wl_blocked():
            return
        typed = self.ent_power.get().strip()
        power = None
        if typed:
            try:
                power = float(typed)
                if power <= 0:
                    raise ValueError("it must be above 0")
            except ValueError as e:
                messagebox.showerror("Read + Add", f"Check the power: {e}", parent=self.win)
                return
        elif not self._meter_ready():
            messagebox.showerror("Read + Add", "The meter is not connected or not set to this wavelength yet. "
                                 "Type the power instead, or wait a moment.", parent=self.win)
            return
        if not self._path_ok():
            return
        if self.current_key() not in self.dark:
            # The laser panel switches this laser: take the dark automatically first.
            self.measure_dark(then=lambda ok: ok and self.add_point())
            return
        self._busy = "add"
        self._update_state()

        def done(ok):
            self._busy = None
            if ok:
                self.ent_power.delete(0, "end")
            self.refresh()
        if power is None:
            self._wait_settled(lambda readings: self._read_and_add(None, readings, done))
        else:
            self._read_and_add(power, None, done)

    def _path_ok(self, quiet=False):
        name, wl = self.name(), self.wavelength()
        path = self.installed()
        t_path = self.panel.path_model.transmission(name, wl, path, self.panel.linewidth_of(name))
        if t_path < self.cal.MIN_PATH_TRANSMISSION:
            if not quiet:
                messagebox.showerror("Read + Add", f"Only {t_path * 100:.2f}% of the {name} beam reaches the "
                                     f"objective at {wl:g} nm with {self.panel.path_model.label(path)}.",
                                     parent=self.win)
            return False
        return True

    def _read_and_add(self, power, settled_readings, then, quiet=False):
        """Read the photodiode (and average the meter over it when power is None), add the point,
        then call then(added: bool). quiet: report problems in the sweep line instead of dialogs."""
        name, wl, key = self.name(), self.wavelength(), self.key
        path = self.installed()
        lw = self.panel.linewidth_of(name)
        use_meter = power is None
        if use_meter:
            self.meter.start_capture()

        def fail(msg):
            if quiet:
                self.lbl_sweep.config(text=msg, fg=C.red)
            else:
                messagebox.showerror("Read + Add", msg, parent=self.win)
            then(False)

        def finish(v, peak):
            captured = self.meter.stop_capture() if (use_meter and self.meter is not None) else []
            if self._closed:
                return
            if v is None:
                fail(f"DAQ read failed: {peak}")
                return
            if self.current_key() != key or abs(self.wavelength() - wl) > 1e-6:
                fail("The laser, gain or wavelength changed during the reading, so the point was not added.")
                return
            if peak >= 0.95 * 10.0:
                fail(f"{name} saturated ({peak:.2f} V peak), so the point was not added. "
                     "Lower the gain or the power.")
                return
            p_mw = power
            if use_meter:
                m = list(captured) + list(settled_readings or [])
                if not m:
                    fail("No meter reading arrived.")
                    return
                p_mw = sum(m) / len(m) - (self.dark[key][1] or 0.0)
                if p_mw <= 0:
                    fail(f"The meter read {p_mw:.4g} mW at {wl:g} nm. Is the beam on the sensor?")
                    return
            det = self.points
            gain = key[2]
            if not any(p.power_mw == 0 and p.wavelength_nm == wl for p in det.points):
                det.points.append(self.cal.CalibrationPoint(wl, 0.0, self.dark[key][0], path, lw, gain))
            det.points.append(self.cal.CalibrationPoint(wl, p_mw, v, path, lw, gain))
            self.dirty = True
            self.lbl_last.config(text=f"added {_fmt_mw(p_mw)}{' (meter)' if use_meter else ''} -> {v:.5f} V")
            logger.info("calibration point %s %g nm: %.6g mW, %.6f V", name, wl, p_mw, v)
            then(True)
        self._read(finish)

    # -- automatic SuperK sweep ---------------------------------------------------------
    def _build_sweep(self):
        settings = self.cal.load_settings()
        frm = ttk.LabelFrame(self._left, text="Automatic sweep (SuperK + power meter)")
        self._sweep_frame = frm
        r1 = ttk.Frame(frm)
        r1.pack(fill="x", padx=6, pady=(4, 2))
        ttk.Label(r1, text="Wavelengths (nm)").pack(side="left")
        self.ent_sweep_wl = ttk.Entry(r1, width=22)
        self.ent_sweep_wl.insert(0, settings.get("sweep_wavelengths", "450-1000:5"))
        self.ent_sweep_wl.pack(side="left", padx=4)
        r1b = ttk.Frame(frm)
        r1b.pack(fill="x", padx=6, pady=2)
        ttk.Label(r1b, text="Powers (x max)").pack(side="left")
        self.ent_sweep_p = ttk.Entry(r1b, width=14)
        self.ent_sweep_p.insert(0, settings.get("sweep_powers", "1, 0.5, 0.15")
                                if settings.get("sweep_fractions", True) else "1, 0.5, 0.15")
        self.ent_sweep_p.pack(side="left", padx=4)
        ToolTip(r1b, "Powers: SuperK power setpoints as fractions of the maximum it reports for that wavelength "
                     "and bandwidth (1, 0.5, 0.15 = max, half, about 1/7).")
        ToolTip(r1, "Wavelengths: values and ranges, e.g. 500-750:25, 800, 980 (ranges include both ends).\n"
                    "Powers: SuperK power setpoints as fractions of the maximum it reports for that wavelength "
                    "and bandwidth (1, 0.5, 0.15 = max, half, about 1/7).")
        r2 = ttk.Frame(frm)
        r2.pack(fill="x", padx=6, pady=2)
        ttk.Label(r2, text="Bandwidth (nm)").pack(side="left")
        self.ent_sweep_bw = ttk.Entry(r2, width=6)
        self.ent_sweep_bw.insert(0, f"{settings.get('qt3microscope_sweep_bandwidth_nm', 10):g}")
        self.ent_sweep_bw.pack(side="left", padx=4)
        ttk.Label(r2, text="Settle within (%)").pack(side="left", padx=(10, 0))
        self.ent_settle = ttk.Entry(r2, width=5)
        self.ent_settle.insert(0, f"{settings.get('sweep_settle_pct', 1):g}")
        self.ent_settle.pack(side="left", padx=4)
        r3 = ttk.Frame(frm)
        r3.pack(fill="x", padx=6, pady=(2, 4))
        self.btn_sweep = tk.Button(r3, text="Start Sweep", bg=C.go, fg="white", activebackground=C.go,
                                   activeforeground="white", disabledforeground=C.faint, command=self.start_sweep)
        self.btn_sweep.pack(side="left", padx=(0, 4))
        self.btn_sweep_stop = tk.Button(r3, text="Stop", bg=C.stop, fg="white", activebackground=C.stop,
                                        activeforeground="white", disabledforeground=C.faint,
                                        command=lambda: self.stop_sweep("stopped"))
        self.btn_sweep_stop.pack(side="left")
        ToolTip(r2, f"For each wavelength and power: set the SuperK filter, wait for its motors and the meter "
                    f"(at least {SETTLE_MIN_S:g} s, then the averages of two {SETTLE_WINDOW_S:g} s windows agree "
                    "within 'Settle within'), then read the photodiode and add the point. The SuperK's filter "
                    "settings are restored at the end. Emission is never touched.")
        self.lbl_sweep = _Label(frm, text="", fg=C.muted, anchor="w", justify="left")
        self.lbl_sweep.pack(fill="x", padx=6, pady=(0, 4))
        _no_grow(self.lbl_sweep, self.px(120))

    def _update_sweep_buttons(self, blocked=None):
        if not hasattr(self, "btn_sweep"):
            return
        running = self._sweep is not None
        self.btn_sweep_stop.configure(state="normal" if running else "disabled")
        why = None
        if not running:
            sk = self.panel.superk
            if not self.panel._superk_follows(self.name()):
                why = f"The sweep needs a detector that sees the SuperK ({self.name()} sees "
                why += f"{self.panel.laser_of(self.name()) or 'another laser'} now)."
            elif not sk.connected:
                why = "Connect the SuperK in the power panel (close NKT CONTROL's Ethernet link first)."
            elif self.meter is None or not self.meter.state.connected:
                why = "Connect the power meter to sweep."
            elif blocked:
                why = blocked
            if why and self.lbl_sweep.cget("fg") != C.red:
                self.lbl_sweep.config(text=why, fg=C.muted)
            elif not why and self.lbl_sweep.cget("text").startswith(("The sweep needs", "Connect the")):
                self.lbl_sweep.config(text="")
        self.btn_sweep.configure(state="normal" if (not running and why is None and self._busy is None
                                                    and not self._sweep_starting)
                                 else "disabled")

    def start_sweep(self):
        if self._busy or self._sweep is not None or self._sweep_starting:
            return
        if self._wl_blocked():
            return
        self._update_state()
        if self.current_key() != self.key:
            messagebox.showerror("Sweep", self.lbl_hint.cget("text"), parent=self.win)
            return
        from qt3utils.applications.qt3power.main import parse_number_list, parse_wavelength_list
        try:
            wls = parse_wavelength_list(self.ent_sweep_wl.get())
            fracs = parse_number_list(self.ent_sweep_p.get())
            bw = float(self.ent_sweep_bw.get())
            tol = float(self.ent_settle.get()) / 100
            if not (0 < max(fracs) <= 1 and min(fracs) > 0):
                raise ValueError("powers are fractions of the maximum, above 0 and at most 1")
            if bw <= 0 or tol <= 0:
                raise ValueError("bandwidth and settle tolerance must be above 0")
        except ValueError as e:
            messagebox.showerror("Sweep", f"Check the sweep settings: {e}", parent=self.win)
            return
        try:
            self.cal.update_settings({"sweep_wavelengths": self.ent_sweep_wl.get(),
                                      "sweep_powers": self.ent_sweep_p.get(), "sweep_fractions": True,
                                      "sweep_settle_pct": tol * 100, "qt3microscope_sweep_bandwidth_nm": bw})
        except OSError:
            pass
        n = len(wls) * len(fracs)
        if not messagebox.askyesno(
                "Sweep", f"Record {n} points ({len(wls)} wavelengths x {len(fracs)} powers) at {bw:g} nm "
                f"bandwidth? About {n * 2.5 / 60:.0f} min.\n\nFirst a new dark is taken with the SuperK shutter "
                "closed, then the SuperK is turned on (emission on, shutter open). The filter will be changed "
                "and restored at the end. Keep the meter where it is.", parent=self.win):
            return
        self.lbl_sweep.config(text="Taking a new dark (shutter closed)...", fg=C.muted)
        self._sweep_starting = True
        self.measure_dark(then=lambda ok: self._sweep_after_dark(ok, wls, fracs, bw, tol))

    def _sweep_after_dark(self, ok, wls, fracs, bw, tol):
        if self._closed:
            return
        if not ok or self.current_key() not in self.dark:
            self._sweep_starting = False
            self.lbl_sweep.config(text="Sweep not started: the dark reading failed.", fg=C.red)
            self._update_state()
            return
        sw = self._dark_laser()
        if sw is not None and sw.laser_state is not True:
            self.lbl_sweep.config(text="Turning the SuperK on...", fg=C.muted)

            def on(ok2, err):
                if self._closed:
                    return
                if not ok2:
                    self._sweep_starting = False
                    self.lbl_sweep.config(text=f"Sweep not started: could not turn the SuperK on ({err}).",
                                          fg=C.red)
                    self._update_state()
                    return
                self._begin_sweep(wls, fracs, bw, tol)
            sw.switch(True, on)
            return
        self._begin_sweep(wls, fracs, bw, tol)

    def _begin_sweep(self, wls, fracs, bw, tol):
        self._sweep_starting = False
        if self._busy or self._sweep is not None:
            return
        n = len(wls) * len(fracs)
        sk = self.panel.superk
        self._sweep = {"wls": wls, "fracs": fracs, "bw": bw, "tol": tol, "i_wl": 0, "i_p": 0, "n": n, "done": 0,
                       "skipped": [], "t0": time.monotonic(), "original": sk.state}
        sk.paused = True
        self.lbl_sweep.config(text="Starting...", fg=C.muted)
        self._update_state()
        self._sweep_next_wavelength()

    def stop_sweep(self, why):
        sw, self._sweep = self._sweep, None
        if sw is None:
            return
        sk = self.panel.superk
        o = sw.get("original")
        if o is not None and sk.connected:
            self._superk(sk.control.set_filter(o.center_nm, o.bandwidth_nm, o.power_setpoint_mw),
                         lambda st: None, "restore")
        sk.paused = False
        extra = f"; skipped {', '.join(sw['skipped'])}" if sw["skipped"] else ""
        mins = (time.monotonic() - sw["t0"]) / 60
        self.lbl_sweep.config(text=f"Sweep {why}: {sw['done']} of {sw['n']} points in {mins:.1f} min{extra}. "
                                   "Save to keep them.", fg=C.red if why.startswith("stopped:") else C.muted)
        logger.info("calibration sweep %s: %d of %d points%s", why, sw["done"], sw["n"], extra)
        self.refresh()

    def _superk(self, future, on_ok, what):
        """Run a SuperK call from the Tk loop; on error stop the sweep."""
        def poll():
            if self._closed:
                return
            if not future.done():
                self.win.after(50, poll)
                return
            try:
                st = future.result()
            except Exception as e:
                logger.warning("SuperK %s failed: %r", what, e)
                if self._sweep is not None:
                    self.stop_sweep(f"stopped: SuperK {what} failed ({e})")
                return
            if st is not None:
                sk = self.panel.superk
                sk.state = st
                sk._notify()  # the power panel (and so this window) follows the filter
            on_ok(st)
        poll()

    def _sweep_next_wavelength(self):
        sw = self._sweep
        if sw is None:
            return
        if sw["i_wl"] >= len(sw["wls"]):
            self.stop_sweep("finished")
            return
        wl = sw["wls"][sw["i_wl"]]
        sw["i_p"] = 0
        self.lbl_sweep.config(text=f"{wl:g} nm: setting the SuperK filter...", fg=C.muted)

        def got(st):
            if self._sweep is not sw:
                return
            if not st.est_max_mw:
                self.stop_sweep(f"stopped: the SuperK reports no max power at {wl:g} nm")
                return
            sw["targets"] = [f * st.est_max_mw for f in sw["fracs"]]
            self._sweep_next_power()
        self._superk(self.panel.superk.control.set_filter(wl, sw["bw"], None), got, "set wavelength")

    def _sweep_next_power(self):
        sw = self._sweep
        if sw is None:
            return
        if sw["i_p"] >= len(sw["targets"]):
            sw["i_wl"] += 1
            self._sweep_next_wavelength()
            return
        wl, p = sw["wls"][sw["i_wl"]], sw["targets"][sw["i_p"]]

        def set_done(st):
            if self._sweep is not sw:
                return
            sw["t_change"] = time.monotonic()
            if self.meter is not None:
                self.meter.clear_history()
            self.win.after(250, self._sweep_wait)
        self._superk(self.panel.superk.control.set_filter(wl, sw["bw"], p), set_done, "set power")

    def _sweep_wait(self):
        sw = self._sweep
        if sw is None or self._closed:
            return
        if self.meter is None or not self.meter.state.connected:
            self.stop_sweep("stopped: power meter disconnected")
            return
        wl, target = sw["wls"][sw["i_wl"]], sw["targets"][sw["i_p"]]
        waited = time.monotonic() - sw["t_change"]

        def check(st):
            if self._sweep is not sw:
                return
            refresh_ok = self.current_key() == self.key and abs(self.wavelength() - wl) < 0.051
            if not refresh_ok:
                self.refresh(light=True)  # adopt the new wavelength (and send it to the meter)
            ok_wl = self._meter_ready() and abs(self.wavelength() - wl) < 0.051
            both = self.meter.recent(2 * SETTLE_WINDOW_S)
            last = self.meter.recent(SETTLE_WINDOW_S)
            prev = both[: len(both) - len(last)]
            spread = None
            if len(prev) >= 2 and len(last) >= 2:
                a, b = sum(prev) / len(prev), sum(last) / len(last)
                if b > 0:
                    spread = abs(b - a) / b
            if (not st.moving and ok_wl and waited >= SETTLE_MIN_S and spread is not None
                    and spread <= sw["tol"] and self.current_key() == self.key):
                self._sweep_record(last)
                return
            if waited > SETTLE_TIMEOUT_S * 2:
                why = ("filter motors still moving" if st.moving else "meter not at this wavelength" if not ok_wl
                       else f"meter drifting {spread * 100:.1f}%" if spread is not None else "no meter readings")
                logger.warning("sweep: %g nm, %.3g mW skipped (%s)", wl, target, why)
                sw["skipped"].append(f"{wl:g} nm/{target:.3g} mW ({why})")
                sw["i_p"] += 1
                self._sweep_next_power()
                return
            status = "filter moving" if st.moving else ("meter wavelength" if not ok_wl else (
                f"settling (drift {spread * 100:.1f}%)" if spread is not None else "settling"))
            self.lbl_sweep.config(text=f"{wl:g} nm, {_fmt_mw(target)}: {status}, {waited:.0f} s   "
                                       f"[{sw['done']}/{sw['n']}]", fg=C.muted)
            self.win.after(250, self._sweep_wait)
        self._superk(self.panel.superk.control.read_state(), check, "read")

    def _sweep_record(self, settled):
        sw = self._sweep
        if not self._path_ok(quiet=True):
            self.stop_sweep(f"stopped: almost no light reaches the objective at {self.wavelength():g} nm")
            return

        def added(ok):
            if self._sweep is not sw:
                return
            if not ok:
                self.stop_sweep("stopped: " + self.lbl_sweep.cget("text"))
                return
            sw["done"] += 1
            sw["i_p"] += 1
            elapsed = time.monotonic() - sw["t0"]
            left = elapsed / sw["done"] * (sw["n"] - sw["done"] - len(sw["skipped"]))
            self.lbl_sweep.config(text=f"[{sw['done']}/{sw['n']}] {self.lbl_last.cget('text')}; "
                                       f"about {left / 60:.0f} min left", fg=C.muted)
            self.refresh()
            self._sweep_next_power()
        self._read_and_add(None, settled, added, quiet=True)

    def delete_selected(self):
        idx = set()
        for iid in self.tree.selection():
            if iid.startswith("p"):
                idx.add(int(iid[1:]))
            else:
                idx.update(int(c[1:]) for c in self.tree.get_children(iid))
        for i in sorted(idx, reverse=True):
            del self.points.points[i]
        if idx:
            self.dirty = True
        self.refresh()

    def save(self):
        cal = self.cal
        name, optics, gain = self.key
        installed = self.points.points[0].path if self.points.points else self.installed()
        cal.CALIBRATIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = cal.CALIBRATIONS_DIR / cal.default_calibration_filename(name, installed, gain)
        try:
            cal.save_calibration(path, self.points, notes="Calibrated in QT3 Microscope")
        except OSError as e:
            messagebox.showerror("Save", f"Could not save {path}: {e}", parent=self.win)
            return
        logger.info("saved calibration %s (%d points)", path, len(self.points.points))
        self.dirty = False
        self.base_path = path
        self.panel._load_newest()
        self.panel._refresh_status()
        self.lbl_last.config(text=f"saved {path.name}")
        self._msg.set(f"Saved {len(self.points.points)} points to {path}")
        self.refresh()

    def close(self):
        if self._sweep is not None and not messagebox.askyesno("Calibrate", "Stop the sweep and close?",
                                                                parent=self.win):
            return
        if self.dirty and not messagebox.askyesno("Calibrate", "Close without saving the new points?",
                                                  parent=self.win):
            return
        if self._sweep is not None:
            self.stop_sweep("stopped: window closed")
        self._closed = True
        if self.meter is not None:
            self.meter.close()
            self.meter = None
        self.panel.calibrate_window = None
        if self.notebook is not None:
            try:
                self.notebook.unbind("<Button-2>", self._middle)
            except tk.TclError:
                pass
            try:
                self.notebook.forget(self.win)
            except tk.TclError:
                pass
        self.win.destroy()

    def lift(self):
        if self.notebook is not None:
            self.notebook.select(self.win)
        else:
            self.win.deiconify()
            self.win.lift()


def _no_grow(label, min_wrap):
    """A label whose changing text never widens its column: it asks for no width and wraps at
    whatever width the layout gives it."""
    label.configure(width=1, wraplength=min_wrap)
    label.bind("<Configure>", lambda e: label.configure(wraplength=max(e.width - 4, min_wrap)), add="+")


def _fmt_mw(p):
    return f"{p * 1000:.4g} µW" if abs(p) < 0.1 else f"{p:.4g} mW"


class _SuperKSwitch:
    """The SuperK made to look like the laser panel for the dark reading and the sweep:
    off = shutter closed; on = emission on (shutter closed, then a settle) and shutter open."""

    def __init__(self, link, widget):
        self.link = link
        self.widget = widget

    @property
    def laser_state(self):
        st = self.link.state
        if st is None or getattr(st, "emission_on", None) is None:
            return None
        return bool(st.emission_on) and getattr(st, "shutter", None) not in (0, None)

    def switch(self, on, then):
        link = self.link

        def fail(e):
            then(False, str(e))
        if not on:
            link.set_shutter(False, lambda _s: then(True, None), fail)
            return

        def open_shutter():
            if not link.connected:
                then(False, "lost the SuperK link")
                return
            link.set_shutter(True, lambda _s: then(True, None), fail)

        def emission(_s=None):
            link.set_emission(True, lambda _s: self.widget.after(SUPERK_SETTLE_MS, open_shutter), fail)
        st = link.state
        if st is not None and getattr(st, "emission_on", False):
            open_shutter()
        elif st is not None and getattr(st, "shutter", None) == 0:
            emission()
        else:
            link.set_shutter(False, emission, fail)
