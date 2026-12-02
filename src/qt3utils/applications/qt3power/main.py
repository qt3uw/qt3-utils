import tkinter as tk
from tkinter import messagebox, filedialog, ttk
import collections
import csv
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

import nidaqmx

from qt3utils.applications.qt3_daq_busy_marker import santec_daq_busy
from qt3utils.applications.qt3power.calibration import (
    CALIBRATIONS_DIR,
    DEFAULT_CALIBRATION_PATH,
    STATUS_CURRENT,
    STATUS_DEFAULT,
    STATUS_OLDER,
    STATUS_OUTDATED,
    STATUS_WRONG_OPTICS,
    calibration_gains,
    calibration_optics,
    gain_label,
    calibration_status,
    default_calibration_filename,
    newest_calibration_file,
    optics_label,
    scan_calibration_files,
    CalibrationPoint,
    DetectorCalibration,
    load_calibration,
    MIN_PATH_TRANSMISSION,
    load_last_wavelengths,
    load_last_gains,
    GAIN_OPTIONS_DB,
    load_settings,
    save_calibration,
    save_last_wavelengths,
    update_settings,
)
from qt3utils.applications.qt3power.santec import laser_config as santec_laser_config
from qt3utils.applications.qt3power.santec import read_santec_wavelength
from qt3utils.applications.qt3power.superk import (
    DEFAULT_CONNECTION as SUPERK_DEFAULT_CONNECTION,
    SimulatedSuperKFilterControl,
    SuperKFilterControl,
    read_superk_settings,
)
from qt3utils.applications.qt3power.pm100d import MeterWorker, PM100D, SimulatedPM100D
from qt3utils.applications.qt3power.micrometers import MicrometerXY, SimulatedMicrometerXY
from qt3utils.applications.qt3power.paths import (
    DEFAULT_PATH_CONFIG,
    PATH_CONFIG_PATH,
    PathModel,
)

DETECTOR_NAMES = ("PDA50B2", "PDA100A2")

# Each reading is a hardware-timed burst averaged over many samples, so pulsed
# sources (e.g. SuperK CHROMATUNE, 0.15-78 MHz) average out. Sized for the lab's
# NI USB-6343 (500 kS/s aggregate; 2 channels x ~100 kS/s = 200 kS/s): 5000
# samples take 50 ms per reading. The rate is deliberately not a round number:
# a rate that divides the pulse rate would sample every pulse at the same phase
# and bias the average.
DEFAULT_BURST_SAMPLES = 5000
DEFAULT_BURST_RATE_HZ = 99991.0
# Bursts averaged by Read DAQ in the Calibrate window.
CALIBRATION_READ_BURSTS = 10

# Thorlabs PM100D reference meter (USB) in the Calibrate window.
METER_POLL_MS = 200
# The meter counts as set to the laser wavelength when its readback is this close.
METER_WL_TOLERANCE_NM = 0.5
METER_LOG_PATH = Path.home() / ".qt3utils" / "qt3power_meter_log.csv"

# Automatic sweep (SuperK + meter). A point is recorded once the meter has been steady:
# at least SETTLE_MIN_S after the change, and the averages of the last two SETTLE_WINDOW_S
# windows agree within the "Settle within" tolerance (no more drift; noise averages out).
# The recorded power is the average of the last window plus the readings taken during the
# DAQ read. After SETTLE_TIMEOUT_S the sweep pauses and asks.
SETTLE_MIN_S = 3.0
SETTLE_WINDOW_S = 2.0
DEFAULT_SETTLE_TOL_PCT = 1.0
SETTLE_TIMEOUT_S = 45.0
SWEEP_POLL_MS = 250
DEFAULT_SWEEP_WAVELENGTHS = "500-750:25, 800-950:50, 980, 1000"
DEFAULT_SWEEP_POWERS = "1, 0.5, 0.15"

# Optimize XY: move the TQLM XY micrometers to maximize the power meter reading.
XY_DEFAULT_RANGE_UM = 1000.0  # never further than this from the start, in X or Y
XY_MIN_STEP_UM = 10.0
XY_SETTLE_S = 0.4  # after each move, before averaging
XY_AVERAGE_S = 0.6  # meter readings averaged per position
XY_IMPROVE = 0.003  # a step must raise the reading by this fraction to count

# Timing log of each automatic sweep (one CSV per sweep), to see where the time goes.
SWEEP_LOG_DIR = Path.home() / ".qt3utils" / "qt3power_sweep_logs"
# Optional overrides in qt3power_settings.json, for trying shorter waits without a code change.
TIMING_SETTINGS = {
    "sweep_settle_min_s": SETTLE_MIN_S,
    "sweep_settle_window_s": SETTLE_WINDOW_S,
    "xy_settle_s": XY_SETTLE_S,
    "xy_average_s": XY_AVERAGE_S,
}


def timing_settings() -> Dict[str, float]:
    """The sweep and Optimize XY waits: the defaults above, overridden by qt3power_settings.json."""
    saved = load_settings()
    out = {}
    for key, default in TIMING_SETTINGS.items():
        try:
            v = float(saved.get(key, default))
            out[key] = v if v > 0 else default
        except (TypeError, ValueError):
            out[key] = default
    return out


class SweepLog:
    """One CSV row per sweep event with its duration, plus totals per event at the end.

    Columns: t_s (since the sweep started), wavelength_nm, target_mw, event, dt_s, detail.
    Events counted in the totals don't overlap, so the totals add up to the sweep time:
    set_wavelength, set_max_power, xy_pre_wait, optimize_xy, set_power, settle, record.
    xy_reading and settle_check rows break those down and are not totaled.
    """

    TOTALED = ("set_wavelength", "set_max_power", "xy_pre_wait", "optimize_xy", "set_power", "settle", "record")

    def __init__(self) -> None:
        SWEEP_LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.path = SWEEP_LOG_DIR / f"qt3power_sweep_{time.strftime('%Y%m%d-%H%M%S')}.csv"
        self._f = open(self.path, "w", encoding="utf-8", newline="")
        self._w = csv.writer(self._f)
        self._w.writerow(("t_s", "wavelength_nm", "target_mw", "event", "dt_s", "detail"))
        self.t0 = time.monotonic()
        self.totals: Dict[str, float] = collections.defaultdict(float)
        self.counts: Dict[str, int] = collections.Counter()

    def event(self, event: str, wl=None, target=None, dt=None, detail: str = "") -> None:
        if self._f is None:
            return
        if dt is not None and event in self.TOTALED:
            self.totals[event] += dt
            self.counts[event] += 1
        self._w.writerow((f"{time.monotonic() - self.t0:.3f}", "" if wl is None else f"{wl:g}",
                          "" if target is None else f"{target:.4g}", event,
                          "" if dt is None else f"{dt:.3f}", detail))
        self._f.flush()

    def close(self, why: str) -> str:
        """Write the totals and close; returns a one-line summary of the biggest time users."""
        if self._f is None:
            return ""
        total = time.monotonic() - self.t0
        self.event("end", dt=total, detail=why)
        parts = []
        for ev, sec in sorted(self.totals.items(), key=lambda kv: -kv[1]):
            n = self.counts[ev]
            self.event(f"total_{ev}", dt=sec, detail=f"{n} times, mean {sec / n:.2f} s, {100 * sec / total:.0f}% of the sweep")
            parts.append(f"{ev} {100 * sec / total:.0f}%")
        self._f.close()
        self._f = None
        return f"{total / 60:.1f} min: " + ", ".join(parts[:4])

# Measure Dark with the meter connected: wait until the meter has stopped falling (two 2 s
# averages agree within 1% or 0.5 uW), at most METER_DARK_TIMEOUT_S, and warn above
# METER_DARK_WARN_MW (room light on the sensor is normally a few uW at most).
METER_DARK_ABS_TOL_MW = 0.0005
METER_DARK_TIMEOUT_S = 30.0
METER_DARK_WARN_MW = 0.02


def xy_search(x0: float, y0: float, range_um: float):
    """Hill-climb generator: yields (x, y) to measure, receives the meter reading there.

    Coordinate search with steps range/4, then smaller (x0.4) down to XY_MIN_STEP_UM; keeps within
    +/- range_um of the start. Returns (x, y, power) of the best position (StopIteration.value).
    """
    best = (x0, y0)
    best_p = yield best
    step = max(range_um / 4.0, XY_MIN_STEP_UM)
    while True:
        improved = True
        while improved:
            improved = False
            for axis in (0, 1):
                for sign in (1, -1):
                    moved = False
                    while True:
                        cand = list(best)
                        cand[axis] += sign * step
                        if abs(cand[0] - x0) > range_um + 1e-6 or abs(cand[1] - y0) > range_um + 1e-6:
                            break
                        p = yield tuple(cand)
                        if p > best_p * (1 + XY_IMPROVE):
                            best, best_p, moved, improved = tuple(cand), p, True, True
                        else:
                            break
                    if moved:
                        break  # don't try the other direction on this axis after progress
        if step <= XY_MIN_STEP_UM:
            break
        step = max(step * 0.4, XY_MIN_STEP_UM)
    return best[0], best[1], best_p


def parse_wavelength_list(text: str) -> List[float]:
    """'500-750:25, 800, 980' -> [500, 525, ..., 750, 800, 980]. Ranges include both ends."""
    out: List[float] = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part[1:]:
            rng, _, step = part.partition(":")
            a, b = (float(x) for x in rng.split("-", 1))
            step_f = float(step) if step else 25.0
            if step_f <= 0 or b < a:
                raise ValueError(f"bad range '{part}'")
            n = int(round((b - a) / step_f))
            out.extend(a + i * step_f for i in range(n + 1))
            if abs(out[-1] - b) > 1e-6 and out[-1] < b:
                out.append(b)
        else:
            out.append(float(part))
    if not out:
        raise ValueError("no wavelengths")
    return out


def parse_number_list(text: str) -> List[float]:
    vals = [float(x) for x in text.replace(";", ",").split(",") if x.strip()]
    if not vals or any(v <= 0 for v in vals):
        raise ValueError("give one or more positive numbers")
    return vals

# Laser read by each detector; its "Read ..." button fills that detector's boxes.
SUPERK_DETECTOR = "PDA100A2"  # NKT SuperK CHROMATUNE
SANTEC_DETECTOR = "PDA50B2"  # Santec TSL lasers via qt3santec's switch
SOURCE_AUTO_INTERVAL_MS = 5000
# Only broadband sources get a linewidth box; the others are narrow lines (linewidth 0).
LINEWIDTH_DETECTORS = (SUPERK_DETECTOR,)

# Detector output limit (V, high-impedance load; halve for 50 ohm). A burst whose
# largest sample reaches SATURATION_FRACTION of this, or of the DAQ range, is
# flagged: the average is then not linear in power.
DETECTOR_MAX_OUTPUT_V = {"PDA50B2": 10.0, "PDA100A2": 10.0}
SATURATION_FRACTION = 0.95

# Calibration status text colors (yellow darkened to stay readable on grey).
# Reading fonts. Double-clicking a power/voltage reading switches it between regular and large.
REGULAR_READING_FONTS = {"power": ("Arial", 18, "bold"), "voltage": ("Arial", 14)}
LARGE_READING_FONT = ("Arial", 40, "bold")
SOURCE_COLUMN_WIDTH = 130  # px; keeps the wavelength boxes aligned between detector boxes
DEFAULT_LARGE_READINGS = {
    "PDA50B2_power": False,
    "PDA50B2_voltage": False,
    "PDA100A2_power": False,
    "PDA100A2_voltage": False,
}
STATUS_COLORS = {
    STATUS_CURRENT: "#008800",
    STATUS_OLDER: "#b08d00",
    STATUS_WRONG_OPTICS: "#cc0000",
    STATUS_DEFAULT: "#d96c00",
    STATUS_OUTDATED: "#cc0000",
}

_STALE_LOCK_TOOLTIP = (
    "Only use this when qt3santec is not scanning but the busy marker was left behind "
    "(e.g. after a crash or force-close). Do not enable during an active Santec sweep—"
    "both apps may touch the same DAQ channels and cause errors. "
    "While reads continue through a sweep, the PDA50B2 wavelength box is not updated, "
    "so its power is converted at the pre-sweep wavelength."
)


def _gain_text(gain_db: Optional[int]) -> str:
    return "" if gain_db is None else f"{gain_db} dB"


def _attach_tooltip(widget: tk.Widget, text: Union[str, Callable[[], str]]) -> None:
    """Show text (or text() if callable) in a borderless Toplevel while the pointer is over widget."""
    tip_window: Dict[str, Optional[tk.Toplevel]] = {"w": None}

    def on_enter(_event: object) -> None:
        if tip_window["w"] is not None:
            return
        x = widget.winfo_rootx() + 20
        y = widget.winfo_rooty() + widget.winfo_height() + 2
        tw = tk.Toplevel(widget)
        tip_window["w"] = tw
        tw.wm_overrideredirect(True)
        tw.attributes("-topmost", True)
        tw.wm_geometry(f"+{x}+{y}")
        lbl = tk.Label(
            tw,
            text=text() if callable(text) else text,
            justify="left",
            background="#ffffe0",
            relief="solid",
            borderwidth=1,
            padx=6,
            pady=4,
            font=("Arial", 9),
        )
        lbl.pack()

    def on_leave(_event: object) -> None:
        tw = tip_window["w"]
        tip_window["w"] = None
        if tw is not None:
            tw.destroy()

    widget.bind("<Enter>", on_enter)
    widget.bind("<Leave>", on_leave)


class PhotodetectorController:
    """Minimal controller for reading voltage from two photodetectors via NI DAQ."""

    def __init__(
        self,
        device_name: str = "Dev1",
        channel1: str = "ai2",
        channel2: str = "ai0",
        min_voltage: float = -10.0,
        max_voltage: float = 10.0,
        burst_samples: int = DEFAULT_BURST_SAMPLES,
        burst_rate_hz: float = DEFAULT_BURST_RATE_HZ,
    ) -> None:
        """
        Initialize photodetector controller.

        Args:
            device_name: NI DAQ device name (e.g., 'Dev1').
            channel1: Analog input channel for first detector (PDA50B2).
            channel2: Analog input channel for second detector (PDA100A2).
            min_voltage: Minimum expected voltage.
            max_voltage: Maximum expected voltage.
            burst_samples: Samples per channel averaged for each reading (1 = single sample).
            burst_rate_hz: Sample rate per channel for the burst.
        """
        self.device_name = device_name
        self.channel1 = channel1
        self.channel2 = channel2
        self.min_voltage = min_voltage
        self.max_voltage = max_voltage
        self.burst_samples = max(1, int(burst_samples))
        self.burst_rate_hz = float(burst_rate_hz)
        # Largest |V| seen in the last burst, per detector (for saturation checks).
        self.last_peaks: Tuple[float, float] = (0.0, 0.0)

    def read_both_detectors(self) -> Tuple[float, float]:
        """
        Read both detectors over one burst and return the mean voltages.

        Also stores the largest |V| of each channel in last_peaks.

        Returns:
            (voltage1, voltage2) in volts.

        Raises:
            RuntimeError: If there is an error talking to the DAQ.
        """
        try:
            with nidaqmx.Task() as task:
                task.ai_channels.add_ai_voltage_chan(
                    f"{self.device_name}/{self.channel1}",
                    min_val=self.min_voltage,
                    max_val=self.max_voltage,
                )
                task.ai_channels.add_ai_voltage_chan(
                    f"{self.device_name}/{self.channel2}",
                    min_val=self.min_voltage,
                    max_val=self.max_voltage,
                )
                n = self.burst_samples
                if n > 1:
                    task.timing.cfg_samp_clk_timing(
                        rate=self.burst_rate_hz,
                        sample_mode=nidaqmx.constants.AcquisitionType.FINITE,
                        samps_per_chan=n,
                    )
                data = task.read(number_of_samples_per_channel=n, timeout=n / self.burst_rate_hz + 2.0)

            if isinstance(data, (list, tuple)) and len(data) >= 2:
                s1 = [float(x) for x in (data[0] if hasattr(data[0], "__len__") else [data[0]])]
                s2 = [float(x) for x in (data[1] if hasattr(data[1], "__len__") else [data[1]])]
                self.last_peaks = (max(abs(x) for x in s1), max(abs(x) for x in s2))
                return sum(s1) / len(s1), sum(s2) / len(s2)

            raise RuntimeError(f"Unexpected data format from DAQ: {type(data)}")
        except Exception as e:
            raise RuntimeError(f"Error reading detectors: {e}")


class PowerMonitorApp:
    """
    Simple GUI that shows power in mW for two photodetectors read via NI DAQ.
    Displayed power is the power at the objective: the detectors read a sampled
    beam, and the swappable optics after the sampler are applied via paths.py.

    The conversion is wavelength dependent (see calibration.py):
        power_mW = (voltage_V - offset_V) / k(wavelength)
    By default k = 7.0 V/mW (0.7 V -> 0.1 mW) at a reference wavelength
    (1550 nm PDA50B2, 980 nm PDA100A2), scaled by the
    detector's responsivity curve at other wavelengths. A measured calibration,
    if loaded, overrides the default. The gain dropdowns record each detector's gain
    switch (saved with calibration points); they do not change the conversion.
    """

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("QT3 Power Monitor")
        self.root.minsize(500, 250)

        self.detector_ctrl: Optional[PhotodetectorController] = None
        self.running = False
        self.update_interval_ms = 200  # ~5 Hz polling
        self.var_ignore_santec_lock = tk.BooleanVar(value=False)

        self.wavelengths: Dict[str, float] = load_last_wavelengths()
        self.wavelength_entries: Dict[str, tk.Entry] = {}
        saved_gains = load_last_gains()
        self.gain_vars: Dict[str, tk.StringVar] = {
            name: tk.StringVar(value=_gain_text(saved_gains.get(name))) for name in DETECTOR_NAMES
        }
        for name, var in self.gain_vars.items():
            var.trace_add("write", lambda *_a: self._on_gain_change())
        saved_lw = load_settings().get("linewidth_nm", {})
        self.linewidths: Dict[str, float] = {
            name: float(saved_lw.get(name, 0.0))
            if isinstance(saved_lw, dict) and name in LINEWIDTH_DETECTORS
            else 0.0
            for name in DETECTOR_NAMES
        }
        self.linewidth_entries: Dict[str, tk.Entry] = {}
        saved_superk = load_settings().get("superk", {})
        self.superk_connection = dict(SUPERK_DEFAULT_CONNECTION)
        if isinstance(saved_superk, dict):
            self.superk_connection.update(saved_superk)
        self.source_controls: Dict[str, "LaserSourceControls"] = {}
        self.detectors: Dict[str, DetectorCalibration] = {
            name: DetectorCalibration(name) for name in DETECTOR_NAMES
        }
        # Each detector has its own calibration file, loaded and saved independently.
        self.calibration_path: Dict[str, Optional[Path]] = {name: None for name in DETECTOR_NAMES}
        self.calibration_dirty: Dict[str, bool] = {name: False for name in DETECTOR_NAMES}  # unsaved points
        self.cal_status_labels: Dict[str, tk.Label] = {}
        self.calibration_window: Optional["CalibrationWindow"] = None
        self.last_voltages: Optional[Tuple[float, float]] = None

        path_config_error = None
        try:
            self.path_model = PathModel()
        except Exception as e:
            path_config_error = e
            self.path_model = PathModel(DEFAULT_PATH_CONFIG)
        self.path_model.set_installed(load_settings().get("path", {}))
        self.path_vars: Dict[str, tk.StringVar] = {}
        self._wire_detectors()

        self._build_gui()

        if path_config_error is not None:
            messagebox.showwarning(
                "Optics path",
                f"Could not read {PATH_CONFIG_PATH}:\n{path_config_error}\nUsing the built-in path.",
            )

        self._load_newest_calibration_for_installed_optics()
        self._refresh_conversion_display()

    def _build_gui(self) -> None:
        main_frame = tk.Frame(self.root)
        main_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # Configuration: DAQ, optics to objective, calibration
        cfg_frame = tk.LabelFrame(main_frame, text="Configuration")
        cfg_frame.pack(fill="x", pady=5)

        daq_row = tk.Frame(cfg_frame)
        daq_row.grid(row=0, column=0, sticky="w")
        tk.Label(daq_row, text="DAQ Device:").pack(side="left")
        self.ent_device = tk.Entry(daq_row, width=5)
        self.ent_device.pack(side="left", padx=(2, 10))
        self.ent_device.insert(0, "Dev1")

        channel_entries = {}
        for name, default_ch in zip(DETECTOR_NAMES, ("ai2", "ai0")):
            tk.Label(daq_row, text=f"{name} Ch:").pack(side="left")
            ent = tk.Entry(daq_row, width=4)
            ent.pack(side="left", padx=(2, 4))
            ent.insert(0, default_ch)
            channel_entries[name] = ent
            tk.Label(daq_row, text="Gain:").pack(side="left")
            self._gain_box(daq_row, name).pack(side="left", padx=(2, 10))
        self.ent_ch1 = channel_entries["PDA50B2"]
        self.ent_ch2 = channel_entries["PDA100A2"]

        self.btn_init = tk.Button(
            daq_row,
            text="Initialize DAQ",
            command=self.init_daq,
            bg="#dddddd",
        )
        self.btn_init.pack(side="left")

        self.lbl_status = tk.Label(daq_row, text="DAQ: Not initialized", fg="red")
        self.lbl_status.pack(side="left", padx=8)

        # Optics between the beam sampler and the objective, one dropdown per slot
        optics_row = tk.Frame(cfg_frame)
        optics_row.grid(row=1, column=0, sticky="w")
        for slot, spec in self.path_model.slots.items():
            tk.Label(optics_row, text=f"{slot}:").pack(side="left", padx=(0, 3))
            var = tk.StringVar(value=self.path_model.installed[slot])
            box = ttk.Combobox(optics_row, textvariable=var, values=spec["options"], state="readonly", width=12)
            box.pack(side="left", padx=(0, 12))
            box.bind("<<ComboboxSelected>>", lambda _e, s=slot: self.set_installed_optic(s))
            self.path_vars[slot] = var
        tk.Button(optics_row, text="Calibrate...", command=self.open_calibration_window).pack(side="left", padx=2)

        # One calibration file per detector: its own Load/Default buttons and status.
        # (Saving happens in the Calibrate window, the only place points are added.)
        cal_frame = tk.Frame(cfg_frame)
        cal_frame.grid(row=2, column=0, sticky="w")
        for r, name in enumerate(DETECTOR_NAMES):
            tk.Label(cal_frame, text=f"{name} cal:").grid(row=r, column=0, sticky="w")
            for c, (text, cmd) in enumerate((
                ("Load...", self.load_calibration_dialog),
                ("Default", self.clear_calibration),
            )):
                tk.Button(cal_frame, text=text, command=lambda f=cmd, n=name: f(n)).grid(
                    row=r, column=1 + c, padx=2, pady=1
                )
            lbl = tk.Label(cal_frame, text="", anchor="w", justify="left", wraplength=520, font=("Arial", 10))
            lbl.grid(row=r, column=3, sticky="w", padx=6)
            self.cal_status_labels[name] = lbl

        for child in cfg_frame.winfo_children():
            child.grid_configure(padx=3, pady=3)

        # Power display: one labeled subsection per detector
        self.reading_labels: Dict[str, tk.Label] = {}
        sat_labels: Dict[str, tk.Label] = {}
        saved_large = load_settings().get("large_readings", {})
        self.large_readings: Dict[str, bool] = {
            key: bool(saved_large.get(key, default)) for key, default in DEFAULT_LARGE_READINGS.items()
        }
        for name, source, title, color, prepare, read, settings in (
            ("PDA50B2", SANTEC_DETECTOR, "Santec", "#0044aa",
             self._prepare_santec_read, self._read_santec, None),
            ("PDA100A2", SUPERK_DETECTOR, "SuperK", "#006600",
             self._prepare_superk_read, self._read_superk, self.open_superk_settings),
        ):
            frame = tk.LabelFrame(main_frame, text=f"{name} ({title})", font=("Arial", 10, "bold"))
            frame.pack(fill="x", pady=5)

            tk.Label(frame, text="Excitation Power (mW):", font=("Arial", 11, "bold")).grid(
                row=0, column=0, sticky="e"
            )
            power = tk.Label(frame, text="--", fg=color)
            power.grid(row=0, column=1, sticky="w")
            tk.Label(frame, text="Voltage (V):").grid(row=1, column=0, sticky="e")
            voltage = tk.Label(frame, text="--")
            voltage.grid(row=1, column=1, sticky="w")
            sat = tk.Label(frame, text="", fg="#cc0000", font=("Arial", 10, "bold"))
            sat.grid(row=1, column=2, sticky="w")
            sat_labels[name] = sat

            self._build_wavelength_entry(frame, name, row=0)
            self.source_controls[source] = LaserSourceControls(
                self, frame, row=0, detector=source, title=title,
                prepare=prepare, read=read, open_settings=settings,
            )
            for child in frame.winfo_children():
                child.grid_configure(padx=5, pady=3)
            frame.grid_columnconfigure(1, weight=1)
            frame.grid_columnconfigure(5, minsize=SOURCE_COLUMN_WIDTH)

            for kind, lbl in (("power", power), ("voltage", voltage)):
                key = f"{name}_{kind}"
                self.reading_labels[key] = lbl
                self._apply_reading_size(key)
                lbl.bind("<Double-Button-1>", lambda _e, k=key: self.toggle_reading_size(k))
                _attach_tooltip(lbl, lambda n=name: self._conversion_text(n) + "\n\nDouble-click to resize.")

        self.lbl_pda50b2_power = self.reading_labels["PDA50B2_power"]
        self.lbl_pda50b2_voltage = self.reading_labels["PDA50B2_voltage"]
        self.lbl_pda100a2_power = self.reading_labels["PDA100A2_power"]
        self.lbl_pda100a2_voltage = self.reading_labels["PDA100A2_voltage"]
        self.lbl_pda50b2_sat = sat_labels["PDA50B2"]
        self.lbl_pda100a2_sat = sat_labels["PDA100A2"]

        # Controls
        ctrl_frame = tk.Frame(main_frame)
        ctrl_frame.pack(fill="x", pady=5)

        self.btn_start = tk.Button(
            ctrl_frame,
            text="Start",
            width=10,
            command=self.start_monitoring,
            bg="green",
            fg="white",
        )
        self.btn_start.pack(side="left", padx=5)

        self.btn_stop = tk.Button(
            ctrl_frame,
            text="Stop",
            width=10,
            command=self.stop_monitoring,
            state="disabled",
            bg="red",
            fg="white",
        )
        self.btn_stop.pack(side="left", padx=5)

        self.lbl_run_status = tk.Label(ctrl_frame, text="Monitor: Stopped")
        self.lbl_run_status.pack(side="left", padx=15)

        stale_lock_label = "Stale lock: allow DAQ reads anyway (unsafe if Santec is scanning)"
        self.chk_ignore_lock = tk.Checkbutton(
            ctrl_frame,
            text=stale_lock_label,
            variable=self.var_ignore_santec_lock,
        )
        self.chk_ignore_lock.pack(side="left", padx=10)
        _attach_tooltip(self.chk_ignore_lock, _STALE_LOCK_TOOLTIP)

    def init_daq(self) -> None:
        """Initialize the DAQ and test read once."""
        device = self.ent_device.get().strip()
        ch1 = self.ent_ch1.get().strip()
        ch2 = self.ent_ch2.get().strip()

        if not device or not ch1 or not ch2:
            messagebox.showerror("Error", "Please specify DAQ device and both channels.")
            return

        if santec_daq_busy() and not self.var_ignore_santec_lock.get():
            messagebox.showwarning(
                "Santec scanning",
                "qt3santec has the DAQ (scan in progress). Stop the scan or enable "
                "'Stale lock: allow DAQ reads anyway (unsafe if Santec is scanning)' "
                "only if you are sure the marker is stale—not during a real sweep.",
            )
            return

        try:
            # Test connection by reading once.
            test_ctrl = PhotodetectorController(device, ch1, ch2)
            v1, v2 = test_ctrl.read_both_detectors()

            # If we get here, DAQ is working; keep a controller instance.
            self.detector_ctrl = test_ctrl
            self.lbl_status.config(
                text="DAQ: Initialized",
                fg="green",
            )
            self._show_readings(v1, v2)

            self.btn_start.config(state="normal")
            self.btn_stop.config(state="disabled")
            self.lbl_run_status.config(text="Monitor: Ready")
        except Exception as e:
            self.detector_ctrl = None
            self.lbl_status.config(text="DAQ: Error", fg="red")
            self.btn_start.config(state="normal")
            self.btn_stop.config(state="disabled")
            messagebox.showerror("DAQ Error", str(e))

    def saturated_detectors(self) -> List[str]:
        """Detectors whose last burst came within SATURATION_FRACTION of their output or DAQ limit."""
        if self.detector_ctrl is None:
            return []
        ctrl = self.detector_ctrl
        out = []
        for name, peak in zip(DETECTOR_NAMES, ctrl.last_peaks):
            limit = min(DETECTOR_MAX_OUTPUT_V[name], ctrl.max_voltage)
            if peak >= SATURATION_FRACTION * limit:
                out.append(name)
        return out

    def _show_readings(self, v1: float, v2: float) -> None:
        saturated = self.saturated_detectors()
        self.lbl_pda50b2_sat.config(text="SATURATED" if "PDA50B2" in saturated else "")
        self.lbl_pda100a2_sat.config(text="SATURATED" if "PDA100A2" in saturated else "")
        self.last_voltages = (v1, v2)
        self.lbl_pda50b2_voltage.config(text=f"{v1:.4f}")
        self.lbl_pda100a2_voltage.config(text=f"{v2:.4f}")
        self.lbl_pda50b2_power.config(text=f"{self._voltage_to_mw('PDA50B2', v1):.4f}")
        self.lbl_pda100a2_power.config(text=f"{self._voltage_to_mw('PDA100A2', v2):.4f}")

    def _voltage_to_mw(self, detector: str, voltage: float) -> float:
        """Convert voltage (V) to power at the objective (mW) at the current wavelength and optics."""
        wl = self.wavelengths[detector]
        lw = self.linewidths[detector]
        t_path = self.path_model.transmission(detector, wl, linewidth_nm=lw)
        return self.detectors[detector].voltage_to_mw(voltage, wl, t_path, lw)

    def _wire_detectors(self) -> None:
        """Let each detector's calibration look up the path transmission of its recorded points."""
        for name, det in self.detectors.items():
            # Points without a recorded path predate path support: treat as no optics.
            det.point_transmission = lambda p, n=name: (
                self.path_model.transmission(n, p.wavelength_nm, p.path, p.linewidth_nm) if p.path else 1.0
            )

    def set_installed_optic(self, slot: str) -> None:
        self.path_model.installed[slot] = self.path_vars[slot].get()
        try:
            update_settings({"path": self.path_model.installed})
        except OSError:
            pass  # remembering the optics is a convenience; don't block on it
        self._load_newest_calibration_for_installed_optics()
        self._refresh_conversion_display()
        if self.calibration_window is not None:
            self.calibration_window.refresh()

    # ---- Reading size (double-click toggles; large is for reading across the room while aligning) ----

    def _apply_reading_size(self, key: str) -> None:
        kind = key.rsplit("_", 1)[1]
        font = LARGE_READING_FONT if self.large_readings[key] else REGULAR_READING_FONTS[kind]
        self.reading_labels[key].config(font=font)

    def toggle_reading_size(self, key: str) -> None:
        self.large_readings[key] = not self.large_readings[key]
        self._apply_reading_size(key)
        update_settings({"large_readings": self.large_readings})

    # ---- Detector gain (recorded with calibration points) ----

    def _gain_box(self, parent: tk.Widget, name: str) -> ttk.Combobox:
        box = ttk.Combobox(
            parent, textvariable=self.gain_vars[name], state="readonly", width=6,
            values=[_gain_text(g) for g in GAIN_OPTIONS_DB[name]],
        )
        _attach_tooltip(box, f"Position of the {name} gain switch. Saved with calibration points.")
        return box

    def gain_db(self, name: str) -> Optional[int]:
        text = self.gain_vars[name].get().replace("dB", "").strip()
        return int(text) if text else None

    def _on_gain_change(self) -> None:
        try:
            update_settings({"gain_db": {name: self.gain_db(name) for name in DETECTOR_NAMES}})
        except OSError:
            pass
        if not getattr(self, "cal_status_labels", None):
            return  # still building the GUI
        # Like the dichroic: load the newest calibration matching the new gain, if any.
        self._load_newest_calibration_for_installed_optics()
        self._refresh_conversion_display()
        if self.calibration_window is not None:
            self.calibration_window.refresh()

    # ---- Wavelength / calibration ----

    def _build_wavelength_entry(self, parent: tk.Widget, name: str, row: int) -> None:
        tk.Label(parent, text="Wavelength (nm):").grid(row=row, column=3, sticky="e", padx=5)
        ent = tk.Entry(parent, width=8)
        ent.grid(row=row, column=4, sticky="w", padx=5)
        ent.insert(0, f"{self.wavelengths[name]:g}")
        ent.bind("<Return>", lambda _e: self.set_wavelength(name))
        ent.bind("<FocusOut>", lambda _e: self.set_wavelength(name))
        self.wavelength_entries[name] = ent

        if name not in LINEWIDTH_DETECTORS:
            return
        tk.Label(parent, text="Linewidth (nm):").grid(row=row + 1, column=3, sticky="e", padx=5)
        lw = tk.Entry(parent, width=8)
        lw.grid(row=row + 1, column=4, sticky="w", padx=5)
        lw.insert(0, f"{self.linewidths[name]:g}")
        lw.bind("<Return>", lambda _e: self.set_linewidth(name))
        lw.bind("<FocusOut>", lambda _e: self.set_linewidth(name))
        self.linewidth_entries[name] = lw
        _attach_tooltip(lw, "Source spectral width (flat top). 0 for a narrow line.")

    # ---- Laser sources (read-only) ----
    # prepare() runs on the main thread and returns the argument for read(), which
    # runs in a background thread (no Tk calls) and returns a SourceReading.

    @staticmethod
    def _read_superk(conn: dict) -> "SourceReading":
        r = read_superk_settings(conn)
        rep = f"{r.rep_rate_mhz:.3g} MHz" if r.rep_rate_mhz else "rep rate n/a"
        emission = {True: "on", False: "off", None: "?"}[r.emission_on]
        return SourceReading(
            wavelength_nm=r.center_nm,
            linewidth_nm=r.bandwidth_nm,
            status=f"{rep}, emission {emission}",
            detail=f"SuperK (last read): {r.center_nm:g} nm, {r.bandwidth_nm:g} nm wide, rep {rep}",
        )

    def _prepare_superk_read(self) -> dict:
        cw = self.calibration_window
        if cw is not None and cw.superk is not None:
            raise SourceBusy("The Calibrate window holds the SuperK link (sweep). Disconnect it there first.")
        return dict(self.superk_connection)

    def _prepare_santec_read(self) -> list:
        if santec_daq_busy() and not self.var_ignore_santec_lock.get():
            raise SourceBusy("qt3santec is sweeping; the wavelength is changing. Try again after the sweep.")
        return santec_laser_config()

    @staticmethod
    def _read_santec(configs: list) -> "SourceReading":
        r = read_santec_wavelength(configs)
        sweeping = ", SWEEPING" if r.sweeping else ""
        return SourceReading(
            wavelength_nm=r.wavelength_nm,
            linewidth_nm=None,  # tunable CW laser: narrow line, no linewidth box
            status=f"{r.ip}{sweeping}",
            detail=f"Santec (last read): {r.wavelength_nm:g} nm from {r.ip}{sweeping}",
        )

    def apply_source_reading(self, name: str, reading: "SourceReading") -> None:
        for entry, value, setter in (
            (self.wavelength_entries[name], reading.wavelength_nm, self.set_wavelength),
            (self.linewidth_entries.get(name), reading.linewidth_nm, self.set_linewidth),
        ):
            if value is None or entry is None:
                continue
            entry.delete(0, tk.END)
            entry.insert(0, f"{value:g}")
            setter(name)
        if self.calibration_window is not None:
            self.calibration_window.refresh()

    def open_superk_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("SuperK connection")
        entries = {}
        fields = (
            ("host_ip", "This PC's IP"),
            ("host_port", "Host port"),
            ("laser_ip", "Laser IP"),
            ("laser_port", "Laser port"),
            ("timeout_ms", "Timeout (ms)"),
        )
        for i, (key, label) in enumerate(fields):
            tk.Label(win, text=f"{label}:").grid(row=i, column=0, sticky="e", padx=5, pady=2)
            ent = tk.Entry(win, width=16)
            ent.grid(row=i, column=1, sticky="w", padx=5, pady=2)
            ent.insert(0, str(self.superk_connection[key]))
            entries[key] = ent
        tk.Label(
            win,
            text="The main window only reads the laser. The Calibrate window's sweep sets\n"
            "only the filter wavelength, bandwidth and power (never emission).\n"
            "Close NKT CONTROL's Ethernet connection first. Laser IP SIM = simulator.",
            fg="#555555",
            justify="left",
        ).grid(row=len(fields), column=0, columnspan=2, sticky="w", padx=5, pady=4)

        def save() -> None:
            try:
                new = {
                    "host_ip": entries["host_ip"].get().strip(),
                    "host_port": int(entries["host_port"].get()),
                    "laser_ip": entries["laser_ip"].get().strip(),
                    "laser_port": int(entries["laser_port"].get()),
                    "timeout_ms": int(entries["timeout_ms"].get()),
                }
            except ValueError:
                messagebox.showerror("SuperK connection", "Ports and timeout must be integers.", parent=win)
                return
            self.superk_connection = new
            try:
                update_settings({"superk": new})
            except OSError:
                pass
            win.destroy()

        tk.Button(win, text="Save", command=save).grid(row=len(fields) + 1, column=1, sticky="e", padx=5, pady=5)

    def set_linewidth(self, name: str) -> None:
        ent = self.linewidth_entries[name]
        text = ent.get().strip()
        try:
            lw = float(text)
            if lw < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Linewidth", f"Invalid {name} linewidth: {text!r}")
            ent.delete(0, tk.END)
            ent.insert(0, f"{self.linewidths[name]:g}")
            return
        if lw == self.linewidths[name]:
            return
        self.linewidths[name] = lw
        try:
            update_settings({"linewidth_nm": self.linewidths})
        except OSError:
            pass  # remembering the linewidth is a convenience; don't block on it
        self._refresh_conversion_display()

    def set_wavelength(self, name: str) -> None:
        ent = self.wavelength_entries[name]
        text = ent.get().strip()
        try:
            wl = float(text)
            if wl <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Wavelength", f"Invalid {name} wavelength: {text!r}")
            ent.delete(0, tk.END)
            ent.insert(0, f"{self.wavelengths[name]:g}")
            return
        if wl == self.wavelengths[name]:
            return
        self.wavelengths[name] = wl
        try:
            save_last_wavelengths(self.wavelengths)
        except OSError:
            pass  # remembering the wavelength is a convenience; don't block on it
        self._refresh_conversion_display()

    def _conversion_text(self, name: str) -> str:
        """Tooltip text describing how this detector's voltage becomes power."""
        det = self.detectors[name]
        wl = self.wavelengths[name]
        lw = self.linewidths[name]
        k, offset = det.factor_and_offset(wl)
        k *= det.band_factor(wl, lw)
        t_path = self.path_model.transmission(name, wl, linewidth_nm=lw)
        band = f" (linewidth {lw:g} nm)" if lw > 0 else ""
        lines = [f"{name} at {wl:g} nm{band}, power at objective"]
        if t_path > 0:
            lines.append(f"Overall: {k / t_path:.4g} V/mW")
        lines.append(f"Detector: {k:.4g} V/mW")
        if offset:
            lines.append(f"Offset: {offset * 1000:+.2f} mV")
        lines.append(f"Optics to objective: {t_path * 100:.1f}%")
        lines.extend("  " + line for line in self.path_model.describe(name, wl, linewidth_nm=lw))
        if t_path < 0.05:
            lines.append("Note: almost no light reaches the objective on this path at this wavelength")
        if det.is_calibrated:
            lo, hi = det.calibrated_range()
            lines.append(f"Source: calibration, {len(det.points)} pts, {lo:g}-{hi:g} nm")
            cal_paths = {self.path_model.label(p.path) for p in det.points if p.path}
            if cal_paths and cal_paths != {self.path_model.label()}:
                lines.append(f"Calibrated with {'; '.join(sorted(cal_paths))}, rescaled to current optics")
            if not lo <= wl <= hi:
                lines.append("Note: outside calibrated range, extrapolated with Thorlabs curve shape")
        elif det.curve is not None:
            lines.append(f"Source: Thorlabs {name} curve, R = {det.responsivity(wl):.3f} A/W")
            lines.append(f"({det.ref_factor_v_per_mw:g} V/mW at {det.ref_wavelength_nm:g} nm, scaled by responsivity)")
            if not det.in_curve_range(wl):
                lo, hi = det.curve[0][0], det.curve[-1][0]
                lines.append(f"Note: outside curve range {lo:g}-{hi:g} nm, using the end value")
        else:
            lines.append("Source: fixed factor, no responsivity curve")
        if self.calibration_path[name] is not None:
            lines.append(f"File: {self.calibration_path[name]}")
        source = self.source_controls.get(name)
        if source is not None and source.last is not None:
            lines.append(source.last.detail)
        if self.detector_ctrl is not None:
            ctrl = self.detector_ctrl
            peak = ctrl.last_peaks[DETECTOR_NAMES.index(name)]
            lines.append(
                f"Averaging: {ctrl.burst_samples} samples at {ctrl.burst_rate_hz:g} Hz, peak |V| {peak:.3f} V"
            )
            if name in self.saturated_detectors():
                limit = min(DETECTOR_MAX_OUTPUT_V[name], ctrl.max_voltage)
                lines.append(
                    f"SATURATED: peak is within {(1 - SATURATION_FRACTION) * 100:.0f}% of {limit:g} V. "
                    "Lower the detector gain or the power."
                )
        return "\n".join(lines)

    def _refresh_conversion_display(self) -> None:
        library = self._calibration_library()
        for name in DETECTOR_NAMES:
            status, text = calibration_status(
                self.detectors[name],
                self.calibration_path[name],
                self.calibration_dirty[name],
                self.path_model.installed,
                self.gain_db(name),
                library,
            )
            self.cal_status_labels[name].config(text=text, fg=STATUS_COLORS[status])
        if self.last_voltages is not None:
            self._show_readings(*self.last_voltages)

    def _apply_loaded_calibration(self, name: str, det: DetectorCalibration, path: Optional[Path]) -> None:
        self.detectors[name] = det
        self.calibration_path[name] = path
        self.calibration_dirty[name] = False
        self._wire_detectors()

    def _confirm_discard_unsaved(self, name: str, action: str) -> bool:
        if not self.calibration_dirty[name]:
            return True
        return messagebox.askyesno(
            "Unsaved calibration",
            f"You have unsaved {name} calibration points. {action} anyway and discard them?",
        )

    def _calibration_library(self):
        """Saved calibration files the status compares against, newest first."""
        folders = [CALIBRATIONS_DIR, DEFAULT_CALIBRATION_PATH.parent]
        folders += [p.parent for p in self.calibration_path.values() if p is not None]
        return scan_calibration_files(folders)

    def _load_newest_calibration_for_installed_optics(self) -> None:
        """For each detector, load the newest saved calibration measured with the installed optics.

        Runs at startup and when the optics change. A detector with unsaved points, or with no
        file for these optics, keeps its current calibration (rescaled to the new optics).
        """
        library = self._calibration_library()
        for name in DETECTOR_NAMES:
            if self.calibration_dirty[name]:
                continue
            info = newest_calibration_file(library, name, self.path_model.installed, self.gain_db(name))
            if info is None:
                continue
            try:
                self._apply_loaded_calibration(name, load_calibration(info.path, name), info.path)
            except Exception as e:
                messagebox.showwarning(
                    "Calibration",
                    f"Could not load {info.path}:\n{e}\nUsing the default {name} curve.",
                )

    def load_calibration_dialog(self, name: str) -> None:
        if not self._confirm_discard_unsaved(name, "Load a calibration"):
            return
        path = filedialog.askopenfilename(
            title=f"Load {name} calibration",
            initialdir=str(CALIBRATIONS_DIR if CALIBRATIONS_DIR.is_dir() else DEFAULT_CALIBRATION_PATH.parent),
            filetypes=[(f"{name} calibration", f"*{name}*.json"), ("JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            det = load_calibration(path, name)
        except Exception as e:
            messagebox.showerror("Calibration", f"Could not load {path}:\n{e}")
            return
        self._apply_loaded_calibration(name, det, Path(path))
        self._refresh_conversion_display()
        if self.calibration_window is not None:
            self.calibration_window.refresh()

    def save_calibration_dialog(self, name: str) -> bool:
        """Save one detector's calibration to its own file. Returns True if saved."""
        if not self.detectors[name].points:
            messagebox.showinfo("Save calibration", f"{name} has no calibration points to save.")
            return False
        CALIBRATIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            title=f"Save {name} calibration",
            initialdir=str(CALIBRATIONS_DIR),
            initialfile=default_calibration_filename(
                name, self.path_model.installed, (calibration_gains(self.detectors[name]) or [None])[0]
            ),
            defaultextension=".json",
            filetypes=[("JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return False
        try:
            save_calibration(path, self.detectors[name])
        except Exception as e:
            messagebox.showerror("Calibration", f"Could not save {path}:\n{e}")
            return False
        self.calibration_path[name] = Path(path)
        self.calibration_dirty[name] = False
        self._refresh_conversion_display()
        if Path(path).expanduser().resolve().parent not in (
            CALIBRATIONS_DIR.resolve(),
            DEFAULT_CALIBRATION_PATH.parent.resolve(),
        ):
            messagebox.showinfo(
                "Calibration saved",
                f"Saved to {path}.\nOnly files in {CALIBRATIONS_DIR} are picked up automatically "
                "at startup and compared when checking for the newest calibration.",
            )
        return True

    def clear_calibration(self, name: str) -> None:
        if self.detectors[name].is_calibrated:
            if not messagebox.askyesno(
                "Use default curve",
                f"Discard the {name} calibration in memory and use the default responsivity curve?\n"
                "(Saved files are not deleted.)",
            ):
                return
        self._apply_loaded_calibration(name, DetectorCalibration(name), None)
        self._refresh_conversion_display()
        if self.calibration_window is not None:
            self.calibration_window.refresh()

    def open_calibration_window(self) -> None:
        if self.calibration_window is not None:
            self.calibration_window.win.lift()
            return
        self.calibration_window = CalibrationWindow(self)

    def read_average_voltages(self, n_samples: int) -> Tuple[float, float]:
        """Average n_samples burst reads of both detectors. Raises RuntimeError if the DAQ is unavailable.

        Afterwards, detector_ctrl.last_peaks holds the largest |V| over all bursts.
        """
        if self.detector_ctrl is None:
            raise RuntimeError("Initialize DAQ first.")
        if santec_daq_busy() and not self.var_ignore_santec_lock.get():
            raise RuntimeError("qt3santec has the DAQ (scan in progress).")
        v1s, v2s = [], []
        peak1 = peak2 = 0.0
        for _ in range(max(1, n_samples)):
            v1, v2 = self.detector_ctrl.read_both_detectors()
            v1s.append(v1)
            v2s.append(v2)
            peak1 = max(peak1, self.detector_ctrl.last_peaks[0])
            peak2 = max(peak2, self.detector_ctrl.last_peaks[1])
        self.detector_ctrl.last_peaks = (peak1, peak2)
        return sum(v1s) / len(v1s), sum(v2s) / len(v2s)

    def _set_power_widgets_paused(self, paused: bool) -> None:
        if paused:
            self.lbl_pda50b2_power.config(fg="#888888")
            self.lbl_pda100a2_power.config(fg="#888888")
            self.lbl_pda50b2_voltage.config(fg="#888888")
            self.lbl_pda100a2_voltage.config(fg="#888888")
        else:
            self.lbl_pda50b2_power.config(fg="#0044aa")
            self.lbl_pda100a2_power.config(fg="#006600")
            self.lbl_pda50b2_voltage.config(fg="black")
            self.lbl_pda100a2_voltage.config(fg="black")

    def start_monitoring(self) -> None:
        if self.running:
            return
        if self.detector_ctrl is None:
            # Start initializes the DAQ itself; init_daq shows any error (or the Santec-busy warning).
            self.init_daq()
            if self.detector_ctrl is None:
                return

        self.running = True
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.lbl_run_status.config(text="Monitor: Running")
        self._schedule_next_update()

    def stop_monitoring(self) -> None:
        self.running = False
        self._set_power_widgets_paused(False)
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.lbl_run_status.config(text="Monitor: Stopped")

    def _schedule_next_update(self) -> None:
        if self.running:
            self.root.after(self.update_interval_ms, self._update_readings)

    def _update_readings(self) -> None:
        if not self.running or self.detector_ctrl is None:
            return

        try:
            if santec_daq_busy() and not self.var_ignore_santec_lock.get():
                self.lbl_run_status.config(
                    text="Monitor: Running — paused (Santec scan, DAQ shared)",
                )
                self._set_power_widgets_paused(True)
            else:
                self.lbl_run_status.config(text="Monitor: Running")
                self._set_power_widgets_paused(False)
                v1, v2 = self.detector_ctrl.read_both_detectors()
                self._show_readings(v1, v2)

            self.lbl_status.config(fg="green")
        except Exception as e:
            # Stop monitoring on error to avoid spamming the DAQ.
            self.running = False
            self.detector_ctrl = None  # next Start re-initializes the DAQ
            self.btn_start.config(state="normal")
            self.btn_stop.config(state="disabled")
            self.lbl_run_status.config(text="Monitor: Error")
            self.lbl_status.config(text=f"DAQ: Error ({e})", fg="red")
        finally:
            self._schedule_next_update()

    def on_closing(self) -> None:
        """Cleanly stop monitoring and close the window."""
        for name in DETECTOR_NAMES:
            if not self.calibration_dirty[name]:
                continue
            answer = messagebox.askyesnocancel(
                "Unsaved calibration",
                f"You have unsaved {name} calibration points. Save them before closing?",
            )
            if answer is None:
                return
            if answer and not self.save_calibration_dialog(name):
                return
        self.running = False
        for source in self.source_controls.values():
            source.var_auto.set(False)
        # No persistent DAQ task is kept open in this minimal app, so nothing to close.
        self.root.destroy()


class SourceBusy(RuntimeError):
    """The source can't be read right now but will be later (e.g. during a sweep)."""


@dataclass
class SourceReading:
    wavelength_nm: float
    linewidth_nm: Optional[float]  # None leaves the linewidth box alone
    status: str  # short text under the button
    detail: str  # line for the power tooltip


class LaserSourceControls:
    """'Read <laser>' button, '...' settings, Auto checkbox and status line for one detector."""

    def __init__(
        self,
        app: "PowerMonitorApp",
        parent: tk.Widget,
        row: int,
        detector: str,
        title: str,
        prepare: Callable[[], object],
        read: Callable[[object], SourceReading],
        open_settings: Optional[Callable[[], None]] = None,
    ) -> None:
        self.app = app
        self.detector = detector
        self.title = title
        self.prepare = prepare
        self.read_fn = read
        self.busy = False
        self.last: Optional[SourceReading] = None
        self.var_auto = tk.BooleanVar(value=False)

        frm = tk.Frame(parent)
        frm.grid(row=row, column=5, rowspan=2, sticky="nw", padx=5)
        tk.Button(frm, text=f"Read {title}", command=lambda: self.read(manual=True)).pack(anchor="w")
        row2 = tk.Frame(frm)
        row2.pack(anchor="w")
        tk.Checkbutton(row2, text="Auto", variable=self.var_auto, command=self._on_auto_toggle).pack(side="left")
        if open_settings is not None:
            tk.Button(row2, text="...", width=2, command=open_settings).pack(side="left", padx=2)
        self.lbl = tk.Label(frm, text="", fg="#555555", font=("Arial", 8), justify="left")
        self.lbl.pack(anchor="w")

    def read(self, manual: bool = False) -> None:
        if self.busy:
            return
        try:
            arg = self.prepare()
        except SourceBusy as e:
            # Temporary (e.g. a sweep): Auto just waits for the next tick.
            self.lbl.config(text=f"Waiting: sweep running\n{time.strftime('%H:%M:%S')}")
            if manual:
                messagebox.showinfo(f"Read {self.title}", str(e))
            return
        except Exception as e:
            self._failed(e, manual)
            return
        self.busy = True
        self.lbl.config(text="Reading...")
        outcome: Dict[str, object] = {}

        def worker() -> None:
            # No Tk calls here: Tk is not thread safe. The main thread polls outcome.
            try:
                outcome["result"] = self.read_fn(arg)
            except Exception as e:
                outcome["error"] = e

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        def poll() -> None:
            if thread.is_alive():
                self.app.root.after(50, poll)
                return
            self.busy = False
            if "result" in outcome:
                self.last = outcome["result"]
                self.app.apply_source_reading(self.detector, self.last)
                self.lbl.config(text=f"{self.last.status}\nread {time.strftime('%H:%M:%S')}")
            else:
                self._failed(outcome.get("error", RuntimeError("unknown error")), manual)

        self.app.root.after(50, poll)

    def _failed(self, error: Exception, manual: bool) -> None:
        self.lbl.config(text=f"Read failed {time.strftime('%H:%M:%S')}")
        if manual:
            messagebox.showerror(f"Read {self.title}", str(error))
        elif self.var_auto.get():
            # Don't keep hammering a busy or unreachable link with popups; stop auto.
            self.var_auto.set(False)
            messagebox.showwarning(f"Read {self.title}", f"{error}\n\nAuto read turned off.")

    def _on_auto_toggle(self) -> None:
        if self.var_auto.get():
            self._auto_tick()

    def _auto_tick(self) -> None:
        if not self.var_auto.get():
            return
        self.read(manual=False)
        self.app.root.after(SOURCE_AUTO_INTERVAL_MS, self._auto_tick)


class CalibrationWindow:
    """
    Calibrate one detector against a reference power meter at the objective.

    1. Setup, once per series: pick the detector; turn the other laser off (the meter
       sees both beams); confirm the dichroic (from the main window) and gain; block
       the beam and measure the dark offset.
    2. Points: set the wavelength and the meter to it; change only the laser power
       (3-5 levels), typing the meter reading and pressing "Read DAQ + Add". Then
       change the wavelength and repeat.

    Each point records the dichroic and gain; the dark reading is stored as a 0 mW
    point at each wavelength so every fit has an offset. Points take effect in the
    main window immediately; Save keeps them in this detector's own file.
    """

    OTHER_LASER = {SANTEC_DETECTOR: "SuperK", SUPERK_DETECTOR: "Santec"}
    OWN_LASER = {SANTEC_DETECTOR: "Santec", SUPERK_DETECTOR: "SuperK"}

    def __init__(self, app: PowerMonitorApp) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("qt3power Calibration")
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.dark_v: Dict[str, Optional[float]] = {name: None for name in DETECTOR_NAMES}

        # ---- 1. Setup ----
        setup = tk.LabelFrame(self.win, text="1. Setup (once per series)", font=("Arial", 10, "bold"))
        setup.pack(fill="x", padx=10, pady=(8, 4))

        top = tk.Frame(setup)
        top.grid(row=0, column=0, columnspan=3, sticky="w", pady=(2, 4))
        tk.Label(top, text="Detector:").pack(side="left")
        self.var_detector = tk.StringVar(value=DETECTOR_NAMES[0])
        for name in DETECTOR_NAMES:
            tk.Radiobutton(
                top, text=f"{name} ({self.OWN_LASER[name]})", variable=self.var_detector, value=name,
                command=self._on_detector_change,
            ).pack(side="left", padx=4)

        self.checks: Dict[str, tk.BooleanVar] = {}

        def check_row(row: int, key: str) -> tk.Frame:
            var = tk.BooleanVar(value=False)
            var.trace_add("write", lambda *_a: self._update_points_state())
            self.checks[key] = var
            tk.Checkbutton(setup, variable=var).grid(row=row, column=0, sticky="nw")
            frm = tk.Frame(setup)
            frm.grid(row=row, column=1, sticky="w", pady=1)
            return frm

        frm = check_row(1, "other")
        self.lbl_other = tk.Label(frm, text="")
        self.lbl_other.pack(side="left")

        frm = check_row(2, "dichroic")
        self.lbl_dichroic = tk.Label(frm, text="")
        self.lbl_dichroic.pack(side="left")

        frm = check_row(3, "gain")
        tk.Label(frm, text="Gain switch on the detector is at").pack(side="left")
        self.gain_frame = tk.Frame(frm)
        self.gain_frame.pack(side="left", padx=4)
        self.gain_box: Optional[ttk.Combobox] = None

        frm = check_row(4, "dark")
        tk.Label(frm, text="Laser off, room lights as during use (not the sensor covered):").pack(side="left")
        self.btn_dark = tk.Button(frm, text="Measure Dark", command=self.measure_dark)
        self.btn_dark.pack(side="left", padx=4)
        self._dark_wait: Optional[float] = None
        self.lbl_dark = tk.Label(frm, text="not measured")
        self.lbl_dark.pack(side="left", padx=4)

        # ---- 2. Points ----
        self.points_frame = tk.LabelFrame(self.win, text="2. Points", font=("Arial", 10, "bold"))
        self.points_frame.pack(fill="both", expand=True, padx=10, pady=4)
        self.lbl_points_hint = tk.Label(self.points_frame, text="", fg="#555555", justify="left", anchor="w")
        self.lbl_points_hint.pack(fill="x", padx=4)

        # Wavelength: set for each group of points, so it lives here rather than in Setup.
        wl_row = tk.Frame(self.points_frame)
        wl_row.pack(fill="x", padx=4, pady=(4, 0))
        tk.Label(wl_row, text="Wavelength (nm):").pack(side="left")
        self.ent_wl = tk.Entry(wl_row, width=8)
        self.ent_wl.pack(side="left", padx=(2, 8))
        self.ent_wl.bind("<Return>", lambda _e: self._set_wavelength())
        self.ent_wl.bind("<FocusOut>", lambda _e: self._set_wavelength())
        self.lw_frame = tk.Frame(wl_row)  # shown only for detectors with a linewidth
        tk.Label(self.lw_frame, text="Linewidth (nm):").pack(side="left")
        self.ent_lw = tk.Entry(self.lw_frame, width=6)
        self.ent_lw.pack(side="left", padx=(2, 8))
        self.ent_lw.bind("<Return>", lambda _e: self._set_linewidth())
        self.ent_lw.bind("<FocusOut>", lambda _e: self._set_linewidth())
        self.btn_read_laser = tk.Button(wl_row, text="Read", command=self._read_laser)
        self.btn_read_laser.pack(side="left")
        # Cleared whenever the wavelength changes, so the meter is re-set for every wavelength.
        self.var_meter_wl = tk.BooleanVar(value=False)
        self.var_meter_wl.trace_add("write", lambda *_a: self._update_points_state())
        self._meter_wl: Optional[float] = None
        self.chk_meter_wl = tk.Checkbutton(
            wl_row, text="Power meter is set to this wavelength", variable=self.var_meter_wl
        )
        self.chk_meter_wl.pack(side="left", padx=10)

        # Reference power meter over USB (optional). When connected it follows the wavelength,
        # fills the power in Read DAQ + Add, and keeps a peak for hand-held readings.
        self.meter: Optional[MeterWorker] = None
        meter_row = tk.Frame(self.points_frame)
        meter_row.pack(fill="x", padx=4, pady=(4, 0))
        tk.Label(meter_row, text="Power meter (PM100D, USB):").pack(side="left")
        self.btn_meter = tk.Button(meter_row, text="Connect", command=self.toggle_meter)
        self.btn_meter.pack(side="left", padx=4)
        self.lbl_meter_status = tk.Label(meter_row, text="not connected", fg="#555555")
        self.lbl_meter_status.pack(side="left", padx=4)

        live_row = tk.Frame(self.points_frame)
        live_row.pack(fill="x", padx=4, pady=(2, 0))
        tk.Label(live_row, text="Meter:").pack(side="left")
        self.lbl_meter_live = tk.Label(live_row, text="--", font=("Arial", 14, "bold"), width=12, anchor="w")
        self.lbl_meter_live.pack(side="left")
        tk.Label(live_row, text="Peak:").pack(side="left", padx=(8, 0))
        self.lbl_meter_peak = tk.Label(live_row, text="--", font=("Arial", 14, "bold"), fg="#aa4400",
                                       width=12, anchor="w")
        self.lbl_meter_peak.pack(side="left")
        tk.Button(live_row, text="Reset Peak", command=self.reset_meter_peak).pack(side="left", padx=4)
        tk.Label(live_row, text="Note:").pack(side="left", padx=(12, 0))
        self.ent_meter_note = tk.Entry(live_row, width=22)
        self.ent_meter_note.pack(side="left", padx=2)
        tk.Button(live_row, text="Log Peak", command=self.log_meter_peak).pack(side="left", padx=4)
        _attach_tooltip(
            live_row,
            "Peak keeps the highest reading since Reset Peak: reset, sweep the hand-held sensor through "
            f"the beam, then Log Peak. Log Peak appends the time, wavelength, live and peak readings and "
            f"the note to {METER_LOG_PATH}.",
        )
        self.var_meter_fill = tk.BooleanVar(value=True)

        xy_row = tk.Frame(self.points_frame)
        xy_row.pack(fill="x", padx=4, pady=(2, 0))
        tk.Label(xy_row, text="XY micrometers:").pack(side="left")
        self.btn_xy = tk.Button(xy_row, text="Optimize XY", command=self.start_xy_optimize)
        self.btn_xy.pack(side="left", padx=4)
        tk.Label(xy_row, text="within \u00b1").pack(side="left")
        self.ent_xy_range = tk.Entry(xy_row, width=6)
        self.ent_xy_range.insert(0, f"{load_settings().get('xy_range_um', XY_DEFAULT_RANGE_UM):g}")
        self.ent_xy_range.pack(side="left")
        tk.Label(xy_row, text="\u00b5m").pack(side="left", padx=(2, 6))
        self.btn_xy_stop = tk.Button(xy_row, text="Stop", state="disabled",
                                     command=lambda: self._xy_finish("stopped", go_best=True))
        self.btn_xy_stop.pack(side="left")
        self.lbl_xy = tk.Label(xy_row, text="", fg="#555555")
        self.lbl_xy.pack(side="left", padx=6)
        _attach_tooltip(
            xy_row,
            "Moves the XY micrometers to maximize the power meter reading (beam centered on the sensor): "
            "a hill climb in X and Y with shrinking steps, never further than the range from where it starts, "
            "ending at the best position. Close QT3 Microscope first (only one program can hold the stage); "
            "the position is written back to QT3 Microscope's saved position. No cryostat limits: use only "
            "with the meter above the cryostat.",
        )
        self.xy: Optional[MicrometerXY] = None
        self._xy_run: Optional[dict] = None
        self.meter_dark_mw: Dict[str, Optional[float]] = {name: None for name in DETECTOR_NAMES}

        add = tk.Frame(self.points_frame)
        add.pack(fill="x", padx=4, pady=4)
        tk.Label(add, text="Power at objective (mW):").pack(side="left")
        self.ent_power = tk.Entry(add, width=10)
        self.ent_power.pack(side="left", padx=4)
        self.ent_power.bind("<Return>", lambda _e: self.add_point())
        self.btn_add = tk.Button(add, text="Read DAQ + Add", command=self.add_point, bg="#ccffcc")
        self.btn_add.pack(side="left", padx=4)
        self.chk_meter_fill = tk.Checkbutton(
            add, text="Power from meter (when the box is empty)", variable=self.var_meter_fill
        )
        self.chk_meter_fill.pack(side="left", padx=4)
        self.btn_delete = tk.Button(add, text="Delete Selected", command=self.delete_selected)
        self.btn_delete.pack(side="left", padx=4)
        self.lbl_last = tk.Label(add, text="", fg="#555555")
        self.lbl_last.pack(side="left", padx=8)

        cols = ("power", "voltage", "k", "gain", "optics")
        self.tree = ttk.Treeview(self.points_frame, columns=cols, show="tree headings", height=9)
        self.tree.heading("#0", text="Wavelength / fit")
        self.tree.column("#0", width=330, anchor="w")
        for c, title, w in zip(
            cols, ("Power (mW)", "Voltage (V)", "Slope (V/mW)", "Gain", "Dichroic"), (85, 85, 110, 55, 85)
        ):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=w, anchor="center")
        self.tree.pack(fill="both", expand=True, padx=4, pady=4)

        self._build_sweep_frame()

        bottom = tk.Frame(self.win)
        bottom.pack(fill="x", padx=10, pady=(0, 8))
        self.btn_save = tk.Button(bottom, text="Save", command=self._save)
        self.btn_save.pack(side="right")
        self.lbl_status = tk.Label(bottom, text="", anchor="w")
        self.lbl_status.pack(side="left")

        self._on_detector_change()

    # ---- setup ----

    def _name(self) -> str:
        return self.var_detector.get()

    def _detector(self) -> DetectorCalibration:
        return self.app.detectors[self._name()]

    def _on_detector_change(self) -> None:
        name = self._name()
        for var in self.checks.values():
            var.set(False)
        self.var_meter_wl.set(False)
        self.lbl_other.config(
            text=f"The {self.OTHER_LASER[name]} is off or shuttered (the meter at the objective sees both beams)."
        )
        self.btn_read_laser.config(text=f"Read {self.OWN_LASER[name]}")
        self.lbl_last.config(text="")
        if self.gain_box is not None:
            self.gain_box.destroy()
        # Shares the main window's gain variable, so both always show the same (last used) gain.
        self.gain_box = self.app._gain_box(self.gain_frame, name)
        self.gain_box.pack()
        if name in LINEWIDTH_DETECTORS:
            self.lw_frame.pack(side="left", before=self.btn_read_laser)
        else:
            self.lw_frame.pack_forget()
        self._show_dark()
        self.refresh()

    def _set_wavelength(self) -> None:
        name = self._name()
        ent = self.app.wavelength_entries[name]
        ent.delete(0, tk.END)
        ent.insert(0, self.ent_wl.get().strip())
        self.app.set_wavelength(name)
        self.refresh()

    def _set_linewidth(self) -> None:
        name = self._name()
        ent = self.app.linewidth_entries.get(name)
        if ent is None:
            return
        ent.delete(0, tk.END)
        ent.insert(0, self.ent_lw.get().strip())
        self.app.set_linewidth(name)
        self.refresh()

    def _read_laser(self) -> None:
        # Same read-only reader as the main window; its result updates the main window, then refresh() here.
        self.app.source_controls[self._name()].read(manual=True)

    def _read_voltage(self, title: str) -> Optional[float]:
        try:
            v1, v2 = self.app.read_average_voltages(CALIBRATION_READ_BURSTS)
        except Exception as e:
            messagebox.showerror(title, str(e), parent=self.win)
            return None
        name = self._name()
        if name in self.app.saturated_detectors():
            messagebox.showwarning(
                title,
                f"{name} saturated during this reading, so it was not used. "
                "Lower the detector gain or the power.",
                parent=self.win,
            )
            return None
        return v1 if name == "PDA50B2" else v2

    def measure_dark(self) -> None:
        if getattr(self, "_dark_wait", None) is not None:
            return
        if not self._meter_connected():
            self._finish_dark([])
            return
        # The meter responds slowly after the laser goes off: wait until it stops falling.
        self.meter.clear_history()
        self._dark_wait = time.monotonic()
        self.btn_dark.config(state="disabled")
        self._poll_dark()

    def _poll_dark(self) -> None:
        t0 = self._dark_wait
        if t0 is None or not self.win.winfo_exists():
            return
        waited = time.monotonic() - t0
        if not self._meter_connected():
            self._dark_wait = None
            self.btn_dark.config(state="normal")
            self._finish_dark([])
            return
        both = self.meter.recent(2 * SETTLE_WINDOW_S)
        last = self.meter.recent(SETTLE_WINDOW_S)
        prev = both[: len(both) - len(last)]
        if waited >= SETTLE_MIN_S and len(prev) >= 3 and len(last) >= 3:
            m_prev, m_last = sum(prev) / len(prev), sum(last) / len(last)
            if abs(m_last - m_prev) <= max(0.01 * abs(m_last), METER_DARK_ABS_TOL_MW):
                self._dark_wait = None
                self.btn_dark.config(state="normal")
                self._finish_dark(last)
                return
        if waited > METER_DARK_TIMEOUT_S:
            self._dark_wait = None
            self.btn_dark.config(state="normal")
            if messagebox.askyesno(
                "Measure Dark", f"The power meter is still changing after {METER_DARK_TIMEOUT_S:g} s. "
                "Is the laser off?\n\nYes: use its last readings anyway. No: cancel.", parent=self.win,
            ):
                self._finish_dark(last)
            else:
                self._show_dark()
            return
        cur = self.meter.state.power_mw
        self.lbl_dark.config(text=f"waiting for the meter to settle ({waited:.0f} s"
                             + (f", {cur * 1000:.3g} \u00b5W)" if cur is not None else ")"))
        self.win.after(250, self._poll_dark)

    def _finish_dark(self, settled: List[float]) -> None:
        use_meter = self._meter_connected()
        if use_meter:
            self.meter.start_capture()
        v = self._read_voltage("Measure Dark")
        readings = (self.meter.stop_capture() + list(settled)) if use_meter else []
        if v is None:
            self._show_dark()
            return
        name = self._name()
        meter_dark = sum(readings) / len(readings) if readings else None
        if meter_dark is not None and meter_dark > METER_DARK_WARN_MW:
            if not messagebox.askyesno(
                "Measure Dark",
                f"The power meter reads {meter_dark * 1000:.3g} \u00b5W with the laser supposedly off. Room "
                "light is normally a few \u00b5W at most, so the laser may still be reaching it.\n\n"
                "Yes: subtract it anyway. No: don't subtract a meter dark (photodiode dark still saved).",
                parent=self.win,
            ):
                meter_dark = None
        self.dark_v[name] = v
        # The meter's own reading with the laser off (room light on the sensor), subtracted from
        # every meter-filled point.
        self.meter_dark_mw[name] = meter_dark
        self._show_dark()
        self.checks["dark"].set(True)

    def _show_dark(self) -> None:
        v = self.dark_v[self._name()]
        m = self.meter_dark_mw.get(self._name()) if hasattr(self, "meter_dark_mw") else None
        text = "not measured" if v is None else f"{v * 1000:+.2f} mV"
        if v is not None and m is not None:
            text += f", meter {m * 1000:+.3g} \u00b5W (subtracted)"
        self.lbl_dark.config(text=text)

    def _update_points_state(self) -> None:
        if not hasattr(self, "btn_add"):
            return  # still building the window
        setup_done = all(var.get() for var in self.checks.values()) and self.dark_v[self._name()] is not None
        ready = setup_done and self.var_meter_wl.get()
        self.btn_add.config(state="normal" if ready else "disabled")
        self.ent_power.config(state="normal" if ready else "disabled")
        if not setup_done:
            hint = "Finish the setup checks above (including Measure Dark) to add points."
        elif not ready:
            hint = "Set the wavelength, set the power meter to it, then tick the box."
        else:
            hint = ("Change only the laser power (3-5 levels) at this wavelength, then change the wavelength "
                    "and repeat.\n" + (
                        "Press Read DAQ + Add: the meter is read during the DAQ reading (or type a power to use instead)."
                        if self._meter_fills() else "Type the meter reading, then Read DAQ + Add."))
        self.lbl_points_hint.config(text=hint)

    # ---- points ----

    def add_point(self, extra_meter_readings: Optional[List[float]] = None, quiet: bool = False) -> None:
        """Read the DAQ and add a point. extra_meter_readings (from the sweep's settled window) are
        averaged with the meter readings taken during the DAQ read; quiet skips the spread warning."""
        if str(self.btn_add.cget("state")) == "disabled":
            return
        name = self._name()
        typed = self.ent_power.get().strip()
        use_meter = not typed and self._meter_fills()
        power = 0.0
        if not use_meter:
            try:
                power = float(typed)
                if power <= 0:
                    raise ValueError("power must be > 0")
            except ValueError as e:
                messagebox.showerror("Add Point", f"Check the power at the objective: {e}", parent=self.win)
                return
        gain = self.app.gain_db(name)
        if gain is None:
            messagebox.showerror("Add Point", f"Set the {name} gain first.", parent=self.win)
            return
        wl = self.app.wavelengths[name]
        linewidth = self.app.linewidths[name]
        path = dict(self.app.path_model.installed)
        t_path = self.app.path_model.transmission(name, wl, path, linewidth)
        if t_path < MIN_PATH_TRANSMISSION:
            messagebox.showerror(
                "Add Point",
                f"Only {t_path * 100:.2f}% of the {name} beam reaches the objective at {wl:g} nm "
                f"with {self.app.path_model.label(path)}. Check the wavelength and dichroic.",
                parent=self.win,
            )
            return
        det = self._detector()
        mismatch = []
        if det.points and calibration_optics(det) != [optics_label(path)]:
            mismatch.append(
                f"was measured with {'; '.join(calibration_optics(det))}, but {optics_label(path)} is installed"
            )
        if det.points and calibration_gains(det) not in ([], [gain]):
            mismatch.append(f"was taken at {gain_label(calibration_gains(det))}, but {gain} dB is set")
        if mismatch:
            answer = messagebox.askyesnocancel(
                "Add Point",
                f"The {name} calibration in use " + " and ".join(mismatch) + ".\n\n"
                f"Yes: start a new {name} calibration for {optics_label(path)} at {gain} dB "
                "(saved files are not changed).\n"
                "No: add this point to the current calibration anyway (mixed).",
                parent=self.win,
            )
            if answer is None:
                return
            if answer:
                self.app._apply_loaded_calibration(name, DetectorCalibration(name), None)
                det = self._detector()
        if use_meter:
            self.meter.start_capture()
        voltage = self._read_voltage("Add Point")
        if use_meter:
            readings = self.meter.stop_capture() + list(extra_meter_readings or [])
            if voltage is None:
                return
            if not readings and self.meter.state.power_mw is not None:
                readings = [self.meter.state.power_mw]
            if not readings:
                messagebox.showerror("Add Point", "No power meter reading arrived. Type the power instead.",
                                     parent=self.win)
                return
            power = sum(readings) / len(readings) - (self.meter_dark_mw.get(name) or 0.0)
            if power <= 0:
                messagebox.showerror("Add Point", f"The meter read {power:.4g} mW. Is the beam on the sensor?",
                                     parent=self.win)
                return
            spread = (max(readings) - min(readings)) / power if len(readings) > 1 else 0.0
            if spread > 0.05 and not quiet:
                if not messagebox.askyesno(
                    "Add Point",
                    f"The meter varied by {spread * 100:.0f}% during the reading "
                    f"({min(readings):.4g} to {max(readings):.4g} mW). Add the average ({power:.4g} mW) anyway?",
                    parent=self.win,
                ):
                    return
        if voltage is None:
            return
        # The dark reading becomes a 0 mW point at each new wavelength, so each fit has an offset.
        if not any(p.power_mw == 0 and p.wavelength_nm == wl for p in det.points):
            det.points.append(CalibrationPoint(wl, 0.0, self.dark_v[name], path, linewidth, gain))
        det.points.append(CalibrationPoint(wl, power, voltage, path, linewidth, gain))
        self.app.calibration_dirty[name] = True
        self.lbl_last.config(
            text=f"added {power:.5g} mW{' (meter)' if use_meter else ''} -> {voltage:.5f} V")
        self.ent_power.delete(0, tk.END)
        self.refresh()

    def delete_selected(self) -> None:
        det = self._detector()
        idx = set()
        for iid in self.tree.selection():
            if iid.startswith("p"):
                idx.add(int(iid[1:]))
            else:  # a wavelength row: delete all its points
                idx.update(int(c[1:]) for c in self.tree.get_children(iid))
        for i in sorted(idx, reverse=True):
            del det.points[i]
        if idx:
            self.app.calibration_dirty[self._name()] = True
        self.refresh()

    def _save(self) -> None:
        if self.app.save_calibration_dialog(self._name()):
            self.refresh()

    def refresh(self) -> None:
        name = self._name()
        det = self._detector()
        self.lbl_dichroic.config(
            text=f"Installed dichroic is {', '.join(self.app.path_model.installed.values())} "
            f"({self.app.path_model.transmission(name, self.app.wavelengths[name]) * 100:.1f}% of this beam "
            "reaches the objective)."
        )
        if self._meter_wl != self.app.wavelengths[name]:
            self._meter_wl = self.app.wavelengths[name]
            self.var_meter_wl.set(False)
            if self._meter_connected():
                self.meter.set_wavelength(self._meter_wl)
        if self.win.focus_get() is not self.ent_wl:
            self.ent_wl.delete(0, tk.END)
            self.ent_wl.insert(0, f"{self.app.wavelengths[name]:g}")
        if name in LINEWIDTH_DETECTORS and self.win.focus_get() is not self.ent_lw:
            self.ent_lw.delete(0, tk.END)
            self.ent_lw.insert(0, f"{self.app.linewidths[name]:g}")

        self.tree.delete(*self.tree.get_children())
        fits = {wl: (k, offset) for wl, k, offset, _n in det.fit_by_wavelength()}
        groups: Dict[float, List[int]] = {}
        for i, p in enumerate(det.points):
            groups.setdefault(round(float(p.wavelength_nm), 3), []).append(i)
        for wl in sorted(groups):
            lw = det.points[groups[wl][0]].linewidth_nm
            text = f"{wl:g} nm" + (f" (width {lw:g})" if lw else "")
            if wl in fits:
                k, offset = fits[wl]
                text += f"   fit x{k / det.default_factor(wl):.3f} of default, offset {offset * 1000:+.2f} mV"
            parent = self.tree.insert("", "end", iid=f"w{wl}", text=text, open=True)
            dark = next((det.points[i].voltage_v for i in groups[wl] if det.points[i].power_mw == 0), 0.0)
            for i in groups[wl]:
                p = det.points[i]
                k = (p.voltage_v - dark) / p.power_mw if p.power_mw else float("nan")
                self.tree.insert(
                    parent, "end", iid=f"p{i}", text="",
                    values=(
                        "dark" if p.power_mw == 0 else f"{p.power_mw:.5g}",
                        f"{p.voltage_v:.5f}",
                        "" if p.power_mw == 0 else f"{k:.4g}",
                        _gain_text(p.gain_db) or "?",
                        ", ".join(p.path.values()) if p.path else "?",
                    ),
                )
        n = sum(1 for p in det.points if p.power_mw > 0)
        unsaved = " (unsaved)" if self.app.calibration_dirty[name] else ""
        self.lbl_status.config(
            text=f"{name}: {n} point(s) at {len(groups)} wavelength(s){unsaved}" if n else
            f"{name}: no points, using the default curve"
        )
        self.btn_save.config(text=f"Save {name} Calibration...", state="normal" if det.points else "disabled")
        self._update_points_state()
        self.app._refresh_conversion_display()

    # ---- automatic sweep (SuperK + meter) ----

    def _build_sweep_frame(self) -> None:
        self.superk: Optional[SuperKFilterControl] = None
        self._superk_original = None  # filter settings at connect, restored afterward
        self._sweep: Optional[dict] = None
        self._sweep_log: Optional[SweepLog] = None
        frm = tk.LabelFrame(self.win, text="3. Automatic sweep (SuperK + power meter)", font=("Arial", 10, "bold"))
        frm.pack(fill="x", padx=10, pady=4)

        r1 = tk.Frame(frm)
        r1.pack(fill="x", padx=4, pady=2)
        tk.Label(r1, text="SuperK:").pack(side="left")
        self.btn_superk = tk.Button(r1, text="Connect", command=self.toggle_superk)
        self.btn_superk.pack(side="left", padx=4)
        self.lbl_superk = tk.Label(r1, text="not connected (close NKT CONTROL's Ethernet link first)", fg="#555555")
        self.lbl_superk.pack(side="left", padx=4)

        r2 = tk.Frame(frm)
        r2.pack(fill="x", padx=4, pady=2)
        tk.Label(r2, text="Wavelengths (nm):").pack(side="left")
        self.ent_sweep_wl = tk.Entry(r2, width=34)
        self.ent_sweep_wl.insert(0, load_settings().get("sweep_wavelengths", DEFAULT_SWEEP_WAVELENGTHS))
        self.ent_sweep_wl.pack(side="left", padx=4)
        tk.Label(r2, text="Powers:").pack(side="left", padx=(8, 0))
        self.ent_sweep_p = tk.Entry(r2, width=14)
        self.ent_sweep_p.insert(0, load_settings().get("sweep_powers", DEFAULT_SWEEP_POWERS))
        self.ent_sweep_p.pack(side="left", padx=4)
        self.var_sweep_frac = tk.BooleanVar(value=load_settings().get("sweep_fractions", True))
        tk.Radiobutton(r2, text="x max available", variable=self.var_sweep_frac, value=True).pack(side="left")
        tk.Radiobutton(r2, text="mW", variable=self.var_sweep_frac, value=False).pack(side="left")
        self.var_sweep_xy = tk.BooleanVar(value=load_settings().get("sweep_optimize_xy", False))
        tk.Checkbutton(r2, text="Optimize XY at each wavelength", variable=self.var_sweep_xy).pack(
            side="left", padx=(8, 0))
        _attach_tooltip(
            r2,
            "Wavelengths: values and ranges, e.g. 500-750:25, 800, 980 (ranges include both ends).\n"
            "Powers: SuperK power setpoints, either fractions of the maximum the SuperK reports for that "
            "wavelength and bandwidth (1, 0.5, 0.15 = max, half, about 1/7) or mW.\n"
            "Bandwidth: the Linewidth box above.",
        )

        r3 = tk.Frame(frm)
        r3.pack(fill="x", padx=4, pady=(2, 4))
        self.btn_sweep = tk.Button(r3, text="Start Sweep", command=self.start_sweep, bg="#ccffcc")
        self.btn_sweep.pack(side="left")
        self.btn_sweep_stop = tk.Button(r3, text="Stop", command=lambda: self.stop_sweep("stopped"),
                                        state="disabled")
        self.btn_sweep_stop.pack(side="left", padx=4)
        tk.Label(r3, text="Settle within (%):").pack(side="left", padx=(8, 0))
        self.ent_settle = tk.Entry(r3, width=5)
        self.ent_settle.insert(0, f"{load_settings().get('sweep_settle_pct', DEFAULT_SETTLE_TOL_PCT):g}")
        self.ent_settle.pack(side="left", padx=2)
        self.lbl_sweep = tk.Label(r3, text="", fg="#555555", justify="left", anchor="w")
        self.lbl_sweep.pack(side="left", padx=8)
        _attach_tooltip(
            r3,
            f"For each wavelength and power: set the SuperK filter, wait for its motors, set the meter, "
            f"then wait until the meter stops drifting (at least {SETTLE_MIN_S:g} s, and the averages of "
            f"the last two {SETTLE_WINDOW_S:g} s windows agree within 'Settle within'), then Read DAQ + Add "
            "with the average of the last window and the readings during the DAQ read. The SuperK's "
            "original filter settings are restored at the end. Emission is never touched.",
        )
        self._update_sweep_state()

    def _update_sweep_state(self) -> None:
        running = self._sweep is not None
        can = self.superk is not None and self._meter_connected() and not running
        self.btn_sweep.config(state="normal" if can else "disabled")
        self.btn_sweep_stop.config(state="normal" if running else "disabled")
        if not running and self.superk is not None and not self._meter_connected():
            self.lbl_sweep.config(text="Connect the power meter (above) to sweep.")

    def _superk_call(self, future, on_done, what: str) -> None:
        """Poll a SuperK future from the Tk loop; on error stop any sweep and report."""
        def poll() -> None:
            if not self.win.winfo_exists():
                return
            if not future.done():
                self.win.after(50, poll)
                return
            try:
                result = future.result()
            except Exception as e:
                self.lbl_superk.config(text=f"{what} failed: {e}", fg="red")
                if self._sweep is not None:
                    self.stop_sweep(f"stopped: SuperK {what} failed")
                return
            on_done(result)
        poll()

    def _show_superk_state(self, st) -> None:
        emission = {True: "on", False: "OFF", None: "?"}[st.emission_on]
        parts = [f"{st.center_nm:g} nm, {st.bandwidth_nm:g} nm wide"]
        if st.power_setpoint_mw is not None:
            parts.append(f"set {st.power_setpoint_mw:.3g} mW")
        if st.est_max_mw is not None:
            parts.append(f"max {st.est_max_mw:.3g} mW")
        parts.append(f"emission {emission}")
        if st.power_mode:
            parts.append(f"mode {st.power_mode}")
        if st.watchdog_s:
            parts.append(f"watchdog {st.watchdog_s} s")
        self.lbl_superk.config(text=", ".join(parts), fg="red" if st.emission_on is False else "#006600")

    def toggle_superk(self) -> None:
        if self._sweep is not None:
            return
        if self.superk is not None:
            self._disconnect_superk()
            return
        conn = dict(self.app.superk_connection)
        cls = SimulatedSuperKFilterControl if conn.get("laser_ip") == "SIM" else SuperKFilterControl
        ctl = cls(conn)
        self.btn_superk.config(state="disabled")
        self.lbl_superk.config(text="connecting...", fg="#555555")

        def done(st) -> None:
            self.superk = ctl
            self._superk_original = st
            self.btn_superk.config(text="Disconnect", state="normal")
            self._show_superk_state(st)
            self._update_sweep_state()

        def poll() -> None:
            if not fut.done():
                self.win.after(50, poll)
                return
            self.btn_superk.config(state="normal")
            try:
                done(fut.result())
            except Exception as e:
                self.lbl_superk.config(text=f"connect failed: {e}", fg="red")
        fut = ctl.open()
        poll()

    def _disconnect_superk(self, restore: bool = False) -> None:
        ctl, orig = self.superk, self._superk_original
        self.superk = None
        if ctl is None:
            return
        if restore and orig is not None:
            ctl.set_filter(orig.center_nm, orig.bandwidth_nm, orig.power_setpoint_mw)
        ctl.close()  # queued after the restore on the same worker thread
        self.btn_superk.config(text="Connect")
        self.lbl_superk.config(text="not connected", fg="#555555")
        self._update_sweep_state()

    def start_sweep(self) -> None:
        name = self._name()
        if name != SUPERK_DETECTOR:
            messagebox.showerror("Sweep", f"The sweep uses the SuperK: select {SUPERK_DETECTOR} above.",
                                 parent=self.win)
            return
        if not (all(v.get() for v in self.checks.values()) and self.dark_v[name] is not None):
            messagebox.showerror("Sweep", "Finish the setup checks (including Measure Dark) first.",
                                 parent=self.win)
            return
        try:
            wls = parse_wavelength_list(self.ent_sweep_wl.get())
            powers = parse_number_list(self.ent_sweep_p.get())
        except ValueError as e:
            messagebox.showerror("Sweep", f"Check the wavelengths and powers: {e}", parent=self.win)
            return
        try:
            settle_tol = float(self.ent_settle.get()) / 100
            if settle_tol <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Sweep", "Settle within (%) must be a positive number.", parent=self.win)
            return
        if self.var_sweep_frac.get() and max(powers) > 1:
            messagebox.showerror("Sweep", "Fractions of max must be at most 1.", parent=self.win)
            return
        try:
            update_settings({"sweep_wavelengths": self.ent_sweep_wl.get(), "sweep_powers": self.ent_sweep_p.get(),
                             "sweep_fractions": self.var_sweep_frac.get(), "sweep_settle_pct": settle_tol * 100,
                             "sweep_optimize_xy": self.var_sweep_xy.get()})
        except OSError:
            pass
        bandwidth = self.app.linewidths[name] or 10.0
        n = len(wls) * len(powers)
        if not messagebox.askyesno(
            "Sweep",
            f"Record {n} points ({len(wls)} wavelengths x {len(powers)} powers) at {bandwidth:g} nm bandwidth?\n\n"
            "The SuperK filter will be changed (emission is not touched) and restored at the end. "
            "Keep the meter where it is during the sweep.",
            parent=self.win,
        ):
            return
        self.ent_power.delete(0, tk.END)
        self.var_meter_fill.set(True)
        timing = timing_settings()
        self._sweep = {"xy": self.var_sweep_xy.get(), "tol": settle_tol, "wls": wls, "powers": powers, "frac": self.var_sweep_frac.get(), "bw": bandwidth,
                       "i_wl": 0, "i_p": 0, "n": n, "done": 0, "skipped": [], "t0": time.monotonic(),
                       "min_s": timing["sweep_settle_min_s"], "window_s": timing["sweep_settle_window_s"]}
        self._sweep_log = None
        try:
            self._sweep_log = SweepLog()
            self._sweep_log.event(
                "start", detail=f"{len(wls)} wavelengths x {len(powers)} powers, bandwidth {bandwidth:g} nm, "
                f"settle within {settle_tol * 100:g}%, optimize XY {self.var_sweep_xy.get()}, "
                + ", ".join(f"{k} {v:g}" for k, v in timing.items()))
        except OSError as e:
            self.lbl_sweep.config(text=f"(no timing log: {e})")
        self._update_sweep_state()
        self._sweep_next_wavelength()

    def stop_sweep(self, why: str) -> None:
        sw = self._sweep
        self._sweep = None
        if sw is not None and self._xy_run is not None:
            self._xy_run["on_done"] = None
            self._xy_finish("stopped", go_best=True)
        if sw is not None:
            extra = f"; no point at {', '.join(sw['skipped'])}" if sw["skipped"] else ""
            log, self._sweep_log = self._sweep_log, None
            summary = ""
            if log is not None:
                try:
                    summary = f"\nTiming {log.close(why)}. Log: {log.path}"
                except OSError:
                    pass
            self.lbl_sweep.config(text=f"Sweep {why}: {sw['done']} of {sw['n']} points{extra}.{summary}")
            if self.superk is not None and self._superk_original is not None:
                o = self._superk_original
                self._superk_call(self.superk.set_filter(o.center_nm, o.bandwidth_nm, o.power_setpoint_mw),
                                  self._show_superk_state, "restore")
        self._update_sweep_state()

    def _log(self, event: str, dt=None, detail: str = "", target=None) -> None:
        """Add a row to the running sweep's timing log (if any), at the current wavelength."""
        log, sw = getattr(self, "_sweep_log", None), self._sweep
        if log is None or sw is None:
            return
        wl = sw["wls"][sw["i_wl"]] if sw["i_wl"] < len(sw["wls"]) else None
        try:
            log.event(event, wl, target, dt, detail)
        except OSError:
            pass

    def _sweep_next_wavelength(self) -> None:
        sw = self._sweep
        if sw is None:
            return
        if sw["i_wl"] >= len(sw["wls"]):
            self.stop_sweep("finished")
            return
        wl = sw["wls"][sw["i_wl"]]
        sw["i_p"] = 0
        self.lbl_sweep.config(text=f"{wl:g} nm: setting the SuperK filter...")
        # Point qt3power (and so the meter) at the new wavelength.
        self.ent_wl.delete(0, tk.END)
        self.ent_wl.insert(0, f"{wl:g}")
        self._set_wavelength()

        t_set = time.monotonic()

        def got_state(st) -> None:
            self._show_superk_state(st)
            self._log("set_wavelength", time.monotonic() - t_set,
                      f"est max {st.est_max_mw} mW, motors moving {st.moving}")
            if sw["frac"]:
                if not st.est_max_mw:
                    self.stop_sweep(f"stopped: the SuperK reports no max power at {wl:g} nm (use mW)")
                    return
                sw["targets"] = [f * st.est_max_mw for f in sw["powers"]]
            else:
                top = st.est_max_mw or float("inf")
                sw["targets"] = [min(p, top) for p in sw["powers"]]
            if not sw["xy"]:
                self._sweep_next_power()
                return
            # Center the meter at the strongest setting, then go through the powers.
            t_max = time.monotonic()

            def at_max(st2) -> None:
                self._show_superk_state(st2)
                self._log("set_max_power", time.monotonic() - t_max, f"motors moving {st2.moving}",
                          target=max(sw["targets"]))
                self.lbl_sweep.config(text=f"{wl:g} nm: optimizing XY...")
                t_wait = time.monotonic()

                def go() -> None:
                    if self._sweep is not sw:
                        return
                    self._log("xy_pre_wait", time.monotonic() - t_wait, "fixed wait (settle minimum)")
                    self.start_xy_optimize(
                        on_done=lambda ok: self._sweep_next_power() if ok else self.stop_sweep("stopped: Optimize XY"))
                self.win.after(int(1000 * sw["min_s"]), go)
            self._superk_call(self.superk.set_filter(wl, sw["bw"], max(sw["targets"])), at_max, "set power")

        self._superk_call(self.superk.set_filter(wl, sw["bw"], None), got_state, "set wavelength")

    def _sweep_next_power(self) -> None:
        sw = self._sweep
        if sw is None:
            return
        if sw["i_p"] >= len(sw["targets"]):
            sw["i_wl"] += 1
            self._sweep_next_wavelength()
            return
        wl, p = sw["wls"][sw["i_wl"]], sw["targets"][sw["i_p"]]
        self.lbl_sweep.config(text=f"{wl:g} nm, {p:.3g} mW: setting power...")
        t_set = time.monotonic()

        def set_done(st) -> None:
            self._show_superk_state(st)
            self._log("set_power", time.monotonic() - t_set, f"setpoint {st.power_setpoint_mw} mW", target=p)
            sw["t_change"] = time.monotonic()
            # When each settle condition was first met (s after the change), for the log.
            sw["t_motors"] = sw["t_meter_wl"] = sw["t_first_check"] = None
            sw["checks_over"] = 0
            sw["setpoint"] = st.power_setpoint_mw
            self.meter.clear_history()
            self.win.after(SWEEP_POLL_MS, self._sweep_wait)

        self._superk_call(self.superk.set_filter(wl, sw["bw"], p), set_done, "set power")

    def _sweep_wait(self) -> None:
        """Wait for the filter motors, the meter wavelength, and a steady meter reading."""
        sw = self._sweep
        if sw is None or not self.win.winfo_exists():
            return
        wl = sw["wls"][sw["i_wl"]]
        waited = time.monotonic() - sw["t_change"]
        if not self._meter_connected():
            self.stop_sweep("stopped: power meter disconnected")
            return

        t_read = time.monotonic()

        def check(st) -> None:
            if self._sweep is not sw:
                return
            read_s = time.monotonic() - t_read
            m = self.meter.state
            ok_wl = m.wavelength_nm is not None and abs(m.wavelength_nm - wl) <= METER_WL_TOLERANCE_NM
            both = self.meter.recent(2 * sw["window_s"])
            last = self.meter.recent(sw["window_s"])
            prev = both[: len(both) - len(last)]
            spread = None  # drift between the two window averages, as a fraction
            if len(prev) >= 3 and len(last) >= 3:
                m_prev, m_last = sum(prev) / len(prev), sum(last) / len(last)
                if m_last > 0:
                    spread = abs(m_last - m_prev) / m_last
            steady = (not st.moving and ok_wl and waited >= sw["min_s"] and spread is not None
                      and spread <= sw["tol"])
            if sw["t_motors"] is None and not st.moving:
                sw["t_motors"] = waited
            if sw["t_meter_wl"] is None and ok_wl:
                sw["t_meter_wl"] = waited
            can_check = not st.moving and ok_wl and waited >= sw["min_s"] and spread is not None
            if can_check and sw["t_first_check"] is None:
                sw["t_first_check"] = waited
            if can_check and not steady:
                sw["checks_over"] += 1
            target = sw["targets"][sw["i_p"]]
            self._log("settle_check", round(waited, 3), f"moving {st.moving}, meter wl ok {ok_wl}, drift "
                      + ("n/a" if spread is None else f"{spread * 100:.2f}%")
                      + f", readings {len(last)}, SuperK read {read_s:.2f} s", target=target)
            if steady:
                def fmt(v):
                    return "n/a" if v is None else f"{v:.1f} s"
                self._log("settle", waited, f"motors stopped {fmt(sw['t_motors'])}, meter wl {fmt(sw['t_meter_wl'])}, "
                          f"first possible check {fmt(sw['t_first_check'])}, checks over tolerance "
                          f"{sw['checks_over']}, final drift {spread * 100:.2f}%, readings {len(last)}", target=target)
                self._sweep_record(last)
                return
            if waited > SETTLE_TIMEOUT_S:
                why = ("filter motors still moving" if st.moving else
                       "meter not at this wavelength" if not ok_wl else
                       f"meter still drifting by {spread * 100:.1f}%" if spread is not None else "no meter readings")
                if messagebox.askyesno(
                    "Sweep", f"{wl:g} nm, {sw['targets'][sw['i_p']]:.3g} mW: not steady after "
                    f"{SETTLE_TIMEOUT_S:g} s ({why}).\n\nYes: skip this point and go on. No: stop the sweep.",
                    parent=self.win,
                ):
                    self._log("settle", waited, f"TIMEOUT ({why}), point skipped", target=sw["targets"][sw["i_p"]])
                    sw["skipped"].append(f"{wl:g} nm/{sw['targets'][sw['i_p']]:.3g} mW")
                    sw["i_p"] += 1
                    self._sweep_next_power()
                else:
                    self.stop_sweep("stopped")
                return
            status = "filter moving" if st.moving else ("meter wavelength" if not ok_wl else (
                f"settling (drift {spread * 100:.1f}%)" if spread is not None else "settling"))
            self.lbl_sweep.config(
                text=f"{wl:g} nm, {sw['targets'][sw['i_p']]:.3g} mW: {status}, {waited:.0f} s   "
                f"[{sw['done']}/{sw['n']}]")
            self.win.after(SWEEP_POLL_MS, self._sweep_wait)

        self._superk_call(self.superk.read_state(), check, "read")

    def _sweep_record(self, settled_readings: List[float]) -> None:
        sw = self._sweep
        det = self._detector()
        before = len(det.points)
        self.ent_power.delete(0, tk.END)
        t_add = time.monotonic()
        target = sw["targets"][sw["i_p"]]
        self.add_point(extra_meter_readings=settled_readings, quiet=True)
        self._log("record", time.monotonic() - t_add, f"DAQ read + add ({CALIBRATION_READ_BURSTS} bursts)",
                  target=target)
        if self._sweep is not sw:
            return
        if len(det.points) == before:
            self.stop_sweep("stopped: the point was not added")
            return
        sw["done"] += 1
        sw["i_p"] += 1
        elapsed = time.monotonic() - sw["t0"]
        left = elapsed / sw["done"] * (sw["n"] - sw["done"])
        self.lbl_sweep.config(text=f"[{sw['done']}/{sw['n']}] {self.lbl_last.cget('text')}; about {left / 60:.0f} min left")
        self._sweep_next_power()

    # ---- Optimize XY (micrometers) ----

    def start_xy_optimize(self, on_done=None) -> None:
        if self._xy_run is not None:
            return
        if not self._meter_connected():
            messagebox.showerror("Optimize XY", "Connect the power meter first.", parent=self.win)
            if on_done:
                on_done(False)
            return
        try:
            rng = float(self.ent_xy_range.get())
            if not 0 < rng <= 3000:
                raise ValueError
        except ValueError:
            messagebox.showerror("Optimize XY", "The range must be between 0 and 3000 \u00b5m.", parent=self.win)
            if on_done:
                on_done(False)
            return
        try:
            update_settings({"xy_range_um": rng})
        except OSError:
            pass
        timing = timing_settings()
        self._xy_run = {"range": rng, "on_done": on_done, "gen": None, "n": 0, "start": None, "best": None,
                        "t0": time.monotonic(), "move_s": 0.0, "settle_s": timing["xy_settle_s"],
                        "average_s": timing["xy_average_s"]}
        self.btn_xy.config(state="disabled")
        self.btn_xy_stop.config(state="normal")
        if self.xy is None:
            sim = load_settings().get("pm100d_resource") == "SIM"
            xy = (SimulatedMicrometerXY if sim else MicrometerXY)("TQLM")
            self.lbl_xy.config(text="connecting...")
            self._xy_future(xy.open(), lambda pos: self._xy_connected(xy, pos), "connect")
        else:
            self._xy_begin(self.xy.position)

    def _xy_future(self, fut, on_ok, what: str) -> None:
        def poll() -> None:
            if not self.win.winfo_exists():
                return
            if not fut.done():
                self.win.after(30, poll)
                return
            try:
                result = fut.result()
            except Exception as e:
                self.lbl_xy.config(text=f"{what} failed: {e}", fg="red")
                self._xy_finish(f"{what} failed", go_best=False)
                return
            on_ok(result)
        poll()

    def _xy_connected(self, xy: MicrometerXY, pos) -> None:
        self.xy = xy
        self._xy_begin(pos)

    def _xy_begin(self, pos) -> None:
        run = self._xy_run
        if run is None:
            return
        x0, y0 = pos
        run["start"] = (x0, y0)
        run["gen"] = xy_search(x0, y0, run["range"])
        target = next(run["gen"])  # the start itself: measure it without moving
        self.lbl_xy.config(text="measuring the start...", fg="#555555")
        self._xy_measure_at(target, moved=False)

    def _xy_measure_at(self, target, moved: bool = True) -> None:
        run = self._xy_run
        if run is None:
            return

        t_move = time.monotonic()

        def arrived(_pos=None) -> None:
            if self._xy_run is not run:
                return
            run["t_arrive"] = time.monotonic()
            run["last_move_s"] = run["t_arrive"] - t_move if moved else 0.0
            run["move_s"] += run["last_move_s"]
            self.win.after(int(1000 * (run["settle_s"] + run["average_s"])), lambda: self._xy_read(target))

        if moved:
            self._xy_future(self.xy.move_to(*target), arrived, "move")
        else:
            arrived()

    def _xy_read(self, target) -> None:
        run = self._xy_run
        if run is None:
            return
        readings = self.meter.recent(run["average_s"]) if self._meter_connected() else []
        if not readings:
            self.win.after(100, lambda: self._xy_read(target))
            return
        p = sum(readings) / len(readings)
        run["n"] += 1
        sx0, sy0 = run["start"]
        self._log("xy_reading", time.monotonic() - run["t_arrive"] + run.get("last_move_s", 0.0),
                  f"#{run['n']} at ({target[0] - sx0:+.0f}, {target[1] - sy0:+.0f}) um: move "
                  f"{run.get('last_move_s', 0.0):.2f} s, {p:.5g} mW from {len(readings)} readings")
        if run["best"] is None or p > run["best"][2]:
            run["best"] = (target[0], target[1], p)
        sx, sy = run["start"]
        self.lbl_xy.config(
            text=f"#{run['n']}: ({target[0] - sx:+.0f}, {target[1] - sy:+.0f}) \u00b5m from start, "
            f"{p:.4g} mW (best {run['best'][2]:.4g})", fg="#555555")
        try:
            nxt = run["gen"].send(p)
        except StopIteration as stop:
            bx, by, bp = stop.value
            run["best"] = (bx, by, bp)
            self._xy_finish("done", go_best=True)
            return
        self._xy_measure_at(nxt)

    def _xy_finish(self, why: str, go_best: bool) -> None:
        run = self._xy_run
        if run is None:
            return
        self._xy_run = None
        self.btn_xy.config(state="normal")
        self.btn_xy_stop.config(state="disabled")
        on_done = run["on_done"]
        best = run["best"]
        if go_best and best is not None and self.xy is not None:
            sx, sy = run["start"]

            def moved(_pos) -> None:
                self._log("optimize_xy", time.monotonic() - run["t0"],
                          f"{why}, {run['n']} readings, moving {run['move_s']:.1f} s, best "
                          f"({best[0] - sx:+.0f}, {best[1] - sy:+.0f}) um at {best[2]:.5g} mW")
                self.lbl_xy.config(
                    text=f"{why}: moved ({best[0] - sx:+.0f}, {best[1] - sy:+.0f}) \u00b5m, {best[2]:.4g} mW "
                    f"after {run['n']} readings", fg="#006600")
                if on_done:
                    on_done(why == "done")
            self._xy_future(self.xy.move_to(best[0], best[1]), moved, "move to best")
        else:
            if on_done:
                on_done(False)

    # ---- power meter ----

    def _meter_connected(self) -> bool:
        return self.meter is not None and self.meter.state.connected

    def _meter_fills(self) -> bool:
        return self._meter_connected() and self.var_meter_fill.get()

    def toggle_meter(self) -> None:
        if self.meter is not None:
            self.meter.close()
            self.meter = None
            self.btn_meter.config(text="Connect")
            self.lbl_meter_status.config(text="not connected", fg="#555555")
            self.lbl_meter_live.config(text="--")
            self.lbl_meter_peak.config(text="--")
            self._update_points_state()
            if self._sweep is not None:
                self.stop_sweep("stopped: power meter disconnected")
            self._update_sweep_state()
            return
        resource = load_settings().get("pm100d_resource", "")
        if resource == "SIM":
            factory = SimulatedPM100D
        else:
            factory = lambda: PM100D(resource or None)  # noqa: E731
        self.meter = MeterWorker(factory)
        self.btn_meter.config(text="Disconnect")
        self.lbl_meter_status.config(text="connecting...", fg="#555555")
        self._meter_wl = None  # so refresh() sends the wavelength once connected
        self.win.after(METER_POLL_MS, self._poll_meter)

    def _poll_meter(self) -> None:
        if self.meter is None or not self.win.winfo_exists():
            return
        s = self.meter.state
        if not s.connected:
            if s.error:
                self.lbl_meter_status.config(text=f"error: {s.error}", fg="red")
                self.meter = None
                self.btn_meter.config(text="Connect")
                self._update_points_state()
                return
            self.win.after(METER_POLL_MS, self._poll_meter)
            return
        if self._meter_wl is None:
            self.refresh()  # sends the current wavelength to the meter
        wl_ok = s.wavelength_nm is not None and abs(s.wavelength_nm - self.app.wavelengths[self._name()]) \
            <= METER_WL_TOLERANCE_NM
        if wl_ok and not self.var_meter_wl.get():
            self.var_meter_wl.set(True)
        status = f"{s.idn.split(',')[1] if ',' in s.idn else s.idn}, set to " + (
            f"{s.wavelength_nm:g} nm" if s.wavelength_nm is not None else "? nm")
        if s.error:
            self.lbl_meter_status.config(text=f"{status}; {s.error}", fg="red")
        else:
            self.lbl_meter_status.config(text=status, fg="#006600" if wl_ok else "#aa6600")
        self.lbl_meter_live.config(text="--" if s.power_mw is None else f"{s.power_mw:.4g} mW")
        self.lbl_meter_peak.config(text="--" if s.peak_mw is None else f"{s.peak_mw:.4g} mW")
        self._update_points_state()
        self._update_sweep_state()
        self.win.after(METER_POLL_MS, self._poll_meter)

    def reset_meter_peak(self) -> None:
        if self.meter is not None:
            self.meter.reset_peak()
        self.lbl_meter_peak.config(text="--")

    def log_meter_peak(self) -> None:
        if not self._meter_connected():
            messagebox.showerror("Log Peak", "Connect the power meter first.", parent=self.win)
            return
        s = self.meter.state
        new = not METER_LOG_PATH.exists()
        METER_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        note = self.ent_meter_note.get().replace(",", ";")
        with open(METER_LOG_PATH, "a") as f:
            if new:
                f.write("time,meter_wavelength_nm,live_mw,peak_mw,note\n")
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{s.wavelength_nm},{s.power_mw},{s.peak_mw},{note}\n")
        self.lbl_last.config(text=f"logged peak {s.peak_mw:.4g} mW" + (f" ({note})" if note else ""))

    def close(self) -> None:
        if self._sweep is not None:
            self.stop_sweep("stopped")
        if self.superk is not None:
            self._disconnect_superk(restore=False)  # stop_sweep already queued the restore
        self._xy_run = None
        if self.xy is not None:
            self.xy.close()
            self.xy = None
        if self.meter is not None:
            self.meter.close()
            self.meter = None
        self.app.calibration_window = None
        self.win.destroy()


def main() -> None:
    root = tk.Tk()
    app = PowerMonitorApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    root.mainloop()


if __name__ == "__main__":
    main()

