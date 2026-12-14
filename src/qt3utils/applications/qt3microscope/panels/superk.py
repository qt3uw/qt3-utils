"""
SuperK panel: the NKT SuperK CHROMATUNE (formerly the qt3chromatune app), on both setups.

- Header button (the light at the sample, Kendall 2026-12-02):
    Connect (blue, not connected): unfolds the section and connects; it turns
      into the light button only once connected. QT3 Microscope opens with the
      section folded when the SuperK was not connected last time.
    OFF (gray, emission off): closes the shutter, turns emission on, waits for
      it to settle and opens the shutter -> ON. (It assumes the fiber is on
      this microscope.)
    ON (green, shutter open): closes the shutter -> CLOSED.
    CLOSED (yellow, emission on, shutter closed): opens the shutter -> ON.
  "Laser off" in the body turns emission off.
- Body: center wavelength, linewidth (filter bandwidth), output power (mW, the
  front panel's power, as a box and a slider over the range NKT CONTROL offers:
  the most it can give at this λ/Δλ down to 16 dB below that) and rep rate
  (seed rate / pulse picker ratio, with its period); each with Set and read
  back. A "check interlock" warning, and the watchdog time.
- ⚙ (shown by itself while not connected): Connect / Disconnect. Connect says why
  it can't connect: NKT CONTROL on this PC (the button becomes Show CONTROL), the
  other microscope's QT3 Microscope or NKT CONTROL (a slide-to-take-control bar
  appears), or the SuperK not answering (is it on?).

The link is the window's one SuperK link (superk_link.py), shared with the
power panel and its calibration sweep. Disconnecting and closing the window
leave emission and the shutter as they are.
"""

import logging
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.superk_link import get_link, was_connected
from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, ORANGE, RED, StatusLine, ToolTip

logger = logging.getLogger(__name__)

# CHROMATUNE filter limits: 400-1000 nm center, 5-50 nm wide (profile can change them).
CENTER_MIN_NM, CENTER_MAX_NM = 400.0, 1000.0
BW_MIN_NM, BW_MAX_NM = 5.0, 50.0
YELLOW = "#e6c200"
BLUE = "#1864ab"  # header Connect button (not connected)
SETTLE_MS = 2000
# NKT CONTROL's power range is 16 dB below the most the SuperK can give at this λ/Δλ
# (901 nm, 10.7 nm: 0.139610-5.557960 mW = exactly 16.000 dB, Kendall 2026-12-03).
POWER_RANGE_DB = 16.0


def min_power_mw(max_mw):
    return max_mw * 10 ** (-POWER_RANGE_DB / 10)  # after emission comes on, before the shutter opens
# Pulse picker ratios offered in the rep rate list (any rate can be typed).
# The pulse picker (VRR) dividers the CHROMATUNE allows (Product Guide, Table 3 "Frequency
# versus VRR factor"; CONTROL snaps to these). Others are refused.
RATIOS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 14, 16, 18, 20, 22, 25, 27, 29, 32, 34, 37, 40, 64, 128, 256, 512)


def min_bandwidth_nm(center_nm):
    """Narrowest line the laser actually emits: 5 nm at 400 nm rising about linearly to 10 nm at
    1000 nm (Product Guide). Narrower settings are accepted but emit about this width."""
    return 5.0 + 5.0 * min(max((center_nm - 400.0) / 600.0, 0.0), 1.0)


def _seed_mhz():
    try:
        from qt3utils.applications.qt3power.superk import SEED_REP_RATE_MHZ
        return float(SEED_REP_RATE_MHZ)
    except Exception:
        return 78.0


def pulse_energy_text(avg_mw, rate_mhz):
    """'35.9 pJ' = average power / rep rate (None if the rate is unknown)."""
    if avg_mw is None or not rate_mhz:
        return None
    j = avg_mw * 1e-3 / (rate_mhz * 1e6)
    for unit, f in (("µJ", 1e-6), ("nJ", 1e-9), ("pJ", 1e-12), ("fJ", 1e-15)):
        if j >= f or unit == "fJ":
            return f"{j / f:.3g} {unit}"


def rate_text(ratio, seed=None):
    """'39 MHz (25.64 ns)' for a pulse picker ratio."""
    f = (seed or _seed_mhz()) / ratio
    period_ns = 1e3 / f
    f_txt = f"{f:.4g} MHz" if f >= 1 else f"{f * 1e3:.4g} kHz"
    p_txt = f"{period_ns:.4g} ns" if period_ns < 1000 else f"{period_ns / 1e3:.4g} µs"
    return f"{f_txt} ({p_txt})"


class SuperKPanel:
    def __init__(self, section, hub, cfg, set_status=None, setup=""):
        self.section = section
        self.hub = hub
        self.cfg = dict(cfg or {})
        self.setup = setup or getattr(hub, "setup", "")
        self.set_status = set_status or (lambda value, color=GRAY, color2=None: None)
        self.limits = (float(self.cfg.pop("center_min_nm", CENTER_MIN_NM)),
                       float(self.cfg.pop("center_max_nm", CENTER_MAX_NM)),
                       float(self.cfg.pop("bw_min_nm", BW_MIN_NM)),
                       float(self.cfg.pop("bw_max_nm", BW_MAX_NM)))
        self.max_ratio = int(self.cfg.pop("max_picker_ratio", 512))
        self.seed = _seed_mhz()
        self.link = get_link(hub, section.body, self.cfg, setup=self.setup)
        self._busy = ""  # what is running ("" = nothing)
        self._auto_gear = False
        self._filled = False
        self._warned_interlock = False
        self._peer_note_hidden = None  # the peer note the × hid (shown again when it changes)
        self._build(section.body)
        # Opening with the SuperK disconnected (and not reconnecting): the section starts
        # folded and its header button says Connect (Kendall 2026-12-03).
        if not self.link.connected and not was_connected():
            section.set_open(False)
        self.link.listen(self._changed)
        self._changed()

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        gear = self.section.settings()
        conn = ttk.Frame(gear)
        conn.pack(fill="x")
        self.conn_dot = tk.Canvas(conn, width=14, height=14, highlightthickness=0)
        self.conn_dot.pack(side="left")
        self._dot = self.conn_dot.create_oval(2, 2, 12, 12, fill=GRAY, outline="")
        self.conn_var = tk.StringVar(value="Not connected")
        # The status gets its own full-width line (it was cut off next to the buttons on the TQLM).
        wrap = int(320 * max(1.0, body.winfo_fpixels("1i") / 96.0))
        self.dismiss_btn = tk.Button(conn, text="×", width=2, padx=0, pady=0, bd=0, relief="flat",
                                     fg=C.muted, bg=C.bg, activebackground=C.header_active,
                                     cursor="hand2", command=self.dismiss)
        ToolTip(self.dismiss_btn, "Dismiss this message. Nothing is sent to the SuperK or the other PC; "
                "Connect tries again.")
        ttk.Label(conn, textvariable=self.conn_var, wraplength=wrap, justify="left").pack(
            side="left", padx=(6, 6), fill="x", expand=True)
        btns = ttk.Frame(gear)
        btns.pack(fill="x", pady=(4, 0))
        self.disconnect_btn = ttk.Button(btns, text="Disconnect", command=self.link.disconnect)
        self.disconnect_btn.pack(side="right")
        self.connect_btn = ttk.Button(btns, text="Connect", command=self._connect)
        self.connect_btn.pack(side="right", padx=(0, 4))
        peer = self.link.peer_name if self.link.peer else ""
        ToolTip(self.connect_btn, "Connects to the SuperK over Ethernet. "
                + (f"First asks the {peer} QT3 Microscope whether it holds the SuperK. " if peer else "")
                + "The SuperK takes one program at a time: close NKT CONTROL's Ethernet link first. "
                "The power panel and its calibration sweep use this same connection.")
        ToolTip(self.disconnect_btn, "Lets go of the SuperK so the other microscope or NKT CONTROL can "
                "connect. Emission and the shutter are left as they are.")
        wrap2 = int(330 * max(1.0, body.winfo_fpixels("1i") / 96.0))
        self.peer_lbl = tk.Label(gear, text="", fg=C.muted, anchor="w", justify="left", wraplength=wrap2)
        self.peer_lbl.pack(fill="x", pady=(4, 0))
        # Taking the SuperK from the other microscope: slide to unlock (Kendall 2026-12-03).
        self.take_frame = ttk.Frame(gear)
        self.take_lbl = tk.Label(self.take_frame, text="", fg=C.muted, anchor="w", justify="left", wraplength=wrap2)
        self.take_lbl.pack(fill="x")
        self.slider = SlideToConfirm(self.take_frame, "slide to take control", self.link.take_over,
                                     scale=max(1.0, body.winfo_fpixels("1i") / 96.0))
        self.slider.pack(anchor="w", pady=(2, 0))

        rb = ttk.Frame(body)
        rb.pack(fill="x", pady=(0, 2))
        self.wl_read = tk.Label(rb, text="—", font=("TkDefaultFont", 16, "bold"), fg=C.reading)
        self.wl_read.pack(side="left")
        self.info_read = tk.Label(rb, text="", font=("TkDefaultFont", 11), fg=C.muted)
        self.info_read.pack(side="left", padx=(10, 0), anchor="s", pady=(0, 2))
        self.out_lbl = tk.Label(body, text="", fg=C.muted, anchor="w")
        self.out_lbl.pack(fill="x")
        ToolTip(self.out_lbl, "Average output power (the SuperK's own photodiode after the filter) and energy per "
                "pulse = average power ÷ rep rate. Peak power would also need the pulse length, which the "
                "SuperK doesn't report.")

        grid = ttk.Frame(body)
        grid.pack(fill="x", pady=(2, 0))
        grid.columnconfigure(4, weight=1)

        def label(text, row, col, **kw):
            ttk.Label(grid, text=text).grid(row=row, column=col, sticky="w", **kw)

        # Row 0: wavelength + linewidth.
        label("λ", 0, 0)
        f0 = ttk.Frame(grid)
        f0.grid(row=0, column=1, columnspan=3, sticky="w", pady=1)
        self.wl_entry = ttk.Entry(f0, width=7)
        self.wl_entry.pack(side="left", padx=(4, 2))
        ttk.Label(f0, text="nm   Δλ").pack(side="left")
        self.bw_entry = ttk.Entry(f0, width=5)
        self.bw_entry.pack(side="left", padx=(4, 2))
        ttk.Label(f0, text="nm").pack(side="left")
        ToolTip(self.wl_entry, lambda: f"Center wavelength: {self.limits[0]:g} to {self.limits[1]:g} nm.")
        ToolTip(self.bw_entry, lambda: f"Linewidth (filter bandwidth): {self.limits[2]:g} to {self.limits[3]:g} nm. "
                "The narrowest line the laser actually emits grows from 5 nm at 400 nm to about 10 nm at 1000 nm"
                + (f" (about {min_bandwidth_nm(self.link.state.center_nm):.1f} nm at {self.link.state.center_nm:g} nm)"
                   if self.link.state is not None else "") + ".")
        self.set_btn = ttk.Button(grid, text="Set", width=4, command=self.set_filter)
        self.set_btn.grid(row=0, column=5, sticky="e", padx=(4, 0))
        lo, hi, blo, bhi = self.limits
        ToolTip(self.set_btn, f"Sets the CHROMATUNE filter: center {lo:g}-{hi:g} nm, linewidth (bandwidth) "
                f"{blo:g}-{bhi:g} nm, and reads it back. The power panel follows it.")

        # Row 1: power.
        label("P", 1, 0)
        f1 = ttk.Frame(grid)
        f1.grid(row=1, column=1, columnspan=4, sticky="w", pady=1)
        self.p_entry = ttk.Entry(f1, width=7)
        self.p_entry.pack(side="left", padx=(4, 2))
        ttk.Label(f1, text="mW").pack(side="left")
        self.pmax_lbl = tk.Label(f1, text="", fg=C.muted)
        self.pmax_lbl.pack(side="left", padx=(8, 0))
        self.p_btn = ttk.Button(grid, text="Set", width=4, command=self.set_power)
        self.p_btn.grid(row=1, column=5, sticky="e", padx=(4, 0))
        ToolTip(self.p_btn, "Output power setpoint in mW (the front panel's power), read back. The laser "
                "ignores a setpoint it can't reach: the range shown is what NKT CONTROL offers at this wavelength "
                "and linewidth.")

        # Row 2: power slider over the range the SuperK can give at this λ/Δλ (Kendall
        # 2026-12-02). Dragging shows the value in the box; letting go sets it.
        bar = ttk.Frame(grid)
        bar.grid(row=2, column=1, columnspan=5, sticky="ew", padx=(4, 0), pady=(0, 2))
        self.pmin_lbl = tk.Label(bar, text="", fg=C.muted, font=("TkDefaultFont", 8))
        self.pmin_lbl.pack(side="left")
        self.p_var = tk.DoubleVar(value=0.0)
        self.p_scale = ttk.Scale(bar, from_=0.0, to=1.0, orient="horizontal", variable=self.p_var,
                                 command=self._slider_moved)
        self.p_scale.pack(side="left", fill="x", expand=True, padx=4)
        self.prange_lbl = tk.Label(bar, text="", fg=C.muted, font=("TkDefaultFont", 8))
        self.prange_lbl.pack(side="left")
        self.p_scale.bind("<ButtonRelease-1>", lambda e: self._slider_released())
        ToolTip(self.p_scale, lambda: "Output power: drag, then let go to set it. The bar spans the range NKT CONTROL "
                f"offers at {self._range_text()}: the most the SuperK can give, down to {POWER_RANGE_DB:g} dB below it. Type an exact value in the box above.")
        self._slider_dragging = False
        self._slider_hold = None  # released value, kept until its Set finishes (no jump back)
        self._p_range_max = None

        # Row 2: rep rate.
        label("Rep", 3, 0)
        self.rate_var = tk.StringVar()
        self.rate_box = ttk.Combobox(grid, textvariable=self.rate_var, width=22,
                                     values=[rate_text(r, self.seed) for r in RATIOS if r <= self.max_ratio])
        self.rate_box.grid(row=3, column=1, columnspan=4, sticky="w", padx=(4, 0), pady=1)
        self.rate_btn = ttk.Button(grid, text="Set", width=4, command=self.set_rate)
        self.rate_btn.grid(row=3, column=5, sticky="e", padx=(4, 0))
        ToolTip(self.rate_btn, f"Repetition rate: the {self.seed:g} MHz seed divided by a whole number (the "
                "pulse picker ratio). Pick one or type a rate in MHz; the nearest possible rate is set and "
                "read back, with its period.")

        for e, b in ((self.wl_entry, self.set_btn), (self.bw_entry, self.set_btn),
                     (self.p_entry, self.p_btn), (self.rate_box, self.rate_btn)):
            e.bind("<Return>", lambda ev, b=b: b.invoke())
            e.bind("<KP_Enter>", lambda ev, b=b: b.invoke())

        # Warnings, watchdog, Laser off.
        bottom = ttk.Frame(body)
        bottom.pack(fill="x", pady=(4, 0))
        self.warn_lbl = tk.Label(bottom, text="", fg=C.red, anchor="w", font=("TkDefaultFont", 9, "bold"))
        self.warn_lbl.pack(side="left")
        ToolTip(self.warn_lbl, lambda: "The SuperK reports its interlock as not OK (register 0x32 = "
                f"0x{(getattr(self.link.state, 'interlock_raw', 0) or 0):04X}), so emission can't come on. Check "
                "the doors, key switch and interlock plug, then reset it on the front panel or in NKT CONTROL.")
        self.wd_lbl = tk.Label(bottom, text="", fg=C.muted, anchor="w")
        self.wd_lbl.pack(side="left", padx=(6, 0))
        ToolTip(self.wd_lbl, "Watchdog: if no program talks to the SuperK for this many seconds (closed, "
                "crashed, disconnected), the laser turns emission off by itself. 0 = off. While connected, "
                "this section reads it every 2 s, which keeps it alive.")
        self.off_btn = ttk.Button(bottom, text="Laser off", command=self.laser_off)
        self.off_btn.pack(side="right")
        ToolTip(self.off_btn, "Turns SuperK emission off (for when you are done). The header button only "
                "opens and closes the shutter while emission is on.")

        self.msg = StatusLine(self.hub, "SuperK", self.section)

        self.em_btn = tk.Button(self.section.quick, text="OFF", width=7, padx=4, pady=0, bd=1,
                                bg=GRAY, fg="white", activebackground=GRAY, activeforeground="white",
                                disabledforeground="#d0d0d0", font=("TkDefaultFont", 9, "bold"),
                                command=self.header_click)
        self.em_btn.pack(side="left", padx=(1, 4))
        ToolTip(self.em_btn, lambda: "Connects to the SuperK (unfolds this section)." if not self.link.connected
                else "The SuperK light at the sample.\n"
                "OFF (gray): emission off. Click to turn on: emission on with the shutter closed, then the "
                "shutter opens once it has settled.\n"
                "ON (green): light out. Click to close the shutter.\n"
                "CLOSED (yellow): laser on, shutter closed. Click to open it.\n"
                "Laser off in the section turns emission off.")

    def _say(self, text, problem=False):
        self.msg.set(text, "warning" if problem else "info")

    # -- actions -------------------------------------------------------------
    def _connect(self):
        if self.link.status == "blocked" and self.link.blocker == "control_here":
            self.link.show_control()
        else:
            self.link.connect()

    def dismiss(self):
        """× next to the connection message: clear a failed Connect / lost link and its notes."""
        self.link.dismiss()
        if self.link.peer_reachable is False:  # hide "not answering" until it changes
            self._peer_note_hidden = self.peer_lbl.cget("text")
        self.section.set_alert(None)
        self._changed()

    def _ready(self):
        return self.link.connected and self.link.state is not None and not self._busy

    def _start(self, what):
        self._busy = what
        self._changed()

    def _done(self, text=None, problem=False):
        self._busy = ""
        if text:
            self._say(text, problem)
        self._changed()

    def _fail(self, what):
        def err(e):
            hint = ""
            st = self.link.state
            if st is not None and st.interlock_ok is False and "interlock" not in str(e).lower():
                hint = " Check the interlock."
            self._done(f"Could not {what}: {e}{hint}", True)
        return err

    def header_click(self):
        if not self.link.connected:
            if self.link.status in ("checking", "connecting", "requesting"):
                return
            self.section.set_open(True)
            self._connect()
            return
        if not self._ready():
            return
        st = self.link.state
        if self.link.paused and not (st.emission_on and st.shutter in (1, 2)):
            self._say("Busy: the calibration sweep is using the SuperK (only closing the shutter and Laser off work).", True)
            return
        if not st.emission_on:
            self.turn_on()
        elif st.shutter == 0:
            self._start("opening shutter")
            self.link.set_shutter(True, lambda s: self._done("Shutter open: SuperK light ON."),
                                  self._fail("open the shutter"))
        else:
            self._start("closing shutter")
            self.link.set_shutter(False, lambda s: self._done("Shutter closed (emission still on)."),
                                  self._fail("close the shutter"))

    def turn_on(self):
        """OFF -> ON: close the shutter, emission on, let it settle, open the shutter."""
        st = self.link.state
        if st.interlock_ok is False:
            self._say("The interlock is not OK: check the interlock (doors, key, interlock plug).", True)
        self._start("closing shutter")
        self._say("Turning on 1/3: closing the shutter...")

        def emission(_s=None):
            self._busy = "emission on"
            self._say("Turning on 2/3: emission on...")
            self._changed()
            self.link.set_emission(True, settle, self._fail("turn emission on"))

        def settle(_s):
            self._busy = "settling"
            self._say(f"Turning on 3/3: emission on, opening the shutter in {SETTLE_MS / 1000:g} s...")
            self._changed()
            self.section.after(SETTLE_MS, open_shutter)

        def open_shutter():
            if not self.link.connected:
                self._done("Lost the SuperK link while turning on.", True)
                return
            self.link.set_shutter(True, lambda s: self._done("SuperK ON: emission on, shutter open."),
                                  self._fail("open the shutter"))

        if st.shutter == 0:
            emission()
        else:
            self.link.set_shutter(False, emission, self._fail("close the shutter"))

    def laser_off(self):
        if not self._ready():
            return
        self._start("emission off")
        self.link.set_emission(False, lambda s: self._done("SuperK emission OFF."), self._fail("turn emission off"))

    def _filter_check(self):
        if not self._ready():
            return False
        if self.link.paused:
            self._say("Busy: the calibration sweep is setting the filter.", True)
            return False
        return True

    def set_filter(self):
        if not self._filter_check():
            return
        st = self.link.state
        lo, hi, blo, bhi = self.limits
        try:
            wl = float(self.wl_entry.get()) if self.wl_entry.get().strip() else st.center_nm
            bw = float(self.bw_entry.get()) if self.bw_entry.get().strip() else st.bandwidth_nm
        except ValueError:
            self._say("The wavelength and linewidth must be numbers.", True)
            return
        if not (lo <= wl <= hi):
            self._say(f"The center wavelength must be {lo:g} to {hi:g} nm.", True)
            return
        if not (blo <= bw <= bhi):
            self._say(f"The linewidth must be {blo:g} to {bhi:g} nm.", True)
            return
        self._start("setting filter")
        self.link.set_filter(wl, bw, lambda s: self._done(f"Filter set: {s.center_nm:g} nm, {s.bandwidth_nm:g} nm wide."),
                             self._fail("set the filter"))

    def set_power(self):
        if not self._filter_check():
            return
        try:
            p = float(self.p_entry.get())
        except ValueError:
            self._say("The power must be a number in mW.", True)
            return
        st = self.link.state
        if p <= 0:
            self._say("The power must be larger than 0 mW (the SuperK ignores 0).", True)
            return
        if st.est_max_mw is not None and p < min_power_mw(st.est_max_mw) * 0.999:
            self._say(f"{p:g} mW is below the {min_power_mw(st.est_max_mw):.3g} mW minimum at this setting "
                      f"({POWER_RANGE_DB:g} dB below the {st.est_max_mw:.3g} mW maximum).", True)
            return
        if st.est_max_mw is not None and p > st.est_max_mw * 1.001:
            self._say(f"{p:g} mW is larger than the {st.est_max_mw:.3g} mW the SuperK can give at this setting.", True)
            return
        self._start("setting power")
        self.link.set_power(p, lambda s: self._done(f"Power set: {s.power_setpoint_mw:.4g} mW."),
                            self._fail("set the power"))

    def _range_text(self):
        st = self.link.state
        if st is None:
            return "this setting"
        return f"{st.center_nm:g} nm, {st.bandwidth_nm:g} nm wide"

    def _slider_moved(self, _value=None):
        if self._p_range_max is None:
            return
        self._slider_dragging = True
        v = self.p_var.get()
        self.p_entry.delete(0, "end")
        self.p_entry.insert(0, f"{v:.3g}")

    def _slider_released(self):
        if not self._slider_dragging:
            return
        self._slider_dragging = False
        if self._p_range_max is None or not self._ready():
            return
        v = max(self.p_var.get(), min_power_mw(self._p_range_max))
        self.p_entry.delete(0, "end")
        self.p_entry.insert(0, f"{v:.3g}")
        self._slider_hold = v
        self.p_var.set(v)
        self.set_power()
        if not self._busy:  # refused before sending (out of range): let it go back
            self._slider_hold = None

    def _update_power_bar(self, st, ready):
        """Range min..est max at this λ/Δλ (16 dB, like CONTROL); the slider sits at the setpoint unless dragged."""
        mx = st.est_max_mw if st is not None else None
        if mx is None or mx <= 0:
            self._p_range_max = None
            self.p_scale.state(["disabled"])
            self.prange_lbl.config(text="")
            self.pmin_lbl.config(text="")
            return
        if self._p_range_max is None or abs(mx - self._p_range_max) > 1e-9:
            self._p_range_max = mx
            self.p_scale.configure(from_=min_power_mw(mx), to=mx)
        self.prange_lbl.config(text=f"{mx:.3g} mW")
        self.pmin_lbl.config(text=f"{min_power_mw(mx):.3g}")
        self.p_scale.state(["!disabled"] if ready else ["disabled"])
        if self._slider_hold is not None:
            if self._busy:
                return  # the released value stays put while it is being set
            self._slider_hold = None
        if not self._slider_dragging and st.power_setpoint_mw is not None:
            self.p_var.set(max(min(st.power_setpoint_mw, mx), min_power_mw(mx)))

    def parse_rate(self, text):
        """An allowed pulse picker ratio from '39 MHz (25.64 ns)', '39', '500 kHz' or '÷2' (nearest allowed)."""
        t = text.strip().lower().replace(",", "")
        if not t:
            raise ValueError("empty")
        if t.startswith("÷") or t.startswith("/"):
            ratio = float(t[1:].split()[0])
        else:
            num = float(t.split()[0].replace("mhz", "").replace("khz", ""))
            unit = "khz" if "khz" in t.split("(")[0] else "mhz"
            mhz = num / 1e3 if unit == "khz" else num
            if mhz <= 0:
                raise ValueError("rate must be > 0")
            ratio = self.seed / mhz
        allowed = [r for r in RATIOS if r <= self.max_ratio]
        if not allowed[0] / 1.5 <= ratio <= allowed[-1] * 1.5:
            raise ValueError(f"ratio {ratio:g} outside 1-{self.max_ratio}")
        # The nearest divider the laser allows (closest rate on a log scale).
        import math
        return min(allowed, key=lambda r: abs(math.log(r / ratio)))

    def set_rate(self):
        if not self._ready():
            return
        try:
            ratio = self.parse_rate(self.rate_var.get())
        except (ValueError, IndexError):
            lo = self.seed / self.max_ratio
            self._say(f"The rep rate must be {lo * 1e3:.3g} kHz to {self.seed:g} MHz (pick one from the list).", True)
            return
        self._start("setting rep rate")

        def ok(s):
            self.rate_var.set(rate_text(s.picker_ratio, self.seed))
            self._done(f"Rep rate set: {rate_text(s.picker_ratio, self.seed)}, pulse picker ÷{s.picker_ratio}.")
        self.link.set_picker_ratio(ratio, ok, self._fail("set the rep rate"))

    # -- display -------------------------------------------------------------
    def _changed(self):
        link, st = self.link, self.link.state
        on = link.connected and st is not None
        status = link.status
        ready = on and not self._busy
        # While the calibration sweep drives the SuperK only Laser off and closing the shutter work.
        params = ready and not link.paused
        for b in (self.set_btn, self.p_btn, self.rate_btn):
            b.configure(state="normal" if params else "disabled")
        for e in (self.wl_entry, self.bw_entry, self.p_entry):
            e.configure(state="normal" if params else "disabled")
        self.rate_box.configure(state="normal" if params else "disabled")
        self.off_btn.configure(state="normal" if (ready and st.emission_on) else "disabled")

        # Connection controls (behind the ⚙; shown by themselves while not connected).
        if not link.connected and not self.section._settings_shown:
            self._auto_gear = True
            was_open = self.section.is_open
            self.section.show_settings(True)
            if not was_open:  # showing the settings must not unfold a folded section
                self.section.set_open(False)
        elif link.connected and self._auto_gear:
            self._auto_gear = False
            self.section.show_settings(False)
        waiting = status in ("checking", "connecting", "requesting")
        show_ctl = status == "blocked" and link.blocker == "control_here"
        self.connect_btn.configure(text="Show CONTROL" if show_ctl else "Connect",
                                   state="disabled" if (link.connected or waiting or status == "held") else "normal")
        take = status == "held" or (status == "blocked" and link.blocker in ("control_peer", "unsure"))
        if take:
            who = f"the {link.peer_name}"
            self.take_lbl.config(text=f"Slide all the way to take the SuperK from {who}." if status == "held" else
                                 f"Slide all the way to try again. This can't close NKT CONTROL on {who}: "
                                 "it works only once CONTROL there lets go.")
            if not self.take_frame.winfo_ismapped():
                self.take_frame.pack(fill="x", pady=(6, 0))
        else:
            self.take_frame.pack_forget()
        slide_text = "slide to take control" if status == "held" else "slide to try again"
        if self.slider.text != slide_text:
            self.slider.text = slide_text
            self.slider._draw()
        self.slider.set_enabled(take)
        self.disconnect_btn.configure(text="Cancel" if status in ("checking", "requesting") else "Disconnect",
                                      state="normal" if (link.connected or waiting or status == "error") else "disabled")
        dot = {"connected": GREEN, "error": RED, "held": ORANGE, "blocked": ORANGE}.get(status, GRAY)
        self.conn_dot.itemconfigure(self._dot, fill=dot)
        self.conn_var.set({
            "connected": "Connected",
            "checking": f"Asking {link.peer_name}...",
            "connecting": "No answer yet, trying again..." if link.retrying else "Connecting...",
            "requesting": f"Waiting for {link.peer_name} to let go...",
            "held": f"The {link.held_by} QT3 Microscope has the SuperK",
            "blocked": {"control_here": "NKT CONTROL on this PC has the SuperK",
                        "control_peer": f"NKT CONTROL on the {link.peer_name} has the SuperK",
                        "off": "The SuperK isn't answering: is it turned on?",
                        "unsure": f"The SuperK isn't answering: off, or NKT CONTROL on the {link.peer_name}?"}.get(link.blocker, "Could not connect"),
            "error": "Lost the SuperK link",
        }.get(status, "Not connected"))
        if link.peer:
            if link.listener is not None and link.listener.error:
                self.peer_lbl.config(text=f"Can't answer {link.peer_name}: {link.listener.error}", fg=C.red)
            elif link.peer_reachable is False:
                self.peer_lbl.config(text=f"{link.peer_name} ({link.peer.get('ip')}) not answering: not running, "
                                          "or its firewall rule is missing.", fg=C.muted)
            elif link.peer_reachable:
                self.peer_lbl.config(text=f"{link.peer_name} answers ({link.peer.get('ip')}).", fg=C.muted)
            else:
                self.peer_lbl.config(text="")
            if self._peer_note_hidden is not None:
                if self.peer_lbl.cget("text") == self._peer_note_hidden:
                    self.peer_lbl.config(text="")
                else:
                    self._peer_note_hidden = None

        if status in ("blocked", "error") or (link.peer_reachable is False and not link.connected
                                               and self.peer_lbl.cget("text")):
            if not self.dismiss_btn.winfo_ismapped():
                self.dismiss_btn.pack(side="right")
        else:
            self.dismiss_btn.pack_forget()

        # Header button: the light at the sample.
        word, color = self._light(st if on else None)
        if not link.connected:
            if waiting:
                self._paint_em("...", BLUE, "disabled")
            else:
                self._paint_em("Connect", BLUE, "normal")
        elif self._busy:
            self._paint_em("...", color, "disabled")
        else:
            usable = on and word != "?" and (not link.paused or word in ("ON", "AUTO"))  # sweep: close only
            self._paint_em(word, color, "normal" if usable else "disabled")

        if on:
            self.wl_read.config(text=f"{st.center_nm:g} nm")
            info = f"Δλ {st.bandwidth_nm:g} nm"
            out = ""
            if st.photodiode_mw is not None:
                out = f"Out: {st.photodiode_mw:.3g} mW average"
                e = pulse_energy_text(st.photodiode_mw, self.seed / st.picker_ratio if st.picker_ratio else None)
                if e:
                    out += f" · {e} per pulse"
            self.out_lbl.config(text=out)
            if st.moving:
                info += " · moving"
            if link.paused:
                info += " · sweep"
            self.info_read.config(text=info)
            self.pmax_lbl.config(text=(f"set {st.power_setpoint_mw:.4g}" if st.power_setpoint_mw is not None else "")
                                 + (f" · {min_power_mw(st.est_max_mw):.3g}-{st.est_max_mw:.3g}" if st.est_max_mw is not None else ""))
            self._update_power_bar(st, ready and not link.paused)
            if not self._filled:  # the first reading fills the boxes
                self._filled = True
                for e, v in ((self.wl_entry, st.center_nm), (self.bw_entry, st.bandwidth_nm),
                             (self.p_entry, st.power_setpoint_mw)):
                    if v is not None and not e.get().strip():
                        e.insert(0, f"{v:.4g}")
                if st.picker_ratio:
                    self.rate_var.set(rate_text(st.picker_ratio, self.seed))
            # Interlock warning, watchdog.
            if st.interlock_ok is False:
                self.warn_lbl.config(text="⚠ Check interlock")
                if not self._warned_interlock:
                    self._warned_interlock = True
                    self._say("Check the SuperK interlock: it is not OK, so emission can't come on.", True)
            else:
                self.warn_lbl.config(text="")
                self._warned_interlock = False
            wd = st.watchdog_s
            self.wd_lbl.config(text="Watchdog off" if wd == 0 else (f"Watchdog {wd} s" if wd is not None else ""))
            summary = f"{st.center_nm:g} nm {word}"
            # The header button already says ON/OFF/CLOSED; the header shows only λ (Kendall 2026-12-03).
            self.section.set_summary(f"{st.center_nm:g} nm")
            chip_color = ORANGE if st.interlock_ok is False and not st.emission_on else color
            self.set_status(summary if st.interlock_ok is not False or st.emission_on else "check interlock",
                            chip_color)
        else:
            self.wl_read.config(text="—")
            self.info_read.config(text="")
            self.out_lbl.config(text="")
            self.pmax_lbl.config(text="")
            self._update_power_bar(None, False)
            self.warn_lbl.config(text="")
            self.wd_lbl.config(text="")
            text = {"held": f"in use by {link.held_by}", "error": "link lost",
                    "blocked": {"control_here": "CONTROL has it", "control_peer": f"CONTROL on {link.peer_name}",
                                "off": "not answering", "unsure": "not answering"}.get(link.blocker, "not connected")}.get(status, "")
            if not text and status != "not connected":
                text = self.conn_var.get().lower()
            # Plain "not connected" stays off the header: the Connect button says it (Kendall 2026-12-03).
            self.section.set_summary(text)
            self.set_status(text or "not connected", ORANGE if status in ("error", "blocked", "held") else GRAY)

    @staticmethod
    def _light(st):
        """(word, color) for the header button."""
        if st is None:
            return "OFF", GRAY
        if st.emission_on is None:
            return "?", ORANGE
        if not st.emission_on:
            return "OFF", GRAY
        if st.shutter == 0:
            return "CLOSED", YELLOW
        if st.shutter == 1:
            return "ON", GREEN
        if st.shutter == 2:
            return "AUTO", GREEN
        return "ON ?", ORANGE

    def _paint_em(self, text, color, state):
        fg = "black" if color == YELLOW else "white"
        self.em_btn.configure(text=text, bg=color, activebackground=color, fg=fg, activeforeground=fg, state=state)


class SlideToConfirm(tk.Canvas):
    """Slide to unlock: drag the handle all the way right to run on_confirm; it snaps back otherwise."""

    def __init__(self, parent, text, on_confirm, width=300, height=30, scale=1.0):
        w, h = int(width * scale), int(height * scale)
        super().__init__(parent, width=w, height=h, highlightthickness=0, bg=C.bg)
        self.w, self.h, self.text, self.on_confirm = w, h, text, on_confirm
        self.hw = int(h * 1.1)  # handle width
        self.x = 0
        self.enabled = True
        self._drag_from = None
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)
        self._draw()

    def set_enabled(self, on):
        if bool(on) != self.enabled:
            self.enabled = bool(on)
            self.x = 0
            self._draw()

    def _draw(self):
        self.delete("all")
        w, h, x = self.w, self.h, self.x
        self.create_rectangle(1, 1, w - 1, h - 1, fill="#f1f1f1", outline="#bbbbbb")
        if x > 0:
            self.create_rectangle(2, 2, x + self.hw, h - 2, fill="#ffd9a0", outline="")
        self.create_text((w + self.hw) / 2, h / 2, text=self.text, fill="#666666")
        color = ORANGE if self.enabled else GRAY
        self.create_rectangle(x + 2, 3, x + self.hw, h - 3, fill=color, outline="")
        self.create_text(x + 2 + (self.hw - 2) / 2, h / 2, text="»", fill="white",
                         font=("TkDefaultFont", 13, "bold"))

    def _press(self, e):
        if self.enabled and self.x <= e.x <= self.x + self.hw:
            self._drag_from = e.x - self.x
            self.configure(cursor="hand2")

    def _move(self, e):
        if self._drag_from is None:
            return
        self.x = max(0, min(self.w - self.hw - 2, e.x - self._drag_from))
        self._draw()

    def _release(self, _e):
        if self._drag_from is None:
            return
        self._drag_from = None
        self.configure(cursor="")
        done = self.x >= self.w - self.hw - 6
        self._snap_back()
        if done:
            self.on_confirm()

    def _snap_back(self):
        if self.x <= 0:
            self.x = 0
            self._draw()
            return
        self.x = max(0, self.x - max(8, self.w // 15))
        self._draw()
        self.after(15, self._snap_back)
