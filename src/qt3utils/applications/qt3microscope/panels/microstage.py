"""
XY micrometers box (TQLM): the MCL MicroDrive stage, formerly qt3move's
microstage controls, always on screen beside the scope.

Lock: one click toggles it. While locked, Set, the step arrows, arrow keys,
Home and Center are grayed out, and every move is refused where the stage is
driven (move()), not only in the buttons, with "Microstage locked" in the
log. The readout keeps updating.

Cryostat mode (TQLM, profile microstage: cryostat:): the objective dips into
the cryostat lid's recess, so moves are kept inside a circle around the
recess's axis whose radius depends on the tip depth (cryostat.py). Each
Unlock asks for the Z micrometer reading; "Z..." changes it while unlocked.
Home is only allowed with the objective above the cryostat top. "Cryostat
center" goes to the recess axis. Moves are routed so they never leave the circle.

Joystick (profile hardware: joystick:, shared with the piezo Stage section
through joystick_control.py): with "Joystick" ticked, tilting the stick makes
small repeated moves, bigger the further it's tilted and the further the +/-
lever is toward "+"; holding the trigger divides them by 10. Every joystick
move goes through the same Lock and cryostat checks as the buttons, so the
Lock is what keeps it from moving by accident. On by default at launch
(joystick_control.py); ticking it here turns off the piezos' toggle.

The stage has no encoders: it keeps its position by counting steps from the
homed corner. The last position, whether it was homed, and the Lock state
are saved to ~/.qt3utils/qt3microscope_microstage_<setup>.json after every
move and restored at startup, so the stage opens as it was left. The first
launch starts locked and not homed.

Directions follow qt3move: Left (◀) is +X, Right (▶) is -X, Up (▲) is +Y.
Arrow keys only act while "Arrow keys" is ticked and the box has keyboard
focus (click anywhere in the box), so typing elsewhere never moves it.
"""

import datetime
import importlib
import json
import logging
import os
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import AMBER, GRAY, GREEN, ORANGE, RED, ToolTip
from qt3utils.applications.qt3microscope.theme import C

logger = logging.getLogger(__name__)

STATE_DIR = os.path.join(os.path.expanduser("~"), ".qt3utils")
KEYS = {"Left": ("x", 1), "Right": ("x", -1), "Up": ("y", 1), "Down": ("y", -1)}
TYPING_CLASSES = {"Entry", "TEntry", "Spinbox", "TSpinbox", "Text", "TCombobox"}


class MicrostagePanel(ttk.Frame):
    def __init__(self, parent, hub, cfg, setup="TQLM", scale=1.0, set_status=None):
        # Status chip "Micrometers": X Y in mm, like the piezo chip.
        self.set_status = set_status or (lambda value, color: None)
        self.jc = getattr(hub, "joystick", None)
        super().__init__(parent, padding=(10, 4), relief="solid", borderwidth=1, takefocus=1)
        self.owns_arrow_keys = True  # the piezo stage leaves arrow keys alone while this has focus
        self.worker = hub.worker("microstage")
        self.cfg = cfg or {}
        self.limits = dict(self.cfg.get("limits") or {})
        self.state_path = os.path.join(STATE_DIR, f"qt3microscope_microstage_{setup}.json")
        self.stage = None
        self.homed = False
        self.busy = False
        self.position = (None, None)
        self._closing = False
        self._warned_unhomed = False
        saved = self._load()
        self.locked = bool(saved.get("locked", True))  # first launch: locked
        self._saved = saved
        # Cryostat mode: only offered when the profile describes the cryostat.
        self.cryo = None
        if self.cfg.get("cryostat"):
            from qt3utils.applications.qt3microscope.cryostat import Cryostat
            self.cryo = Cryostat(self.cfg["cryostat"])
        self.cryo_on = bool(saved.get("cryostat", False)) and self.cryo is not None
        self.z_reading = saved.get("z_reading")
        self.cryo_radius = None   # µm around the recess axis; None: no circle
        if self.cryo_on:
            self.locked = True    # the Z reading is asked again at Unlock

        self.scale = scale
        self._build()
        self._refresh()
        self.bind("<Button-1>", lambda e: self.focus_set(), add="+")
        self.after(200, self._bind_keys)
        hub.on_close(self.close)
        self._connect()

    # -- layout --------------------------------------------------------------
    def _build(self):
        """Simplified 2026-12-02: on screen are the title, the joystick chip,
        Lock and the X/Y position. Set, steps, Home/Center, arrow keys and
        cryostat mode are behind the ⚙. Connect shows only after a failed
        connection; the note under the position shows only for a warning or
        an unhomed stage (the rest is the position's tooltip)."""
        scale = self.scale
        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text="XY micrometers", font=("TkDefaultFont", 10, "bold")).pack(side="left")
        self.gear_btn = tk.Button(top, text="⚙", width=2, padx=0, pady=0, bd=1, relief="flat",
                                  cursor="hand2", command=self.toggle_settings)
        self.gear_btn.pack(side="left", padx=(6, 0))
        ToolTip(self.gear_btn, "Show or hide Set, steps, Home, arrow keys and cryostat mode")
        self.lock_btn = tk.Button(top, width=10, command=self.toggle_lock, font=("TkDefaultFont", 9, "bold"))
        self.lock_btn.pack(side="right")
        # Shown only when the stage could not be connected.
        self.connect_btn = ttk.Button(top, text="Connect", width=8, command=self._connect)
        self.state_lbl = tk.Label(top, text="Connecting...", fg=GRAY)
        self.state_lbl.pack(side="right", padx=8)
        self.js_cfg = dict(self.cfg.get("joystick") or {})  # micrometer step sizes
        self.js_chip = None
        if self.jc is not None:
            # One chip for the joystick: click to give it to the micrometers,
            # then the piezos, then nobody.
            self.js_chip = tk.Button(top, text="Joystick: off", padx=6, pady=0, bd=1, relief="groove",
                                     cursor="hand2", font=("TkDefaultFont", 8), command=self._js_cycle)
            self.js_chip.pack(side="right", padx=(6, 0))
            ToolTip(self.js_chip, "Who the USB joystick moves. Click: micrometers, then piezos (twist = Z), "
                                  "then off.")

        pos = ttk.Frame(self)
        pos.pack(fill="x", pady=(4, 0))
        self.readouts, self.entries = {}, {}
        for col, axis in enumerate(("x", "y")):
            ttk.Label(pos, text=axis.upper(), width=2).grid(row=0, column=3 * col, sticky="w",
                                                            padx=(0 if col == 0 else 12, 0))
            ro = ttk.Label(pos, text="—", width=10, relief="sunken", anchor="e")
            ro.grid(row=0, column=3 * col + 1, padx=2, pady=1)
            ttk.Label(pos, text="µm").grid(row=0, column=3 * col + 2)
            self.readouts[axis] = ro
            ToolTip(ro, lambda: self._info_text())

        # ---- behind the ⚙ ----
        self.settings = ttk.LabelFrame(self, text="Settings", padding=(6, 2, 6, 6))
        self._settings_shown = False
        self.move_widgets = []
        grid = ttk.Frame(self.settings)
        grid.pack(fill="x")
        for col, axis in enumerate(("x", "y")):
            ttk.Label(grid, text=f"Set {axis.upper()}").grid(row=0, column=3 * col, sticky="w",
                                                             padx=(0 if col == 0 else 12, 0))
            e = ttk.Entry(grid, width=9)
            e.grid(row=0, column=3 * col + 1, padx=4)
            e.bind("<Return>", lambda ev, a=axis: self.set_axis(a))
            b = ttk.Button(grid, text="Set", width=5, command=lambda a=axis: self.set_axis(a))
            b.grid(row=0, column=3 * col + 2)
            self.entries[axis] = e
            self.move_widgets += [e, b]

        steps = ttk.Frame(self.settings)
        steps.pack(fill="x", pady=(4, 0))
        ttk.Label(steps, text="Step (µm)").pack(side="left")
        self.step_e = ttk.Entry(steps, width=7)
        self.step_e.insert(0, str(self.cfg.get("step", 10)))
        self.step_e.pack(side="left", padx=4)
        self.move_widgets.append(self.step_e)
        for text, axis, sign in (("◀", "x", 1), ("▲", "y", 1), ("▼", "y", -1), ("▶", "x", -1)):
            b = ttk.Button(steps, text=text, width=3, command=lambda a=axis, s=sign: self.step(a, s))
            b.pack(side="left", padx=1)
            self.move_widgets.append(b)
        goto_row = ttk.Frame(self.settings)
        goto_row.pack(fill="x", pady=(4, 0))
        self.home_btn = ttk.Button(goto_row, text="Home", width=6, command=self.home)
        self.home_btn.pack(side="left", padx=(0, 1))
        self.center_btn = ttk.Button(goto_row, text="Center", width=7, command=self.center)
        self.center_btn.pack(side="left", padx=1)
        self.move_widgets += [self.home_btn, self.center_btn]
        self.cryo_center_btn = None
        if self.cryo is not None:
            # Goes to the cryostat recess axis (works in or out of cryostat mode).
            self.cryo_center_btn = ttk.Button(goto_row, text="Cryostat center", command=self.cryo_center)
            self.cryo_center_btn.pack(side="left", padx=1)
            self.move_widgets.append(self.cryo_center_btn)

        bottom = ttk.Frame(self.settings)
        bottom.pack(fill="x", pady=(4, 0))
        self.keys_var = tk.BooleanVar(value=False)
        self.keys_chk = ttk.Checkbutton(bottom, text="Arrow keys", variable=self.keys_var)
        self.keys_chk.pack(side="left")
        self.move_widgets.append(self.keys_chk)
        if self.jc is not None:
            # The chip in the top row sets this; kept for the joystick hand-over.
            self.js_var = tk.BooleanVar(value=False)  # set at launch by joystick_control
            self.jc.register("micrometers", self._js_tick, self._js_released, self._js_activate)
            self.after(500, self._js_chip_tick)
        if self.cryo is not None:
            self.z_btn = ttk.Button(bottom, text="Z...", width=4, command=self.ask_z)
            self.z_btn.pack(side="right")
            self.cryo_var = tk.BooleanVar(value=self.cryo_on)
            ttk.Checkbutton(bottom, text="Cryostat", variable=self.cryo_var,
                            command=self._cryo_toggled).pack(side="right", padx=(0, 4))
        # Joystick speed, on its own line, only while the joystick is on.
        self.js_speed = ttk.Label(self, foreground=C.muted)
        self._js_speed_txt = None
        self.note = ttk.Label(self, foreground=C.muted, wraplength=int(380 * scale), justify="left")
        self._note_info = ""
        lim = self.limits
        if lim:
            self.limits_text = (f"Limits X {lim.get('x_min', 0):g}–{lim.get('x_max', 0):g}, "
                                f"Y {lim.get('y_min', 0):g}–{lim.get('y_max', 0):g} µm")
        else:
            self.limits_text = ""

    def toggle_settings(self):
        self._settings_shown = not self._settings_shown
        if self._settings_shown:
            self.settings.pack(fill="x", pady=(4, 0), before=self.note if self.note.winfo_manager() else None)
            self.gear_btn.config(relief="sunken")
        else:
            self.settings.pack_forget()
            self.gear_btn.config(relief="flat")

    def _info_text(self):
        parts = [self._note_info, self._cryo_text(), self.limits_text,
                 "Locked: no moves from buttons, arrow keys, joystick or Home." if self.locked else ""]
        return "\n".join(p for p in dict.fromkeys(parts) if p) or "XY micrometer position"

    def _show_note(self, text, color=None, bold=False):
        """The line under the position: only for warnings and an unhomed stage."""
        if not text:
            self.note.pack_forget()
            return
        self.note.configure(text=text, foreground=color or C.muted,
                            font=("TkDefaultFont", 9, "bold") if bold else "TkDefaultFont")
        if not self.note.winfo_manager():
            self.note.pack(anchor="w", pady=(2, 0))

    def _js_cycle(self):
        """Joystick chip: micrometers -> piezos -> off -> micrometers."""
        owner = self.jc.owner
        stage = getattr(self, "piezo_panel", None)
        if owner is None:
            self.js_var.set(True)
            self._js_toggled()
        elif owner == "micrometers" and stage is not None and hasattr(stage, "js_var"):
            stage.js_var.set(True)
            stage._js_toggled()
        else:
            if owner == "piezos" and stage is not None and hasattr(stage, "js_var"):
                stage.js_var.set(False)
                stage._js_toggled()
            elif owner == "micrometers":
                self.js_var.set(False)
                self._js_toggled()
            else:
                self.jc.release(owner)
        self._js_chip_show()

    def _js_chip_show(self):
        if self.js_chip is None:
            return
        owner = self.jc.owner
        text = {"micrometers": "Joystick: Micrometers", "piezos": "Joystick: Piezos"}.get(owner, "Joystick: off")
        if self.js_chip.cget("text") != text:
            on = owner is not None
            self.js_chip.configure(text=text, bg=C.accent if on else C.button,
                                   fg=("#000000" if C.dark else "white") if on else C.text,
                                   activebackground=C.accent if on else C.button)

    def _js_chip_tick(self):
        if self._closing:
            return
        self._js_chip_show()
        self.after(400, self._js_chip_tick)

    def _warn(self, text):
        """A refused move or other problem: shown in bold red so it isn't missed.
        The next normal update (_refresh) puts the note back to gray."""
        self._show_note(text, RED, bold=True)

    def _refresh(self):
        if self.locked:
            self.lock_btn.config(text="Locked", bg=AMBER, activebackground=AMBER,
                                fg="#000000", activeforeground="#000000")  # dark text on amber in both themes
            state = "disabled"
        else:
            self.lock_btn.config(text="Unlocked", bg=C.button, activebackground=C.button,
                                fg=C.text, activeforeground=C.text)
            state = "normal" if (self.stage is not None and not self.busy) else "disabled"
        for w in self.move_widgets:
            w.configure(state=state)
        if state == "normal" and not self.homed:
            self.center_btn.configure(state="disabled")  # needs a homed stage, as in qt3move
            if self.cryo_center_btn is not None:
                self.cryo_center_btn.configure(state="disabled")
        if state == "normal" and self.cryo_on and self.cryo_radius is not None:
            self.home_btn.configure(state="disabled")  # objective is in the recess
            self.center_btn.configure(state="disabled")  # the travel's middle: use Cryostat center
        if self.cryo is not None:
            self.z_btn.configure(state="normal" if (self.cryo_on and not self.locked) else "disabled")
        for axis, val in zip(("x", "y"), self.position):
            self.readouts[axis].configure(text="—" if val is None else f"{val:.1f}")
        if self.position[0] is None or self.stage is None:
            self.set_status("—" if self.stage is None else "?", GRAY)
        else:
            mm = " ".join(f"{v / 1000:.3f}" for v in self.position)
            self.set_status(mm, GREEN if self.homed else ORANGE)  # orange: not homed, so not trusted
        if self.stage is None:
            return
        if self.busy:
            self.state_lbl.configure(text=self.busy, fg=ORANGE)
        elif not self.homed:
            self.state_lbl.configure(text="Not homed", fg=ORANGE)
        else:
            self.state_lbl.configure(text="Ready", fg=GREEN)
        if not self.homed and not self.locked:
            self._show_note("Not homed: press Home (under ⚙) to find (0, 0). Set and Center need it.", ORANGE)
        else:
            self._show_note("")

    def _cryo_text(self):
        if not self.cryo_on:
            return ""
        z = "?" if self.z_reading is None else f"{float(self.z_reading):.2f}"
        if self.cryo_radius is None:
            return f"Cryostat: Z {z}, objective above the top: no circle. Lower it only while locked."
        cx, cy = self.cryo.center
        return (f"Cryostat: Z {z}, moves kept within {self.cryo_radius / 1000:.2f} mm of "
                f"({cx:.0f}, {cy:.0f}) µm. Home and Center are off. Press Z... after changing Z.")

    def summary_text(self):
        x, y = self.position
        where = "—" if x is None else f"{x:.0f}, {y:.0f} µm"
        return f"XY {where}  " + ("Locked" if self.locked else "Unlocked")

    # -- saved state -----------------------------------------------------------
    def _load(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        x, y = self.position
        data = {"locked": self.locked, "homed": self.homed, "x_um": x, "y_um": y,
                "cryostat": self.cryo_on, "z_reading": self.z_reading,
                "saved_at": datetime.datetime.now().isoformat(timespec="seconds")}
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, self.state_path)
        except OSError as e:
            logger.warning("could not save the microstage state: %r", e)

    # -- hardware (jobs run on the microstage worker) ---------------------------
    def _connect(self):
        saved = self._saved
        self.connect_btn.pack_forget()
        self.state_lbl.configure(text="Connecting...", fg=GRAY)

        def job():
            mod = importlib.import_module(self.cfg.get(
                "import_path", "qt3utils.applications.qt3move.microstage.encoderless_wrapper"))
            conf = dict(self.limits)
            conf["velocity"] = float(self.cfg.get("velocity", 0.5))
            stage = getattr(mod, self.cfg.get("class_name", "EncoderlessMicrostage"))(conf)
            restored = False
            if saved.get("homed") and saved.get("x_um") is not None and saved.get("y_um") is not None:
                stage.set_position(float(saved["x_um"]), float(saved["y_um"]))
                restored = True
            return stage, restored, stage.get_position()

        self.worker.submit("microstage connect", job, self._connected)

    def _connected(self, ok, result):
        if self._closing:
            return
        if not ok:
            self.state_lbl.configure(text="Not connected", fg=RED)
            text = f"Could not connect: {result}"
            if "-8" in str(result) or "Invalid Handle" in str(result):
                # MCL_InitHandle found no free Micro-Drive: another program has it.
                text = ("Could not connect: the stage is in use or unplugged. Close qt3move "
                        "(and any other QT3 Microscope), then press Connect.")
            self._warn(text)
            self.connect_btn.pack(side="right", padx=4, before=self.state_lbl)
            logger.warning("XY micrometers: could not connect: %r", result)
            return
        self.stage, restored, pos = result
        self.homed = restored
        self.position = pos
        self._refresh()
        if restored:
            print(f"XY micrometers: position ({pos[0]:.1f}, {pos[1]:.1f}) µm restored from "
                  f"{self._saved.get('saved_at', 'the last session')}. Press Home if the stage was moved since.")

    def move(self, label, fn):
        """Every move goes through here, so the Lock holds whatever asks for it."""
        if self.locked:
            print("Microstage locked: move refused.")
            self._warn("Microstage locked: unlock to move.")
            return False
        if self.stage is None or self.busy:
            return False
        self.busy = label
        self._refresh()

        def job():
            fn(self.stage)
            return self.stage.get_position()

        self.worker.submit(f"microstage {label}", job, self._moved)
        return True

    def _moved(self, ok, result):
        if self._closing:
            return
        homing = self.busy == "Homing..."
        self.busy = False
        if ok:
            self.position = result
            if homing:
                self.homed = True
        else:
            self._warn(f"Move failed: {result}")
        self._save()
        self._refresh()
        if not ok:
            self._warn(f"Move failed: {result}")

    # -- actions -------------------------------------------------------------------
    def toggle_lock(self):
        if self.locked and self.cryo_on:
            if not self.ask_z(unlocking=True):
                return  # stays locked
        self.locked = not self.locked
        self._save()
        self._refresh()

    # -- cryostat mode ---------------------------------------------------------------
    def _cryo_toggled(self):
        self.cryo_on = bool(self.cryo_var.get())
        self.cryo_radius = None
        if self.cryo_on:
            self.locked = True  # unlocking asks for the Z reading
            print("XY micrometers: cryostat mode on. Unlock asks for the Z micrometer reading.")
        else:
            print("XY micrometers: cryostat mode off: only the rectangular limits apply.")
        self._save()
        self._refresh()

    def ask_z(self, unlocking=False):
        """Ask for the Z micrometer reading and set the circle. Returns False
        (and leaves the stage locked) if there is no safe room to move."""
        cryo = self.cryo
        reading = ZDialog.ask(self, cryo, self.z_reading)
        if reading is None:
            return False
        radius = cryo.radius_um(reading)
        self.z_reading = reading
        if radius is not None and radius <= 0:
            self.cryo_radius = None
            self.locked = True
            self._save()
            self._refresh()
            self._warn(f"Cryostat: at Z {reading:.2f} the objective is too deep to move "
                                     "safely in X/Y. Raise it, then Unlock again.")
            return False
        if radius is not None and self.position[0] is not None \
                and not cryo.inside(*self.position, radius):
            self.cryo_radius = None
            self.locked = True
            self._save()
            self._refresh()
            self._warn(f"Cryostat: the stage is outside the {radius / 1000:.2f} mm circle "
                                     "for this Z. Check the objective and the position (Home with "
                                     "the objective raised), then Unlock again.")
            return False
        self.cryo_radius = radius
        print(f"XY micrometers: cryostat Z {reading:.2f}: "
              + ("no circle (objective above the top)." if radius is None
                 else f"moves kept within {radius / 1000:.2f} mm of the recess axis."))
        self._save()
        self._refresh()
        return True

    def goto(self, x, y, label="Moving...", quiet=False):
        """Every move to a position goes through here, so cryostat mode can
        refuse or route it."""
        if not (self.cryo_on and self.cryo_radius is not None):
            return self.move(label, lambda st: st.move_to(x, y))
        if not self.homed:
            self._warn("Cryostat: the position isn't known (not homed), so no moves.")
            return False
        lim = self.limits
        x = max(float(lim.get("x_min", -1e9)), min(float(lim.get("x_max", 1e9)), x))
        y = max(float(lim.get("y_min", -1e9)), min(float(lim.get("y_max", 1e9)), y))
        path = self.cryo.path(self.position, (x, y), self.cryo_radius)
        if path is None:
            self._warn(f"Cryostat: ({x:.0f}, {y:.0f}) µm is outside the "
                                     f"{self.cryo_radius / 1000:.2f} mm circle: move refused.")
            if not quiet:
                print("XY micrometers: move refused, outside the cryostat circle.")
            return False

        def walk(st):
            for px, py in path:
                st.move_to(px, py)
        return self.move(label, walk)

    def _step_size(self):
        try:
            return abs(float(self.step_e.get()))
        except ValueError:
            self._warn("Step must be a number.")
            return None

    def step(self, axis, sign):
        d = self._step_size()
        if d is None or self.position[0] is None:
            return
        if not self.homed and not self._warned_unhomed:
            self._warned_unhomed = True
            print("XY micrometers: stepping before Home; the limits are only meaningful once homed.")
        x, y = self.position
        if axis == "x":
            x += sign * d
        else:
            y += sign * d
        self.goto(x, y)

    def set_axis(self, axis):
        if not self.homed:
            self._warn("Press Home first: Set needs a homed stage.")
            return
        try:
            target = float(self.entries[axis].get())
        except ValueError:
            self._warn("Type a position in µm.")
            return
        x, y = self.position
        if axis == "x":
            x = target
        else:
            y = target
        self.goto(x, y)

    def home(self):
        if self.cryo_on and self.cryo_radius is not None:
            self._warn("Cryostat: Home drives to the far corner. Raise the objective "
                                     "above the cryostat top and enter that Z first.")
            return
        self.move("Homing...", lambda st: st.find_home())

    def center(self):
        if not self.homed:
            return
        lim = self.limits
        cx = (float(lim.get("x_min", 0)) + float(lim.get("x_max", 12000))) / 2
        cy = (float(lim.get("y_min", 0)) + float(lim.get("y_max", 12000))) / 2
        self.move("Moving...", lambda st: st.move_to(cx, cy))

    def cryo_center(self):
        """Move to the cryostat recess axis (profile cryostat: center_um)."""
        if self.homed and self.cryo is not None:
            self.goto(*self.cryo.center)

    # -- joystick ----------------------------------------------------------------
    def _js_activate(self):
        """At launch: the stick was last given here (or this is the default)."""
        self.js_var.set(True)
        self._js_toggled(quiet=True)

    def _js_toggled(self, quiet=False):
        if not self.js_var.get():
            self.jc.release("micrometers")
            self._js_speed_show(None)
            return
        why = self.jc.take("micrometers")
        if why:
            self.js_var.set(False)
            if quiet:
                logger.info("XY micrometers: joystick not started: %s", why)
            else:
                self._warn(why)
            return
        self._js_refused = False
        print("XY micrometers: joystick on.")

    def _js_speed_show(self, um_s):
        """'Joystick speed: up to 120 µm/s' under the controls, or hidden (None)."""
        txt = None if um_s is None else f"Joystick speed: up to {um_s:.0f} µm/s (+/− lever)"
        if txt == self._js_speed_txt:
            return
        self._js_speed_txt = txt
        if txt is None:
            self.js_speed.pack_forget()
        else:
            self.js_speed.configure(text=txt)
            if not self.js_speed.winfo_ismapped():
                self.js_speed.pack(anchor="w")

    def _js_released(self, reason):
        self.js_var.set(False)
        self._js_speed_show(None)
        if "unplugged" in reason:
            self._warn("Joystick unplugged: turned off.")

    def _js_tick(self, tilt, fine, speed):
        """Tilt sets a speed (µm/s); the distance it covers while the stage is
        busy with the previous move is added up and sent as the next move."""
        self._js_speed_show(float(self.js_cfg.get("max_speed_um_s", 300.0)) * speed)
        c = self.js_cfg
        # Stick left reads -x and is ◀ (+X); forward reads -y and is ▲ (+Y).
        vx = -tilt["x"] if c.get("invert_x", True) else tilt["x"]
        vy = -tilt["y"] if c.get("invert_y", True) else tilt["y"]
        if vx == 0 and vy == 0:
            self._js_refused = False
            self._js_acc = [0.0, 0.0]  # stick let go: stop, don't finish what built up
            self._js_t = time.monotonic()
            return
        if self.locked:
            if not self._js_refused:
                self._warn("Microstage locked: unlock to move with the joystick.")
                self._js_refused = True
            return
        if self.stage is None or self.position[0] is None:
            return
        rate = float(c.get("max_speed_um_s", 300.0)) * speed / (10.0 if fine else 1.0)
        now = time.monotonic()
        dt = min(0.2, max(0.0, now - getattr(self, "_js_t", now - self.jc.poll_ms / 1000.0)))
        self._js_t = now
        cap = rate * float(c.get("max_lag_s", 0.5))  # never more than this much in hand
        acc = getattr(self, "_js_acc", [0.0, 0.0])
        acc = [max(-cap, min(cap, a + v * rate * dt)) for a, v in zip(acc, (vx, vy))]
        self._js_acc = acc
        if self.busy or max(abs(a) for a in acc) < float(c.get("min_step_um", 0.5)):
            return
        vec = tuple(acc)
        x, y = self.position
        if self.cryo_on and self.cryo_radius is not None:
            # Near the circle's edge, shorten the step so the stage creeps up to it.
            for f in (1.0, 0.5, 0.25, 0.1, 0.05):
                if self.cryo.path((x, y), (x + vec[0] * f, y + vec[1] * f), self.cryo_radius):
                    vec = (vec[0] * f, vec[1] * f)
                    break
        self._js_acc = [0.0, 0.0]
        if not self.goto(x + vec[0], y + vec[1], quiet=True):
            self._js_refused = True

    # -- arrow keys ------------------------------------------------------------------
    def _bind_keys(self):
        top = self.winfo_toplevel()
        for key in KEYS:
            top.bind(f"<KeyPress-{key}>", self._on_key, add="+")

    def _on_key(self, event):
        if not self.keys_var.get() or self.locked:
            return
        if event.widget.winfo_class() in TYPING_CLASSES:
            return
        focus = self.focus_get()
        if focus is None or not str(focus).startswith(str(self)):
            return  # only while this box has keyboard focus
        axis, sign = KEYS[event.keysym]
        self.step(axis, sign)

    def close(self):
        self._closing = True
        self._save()
        stage = self.stage
        if stage is not None:
            self.worker.submit("microstage close", stage.close)


class ZDialog:
    """Small modal box: 'Z micrometer reading?' with the last value filled in."""

    @staticmethod
    def ask(parent, cryo, last):
        top = tk.Toplevel(parent)
        top.title("Cryostat: Z micrometer")
        top.transient(parent.winfo_toplevel())
        top.resizable(False, False)
        frm = ttk.Frame(top, padding=12)
        frm.pack(fill="both")
        ttk.Label(frm, text="Z micrometer reading (mm):", font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=0, sticky="w")
        var = tk.StringVar(value="" if last is None else f"{float(last):.2f}")
        e = ttk.Entry(frm, textvariable=var, width=8)
        e.grid(row=0, column=1, padx=6)
        safe = cryo.z_top - cryo.max_safe_depth() if cryo.z_sign < 0 else None
        lines = [f"{cryo.z_top:g} = tip level with the cryostat top (no limit at or above it).",
                 "Below the scale (past 0)? Type 0."]
        if safe is not None and safe > 0:
            lines.append(f"Below about {safe:.1f} the objective is too deep to move in X/Y.")
        ttk.Label(frm, text="\n".join(lines), foreground=C.muted, justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(6, 6))
        msg = ttk.Label(frm, text="", foreground=RED)
        msg.grid(row=2, column=0, columnspan=2, sticky="w")
        result = {}

        def ok(_e=None):
            try:
                v = float(var.get())
            except ValueError:
                msg.configure(text="Type a number, e.g. 2.15")
                return
            if v < 0:
                msg.configure(text="Type 0 if it reads below the scale.")
                return
            result["v"] = v
            top.destroy()

        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="OK", command=ok).pack(side="right")
        ttk.Button(btns, text="Cancel", command=top.destroy).pack(side="right", padx=4)
        e.bind("<Return>", ok)
        top.bind("<Escape>", lambda _e: top.destroy())
        e.focus_set()
        e.select_range(0, "end")
        top.grab_set()
        parent.wait_window(top)
        return result.get("v")
