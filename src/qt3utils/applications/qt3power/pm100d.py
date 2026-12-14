"""Thorlabs PM100D power meter console over USB (SCPI through pyvisa), for qt3power's Calibrate window.

The PM100D shows up as a USB-TMC instrument, e.g. "USB0::0x1313::0x8078::P0012345::INSTR"
(vendor 0x1313 = Thorlabs, product 0x8078 = PM100D). pyvisa needs a VISA library that
can see it: NI-VISA with the console on its NI-VISA driver (Thorlabs' "Power Meter
Driver Switcher" chooses between the TLPM and NI-VISA drivers), or pyvisa-py with
pyusb.

Only a few commands are used, all standard on the PM100 family:
  SENS:CORR:WAV <nm>      set the sensor's wavelength correction
  SENS:CORR:WAV?          read it back
  SENS:POW:UNIT W         report power in watts
  SENS:POW:RANG:AUTO ON   auto range
  SENS:AVER:COUN <n>      average n samples (about 3 ms each) per reading
  MEAS:POW?               one power reading, in W

Nothing here zeroes the meter or changes anything else on it.

PM100D objects are not thread-safe: use one from a single worker thread (MeterWorker).
"""

import collections
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

THORLABS_VID = "0x1313"
# Product ids of the PM100 family (PM100D, PM100A, PM100USB, PM400...), so a sibling console also works.
PM_PRODUCT_IDS = ("0x8070", "0x8072", "0x8075", "0x8078", "0x8079")
TIMEOUT_MS = 3000
DEFAULT_AVERAGES = 30  # about 0.1 s per reading


def find_meters(rm=None) -> List[str]:
    """VISA resource names of connected Thorlabs PM100-family consoles."""
    import pyvisa

    rm = rm or pyvisa.ResourceManager()
    found = []
    for res in rm.list_resources("USB?*::INSTR"):
        parts = res.split("::")
        if len(parts) > 2 and parts[1].lower() == THORLABS_VID and parts[2].lower() in PM_PRODUCT_IDS:
            found.append(res)
    return found


class PM100D:
    def __init__(self, resource: Optional[str] = None, averages: int = DEFAULT_AVERAGES) -> None:
        import pyvisa

        self.rm = pyvisa.ResourceManager()
        if not resource:
            meters = find_meters(self.rm)
            if not meters:
                raise RuntimeError(
                    "No Thorlabs power meter found over USB. Check the cable, that the console is on, "
                    "and that it uses the NI-VISA driver (Thorlabs Power Meter Driver Switcher)."
                )
            resource = meters[0]
        self.resource = resource
        self.inst = self.rm.open_resource(resource)
        self.inst.timeout = TIMEOUT_MS
        self.idn = self.inst.query("*IDN?").strip()
        self.inst.write("SENS:POW:UNIT W")
        self.inst.write("SENS:POW:RANG:AUTO ON")
        self.set_averages(averages)

    def set_averages(self, n: int) -> None:
        self.inst.write(f"SENS:AVER:COUN {max(1, int(n))}")

    def set_wavelength(self, nm: float) -> float:
        """Set the wavelength correction and return what the meter reports back (nm)."""
        self.inst.write(f"SENS:CORR:WAV {nm:.1f}")
        return self.wavelength()

    def wavelength(self) -> float:
        return float(self.inst.query("SENS:CORR:WAV?"))

    def power_mw(self) -> float:
        return float(self.inst.query("MEAS:POW?")) * 1e3

    def close(self) -> None:
        try:
            self.inst.close()
        except Exception:
            pass


@dataclass
class MeterState:
    connected: bool = False
    idn: str = ""
    wavelength_nm: Optional[float] = None
    power_mw: Optional[float] = None
    peak_mw: Optional[float] = None
    error: str = ""
    updated: float = 0.0
    # Readings taken since start_capture(); used to average the meter over a DAQ read.
    capture: Optional[List[float]] = field(default=None)


class MeterWorker:
    """Owns the PM100D on one thread: reads continuously, keeps a peak, and runs queued requests.

    The GUI reads `state` (a snapshot replaced after each reading) and calls the request methods,
    which never block.
    """

    def __init__(self, meter_factory: Callable[[], "PM100D"] = PM100D) -> None:
        self._factory = meter_factory
        self._requests: "queue.Queue[tuple]" = queue.Queue()
        self._lock = threading.Lock()
        self.state = MeterState()
        self._history: "collections.deque[tuple]" = collections.deque(maxlen=200)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="pm100d", daemon=True)
        self._thread.start()

    # ---- requests from the GUI (non-blocking) ----

    def set_wavelength(self, nm: float) -> None:
        self._requests.put(("wl", nm))

    def reset_peak(self) -> None:
        with self._lock:
            self.state.peak_mw = None

    def recent(self, window_s: float) -> List[float]:
        """Readings from the last window_s seconds (taken after the meter's last wavelength change)."""
        now = time.monotonic()
        with self._lock:
            return [p for t, p in self._history if now - t <= window_s]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def start_capture(self) -> None:
        with self._lock:
            self.state.capture = []

    def stop_capture(self) -> List[float]:
        with self._lock:
            got, self.state.capture = self.state.capture or [], None
        return got

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=TIMEOUT_MS / 1000 + 1)

    # ---- worker thread ----

    def _set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.state, k, v)
            self.state.updated = time.monotonic()

    def _run(self) -> None:
        try:
            meter = self._factory()
        except Exception as e:
            self._set(connected=False, error=str(e))
            return
        self._set(connected=True, idn=meter.idn, error="")
        try:
            try:
                self._set(wavelength_nm=meter.wavelength())
            except Exception:
                pass
            while not self._stop.is_set():
                try:
                    while True:
                        kind, arg = self._requests.get_nowait()
                        if kind == "wl":
                            self._set(wavelength_nm=meter.set_wavelength(arg))
                            with self._lock:
                                self._history.clear()  # readings before the change don't count for settling
                except queue.Empty:
                    pass
                try:
                    p = meter.power_mw()
                except Exception as e:
                    self._set(error=f"read failed: {e}")
                    time.sleep(0.5)
                    continue
                with self._lock:
                    s = self.state
                    s.power_mw = p
                    s.peak_mw = p if s.peak_mw is None else max(s.peak_mw, p)
                    if s.capture is not None:
                        s.capture.append(p)
                    self._history.append((time.monotonic(), p))
                    s.error = ""
                    s.updated = time.monotonic()
        finally:
            meter.close()
            self._set(connected=False)


class SimulatedPM100D:
    """Stand-in for testing without hardware: a slowly drifting power around 1 mW."""

    def __init__(self) -> None:
        self.idn = "Thorlabs,PM100D,SIMULATED,0.0"
        self.resource = "SIM"
        self._wl = 980.0
        self._t0 = time.monotonic()

    def set_wavelength(self, nm: float) -> float:
        self._wl = round(float(nm), 1)
        return self._wl

    def wavelength(self) -> float:
        return self._wl

    def power_mw(self) -> float:
        import math

        time.sleep(0.1)
        return 1.0 + 0.05 * math.sin(time.monotonic() - self._t0)

    def close(self) -> None:
        pass


def _selftest() -> None:
    """python -m qt3utils.applications.qt3power.pm100d [wavelength_nm]: list meters, read a few powers."""
    import sys

    import pyvisa

    rm = pyvisa.ResourceManager()
    print("VISA library:", rm.visalib)
    print("All USB instruments:", rm.list_resources("USB?*::INSTR"))
    meters = find_meters(rm)
    print("Thorlabs power meters:", meters)
    if not meters:
        return
    m = PM100D(meters[0])
    print("IDN:", m.idn)
    if len(sys.argv) > 1:
        print("Wavelength set to", m.set_wavelength(float(sys.argv[1])), "nm")
    else:
        print("Wavelength is", m.wavelength(), "nm (unchanged)")
    for _ in range(5):
        print(f"{m.power_mw():.5g} mW")
    m.close()


if __name__ == "__main__":
    _selftest()
