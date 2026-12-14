"""TQLM XY micrometers (MCL Micro-Drive) for qt3power's "Optimize XY": center the power meter on the beam.

The stage has no encoders. QT3 Microscope keeps its position by counting steps and saves it to
~/.qt3utils/qt3microscope_microstage_<setup>.json; this module starts from that saved position and
writes every move back to the same file (keeping the Lock, cryostat and Z entries as they were), so
QT3 Microscope still knows where the stage is afterward.

Only one program can hold the Micro-Drive: close QT3 Microscope (or qt3move) first.
Cryostat limits are not applied: this is only used with the power meter above the cryostat.
All hardware calls run on one worker thread; methods return Futures.
"""

import datetime
import importlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Tuple

STATE_DIR = os.path.join(os.path.expanduser("~"), ".qt3utils")
DEFAULT_CONFIG = {
    "import_path": "qt3utils.applications.qt3move.microstage.encoderless_wrapper",
    "class_name": "EncoderlessMicrostage",
    "velocity": 0.5,
    "limits": {"x_min": 0.0, "x_max": 12000.0, "y_min": 0.0, "y_max": 12000.0},
}


def state_path(setup: str = "TQLM") -> str:
    return os.path.join(STATE_DIR, f"qt3microscope_microstage_{setup}.json")


class MicrometerXY:
    def __init__(self, setup: str = "TQLM", config: Optional[dict] = None) -> None:
        self.setup = setup
        self.cfg = dict(DEFAULT_CONFIG)
        self.cfg.update(config or {})
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qt3power_micrometers")
        self.stage = None
        self.homed = False
        self.position: Tuple[Optional[float], Optional[float]] = (None, None)

    # ---- saved state shared with QT3 Microscope ----

    def _load_state(self) -> dict:
        try:
            with open(state_path(self.setup), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        data = self._load_state()
        data.update({"homed": self.homed, "x_um": self.position[0], "y_um": self.position[1],
                     "saved_at": datetime.datetime.now().isoformat(timespec="seconds")})
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = state_path(self.setup) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, state_path(self.setup))

    # ---- public (non-blocking) ----

    def open(self):
        return self._pool.submit(self._open)

    def move_to(self, x_um: float, y_um: float):
        return self._pool.submit(self._move_to, x_um, y_um)

    def close(self):
        return self._pool.submit(self._close)

    # ---- worker thread ----

    def _open(self) -> Tuple[float, float]:
        saved = self._load_state()
        mod = importlib.import_module(self.cfg["import_path"])
        conf = dict(self.cfg["limits"])
        conf["velocity"] = float(self.cfg["velocity"])
        try:
            stage = getattr(mod, self.cfg["class_name"])(conf)
        except Exception as e:
            if "-8" in str(e) or "Invalid Handle" in str(e):
                raise RuntimeError("The micrometers are in use or unplugged. Close QT3 Microscope and qt3move first.")
            raise
        if saved.get("homed") and saved.get("x_um") is not None and saved.get("y_um") is not None:
            stage.set_position(float(saved["x_um"]), float(saved["y_um"]))
            self.homed = True
        else:
            # Not homed: positions are relative to here. The file then keeps saying "not homed".
            stage.set_position(6000.0, 6000.0)
            self.homed = False
        self.stage = stage
        self.position = stage.get_position()
        return self.position

    def _move_to(self, x_um: float, y_um: float) -> Tuple[float, float]:
        if self.stage is None:
            raise RuntimeError("Micrometers not connected.")
        self.stage.move_to(x_um, y_um)
        self.position = self.stage.get_position()
        if self.homed:
            self._save_state()
        return self.position

    def _close(self) -> None:
        if self.stage is not None:
            try:
                self.stage.close()
            finally:
                self.stage = None


class SimulatedMicrometerXY(MicrometerXY):
    """No hardware: a Gaussian beam spot the meter sees (sim hook: beam_fraction())."""

    BEAM_CENTER = (6150.0, 5900.0)
    BEAM_SIGMA_UM = 400.0

    def _open(self):
        self.position = (6000.0, 6000.0)
        self.homed = False
        self.stage = True
        return self.position

    def _move_to(self, x_um, y_um):
        import time

        time.sleep(0.05)
        self.position = (float(x_um), float(y_um))
        return self.position

    def _close(self):
        self.stage = None

    def beam_fraction(self) -> float:
        import math

        dx = self.position[0] - self.BEAM_CENTER[0]
        dy = self.position[1] - self.BEAM_CENTER[1]
        return math.exp(-(dx * dx + dy * dy) / (2 * self.BEAM_SIGMA_UM ** 2))
