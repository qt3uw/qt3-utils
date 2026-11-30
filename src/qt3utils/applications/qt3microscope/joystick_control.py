"""
One USB joystick shared by the XY micrometer box and the piezo Stage section.

Each of them has a "Joystick" toggle. Turning one on gives it the stick and
turns the other off, so only one ever has control. While someone has it, the
stick is read every poll_ms on the Tk thread (winmm calls take microseconds)
and the owner gets the tilt as -1..1 per direction (dead zone removed,
squared so small tilts are fine), the fine button, and the speed from the
+/- lever (0 = slowest at "-", 1 = fastest at "+").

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

import logging

logger = logging.getLogger(__name__)


class JoystickControl:
    def __init__(self, tk_widget, cfg):
        self.w = tk_widget
        self.cfg = dict(cfg or {})
        self.js = None
        self.owner = None
        self.owners = {}   # name -> (on_tick(tilt dict, fine, speed), on_release(reason))
        self.speed = None
        self._polling = False

    def register(self, name, on_tick, on_release):
        self.owners[name] = (on_tick, on_release)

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
        if not self._polling:
            self._polling = True
            self.w.after(self.poll_ms, self._poll)
        return ""

    def release(self, name):
        if self.owner == name:
            self.owner = None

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
