"""
One USB joystick shared by the XY micrometer box and the piezo Stage section.

Each of them has a "Joystick" toggle. Turning one on gives it the stick and
turns the other off, so only one ever has control. While someone has it, the
stick is read every poll_ms on the Tk thread (winmm calls take microseconds)
and the owner gets the tilt as -1..1 per direction (dead zone removed,
squared so small tilts are fine), the fine button, and the speed from the
+/- lever (0 = slowest at "-", 1 = fastest at "+").

At launch (launch(), called once the panels exist) the stick goes to the
XY micrometers, unless the last choice was made less than 2 hours ago
(RESTORE_WITHIN_S, as for the window and piezo state): then it goes back to
whoever had it, the piezos or nobody. The choice is kept in
~/.qt3utils/qt3microscope_joystick_<setup>.json.

Profile (hardware: joystick:), axis names as the check tool shows them
(python -m qt3utils.hardware.joystick):

    joystick:
      name: ""              # part of the joystick's name, if there are several
      x_axis: x             # stick left/right
      y_axis: y             # stick forward/back (forward reads negative)
      twist_axis: r         # twist (Z for the piezos)
      speed_axis: z         # the +/- lever
      invert_speed: true    # the lever reads negative toward "+"
      deadzone: 0.15
      fine_button: 1        # trigger: moves 1/10 as big while held
      slowest: 0.05         # speed factor at "-" (1 at "+"), log scale between
      poll_ms: 50
"""

import json
import logging
import os
import time

logger = logging.getLogger(__name__)

STATE_DIR = os.path.join(os.path.expanduser("~"), ".qt3utils")
RESTORE_WITHIN_S = 2 * 3600
DEFAULT_OWNER = "micrometers"


class JoystickControl:
    def __init__(self, tk_widget, cfg, setup="default"):
        self.w = tk_widget
        self.cfg = dict(cfg or {})
        self.state_path = os.path.join(STATE_DIR, f"qt3microscope_joystick_{setup}.json")
        self.js = None
        self.owner = None
        self.owners = {}   # name -> (on_tick(tilt dict, fine, speed), on_release(reason))
        self.speed = None
        self._polling = False

    def register(self, name, on_tick, on_release, activate=None):
        """activate(): tick the panel's toggle and take the stick quietly (launch)."""
        self.owners[name] = (on_tick, on_release)
        if activate is not None:
            self._activators = getattr(self, "_activators", {})
            self._activators[name] = activate

    def launch(self):
        """Give the stick to its owner at startup (see the module docstring)."""
        owner = DEFAULT_OWNER
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if 0 <= time.time() - float(saved["time"]) <= RESTORE_WITHIN_S:
                owner = saved.get("owner")
        except (OSError, ValueError, KeyError, TypeError):
            pass
        act = getattr(self, "_activators", {}).get(owner)
        if act is not None:
            act()

    def _save(self):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump({"owner": self.owner, "time": time.time()}, f)
        except OSError as e:
            logger.warning("could not save the joystick choice: %r", e)

    # ----- taking and releasing -----
    def take(self, name):
        """Give the stick to name. Returns "" or the reason it couldn't."""
        if self.js is None:
            try:
                from qt3utils.hardware.joystick import Joystick
                self.js = Joystick.find(self.cfg.get("name") or None)
            except Exception as e:
                logger.warning("joystick: %r", e)
                self.js = None
            if self.js is None:
                return "No joystick found. Is it plugged in and listed in joy.cpl?"
        old, self.owner = self.owner, name
        if old and old != name:
            self.owners[old][1]("the other panel took the joystick")
        logger.info("joystick %s: control to %s", self.js.name, name)
        self._save()
        if not self._polling:
            self._polling = True
            self.w.after(self.poll_ms, self._poll)
        return ""

    def release(self, name):
        if self.owner == name:
            self.owner = None
            self._save()

    @property
    def poll_ms(self):
        return int(self.cfg.get("poll_ms", 50))

    # ----- reading -----
    def tilt(self, state):
        """{'x', 'y', 'twist'} in -1..1 as Windows reports them, dead zone
        removed and squared (sign kept)."""
        c = self.cfg
        dead = float(c.get("deadzone", 0.15))
        out = {}
        for key, axis in (("x", c.get("x_axis", "x")), ("y", c.get("y_axis", "y")),
                          ("twist", c.get("twist_axis", "r"))):
            v = float(state.axes.get(axis, 0.0))
            mag = 0.0 if abs(v) < dead else (abs(v) - dead) / (1.0 - dead)
            out[key] = (mag ** 2) * (1.0 if v > 0 else -1.0) if mag else 0.0
        return out

    def speed_factor(self, state):
        """Speed from the +/- lever: `slowest` at "-", 1 at "+"."""
        c = self.cfg
        v = float(state.axes.get(c.get("speed_axis", "z"), 1.0 if not c.get("invert_speed", True) else -1.0))
        if c.get("invert_speed", True):
            v = -v
        lever = (v + 1.0) / 2.0  # 0 at "-", 1 at "+"
        slowest = float(c.get("slowest", 0.05))
        return slowest ** (1.0 - lever)

    def _poll(self):
        if self.owner is None:
            self._polling = False
            return
        try:
            state = self.js.read()
        except Exception as e:
            logger.warning("joystick read failed: %r", e)
            state = None
        if state is None:
            owner, self.owner, self.js = self.owner, None, None
            self._polling = False
            self.owners[owner][1]("joystick unplugged")
            return
        self.speed = self.speed_factor(state)
        fine = int(self.cfg.get("fine_button", 1)) in state.buttons
        try:
            self.owners[self.owner][0](self.tilt(state), fine, self.speed)
        except Exception:
            logger.exception("joystick handler failed")
        self.w.after(self.poll_ms, self._poll)
