"""Read-only access to the NKT SuperK CHROMATUNE over Ethernet, for qt3power.

Each call connects, reads a few registers, and disconnects. Nothing is ever
written to the laser and emission is never touched (unlike
qt3chromatune.Chromatune.close(), which turns emission off).

Only one program on a PC can talk to the laser over Ethernet at a time (it
replies to a single host port), so this fails while NKT CONTROL or qt3chromatune
holds the Ethernet link.

The NKT DLL creates Qt objects on the thread that first calls it and fails
(openPorts -> OPFailed) when later called from another thread. So every DLL call
runs on one long-lived worker thread.

Register map taken from qt3chromatune; verify with
    python -m qt3utils.tools.test_superk_connection
"""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional

# TQLM lab network: NKT CONTROL reaches the SuperK at 3.3.44.56 (checked 2026-10-27).
# qt3chromatune's 192.168.0.209 -> 192.168.0.139 does not match this setup.
DEFAULT_CONNECTION = {
    "host_ip": "3.3.44.52",
    "host_port": 10001,
    "laser_ip": "3.3.44.56",
    "laser_port": 10001,
    "timeout_ms": 100,
}
MAIN_MODULE = 0x0F
FILTER_MODULE = 0x07
SEED_REP_RATE_MHZ = 78.0  # nominal seed rate (product guide); actual may differ slightly
PORT_NAME = "qt3power_superk"

# A single worker keeps the same thread for the life of the program.
_NKT_THREAD = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qt3power_nkt")


@dataclass
class SuperKSettings:
    center_nm: float
    bandwidth_nm: float
    picker_ratio: Optional[int]  # None if the read failed (e.g. no pulse picker)
    emission_on: Optional[bool]

    @property
    def rep_rate_mhz(self) -> Optional[float]:
        if not self.picker_ratio:
            return None
        return SEED_REP_RATE_MHZ / self.picker_ratio


def read_superk_settings(connection: Optional[dict] = None) -> SuperKSettings:
    """
    Connect, read center wavelength, bandwidth, pulse picker ratio and emission, disconnect.

    Raises:
        RuntimeError: SDK missing, link busy/unreachable, or the filter registers could not be read.
    """
    conn = dict(DEFAULT_CONNECTION)
    conn.update(connection or {})
    return _NKT_THREAD.submit(_read_superk_settings, conn).result()


def _read_superk_settings(conn: dict) -> SuperKSettings:
    try:
        import nkt_tools.NKTP_DLL as nkt
    except Exception as e:
        raise RuntimeError(f"NKT SDK not available ({e}). Install the NKT SDK and `pip install nkt_tools`.")

    port_data = nkt.pointToPointPortData(
        conn["host_ip"], int(conn["host_port"]), conn["laser_ip"], int(conn["laser_port"]), 0, int(conn["timeout_ms"])
    )
    res = nkt.pointToPointPortAdd(PORT_NAME, port_data)
    if res != 0:
        raise RuntimeError(f"Could not set up the Ethernet port: {nkt.P2PPortResultTypes(res)}")
    try:
        res = nkt.openPorts(PORT_NAME, autoMode=1, liveMode=1)  # same mode as qt3chromatune
        if res != 0:
            raise RuntimeError(
                f"Could not open the laser link: {nkt.PortResultTypes(res)}. "
                "Is NKT CONTROL or qt3chromatune connected over Ethernet?"
            )
        try:
            time.sleep(0.3)  # let autoMode find the modules

            def read(reader: str, module: int, reg: int, index: int) -> Optional[int]:
                res, val = getattr(nkt, reader)(PORT_NAME, module, reg, index)
                return val if res == 0 else None

            center = read("registerReadU16", FILTER_MODULE, 0x32, 0)
            bandwidth = read("registerReadU16", FILTER_MODULE, 0x32, 2)
            if center is None or bandwidth is None:
                raise RuntimeError("Connected, but could not read the filter wavelength/bandwidth registers.")
            ratio = read("registerReadU16", MAIN_MODULE, 0x34, -1)
            emission = read("registerReadU8", MAIN_MODULE, 0x30, -1)
            return SuperKSettings(
                center_nm=center / 10.0,
                bandwidth_nm=bandwidth / 10.0,
                picker_ratio=ratio,
                emission_on=None if emission is None else emission == 3,
            )
        finally:
            nkt.closePorts(PORT_NAME)
    finally:
        nkt.pointToPointPortDel(PORT_NAME)


# ---------------------------------------------------------------------------
# Filter control for the Calibrate window's automatic sweep.
#
# Writes ONLY the CHROMATUNE filter setpoints: center wavelength, bandwidth and output
# power (filter module 0x07, register 0x32, as in qt3chromatune). It never writes
# emission, the shutter, the power mode, the interlock or the watchdog, and closing it
# leaves emission as it was. Every write is read back.
# ---------------------------------------------------------------------------

FILTER_STATUS_MOVING_MASK = 0b1_1111 << 16  # LWP, SWP, blocking, ND, shutter motors (reg 0x66)
FILTER_POWER_MODES = {0: "Manual", 1: "Max", 2: "Passive", 3: "Active", 4: "Tracker"}


@dataclass
class SuperKFilterState:
    center_nm: float
    bandwidth_nm: float
    power_setpoint_mw: Optional[float]
    est_max_mw: Optional[float]  # reg 0x77: estimated max power at this setting
    photodiode_mw: Optional[float]  # reg 0x76: the CHROMATUNE's own output monitor
    moving: bool
    emission_on: Optional[bool]
    power_mode: Optional[str]
    watchdog_s: Optional[int]
    # Added for QT3 Microscope's SuperK section (2026-12-02); None if not read.
    shutter: Optional[int] = None  # filter reg 0x30: 0 closed, 1 open, 2 auto
    picker_ratio: Optional[int] = None  # main reg 0x34: rep rate = seed / ratio
    interlock_raw: Optional[int] = None  # main reg 0x32: LSB state (2 = OK), MSB source

    @property
    def rep_rate_mhz(self) -> Optional[float]:
        return SEED_REP_RATE_MHZ / self.picker_ratio if self.picker_ratio else None

    @property
    def interlock_ok(self) -> Optional[bool]:
        """True when the interlock is closed and reset (LSB 2); False when open or waiting for a reset."""
        if self.interlock_raw is None:
            return None
        return (self.interlock_raw & 0xFF) == 2


class SuperKFilterControl:
    """An open link to the CHROMATUNE for setting the filter. All DLL calls run on the NKT worker thread.

    Methods return concurrent.futures.Future objects so the GUI never blocks.
    """

    def __init__(self, connection: Optional[dict] = None) -> None:
        conn = dict(DEFAULT_CONNECTION)
        conn.update(connection or {})
        self.conn = conn
        self.is_open = False

    # ---- public (non-blocking) ----

    def open(self):
        return _NKT_THREAD.submit(self._open)

    def close(self):
        return _NKT_THREAD.submit(self._close)

    def read_state(self):
        return _NKT_THREAD.submit(self._read_state)

    def set_filter(self, center_nm: float, bandwidth_nm: float, power_mw: Optional[float]):
        return _NKT_THREAD.submit(self._set_filter, center_nm, bandwidth_nm, power_mw)

    def set_shutter(self, open_: bool):
        """Open or close the CHROMATUNE output shutter (filter reg 0x30: 1 open, 0 closed)."""
        return _NKT_THREAD.submit(self._set_shutter, bool(open_))

    def set_power(self, power_mw: float):
        """The filter output power setpoint in mW (the front panel's power), read back."""
        return _NKT_THREAD.submit(self._set_power, float(power_mw))

    def set_picker_ratio(self, ratio: int):
        """Pulse picker ratio (main reg 0x34): rep rate = seed rate / ratio, read back."""
        return _NKT_THREAD.submit(self._set_picker_ratio, int(ratio))

    def set_emission(self, on: bool):
        """Emission on or off (main module reg 0x30: 3 = on, 0 = off, as qt3chromatune). Used only by
        QT3 Microscope's SuperK section; the calibration sweep never calls it."""
        return _NKT_THREAD.submit(self._set_emission, bool(on))

    # ---- worker thread ----

    def _nkt(self):
        import nkt_tools.NKTP_DLL as nkt

        return nkt

    def _open(self) -> SuperKFilterState:
        try:
            nkt = self._nkt()
        except Exception as e:
            raise RuntimeError(f"NKT SDK not available ({e}).")
        c = self.conn
        port_data = nkt.pointToPointPortData(
            c["host_ip"], int(c["host_port"]), c["laser_ip"], int(c["laser_port"]), 0, int(c["timeout_ms"])
        )
        res = nkt.pointToPointPortAdd(PORT_NAME, port_data)
        if res != 0:
            raise RuntimeError(f"Could not set up the Ethernet port: {nkt.P2PPortResultTypes(res)}")
        res = nkt.openPorts(PORT_NAME, autoMode=1, liveMode=1)
        if res != 0:
            nkt.pointToPointPortDel(PORT_NAME)
            raise RuntimeError(
                f"Could not open the laser link: {nkt.PortResultTypes(res)}. "
                "Close NKT CONTROL's Ethernet connection first."
            )
        self.is_open = True
        time.sleep(0.3)
        return self._read_state()

    def _close(self) -> None:
        if not self.is_open:
            return
        nkt = self._nkt()
        try:
            nkt.closePorts(PORT_NAME)
        finally:
            nkt.pointToPointPortDel(PORT_NAME)
            self.is_open = False

    def _read(self, reader: str, module: int, reg: int, index: int) -> Optional[int]:
        res, val = getattr(self._nkt(), reader)(PORT_NAME, module, reg, index)
        return val if res == 0 else None

    def _write(self, writer: str, module: int, reg: int, value: int, index: int) -> None:
        nkt = self._nkt()
        res = getattr(nkt, writer)(PORT_NAME, module, reg, value, index)
        if res != 0:
            raise RuntimeError(f"{writer} reg 0x{reg:02X}[{index}] = {value} failed: {nkt.RegisterResultTypes(res)}")

    def _read_state(self) -> SuperKFilterState:
        if not self.is_open:
            raise RuntimeError("SuperK link is not open.")
        center = self._read("registerReadU16", FILTER_MODULE, 0x32, 0)
        bw = self._read("registerReadU16", FILTER_MODULE, 0x32, 2)
        if center is None or bw is None:
            raise RuntimeError("Could not read the filter wavelength/bandwidth registers.")
        power_nw = self._read("registerReadU32", FILTER_MODULE, 0x32, 4)
        est_nw = self._read("registerReadU32", FILTER_MODULE, 0x77, -1)
        pd_nw = self._read("registerReadU32", FILTER_MODULE, 0x76, -1)
        status = self._read("registerReadU32", FILTER_MODULE, 0x66, -1)
        emission = self._read("registerReadU8", MAIN_MODULE, 0x30, -1)
        mode = self._read("registerReadU8", FILTER_MODULE, 0x31, -1)
        watchdog = self._read("registerReadU8", MAIN_MODULE, 0x36, -1)
        shutter = self._read("registerReadU8", FILTER_MODULE, 0x30, -1)
        ratio = self._read("registerReadU16", MAIN_MODULE, 0x34, -1)
        interlock = self._read("registerReadU16", MAIN_MODULE, 0x32, -1)
        return SuperKFilterState(
            center_nm=center / 10.0,
            bandwidth_nm=bw / 10.0,
            power_setpoint_mw=None if power_nw is None else power_nw / 1e6,
            est_max_mw=None if est_nw is None else est_nw / 1e6,
            photodiode_mw=None if pd_nw is None else pd_nw / 1e6,
            moving=bool(status is not None and status & FILTER_STATUS_MOVING_MASK),
            emission_on=None if emission is None else emission == 3,
            power_mode=None if mode is None else FILTER_POWER_MODES.get(mode, str(mode)),
            watchdog_s=watchdog,
            shutter=shutter,
            picker_ratio=ratio,
            interlock_raw=interlock,
        )

    def _set_emission(self, on: bool) -> SuperKFilterState:
        if not self.is_open:
            raise RuntimeError("SuperK link is not open.")
        self._write("registerWriteU8", MAIN_MODULE, 0x30, 3 if on else 0, -1)
        # Emission takes a moment to switch (intermediate states while ramping).
        deadline = time.monotonic() + 5.0
        while True:
            time.sleep(0.2)
            state = self._read_state()
            if state.emission_on == on or time.monotonic() > deadline:
                break
        if state.emission_on != on:
            hint = " Check the interlock." if (on and state.interlock_ok is False) else \
                " (interlock open, or the key switch off?)"
            raise RuntimeError(f"The SuperK did not turn emission {'on' if on else 'off'}.{hint}")
        return state

    def _set_shutter(self, open_: bool) -> SuperKFilterState:
        if not self.is_open:
            raise RuntimeError("SuperK link is not open.")
        self._write("registerWriteU8", FILTER_MODULE, 0x30, 1 if open_ else 0, -1)
        deadline = time.monotonic() + 3.0
        while True:
            time.sleep(0.15)
            state = self._read_state()
            if state.shutter == (1 if open_ else 0) or time.monotonic() > deadline:
                break
        if state.shutter != (1 if open_ else 0):
            raise RuntimeError(f"The shutter did not {'open' if open_ else 'close'} (it reads {state.shutter}).")
        return state

    def _set_power(self, power_mw: float) -> SuperKFilterState:
        if not self.is_open:
            raise RuntimeError("SuperK link is not open.")
        self._write("registerWriteU32", FILTER_MODULE, 0x32, int(round(power_mw * 1e6)), 4)
        time.sleep(0.05)
        state = self._read_state()
        if state.power_setpoint_mw is None or abs(state.power_setpoint_mw - power_mw) > max(1e-5, 0.001 * power_mw):
            raise RuntimeError(f"The SuperK kept {state.power_setpoint_mw} mW after being set to {power_mw:.6g} mW "
                               "(outside its allowed range?).")
        return state

    def _set_picker_ratio(self, ratio: int) -> SuperKFilterState:
        if not self.is_open:
            raise RuntimeError("SuperK link is not open.")
        if ratio < 1:
            raise ValueError("pulse picker ratio must be 1 or more")
        self._write("registerWriteU16", MAIN_MODULE, 0x34, ratio, -1)
        # The new ratio can take a second or two to read back (TQLM 2026-12-03: a 0.1 s
        # read-back reported the old ratio although the change went through).
        deadline = time.monotonic() + 4.0
        while True:
            time.sleep(0.2)
            state = self._read_state()
            if state.picker_ratio == ratio or time.monotonic() > deadline:
                break
        if state.picker_ratio != ratio:
            raise RuntimeError(f"The SuperK kept pulse picker ratio {state.picker_ratio} after being set to {ratio} "
                               "(no pulse picker, or not allowed?).")
        return state

    def _set_filter(self, center_nm: float, bandwidth_nm: float, power_mw: Optional[float]) -> SuperKFilterState:
        if not self.is_open:
            raise RuntimeError("SuperK link is not open.")
        self._write("registerWriteU16", FILTER_MODULE, 0x32, int(round(center_nm * 10)), 0)
        self._write("registerWriteU16", FILTER_MODULE, 0x32, int(round(bandwidth_nm * 10)), 2)
        if power_mw is not None:
            self._write("registerWriteU32", FILTER_MODULE, 0x32, int(round(power_mw * 1e6)), 4)
        time.sleep(0.05)
        state = self._read_state()
        if abs(state.center_nm - center_nm) > 0.15 or abs(state.bandwidth_nm - bandwidth_nm) > 0.15:
            raise RuntimeError(
                f"SuperK read back {state.center_nm:g} nm / {state.bandwidth_nm:g} nm after setting "
                f"{center_nm:g} / {bandwidth_nm:g}. Check the register map."
            )
        # The SuperK silently ignores a power setpoint outside its allowed range (0 mW, for one,
        # leaves the old setpoint in place), so check it took rather than record the wrong power.
        if power_mw is not None and (state.power_setpoint_mw is None or
                                     abs(state.power_setpoint_mw - power_mw) > max(1e-5, 0.001 * power_mw)):
            raise RuntimeError(
                f"The SuperK kept {state.power_setpoint_mw} mW after being set to {power_mw:.6g} mW "
                "(outside its allowed range?)."
            )
        return state


class SimulatedSuperKFilterControl(SuperKFilterControl):
    """Stand-in without hardware (settings: "superk": {"laser_ip": "SIM"})."""

    def __init__(self, connection: Optional[dict] = None) -> None:
        super().__init__(connection)
        self._s = SuperKFilterState(700.0, 10.0, 1.0, 8.0, 1.0, False, False, "Active", 10,
                                    shutter=0, picker_ratio=1, interlock_raw=2)
        self._move_until = 0.0

    def _open(self) -> SuperKFilterState:
        self.is_open = True
        return self._read_state()

    def _close(self) -> None:
        self.is_open = False

    def _read_state(self) -> SuperKFilterState:
        import dataclasses

        self._s.moving = time.monotonic() < self._move_until
        self._s.est_max_mw = 10.5 - abs(self._s.center_nm - 800) / 100
        return dataclasses.replace(self._s)

    def _set_emission(self, on):
        time.sleep(1.0)  # ramps up
        self._s.emission_on = bool(on)
        return self._read_state()

    def _set_shutter(self, open_):
        self._s.shutter = 1 if open_ else 0
        return self._read_state()

    def _set_power(self, power_mw):
        self._s.power_setpoint_mw = self._s.photodiode_mw = power_mw
        return self._read_state()

    def _set_picker_ratio(self, ratio):
        self._s.picker_ratio = int(ratio)
        return self._read_state()

    def _set_filter(self, center_nm, bandwidth_nm, power_mw):
        self._s.center_nm, self._s.bandwidth_nm = round(center_nm, 1), round(bandwidth_nm, 1)
        if power_mw is not None:
            self._s.power_setpoint_mw = self._s.photodiode_mw = power_mw
        self._move_until = time.monotonic() + 0.5
        return self._read_state()


def _selftest() -> None:
    """
    python -m qt3utils.applications.qt3power.superk                 read the filter state only
    python -m qt3utils.applications.qt3power.superk 700 10 2.0      set 700 nm, 10 nm wide, 2.0 mW, read back
                                                                    for 10 s, then restore the original settings
    Emission is never touched. Close NKT CONTROL's Ethernet link first.
    """
    import sys

    from qt3utils.applications.qt3power.calibration import load_settings

    conn = dict(DEFAULT_CONNECTION)
    conn.update(load_settings().get("superk", {}))
    print("Connecting:", conn)
    ctl = SuperKFilterControl(conn)
    orig = ctl.open().result()
    print("Now:", orig)
    if len(sys.argv) >= 4:
        center, bw, p = (float(x) for x in sys.argv[1:4])
        try:
            print(f"Setting {center:g} nm, {bw:g} nm wide, {p:g} mW ...")
            st = ctl.set_filter(center, bw, p).result()
            for _ in range(10):
                print(f"  {st.center_nm:g} nm, {st.bandwidth_nm:g} nm, set {st.power_setpoint_mw} mW, "
                      f"max {st.est_max_mw} mW, monitor {st.photodiode_mw} mW, moving {st.moving}")
                time.sleep(1)
                st = ctl.read_state().result()
        finally:
            print("Restoring:", orig.center_nm, orig.bandwidth_nm, orig.power_setpoint_mw)
            ctl.set_filter(orig.center_nm, orig.bandwidth_nm, orig.power_setpoint_mw).result()
    ctl.close().result()
    print("Closed (emission untouched).")


if __name__ == "__main__":
    _selftest()
