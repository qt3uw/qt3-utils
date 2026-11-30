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
typed in. Reads run on the hub's DAQ worker, so they never overlap other DAQ
jobs, and pause while the standalone qt3santec has the DAQ for a sweep.
"""

import logging
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, ORANGE, RED, ToolTip
from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.panels.power import _big, _load_large, _save_large

logger = logging.getLogger(__name__)

MW_FONT = ("TkDefaultFont", 18, "bold")
V_FONT = ("TkDefaultFont", 9)
SATURATION_FRACTION = 0.95
DETECTOR_MAX_OUTPUT_V = 10.0
STATUS_COLOR_KEYS = {"current": "green", "older": "amber", "wrong_optics": "red", "default": "orange"}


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
        try:
            self.path_model = PathModel()
            self.path_error = None
        except Exception as e:
            self.path_model = PathModel(DEFAULT_PATH_CONFIG)
            self.path_error = e
        self.path_model.set_installed(settings.get("path", {}))
        self.cals = {d["name"]: cal.DetectorCalibration(d["name"]) for d in self.detectors}
        self.cal_paths = {d["name"]: None for d in self.detectors}
        self._wire()

        self._build(section.body)
        self._load_newest()
        self._refresh_status()
        hub.on_close(self.close)
        section.after(500, self._santec_tick)
        if cfg.get("auto_start", True):
            self.start()

    # -- conversion --------------------------------------------------------
    def _wire(self):
        for name, det in self.cals.items():
            det.point_transmission = lambda p, n=name: (
                self.path_model.transmission(n, p.wavelength_nm, p.path, p.linewidth_nm) if p.path else 1.0)

    def to_mw(self, name, volts):
        wl, lw = self.wavelengths[name], self.linewidths.get(name, 0.0)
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
            r["status"].config(text=text, fg=getattr(C, STATUS_COLOR_KEYS.get(status, "muted")))
        self._show()

    def conversion_text(self, name):
        det = self.cals[name]
        wl, lw = self.wavelengths[name], self.linewidths.get(name, 0.0)
        k, offset = det.factor_and_offset(wl)
        k *= det.band_factor(wl, lw)
        t_path = self.path_model.transmission(name, wl, linewidth_nm=lw)
        lines = [f"{name} at {wl:g} nm, power at the objective"]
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
        scale = max(1.0, body.winfo_fpixels("1i") / 96.0)
        wrap = int(330 * scale)
        self.rows = []
        for det in self.detectors:
            name = det["name"]
            box = ttk.Frame(body)
            box.pack(fill="x", pady=(2, 6))
            row = ttk.Frame(box)
            row.pack(fill="x")
            ttk.Label(row, text=det.get("label", name), font=("TkDefaultFont", 10, "bold")).pack(side="left")
            mw = tk.Label(row, text="--", font=MW_FONT, fg=C.reading)
            mw_unit = ttk.Label(row, text="mW")
            volts = tk.Label(row, text="", font=V_FONT, fg=C.muted)
            sat = tk.Label(row, text="", fg=C.red, font=("TkDefaultFont", 9, "bold"))
            sat.pack(side="right")
            big_mw_line = ttk.Frame(box)
            big_mw = tk.Label(big_mw_line, text="--", font=_big(MW_FONT), fg=C.reading, padx=12)
            big_mw.pack(side="left")
            tk.Label(big_mw_line, text="mW", font=_big(("TkDefaultFont", 10)), padx=12).pack(side="left", anchor="s")
            big_v_line = ttk.Frame(box)
            big_v = tk.Label(big_v_line, text="", font=_big(V_FONT), fg=C.text, padx=12)
            big_v.pack(side="left")

            opts = ttk.Frame(box)
            opts.pack(fill="x")
            ttk.Label(opts, text="λ (nm)").pack(side="left")
            wl_entry = ttk.Entry(opts, width=9)
            wl_entry.pack(side="left", padx=(4, 2))
            wl_entry.insert(0, f"{self.wavelengths[name]:g}")
            wl_src = tk.Label(opts, text="", fg=C.muted)
            wl_src.pack(side="left", padx=(2, 8))
            gain_var = tk.StringVar(value="" if self.gains.get(name) is None else f"{self.gains[name]} dB")
            gain = ttk.Combobox(opts, textvariable=gain_var, state="readonly", width=6,
                                values=[f"{g} dB" for g in self.cal.GAIN_OPTIONS_DB.get(name, ())])
            gain.pack(side="right")
            ttk.Label(opts, text="Gain").pack(side="right", padx=(0, 4))
            ToolTip(gain, f"Position of the {name} gain switch. Calibrations are matched to it.")
            status = tk.Label(box, text="", anchor="w", justify="left", wraplength=wrap)
            status.pack(fill="x")

            r = {"key": name, "det": det, "row": row, "mw": mw, "mw_unit": mw_unit, "volts": volts, "sat": sat,
                 "big_mw_line": big_mw_line, "big_mw": big_mw, "big_v_line": big_v_line, "big_v": big_v,
                 "wl_entry": wl_entry, "wl_src": wl_src, "gain_var": gain_var, "status": status, "opts": opts}
            for w in (mw, big_mw, *big_mw_line.winfo_children()):
                w.bind("<Double-Button-1>", lambda _e, r=r: self.toggle_size(r, "mw"))
            for w in (volts, big_v):
                w.bind("<Double-Button-1>", lambda _e, r=r: self.toggle_size(r, "v"))
            for w in (wl_entry,):
                w.bind("<Return>", lambda _e, r=r: self._typed_wavelength(r))
                w.bind("<KP_Enter>", lambda _e, r=r: self._typed_wavelength(r))
                w.bind("<FocusOut>", lambda _e, r=r: self._typed_wavelength(r))
            gain.bind("<<ComboboxSelected>>", lambda _e, r=r: self._gain_changed(r))
            for w in (mw, volts, status):
                ToolTip(w, lambda n=name: self.conversion_text(n))
            self.rows.append(r)
            self._show_size(r)

        optics = ttk.Frame(body)
        optics.pack(fill="x", pady=(2, 0))
        self.path_vars = {}
        for slot, spec in self.path_model.slots.items():
            ttk.Label(optics, text=slot).pack(side="left")
            var = tk.StringVar(value=self.path_model.installed.get(slot))
            box = ttk.Combobox(optics, textvariable=var, state="readonly", width=10, values=list(spec["options"]))
            box.pack(side="left", padx=(4, 12))
            box.bind("<<ComboboxSelected>>", lambda _e, s=slot: self._optic_changed(s))
            ToolTip(box, f"The optic installed in the {slot} slot. Calibrations are matched to it.")
            self.path_vars[slot] = var

        ctrl = ttk.Frame(body)
        ctrl.pack(fill="x", pady=(6, 0))
        self.start_btn = tk.Button(ctrl, text="Start", bg=C.go, fg="white", width=8, command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = tk.Button(ctrl, text="Stop", bg=C.stop, fg="white", width=8, command=self.stop)
        self.stop_btn.pack(side="left", padx=6)
        self.state_var = tk.StringVar(value="Stopped")
        ttk.Label(ctrl, textvariable=self.state_var).pack(side="left", padx=6)
        chans = ", ".join(f"{d['name']} {self.device}/{d['channel']}" for d in self.detectors)
        hint = ttk.Label(body, foreground=C.muted, wraplength=wrap, justify="left",
                         text=f"{chans}. Hover a reading for its conversion; double-click to enlarge. "
                              "Calibrate in the qt3power app.")
        hint.pack(anchor="w", pady=(4, 0))
        self.msg = tk.Label(body, text="", fg=C.muted, wraplength=wrap, justify="left", anchor="w")
        self.msg.pack(fill="x")
        if self.path_error is not None:
            self._say(f"Could not read the qt3power optics file ({self.path_error}); using the built-in path.",
                      problem=True)

    def _say(self, text, problem=False):
        self.msg.config(text=f"{time.strftime('%H:%M:%S')}  {text}" if text else "",
                        fg=C.red if problem else C.muted,
                        font=("TkDefaultFont", 9, "bold") if problem else ("TkDefaultFont", 9))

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
            r["volts"].pack(side="right", padx=(0, 6))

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
        self.path_model.installed[slot] = self.path_vars[slot].get()
        try:
            self.cal.update_settings({"path": self.path_model.installed})
        except OSError:
            pass
        self._load_newest()
        self._refresh_status()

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
            self.state_var.set("No detectors in the profile")
            return
        self.running = True
        self.state_var.set("Running")
        self._say("")
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self._tick()

    def stop(self):
        self.running = False
        self.state_var.set("Stopped")
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")

    def _tick(self):
        if not self.running or self._closing:
            return
        try:
            from qt3utils.applications.qt3_daq_busy_marker import santec_daq_busy
            busy = santec_daq_busy()
        except Exception:
            busy = False
        if busy:
            self.state_var.set("Paused: qt3santec sweep has the DAQ")
        elif not self._waiting:  # skip a tick rather than queue up reads
            self.state_var.set("Running")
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
            self.state_var.set("DAQ error")
            self._say(f"{result}. Press Start to try again.", problem=True)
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
            try:
                p = self.to_mw(name, v)
            except Exception as e:
                logger.warning("power conversion failed for %s: %r", name, e)
                p = float("nan")
            powers.append(p)
            for k in ("mw", "big_mw"):
                r[k].configure(text=f"{p:.4f}")
            for k in ("volts", "big_v"):
                r[k].configure(text=f"{v:.4f} V")
            r["sat"].config(text="SATURATED" if pk >= SATURATION_FRACTION * DETECTOR_MAX_OUTPUT_V else "")
        if powers:
            summary = " · ".join(f"{p:.4f}" for p in powers) + " mW"
            self.section.set_summary(summary)
            saturated = any(r["sat"].cget("text") for r in self.rows)
            self.set_status(summary, ORANGE if saturated else GREEN)

    def close(self):
        self._closing = True
        self.running = False
