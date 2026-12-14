"""
USB game controller (e.g. the TQLM's Logitech joystick) read through Windows'
own joystick API (winmm.dll), so nothing has to be installed.

    js = Joystick.find()          # first joystick Windows knows, or None
    state = js.read()             # JoyState(axes={'x': -1..1, 'y': ...}, buttons={1, 3}, name)

Axes are scaled to -1..1 (center 0). For a stick, x is left (-1) to right (+1)
and y is forward (-1) to back (+1), as Windows reports them. The throttle is
usually z (or r/u/v on some sticks).

Check a stick (move it, press buttons, Ctrl+C to stop):
    python -m qt3utils.hardware.joystick
"""

import ctypes
import dataclasses
import sys
import time
from ctypes import wintypes

JOY_RETURNALL = 0xFF
JOYERR_NOERROR = 0
AXES = ("x", "y", "z", "r", "u", "v")


class JOYINFOEX(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("dwXpos", wintypes.DWORD), ("dwYpos", wintypes.DWORD),
                ("dwZpos", wintypes.DWORD), ("dwRpos", wintypes.DWORD),
                ("dwUpos", wintypes.DWORD), ("dwVpos", wintypes.DWORD),
                ("dwButtons", wintypes.DWORD), ("dwButtonNumber", wintypes.DWORD),
                ("dwPOV", wintypes.DWORD), ("dwReserved1", wintypes.DWORD),
                ("dwReserved2", wintypes.DWORD)]


class JOYCAPSW(ctypes.Structure):
    _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD),
                ("szPname", wintypes.WCHAR * 32),
                ("wXmin", wintypes.UINT), ("wXmax", wintypes.UINT),
                ("wYmin", wintypes.UINT), ("wYmax", wintypes.UINT),
                ("wZmin", wintypes.UINT), ("wZmax", wintypes.UINT),
                ("wNumButtons", wintypes.UINT),
                ("wPeriodMin", wintypes.UINT), ("wPeriodMax", wintypes.UINT),
                ("wRmin", wintypes.UINT), ("wRmax", wintypes.UINT),
                ("wUmin", wintypes.UINT), ("wUmax", wintypes.UINT),
                ("wVmin", wintypes.UINT), ("wVmax", wintypes.UINT),
                ("wCaps", wintypes.UINT), ("wMaxAxes", wintypes.UINT),
                ("wNumAxes", wintypes.UINT), ("wMaxButtons", wintypes.UINT),
                ("szRegKey", wintypes.WCHAR * 32), ("szOEMVxD", wintypes.WCHAR * 260)]


@dataclasses.dataclass
class JoyState:
    axes: dict          # name -> -1..1
    buttons: set        # pressed button numbers, from 1
    pov: object = None  # hat angle in degrees, or None when centered


class Joystick:
    def __init__(self, joy_id, winmm=None):
        self.id = joy_id
        self.winmm = winmm or ctypes.WinDLL("winmm")
        caps = JOYCAPSW()
        if self.winmm.joyGetDevCapsW(ctypes.c_size_t(joy_id), ctypes.byref(caps), ctypes.sizeof(caps)) != 0:
            raise OSError(f"no joystick {joy_id}")
        self.name = caps.szPname or f"joystick {joy_id}"
        self.mid, self.pid = caps.wMid, caps.wPid
        self.n_buttons = caps.wNumButtons
        self.n_axes = caps.wNumAxes
        self.ranges = {"x": (caps.wXmin, caps.wXmax), "y": (caps.wYmin, caps.wYmax),
                       "z": (caps.wZmin, caps.wZmax), "r": (caps.wRmin, caps.wRmax),
                       "u": (caps.wUmin, caps.wUmax), "v": (caps.wVmin, caps.wVmax)}
        self._info = JOYINFOEX()
        self._info.dwSize = ctypes.sizeof(JOYINFOEX)
        self._info.dwFlags = JOY_RETURNALL

    @classmethod
    def find(cls, name_contains=None):
        """The first joystick Windows reports (whose name contains
        name_contains, if given), or None. None off Windows."""
        if sys.platform != "win32":
            return None
        winmm = ctypes.WinDLL("winmm")
        info = JOYINFOEX()
        info.dwSize = ctypes.sizeof(JOYINFOEX)
        info.dwFlags = JOY_RETURNALL
        for joy_id in range(min(int(winmm.joyGetNumDevs()), 16)):
            if winmm.joyGetPosEx(joy_id, ctypes.byref(info)) != JOYERR_NOERROR:
                continue  # nothing plugged in at this slot
            try:
                js = cls(joy_id, winmm)
            except OSError:
                continue
            if name_contains and name_contains.lower() not in js.name.lower():
                continue
            return js
        return None

    def read(self):
        """Current state, or None if the joystick was unplugged."""
        info = self._info
        if self.winmm.joyGetPosEx(self.id, ctypes.byref(info)) != JOYERR_NOERROR:
            return None
        raw = {"x": info.dwXpos, "y": info.dwYpos, "z": info.dwZpos,
               "r": info.dwRpos, "u": info.dwUpos, "v": info.dwVpos}
        axes = {}
        for k, v in raw.items():
            lo, hi = self.ranges[k]
            axes[k] = 0.0 if hi <= lo else max(-1.0, min(1.0, 2.0 * (v - lo) / (hi - lo) - 1.0))
        buttons = {i + 1 for i in range(32) if info.dwButtons & (1 << i)}
        pov = None if info.dwPOV in (0xFFFF, 0xFFFFFFFF) else info.dwPOV / 100.0
        return JoyState(axes, buttons, pov)


def main():
    js = Joystick.find()
    if js is None:
        print("No joystick found. Is it plugged in, and listed in joy.cpl (Win+R, joy.cpl)?")
        return
    print(f"{js.name} (id {js.id}, VID {js.mid:04X} PID {js.pid:04X}, "
          f"{js.n_axes} axes, {js.n_buttons} buttons). Ctrl+C to stop.")
    try:
        while True:
            s = js.read()
            if s is None:
                print("\nJoystick unplugged.")
                return
            axes = "  ".join(f"{k} {s.axes[k]:+.2f}" for k in AXES[:max(2, js.n_axes)])
            btn = ",".join(str(b) for b in sorted(s.buttons)) or "-"
            pov = "-" if s.pov is None else f"{s.pov:.0f}"
            print(f"\r{axes}  buttons {btn:<12} hat {pov:<4}", end="", flush=True)
            time.sleep(0.05)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
