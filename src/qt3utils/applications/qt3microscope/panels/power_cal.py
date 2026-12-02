"""
Power at the objective with qt3power's calibrations (TQLM).

The TQLM's photodiodes sit behind beam samplers: the PDA50B2 reads the Santec
lasers and the PDA100A2 the SuperK. As in the standalone qt3power, each reading
is a hardware-timed DAQ burst, and the power shown is the power at the
objective:

    P_obj = (V - offset) / k(wavelength) * T_path(wavelength)

with k from the detector's calibration (or Thorlabs' responsivity curve) and
T_path from qt3power's optics model (dichroic, beamsplitter, mirrors, beam
samplers; see qt3power/paths.py).

Shared with qt3power: the calibration files (~/.qt3utils/qt3power_calibrations),
the settings file (wavelengths, gains, installed dichroic) and the optics model.
For each detector the newest calibration measured with the installed dichroic
and gain loads automatically, and its status shows in qt3power's colors. New
calibrations are still made in the standalone qt3power.

The PDA50B2's wavelength comes straight from the Santec drawer panel while it
is connected (so no second connection to the laser is needed); otherwise it is
typed in.

Setups list their own detectors and optics in the profile (power: detectors:
and optics:). A detector that sees different lasers depending on a flip
mirror (the VQLM's PDA100A2: 532 nm laser with M5 up, SuperK with M5 down)
has a laser: entry naming an optics slot and the mirror. The slot then
follows the mirror, so the newest calibration for that laser (and gain)
loads by itself, and each laser keeps its own wavelength (fixed_wavelength_nm
pins one, e.g. 532). A detector with white_light: true also sees the
white light source the flip mirrors can put in (VQLM WL mirror): while it is
in, the lasers are blocked and the reading shows "WL in" instead of mW
(the volts still show). uncalibrated_v_to_mw gives a laser a polynomial to use
until it has a calibration. Reads run on the hub's DAQ worker, so they never overlap other DAQ
jobs, and pause while the standalone qt3santec has the DAQ for a sweep.
"""

import logging
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, ORANGE, RED, StatusLine, ToolTip
from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.panels.power import _big, _load_large, _save_large

logger = logging.getLogger(__name__)

MW_FONT = ("TkDefaultFont", 18, "bold")
V_FONT = ("TkDefaultFont", 9)
SATURATION_FRACTION = 0.95
DETECTOR_MAX_OUTPUT_V = 10.0
STATUS_COLOR_KEYS = {"current": "green", "older": "amber", "wrong_optics": "red", "default": "orange",
                     "outdated": "red"}


SUPERK_POLL_MS = 2000
SUPERK_STATE_KEY = "qt3microscope_superk_connected"


class SuperKLink:
    """One read link to the SuperK CHROMATUNE, shared by the power panel and its Calibrate window.

    The SuperK takes one Ethernet client at a time (close NKT CONTROL's Ethernet
    link first). While connected it is read every couple of seconds; `state` is
    the last qt3power SuperKFilterState (center_nm, bandwidth_nm, power, moving...).
    Calibrate's sweep sets the filter through `control`. Nothing here touches emission.
    """

    def __init__(self, widget, connection=None):
        from qt3utils.applications.qt3power import superk
        self._widget = widget
        conn = dict(connection or {})
        sim = str(conn.get("laser_ip", "")).upper() == "SIM"
        self.control = (superk.SimulatedSuperKFilterControl if sim else superk.SuperKFilterControl)(conn)
        self.state = None
        self.error = ""
        self.status = "not connected"  # not connected / connecting / connected / error
        self.paused = False  # the sweep pauses polling while it drives the filter
        self._listeners = []
        self._polling = False

    @property
    def connected(self):
        return self.status == "connected"

    def listen(self, fn):
        self._listeners.append(fn)

    def _notify(self):
        for fn in list(self._listeners):
            try:
                fn()
            except Exception as e:
                logger.warning("SuperK listener failed: %r", e)

    def _call(self, future, on_ok, what):
        def check():
            if not future.done():
                self._widget.after(50, check)
                return
            try:
                result = future.result()
            except Exception as e:
                logger.warning("SuperK %s failed: %r", what, e)
                self.error = str(e)
                if what in ("connect", "read"):
                    self.status = "error"
                    self.control.close()
                self._notify()
                return
            on_ok(result)
        self._widget.after(50, check)

    def connect(self):
        if self.status in ("connected", "connecting"):
            return
        self.status, self.error = "connecting", ""
        self._notify()

        def ok(state):
            self.status, self.state = "connected", state
            _save_superk_connected(True)
            self._notify()
            if not self._polling:
                self._polling = True
                self._widget.after(SUPERK_POLL_MS, self._poll)
        self._call(self.control.open(), ok, "connect")

    def disconnect(self):
        self.status = "not connected"
        self.state = None
        _save_superk_connected(False)
        self.control.close()
        self._notify()

    def _poll(self):
        if not self.connected:
            self._polling = False
            return
        if not self.paused:
            def ok(state):
                self.state = state
                self._notify()
            self._call(self.control.read_state(), ok, "read")
        self._widget.after(SUPERK_POLL_MS, self._poll)

    def close(self):
        if self.status != "not connected":
            self.status = "not connected"
            try:
                self.control.close().result(timeout=3)
            except Exception:
                pass


def _save_superk_connected(on):
    try:
        from qt3utils.applications.qt3power import calibration as cal
        cal.update_settings({SUPERK_STATE_KEY: bool(on)})
    except Exception:
        pass


def _path_config(optics):
    """A qt3power optics config from the profile's optics: section (slots and per-detector modes)."""
    cfg = {"slots": {}, "detectors": {}}
    for slot, spec in (optics.get("slots") or {}).items():
        options = [str(o) for o in spec.get("options", [])]
        cfg["slots"][slot] = {"options": options, "default": str(spec.get("default", options[0]))}
    for name, spec in (optics.get("detectors") or {}).items():
        cfg["detectors"][name] = {"modes": dict((spec or {}).get("modes") or {}),
                                  "polarization": (spec or {}).get("polarization", "unpolarized")}
    return cfg


def read_burst(device, channels, samples, rate_hz, v_range=(-10.0, 10.0)):
    """One hardware-timed burst on each channel: (means, peaks |V|)."""
    import nidaqmx  # imported here so the window still opens without NI-DAQmx
    from nidaqmx.constants import AcquisitionType

    n = max(1, int(samples))
    with nidaqmx.Task() as task:
        for ch in channels:
            task.ai_channels.add_ai_voltage_chan(f"{device}/{ch}", min_val=v_range[0], max_val=v_range[1])
        if n > 1:
            task.timing.cfg_samp_clk_timing(rate=rate_hz, sample_mode=AcquisitionType.FINITE, samps_per_chan=n)
        data = task.read(number_of_samples_per_channel=n, timeout=n / rate_hz + 2.0)
    if len(channels) == 1:
        data = [data]
    means, peaks = [], []
    for d in data:
        d = [float(x) for x in (d if hasattr(d, "__len__") else [d])]
        means.append(sum(d) / len(d))
        peaks.append(max(abs(x) for x in d))
    return means, peaks


class CalibratedPowerPanel:
    def __init__(self, section, hub, cfg, set_status=None, on_layout=None):
        from qt3utils.applications.qt3power import calibration as cal
        from qt3utils.applications.qt3power.paths import DEFAULT_PATH_CONFIG, PathModel

        self.cal = cal
        self.section = section
        self.hub = hub
        self.worker = hub.worker("daq")
        self.device = cfg.get("device", "Dev1")
        self.detectors = [d for d in cfg.get("detectors", []) if not d.get("hidden")]
        # name -> {slot, mirror, up, down}: the laser this detector sees follows a flip mirror.
        self.laser_cfg = {d["name"]: d["laser"] for d in self.detectors if d.get("laser")}
        self.interval_ms = int(cfg.get("interval_ms", 300))
        self.samples = int(cfg.get("burst_samples", 5000))
        self.rate_hz = float(cfg.get("burst_rate_hz", 99991.0))
        self.set_status = set_status or (lambda value, color=GRAY, color2=None: None)
        self.on_layout = on_layout or (lambda: None)
        self.running = False
        self._waiting = False
        self._closing = False
        self.large = _load_large()
        self.last = {}  # name -> (volts, peak)

        settings = cal.load_settings()
        self.wavelengths = cal.load_last_wavelengths()
        self.gains = cal.load_last_gains()
        lw = settings.get("linewidth_nm", {})
        self.linewidths = {d["name"]: float(lw.get(d["name"], 0.0)) if isinstance(lw, dict) else 0.0
                           for d in self.detectors}
        optics = cfg.get("optics")
        try:
            # The profile's own optics (e.g. the VQLM's laser choice), else qt3power's (TQLM) model.
            self.path_model = PathModel(_path_config(optics) if optics else None)
            self.path_error = None
        except Exception as e:
            self.path_model = PathModel(DEFAULT_PATH_CONFIG)
            self.path_error = e
        self.path_model.set_installed(settings.get("path", {}))
        for name, lc in self.laser_cfg.items():
            self.wavelengths[name] = self._laser_wavelength(name)
        self.cals = {d["name"]: cal.DetectorCalibration(d["name"]) for d in self.detectors}
        # Detectors whose wavelength and linewidth come from the SuperK: superk: true (always),
        # or superk: <laser> (only while the detector sees that laser, e.g. VQLM M5 down).
        self.superk_dets = {d["name"]: d["superk"] for d in self.detectors if d.get("superk")}
        self.superk = None
        if self.superk_dets:
            self.superk = SuperKLink(section.body, cfg.get("superk_connection"))
            self.superk.listen(self._superk_changed)
            hub.superk_link = self.superk
        self.cal_paths = {d["name"]: None for d in self.detectors}
        self._wire()

        self._build(section.body)
        for r in self.rows:
            if r["key"] in self.laser_cfg:
                self._apply_laser_wavelength(r)
        self._load_newest()
        self._refresh_status()
        if self.superk is not None:
            self._apply_superk()
        hub.on_close(self.close)
        section.after(500, self._santec_tick)
        if self.superk is not None and settings.get(SUPERK_STATE_KEY):
            section.after(800, self.superk.connect)
        if self.laser_cfg:
            section.after(300, self._laser_tick)
        if cfg.get("auto_start", True):
            self.start()

    # -- conversion --------------------------------------------------------
    def _wire(self):
        for name, det in self.cals.items():
            det.point_transmission = lambda p, n=name: (
                self.path_model.transmission(n, p.wavelength_nm, p.path, p.linewidth_nm) if p.path else 1.0)

    def _det_cfg(self, name):
        return next(d for d in self.detectors if d["name"] == name)

    def laser_of(self, name):
        """The laser this detector sees now (its optics slot), or None for a one-laser detector."""
        lc = self.laser_cfg.get(name)
        return self.path_model.installed.get(lc["slot"]) if lc else None

    def _fixed_wavelength(self, name):
        fixed = (self._det_cfg(name).get("fixed_wavelength_nm") or {}).get(self.laser_of(name))
        return float(fixed) if fixed else None

    def linewidth_of(self, name):
        """Linewidth used in the conversion: 0 for a fixed-wavelength laser (532 nm), else the box's value."""
        if self._fixed_wavelength(name):
            return 0.0
        return self.linewidths.get(name, 0.0)

    def _laser_wavelength(self, name):
        """The wavelength for the laser this detector sees now: fixed, else the last one used with it."""
        fixed = self._fixed_wavelength(name)
        if fixed:
            return fixed
        return float(self.wavelengths.get(f"{name}@{self.laser_of(name)}", self.wavelengths.get(name, 532.0)))

    def _fallback(self, name):
        """(coefficients, wavelength) of the laser's stand-in polynomial while it has no calibration."""
        if self.cals[name].is_calibrated:
            return None
        fb = (self._det_cfg(name).get("uncalibrated_v_to_mw") or {}).get(self.laser_of(name))
        if not fb:
            return None
        if isinstance(fb, dict):
            return [float(c) for c in fb["coefficients"]], float(fb.get("wavelength_nm", self.wavelengths[name]))
        return [float(c) for c in fb], self._fixed_wavelength(name) or self.wavelengths[name]

    def to_mw(self, name, volts):
        wl, lw = self.wavelengths[name], self.linewidth_of(name)
        fb = self._fallback(name)
        if fb is not None:
            coeffs, fb_wl = fb
            p = 0.0
            for c in coeffs:
                p = p * volts + c
            det = self.cals[name]
            return p * det.responsivity(fb_wl) / det.responsivity(wl) if abs(wl - fb_wl) > 1e-6 else p
        t_path = self.path_model.transmission(name, wl, linewidth_nm=lw)
        return self.cals[name].voltage_to_mw(volts, wl, t_path, lw)

    def _library(self):
        cal = self.cal
        folders = [cal.CALIBRATIONS_DIR, cal.DEFAULT_CALIBRATION_PATH.parent]
        return cal.scan_calibration_files(folders)

    def _load_newest(self):
        """Newest saved calibration for the installed optics and gain, per detector (as qt3power)."""
        cal = self.cal
        library = self._library()
        for name in self.cals:
            info = cal.newest_calibration_file(library, name, self.path_model.installed, self.gains.get(name))
            if info is None:
                self.cals[name] = cal.DetectorCalibration(name)
                self.cal_paths[name] = None
                continue
            try:
                self.cals[name] = cal.load_calibration(info.path, name)
                self.cal_paths[name] = info.path
            except Exception as e:
                logger.warning("could not load %s: %r", info.path, e)
                self._say(f"Could not load {info.path.name}: {e}. Using the Thorlabs curve.", problem=True)
        self._wire()

    def _refresh_status(self):
        library = self._library()
        for r in self.rows:
            name = r["key"]
            status, text = self.cal.calibration_status(self.cals[name], self.cal_paths[name], False,
                                                       self.path_model.installed, self.gains.get(name), library)
            if self._fallback(name) is not None:
                others = [o for s, o in sorted(self.path_model.installed.items())
                          if s != (self.laser_cfg.get(name) or {}).get("slot")]
                what = ", ".join([self.laser_of(name)] + others) if others else self.laser_of(name)
                text = f"Not calibrated for {what} yet: using the old polynomial"
            if r.get("laser_lbl") is not None:
                r["laser_lbl"].config(text=self.laser_of(name) or "")
            color = getattr(C, STATUS_COLOR_KEYS.get(status, "muted"))
            if self._fallback(name) is not None:
                status, short, color = "fallback", "Old polynomial: not calibrated yet", C.orange
            else:
                short = self._short_status(status, self.cal_paths[name], library)
            r["outdated"] = status == "outdated"
            r["status"].config(fg=C.red if r["outdated"] else C.text,
                               font=("TkDefaultFont", 9, "bold") if r["outdated"] else "TkDefaultFont")
            r["status_full"] = text
            r["status"].config(text=short)
            d = r["dot"]
            d.delete("all")
            size = int(d.cget("width"))
            d.create_oval(1, 1, size - 1, size - 1, fill=color, outline="")
        self._show()

    @staticmethod
    def _short_status(status, path, library):
        """'Calibrated 2 Dec' and the like; the full text is in the tooltip."""
        when = None
        if path is not None:
            from pathlib import Path
            when = next((i.saved for i in library if i.path.resolve() == Path(path).resolve()), None)
        day = f"{when.day} {when.strftime('%b')}" if when is not None else ""
        if status == "current":
            return f"Calibrated {day}".strip()
        if status == "older":
            return f"Older calibration {day}, newer exists".strip()
        if status == "outdated":
            return "OUTDATED: recalibrate"
        if status == "wrong_optics":
            return "Calibration doesn't match optics or gain"
        return "Thorlabs default curve"

    def conversion_text(self, name):
        det = self.cals[name]
        wl, lw = self.wavelengths[name], self.linewidth_of(name)
        k, offset = det.factor_and_offset(wl)
        k *= det.band_factor(wl, lw)
        t_path = self.path_model.transmission(name, wl, linewidth_nm=lw)
        lines = [f"{name} at {wl:g} nm, power at the objective"]
        if self.laser_of(name):
            lines[0] += f" ({self.laser_of(name)})"
        fb = self._fallback(name)
        if fb is not None:
            coeffs, fb_wl = fb
            lines.append(f"No {self.laser_of(name)} calibration yet: the old polynomial "
                         f"{', '.join(f'{c:g}' for c in coeffs)} (mW from V, highest power first), "
                         f"made at {fb_wl:g} nm")
            if abs(wl - fb_wl) > 1e-6:
                lines.append(f"Scaled by the Thorlabs responsivity from {fb_wl:g} to {wl:g} nm")
            return "\n".join(lines)
        if t_path > 0:
            lines.append(f"Overall: {k / t_path:.4g} V/mW")
        lines.append(f"Detector: {k:.4g} V/mW" + (f", offset {offset * 1000:+.2f} mV" if offset else ""))
        lines.append(f"Optics to objective: {t_path * 100:.1f}%")
        lines.extend("  " + line for line in self.path_model.describe(name, wl, linewidth_nm=lw))
        if det.is_calibrated:
            lo, hi = det.calibrated_range()
            lines.append(f"Calibration: {len(det.points)} points, {lo:g}-{hi:g} nm")
            if not lo <= wl <= hi:
                lines.append("Outside the calibrated range: extrapolated with the Thorlabs curve shape")
        else:
            lines.append(f"Thorlabs {name} curve ({det.ref_factor_v_per_mw:g} V/mW at "
                         f"{det.ref_wavelength_nm:g} nm, scaled by responsivity)")
        if self.cal_paths[name] is not None:
            lines.append(f"File: {self.cal_paths[name]}")
        if name in self.last:
            lines.append(f"Burst: {self.samples} samples at {self.rate_hz:g} Hz, peak {self.last[name][1]:.3f} V")
        return "\n".join(lines)

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        """Simplified 2026-12-02. Each detector: name, the laser it sees
        (read-only, follows the flip mirror), the mW reading with the volts and
        gain as small gray text, then a colored dot with a short calibration
        status and the wavelength. Gain, Δλ, the optics (Dichroic, and Laser
        when the mirror is unknown), the SuperK link and Calibrate... are behind
        the ⚙. Reading starts by itself; ⏸ in the header pauses it."""
        scale = max(1.0, body.winfo_fpixels("1i") / 96.0)
        wrap = int(330 * scale)
        self.scale = scale
        gear = self.section.settings()
        self.rows = []
        for det in self.detectors:
            name = det["name"]
            box = ttk.Frame(body)
            box.pack(fill="x", pady=(2, 6))
            row = ttk.Frame(box)
            row.pack(fill="x")
            ttk.Label(row, text=det.get("label", name), font=("TkDefaultFont", 10, "bold")).pack(side="left")
            laser_lbl = None
            if name in self.laser_cfg:
                # Which laser the detector sees now (follows the flip mirror).
                laser_lbl = tk.Label(row, text=self.laser_of(name) or "", fg=C.accent,
                                     font=("TkDefaultFont", 10, "bold"))
                laser_lbl.pack(side="left", padx=(6, 0))
            mw = tk.Label(row, text="--", font=MW_FONT, fg=C.reading)
            mw_unit = ttk.Label(row, text="mW")
            volts = tk.Label(row, text="", font=("TkDefaultFont", 8), fg=C.faint)
            sat = tk.Label(row, text="", fg=C.red, font=("TkDefaultFont", 9, "bold"))
            sat.pack(side="right")
            big_mw_line = ttk.Frame(box)
            big_mw = tk.Label(big_mw_line, text="--", font=_big(MW_FONT), fg=C.reading, padx=12)
            big_mw.pack(side="left")
            tk.Label(big_mw_line, text="mW", font=_big(("TkDefaultFont", 10)), padx=12).pack(side="left", anchor="s")
            big_v_line = ttk.Frame(box)
            big_v = tk.Label(big_v_line, text="", font=_big(V_FONT), fg=C.text, padx=12)
            big_v.pack(side="left")

            line2 = ttk.Frame(box)
            line2.pack(fill="x")
            dot = tk.Canvas(line2, width=int(10 * scale), height=int(10 * scale), highlightthickness=0, bd=0,
                            bg=C.bg)
            dot.pack(side="left", padx=(0, 4))
            status = tk.Label(line2, text="", anchor="w")
            status.pack(side="left")
            # Where the wavelength comes from (fixed, from SuperK, from Santec):
            # kept as text for the Calibrate tab, shown as the box's tooltip.
            wl_src = tk.Label(line2, text="", fg=C.muted)
            ttk.Label(line2, text="nm").pack(side="right")
            wl_entry = ttk.Entry(line2, width=8)
            wl_entry.pack(side="right", padx=(4, 2))
            wl_entry.insert(0, f"{self.wavelengths[name]:g}")
            ToolTip(wl_entry, lambda w=wl_src: "Wavelength" + (f": {w.cget('text')}" if w.cget("text") else
                                                               ", typed here"))
            ttk.Label(line2, text="λ").pack(side="right")
            # One short line, only while this detector should follow the SuperK
            # but the SuperK is not being read (details in its tooltip).
            sk_warn = tk.Label(box, text="", anchor="w", justify="left", wraplength=wrap, fg=C.orange,
                               font=("TkDefaultFont", 9, "bold"))
            self._sk_warn_tip = ""
            ToolTip(sk_warn, lambda: self._sk_warn_tip)

            # Behind the ⚙: gain and (for SuperK detectors) linewidth.
            opts = ttk.Frame(gear)
            opts.pack(fill="x", pady=(0, 4))
            ttk.Label(opts, text=name, width=10).pack(side="left")
            ttk.Label(opts, text="Gain").pack(side="left")
            gain_var = tk.StringVar(value="" if self.gains.get(name) is None else f"{self.gains[name]} dB")
            gain = ttk.Combobox(opts, textvariable=gain_var, state="readonly", width=6,
                                values=[f"{g} dB" for g in self.cal.GAIN_OPTIONS_DB.get(name, ())])
            gain.pack(side="left", padx=(4, 8))
            ToolTip(gain, f"Position of the {name} gain switch. Calibrations are matched to it.")
            lw_entry = lw_box = None
            if name in self.superk_dets:
                # Linewidth, for when the SuperK is not read (NKT CONTROL holds it).
                lw_box = ttk.Frame(opts)
                ttk.Label(lw_box, text="Δλ (nm)").pack(side="left")
                lw_entry = ttk.Entry(lw_box, width=5)
                lw_entry.pack(side="left", padx=(2, 0))
                lw_entry.insert(0, f"{self.linewidths.get(name, 0.0):g}")
                for ev in ("<Return>", "<KP_Enter>", "<FocusOut>"):
                    lw_entry.bind(ev, lambda _e, n=name: self._typed_linewidth(n))
                ToolTip(lw_entry, "Linewidth (nm): the SuperK filter bandwidth. Filled in from the SuperK while "
                                  "it is read; type it while NKT CONTROL holds the SuperK.")

            r = {"key": name, "det": det, "row": row, "mw": mw, "mw_unit": mw_unit, "volts": volts, "sat": sat,
                 "big_mw_line": big_mw_line, "big_mw": big_mw, "big_v_line": big_v_line, "big_v": big_v,
                 "wl_entry": wl_entry, "wl_src": wl_src, "gain_var": gain_var, "status": status, "opts": opts,
                 "laser_lbl": laser_lbl, "lw_entry": lw_entry, "lw_box": lw_box, "sk_warn": sk_warn,
                 "dot": dot, "line2": line2, "status_full": ""}
            for w in (mw, big_mw, *big_mw_line.winfo_children()):
                w.bind("<Double-Button-1>", lambda _e, r=r: self.toggle_size(r, "mw"))
            for w in (volts, big_v):
                w.bind("<Double-Button-1>", lambda _e, r=r: self.toggle_size(r, "v"))
            for w in (wl_entry,):
                w.bind("<Return>", lambda _e, r=r: self._typed_wavelength(r))
                w.bind("<KP_Enter>", lambda _e, r=r: self._typed_wavelength(r))
                w.bind("<FocusOut>", lambda _e, r=r: self._typed_wavelength(r))
            gain.bind("<<ComboboxSelected>>", lambda _e, r=r: self._gain_changed(r))
            for w in (mw, volts):
                ToolTip(w, lambda n=name: self.conversion_text(n) + "\n\nDouble-click to enlarge.")
            for w in (status, dot):
                ToolTip(w, lambda r=r: f"{r['status_full']}\n\n{self.conversion_text(r['key'])}")
            self.rows.append(r)
            self._show_size(r)

        optics = ttk.Frame(gear)
        optics.pack(fill="x", pady=(2, 0))
        self.path_vars, self.path_boxes, self.path_src = {}, {}, {}
        mirror_of = {lc["slot"]: lc["mirror"] for lc in self.laser_cfg.values()}
        for slot, spec in self.path_model.slots.items():
            line = ttk.Frame(optics)
            line.pack(fill="x", pady=1)
            ttk.Label(line, text=slot, width=10).pack(side="left")
            var = tk.StringVar(value=self.path_model.installed.get(slot))
            box = ttk.Combobox(line, textvariable=var, state="readonly", width=14, values=list(spec["options"]))
            box.pack(side="left", padx=(4, 4))
            box.bind("<<ComboboxSelected>>", lambda _e, s=slot: self._optic_changed(s))
            if slot in mirror_of:
                ToolTip(box, f"The laser the detector sees. It follows flip mirror {mirror_of[slot]} while the "
                             "flip mirrors are connected; otherwise pick it here. Calibrations are matched to it.")
                src = tk.Label(line, text="", fg=C.muted)
                src.pack(side="left", padx=(0, 8))
                self.path_src[slot] = src
            else:
                ToolTip(box, f"The optic installed in the {slot} slot. Calibrations are matched to it.")
            self.path_vars[slot] = var
            self.path_boxes[slot] = box

        if self.superk is not None:
            sk = ttk.Frame(gear)
            sk.pack(fill="x", pady=(4, 0))
            ttk.Label(sk, text="SuperK", width=10).pack(side="left")
            self.superk_btn = ttk.Button(sk, text="Connect", width=10, command=self._toggle_superk)
            self.superk_btn.pack(side="left", padx=4)
            self.superk_lbl = tk.Label(sk, text="not connected", fg=C.muted, anchor="w", justify="left",
                                       wraplength=int(220 * scale))
            self.superk_lbl.pack(side="left", fill="x")
            ToolTip(self.superk_btn, "Read the SuperK CHROMATUNE over Ethernet (read only, every 2 s): its "
                                     "filter wavelength and bandwidth become the detector's wavelength and "
                                     "linewidth. The SuperK takes one client: close NKT CONTROL's Ethernet "
                                     "link first. Reconnects at launch if it was connected.")

        ctrl = ttk.Frame(gear)
        ctrl.pack(fill="x", pady=(6, 0))
        self.calibrate_window = None
        cal_btn = ttk.Button(ctrl, text="Calibrate...", command=self.open_calibrate)
        cal_btn.pack(side="left")
        ToolTip(cal_btn, "Calibrate a detector against the PM100D power meter at the objective. "
                         "Saved calibrations load here by themselves.")
        flag_btn = ttk.Button(ctrl, text="Flag outdated...", command=self.flag_outdated)
        flag_btn.pack(side="left", padx=(4, 0))
        ToolTip(flag_btn, "After an alignment change (or anything else that changes the light reaching the "
                          "photodiode): mark the calibrations in use now as outdated. Readings show in red, "
                          "not to be trusted, until a new calibration is saved. Undo in Calibrate > Files.")
        chans = ", ".join(f"{d['name']} on {self.device}/{d['channel']}" for d in self.detectors)
        ttk.Label(ctrl, text=chans, foreground=C.muted).pack(side="left", padx=8)

        # Pause/resume in the header: reading starts by itself.
        self.pause_btn = tk.Button(self.section.quick, text="⏸", width=2, padx=0, pady=0, bd=1, relief="flat",
                                   bg=C.header, activebackground=C.header_active, cursor="hand2",
                                   command=self._toggle_running)
        self.pause_btn.pack(side="left", padx=(0, 2))
        self._pause_tip = ToolTip(self.pause_btn, lambda: "Pause the power readings" if self.running
                                  else "Resume the power readings")
        self.msg = StatusLine(self.hub, "Power", self.section)
        if self.path_error is not None:
            self._say(f"Could not read the qt3power optics file ({self.path_error}); using the built-in path.",
                      problem=True)

    def flag_outdated(self):
        """Flag the calibration file each detector uses now as outdated."""
        from tkinter import messagebox, simpledialog
        in_use = [(n, p) for n, p in self.cal_paths.items() if p is not None]
        if not in_use:
            messagebox.showinfo("Flag outdated", "No saved calibration is in use now.", parent=self.section)
            return
        names = "\n".join(f"{n}: {p.name}" for n, p in in_use)
        note = simpledialog.askstring(
            "Flag outdated", f"Flag these calibrations as outdated?\n\n{names}\n\nReadings will show in red "
            "until a new calibration is saved.\n\nReason (optional, e.g. 'realigned the SuperK path'):",
            parent=self.section)
        if note is None:  # canceled
            return
        for n, p in in_use:
            try:
                self.cal.set_outdated(p, True, note.strip())
            except Exception as e:
                self._say(f"Could not flag {p.name}: {e}", problem=True)
                continue
            self._say(f"{n}: {p.name} flagged outdated" + (f" ({note.strip()})" if note.strip() else ""))
        self._refresh_status()

    def _toggle_running(self):
        if self.running:
            self.stop()
        else:
            self.start()

    def open_calibrate(self):
        if self.calibrate_window is not None:
            self.calibrate_window.lift()
            return
        from qt3utils.applications.qt3microscope.panels.power_calibrate import CalibrateTab
        if not self.running:
            self.start()
        self.calibrate_window = CalibrateTab(self)

    def _say(self, text, problem=False):
        self.msg.set(text, "warning" if problem else "info")

    def _is_large(self, r, kind):
        return bool(self.large.get(f"{r['key']}_{kind}", False))

    def _show_size(self, r):
        for w in ("mw", "mw_unit", "volts", "big_mw_line", "big_v_line"):
            r[w].pack_forget()
        if self._is_large(r, "mw"):
            r["big_mw_line"].pack(fill="x", after=r["row"])
        else:
            r["mw"].pack(side="left", padx=(10, 2))
            r["mw_unit"].pack(side="left")
        if self._is_large(r, "v"):
            r["big_v_line"].pack(fill="x", after=r["big_mw_line"] if self._is_large(r, "mw") else r["row"])
        else:
            r["volts"].pack(side="left", padx=(6, 0), after=r["mw_unit"] if not self._is_large(r, "mw") else None)

    def toggle_size(self, r, kind):
        key = f"{r['key']}_{kind}"
        self.large[key] = not self.large.get(key, False)
        self._show_size(r)
        _save_large(self.large)
        self.on_layout()

    # -- settings ----------------------------------------------------------
    def _save_wavelengths(self):
        try:
            self.cal.save_last_wavelengths(dict(self.wavelengths))
        except OSError:
            pass

    def _typed_wavelength(self, r):
        if str(r["wl_entry"].cget("state")) == "disabled":
            return
        name = r["key"]
        try:
            wl = float(r["wl_entry"].get())
            if wl <= 0:
                raise ValueError
        except ValueError:
            r["wl_entry"].delete(0, "end")
            r["wl_entry"].insert(0, f"{self.wavelengths[name]:g}")
            return
        if abs(wl - self.wavelengths[name]) > 1e-9:
            self.wavelengths[name] = wl
            if self.laser_of(name):
                self.wavelengths[f"{name}@{self.laser_of(name)}"] = wl
            self._save_wavelengths()
            self._show()

    def _gain_changed(self, r):
        text = r["gain_var"].get().replace("dB", "").strip()
        self.gains[r["key"]] = int(text) if text else None
        try:
            self.cal.update_settings({"gain_db": {k: v for k, v in self.gains.items()}})
        except OSError:
            pass
        self._load_newest()
        self._refresh_status()

    def _optic_changed(self, slot):
        self._set_optic(slot, self.path_vars[slot].get())

    def _set_optic(self, slot, optic):
        self.path_model.installed[slot] = optic
        self.path_vars[slot].set(optic)
        try:
            self.cal.update_settings({"path": self.path_model.installed})
        except OSError:
            pass
        for r in self.rows:
            lc = self.laser_cfg.get(r["key"])
            if lc and lc["slot"] == slot:
                self._apply_laser_wavelength(r)
                if r["key"] in self.superk_dets and not self._superk_follows(r["key"]):
                    self.linewidths[r["key"]] = 0.0  # a narrow line (532 nm), not the SuperK's band
        if self.superk is not None:
            self._apply_superk()
        self._load_newest()
        self._refresh_status()

    def _apply_laser_wavelength(self, r):
        """After a laser change: that laser's wavelength, locked if it is fixed."""
        name = r["key"]
        self.wavelengths[name] = wl = self._laser_wavelength(name)
        entry = r["wl_entry"]
        entry.configure(state="normal")
        entry.delete(0, "end")
        entry.insert(0, f"{wl:g}")
        fixed = self._fixed_wavelength(name) is not None
        entry.configure(state="disabled" if fixed else "normal")
        r["wl_src"].config(text="fixed" if fixed else "")

    def _wl_in(self, name):
        """True while the white light mirror is in and this detector sees it."""
        det = next((d for d in self.detectors if d["name"] == name), {})
        flippers = getattr(self.hub, "flippers", None)
        if not det.get("white_light") or flippers is None or not hasattr(flippers, "white_light_in"):
            return False
        return bool(flippers.white_light_in())

    def _laser_tick(self):
        """Follow the flip mirror that picks each detector's laser (VQLM: M5 up 532 nm, down SuperK)."""
        if self._closing:
            return
        flippers = getattr(self.hub, "flippers", None)
        wl_now = tuple(self._wl_in(d["name"]) for d in self.detectors)
        if wl_now != getattr(self, "_wl_shown", None):
            self._wl_shown = wl_now
            self._show()
        for lc in {lc["slot"]: lc for lc in self.laser_cfg.values()}.values():
            slot, mirror = lc["slot"], lc["mirror"]
            up = flippers.is_up(mirror) if flippers is not None else None
            box, src = self.path_boxes.get(slot), self.path_src.get(slot)
            if up is None:
                if box is not None and str(box.cget("state")) == "disabled":
                    box.configure(state="readonly")
                if src is not None:
                    src.config(text=f"{mirror} unknown: set by hand")
                continue
            laser = str(lc["up"] if up else lc["down"])
            if box is not None and str(box.cget("state")) != "disabled":
                box.configure(state="disabled")
            if src is not None:
                src.config(text=f"from {mirror} ({'up' if up else 'down'})")
            if self.path_model.installed.get(slot) != laser:
                logger.info("power: %s is %s, so the detector sees %s", mirror, "up" if up else "down", laser)
                self._set_optic(slot, laser)
        self.section.after(500, self._laser_tick)

    def _toggle_superk(self):
        if self.superk.status in ("connected", "connecting"):
            self.superk.disconnect()
        else:
            self.superk.connect()

    def _superk_follows(self, name):
        """True while this detector's wavelength should come from the SuperK."""
        want = self.superk_dets.get(name)
        if not want:
            return False
        return want is True or str(want).lower() == "true" or self.laser_of(name) == str(want)

    def _superk_changed(self):
        sk = self.superk
        if self._closing:
            return
        st = sk.state
        if sk.status == "connected" and st is not None:
            text = f"{st.center_nm:g} nm, {st.bandwidth_nm:g} nm wide"
            if st.power_setpoint_mw is not None:
                text += f", {st.power_setpoint_mw:.3g} mW set"
            if st.emission_on is False:
                text += ", emission OFF"
            self.superk_lbl.config(text=text, fg=C.text)
            self.superk_btn.config(text="Disconnect")
        elif sk.status == "connecting":
            self.superk_lbl.config(text="connecting...", fg=C.muted)
            self.superk_btn.config(text="Disconnect")
        elif sk.status == "error":
            self.superk_lbl.config(text=f"error: {sk.error}", fg=C.red)
            self.superk_btn.config(text="Connect")
        else:
            self.superk_lbl.config(text="not connected", fg=C.muted)
            self.superk_btn.config(text="Connect")
        self._apply_superk()

    def _apply_superk(self):
        """Put the SuperK's wavelength and bandwidth into the detectors that follow it now."""
        sk = self.superk
        st = sk.state if (sk is not None and sk.connected) else None
        changed = False
        for r in self.rows:
            name = r["key"]
            if name not in self.superk_dets:
                continue
            entry = r["wl_entry"]
            if st is not None and self._superk_follows(name):
                text = f"{st.center_nm:g}"
                if entry.get() != text or str(entry.cget("state")) != "disabled":
                    entry.configure(state="normal")
                    entry.delete(0, "end")
                    entry.insert(0, text)
                    entry.configure(state="disabled")
                r["wl_src"].config(text=f"from SuperK, {st.bandwidth_nm:g} nm wide")
                if abs(st.center_nm - self.wavelengths[name]) > 1e-6 or \
                        abs(st.bandwidth_nm - self.linewidths.get(name, 0.0)) > 1e-6:
                    self.wavelengths[name] = st.center_nm
                    if self.laser_of(name):
                        self.wavelengths[f"{name}@{self.laser_of(name)}"] = st.center_nm
                    self.linewidths[name] = st.bandwidth_nm
                    changed = True
            elif r["wl_src"].cget("text").startswith("from SuperK"):
                # Back to typing (or the laser's fixed wavelength).
                if name in self.laser_cfg:
                    self._apply_laser_wavelength(r)
                else:
                    entry.configure(state="normal")
                    r["wl_src"].config(text="")
                self.linewidths[name] = 0.0 if name in self.laser_cfg else self.linewidths.get(name, 0.0)
                changed = True
        for r in self.rows:
            if r["key"] in self.superk_dets:
                self._show_superk_warning(r)
        if changed:
            self._save_wavelengths()
            self._save_linewidths()
            self._show()

    def _typed_linewidth(self, name):
        r = next(r for r in self.rows if r["key"] == name)
        e = r["lw_entry"]
        if e is None or str(e.cget("state")) == "disabled":
            return
        try:
            lw = float(e.get())
            if lw < 0:
                raise ValueError
        except ValueError:
            e.delete(0, "end")
            e.insert(0, f"{self.linewidths.get(name, 0.0):g}")
            return
        if abs(lw - self.linewidths.get(name, 0.0)) > 1e-9:
            self.linewidths[name] = lw
            self._save_linewidths()
            self._show()

    def _show_superk_warning(self, r):
        """Warn that the wavelength/linewidth must be typed while the SuperK is not read (measuring goes on)."""
        name = r["key"]
        sk = self.superk
        follows = self._superk_follows(name)
        lw, box = r["lw_entry"], r["lw_box"]
        if box is not None:
            if follows:
                if box.winfo_manager() == "":
                    box.pack(side="left", padx=(0, 4))
            else:
                box.pack_forget()
        if not follows or sk.connected:
            r["sk_warn"].config(text="")
            r["sk_warn"].pack_forget()
            if lw is not None and follows:
                lw.configure(state="normal")
                lw.delete(0, "end")
                lw.insert(0, f"{self.linewidths.get(name, 0.0):g}")
                lw.configure(state="disabled")
            return
        if lw is not None:
            lw.configure(state="normal")
        if sk.status == "connecting":
            text, tip = "Connecting to the SuperK...", ""
        elif sk.status == "error":
            text = "SuperK not read: type λ here, Δλ under ⚙"
            tip = ("Can't read the SuperK (is NKT CONTROL connected to it?). Type the SuperK wavelength here and "
                   f"its linewidth under ⚙ whenever you change them. Error: {sk.error}")
        else:
            text = "SuperK not read: type λ here, Δλ under ⚙"
            tip = ("The SuperK is not being read. Type its wavelength here and its linewidth under ⚙ whenever "
                   "you change them, or press SuperK Connect under ⚙ (close NKT CONTROL's Ethernet link first).")
        self._sk_warn_tip = tip
        r["sk_warn"].config(text=text)
        if r["sk_warn"].winfo_manager() == "":
            r["sk_warn"].pack(fill="x", after=r["line2"])

    def _save_linewidths(self):
        try:
            self.cal.update_settings({"linewidth_nm": {k: v for k, v in self.linewidths.items()}})
        except OSError:
            pass

    def _santec_tick(self):
        """Take the Santec detector's wavelength from the Santec panel while it is connected."""
        if self._closing:
            return
        santec = getattr(self.hub, "santec", None)
        for r in self.rows:
            if r["det"].get("source") != "santec":
                continue
            reading = santec.reading if (santec is not None and santec.connected()) else None
            wl = (reading or {}).get("wavelength_nm")
            entry = r["wl_entry"]
            if wl:
                if str(entry.cget("state")) != "disabled":
                    entry.configure(state="disabled")
                    r["wl_src"].config(text="from Santec")
                text = f"{wl:.2f}".rstrip("0").rstrip(".")
                if entry.get() != text:
                    entry.configure(state="normal")
                    entry.delete(0, "end")
                    entry.insert(0, text)
                    entry.configure(state="disabled")
                if abs(wl - self.wavelengths[r["key"]]) > 0.005:
                    self.wavelengths[r["key"]] = wl
                    self._save_wavelengths()
                    self._show()
            elif str(entry.cget("state")) == "disabled":
                entry.configure(state="normal")
                r["wl_src"].config(text="")
        self.section.after(1000, self._santec_tick)

    # -- reading -----------------------------------------------------------
    def start(self):
        if not self.detectors:
            self._say("No detectors in the profile", problem=True)
            return
        self.running = True
        self.pause_btn.configure(text="⏸")
        self.section.set_alert(None)
        self._tick()

    def stop(self):
        self.running = False
        self.pause_btn.configure(text="▶")
        self.section.set_summary("paused")

    def _tick(self):
        if not self.running or self._closing:
            return
        try:
            from qt3utils.applications.qt3_daq_busy_marker import santec_daq_busy
            busy = santec_daq_busy()
        except Exception:
            busy = False
        if busy:
            self.section.set_summary("paused: qt3santec sweep has the DAQ")
        elif not self._waiting:  # skip a tick rather than queue up reads
            self._waiting = True
            channels = [d["channel"] for d in self.detectors]
            self.worker.submit("power read",
                               lambda: read_burst(self.device, channels, self.samples, self.rate_hz),
                               self._done, quiet=True)
        self.section.after(self.interval_ms, self._tick)

    def _done(self, ok, result):
        self._waiting = False
        if self._closing:
            return
        if not ok:
            self.stop()
            self._say(f"DAQ error: {result}. Press ▶ in the header to try again.", problem=True)
            self.section.set_summary("DAQ error")
            self.set_status("error", RED)
            return
        means, peaks = result
        for d, v, pk in zip(self.detectors, means, peaks):
            self.last[d["name"]] = (v, pk)
        self._show()

    def _show(self):
        powers = []
        for r in self.rows:
            name = r["key"]
            if name not in self.last:
                continue
            v, pk = self.last[name]
            wl_in = self._wl_in(name)
            if r.get("laser_lbl") is not None:
                r["laser_lbl"].config(text=f"{self.laser_of(name) or ''}{' blocked' if wl_in else ''}",
                                      fg=C.faint if wl_in else C.accent)
            if wl_in:
                # The white light reaches the detector and the lasers are
                # blocked: a laser calibration would give a made-up number.
                powers.append(None)
                for k in ("mw", "big_mw"):
                    r[k].configure(text="WL in", fg=C.faint)
            else:
                try:
                    p = self.to_mw(name, v)
                except Exception as e:
                    logger.warning("power conversion failed for %s: %r", name, e)
                    p = float("nan")
                powers.append(p)
                for k in ("mw", "big_mw"):
                    r[k].configure(text=f"{p:.4f}", fg=C.red if r.get("outdated") else C.reading)
            gain = self.gains.get(name)
            r["volts"].configure(text=f"{v:.4f} V" + (f" · {gain} dB" if gain is not None else ""))
            r["big_v"].configure(text=f"{v:.4f} V")
            r["sat"].config(text="SATURATED" if pk >= SATURATION_FRACTION * DETECTOR_MAX_OUTPUT_V else "")
        if powers and all(p is None for p in powers):
            self.section.set_summary("WL in: lasers blocked")
            self.set_status("WL in", GRAY)
        elif powers:
            summary = " · ".join("WL in" if p is None else f"{p:.4f}" for p in powers)
            summary += " mW"
            self.section.set_summary(summary)
            saturated = any(r["sat"].cget("text") for r in self.rows)
            outdated = [r["key"] for r in self.rows if r.get("outdated")]
            self.set_status(summary, RED if outdated else ORANGE if saturated else GREEN)
            alert = (f"{', '.join(outdated)} calibration flagged outdated: do not trust the reading; recalibrate."
                     if outdated else None)
            if alert != getattr(self, "_outdated_alert", None):
                self._outdated_alert = alert
                self.section.set_alert(alert)

    def close(self):
        self._closing = True
        self.running = False
        cw = self.calibrate_window
        if cw is not None:
            cw.dirty = False
            cw.close()
        if self.superk is not None:
            self.superk.close()
