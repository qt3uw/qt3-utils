"""
Flip mirrors panel: TTL flipper mounts on NI-DAQ digital outputs.

Same controls as the standalone qt3mirror app, placed in a drawer section:
Connect, Initialize (sync to UP), All up / All down, a Toggle per mirror
and the preset buttons.

Unlike qt3mirror, the panel connects by itself when the window opens and
puts every line back to the level it had when the window last closed
(remembered in ~/.qt3utils/qt3microscope_flippers.json). With no saved
state yet, it sets every line UP, as qt3mirror's Connect does. Mirror
names, lines and presets come from the profile, in qt3mirror's YAML layout.

Writes run on the hub's DAQ worker. The 0.5 s settle time after each
command is waited out on the window side, so it doesn't hold up the DAQ.
"""

import json
import logging
import os
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, RED, StatusLine, ToolTip
from qt3utils.applications.qt3microscope.theme import C

logger = logging.getLogger(__name__)

SETTLE_MS_AFTER_COMMAND = 500  # as qt3mirror
STATE_PATH = os.path.join(os.path.expanduser("~"), ".qt3utils", "qt3microscope_flippers.json")


def daq_label(line):
    """Name a DO line the way the USB-6343 front panel does: port1/lineN -> PFIN, port2/lineN -> PFI(8+N)."""
    spec = line.strip().strip("/").split("/")
    if len(spec) >= 2 and spec[-2] in ("port1", "port2") and spec[-1].startswith("line"):
        try:
            n = int(spec[-1][4:])
        except ValueError:
            return line
        return f"PFI{n + (8 if spec[-2] == 'port2' else 0)}"
    return "/".join(spec[-2:])  # port0 lines are on the D connector; keep portX/lineY


def load_state(n):
    """Last line levels and action, or (None, "") if there is no usable saved state."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        levels = [bool(x) for x in data["levels"]]
        if len(levels) == n:
            return levels, str(data.get("last_action", ""))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, ""


def save_state(levels, last_action):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"levels": list(levels), "last_action": last_action,
                       "saved": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=2)
    except OSError as e:
        logger.warning("could not save flipper state: %r", e)


class FlippersPanel:
    def __init__(self, section, hub, cfg, set_status=None):
        from qt3utils.applications.qt3mirror.config import load_flipper_config_dict
        self.section = section
        self.hub = hub
        self.worker = hub.worker("daq")
        self.cfg = load_flipper_config_dict(cfg)
        self.set_status = set_status or (lambda value, color: None)
        self.controller = None
        self._busy = False
        self._closing = False
        self._last_action = ""
        # Automatic switching (File > Preferences): mirror index -> level for
        # "camera" and "counter", from the profile's flippers: auto: section.
        self.auto_enabled = lambda: False  # set by the window from the preferences
        self.auto_targets = {}
        names = list(self.cfg.flipper_names)
        for mode, targets in ((cfg.get("auto") or {}).items()):
            try:
                self.auto_targets[mode] = {names.index(n): str(v).lower() in ("up", "true", "1")
                                           for n, v in (targets or {}).items()}
            except ValueError as e:
                logger.warning("flippers auto %s: unknown mirror name (%s)", mode, e)
        self._build(section.body)
        self._update_states()
        hub.flippers = self  # other panels (power) ask for mirror positions
        hub.on_close(self.close)
        if cfg.get("auto_connect", True):
            self.connect()

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        """Simplified 2026-12-02: the mirrors are one row of toggle chips (the
        DAQ line is in each chip's tooltip), then the preset buttons.
        Connect/Disconnect/Initialize and All up/down are behind the ⚙; a
        Reconnect button shows by itself after a failure. Messages go to the
        status bar and Log."""
        gear = self.section.settings()
        top = ttk.Frame(gear)
        top.pack(fill="x")
        self.connect_btn = ttk.Button(top, text="Connect", command=self.connect)
        self.connect_btn.pack(side="left")
        self.disconnect_btn = ttk.Button(top, text="Disconnect", command=self.disconnect)
        self.disconnect_btn.pack(side="left", padx=4)
        self.sync_btn = ttk.Button(top, text="Initialize (sync UP)", command=self.sync_all_up)
        self.sync_btn.pack(side="left")
        allrow = ttk.Frame(gear)
        allrow.pack(fill="x", pady=(4, 0))
        self.all_up_btn = ttk.Button(allrow, text="All up", command=lambda: self._do("All up", "all_up"))
        self.all_up_btn.pack(side="left")
        self.all_down_btn = ttk.Button(allrow, text="All down", command=lambda: self._do("All down", "all_down"))
        self.all_down_btn.pack(side="left", padx=4)

        # Shown only after a failure (connect or a mirror command).
        self.retry_row = ttk.Frame(body)
        ttk.Label(self.retry_row, text="Mirrors not responding", foreground=C.red).pack(side="left")
        ttk.Button(self.retry_row, text="Reconnect", command=self.reconnect).pack(side="right")

        row = ttk.Frame(body)
        row.pack(fill="x")
        self.state_lbls, self.toggle_btns = [], []
        for i, name in enumerate(self.cfg.flipper_names):
            # A tk.Button so it can be colored: green UP, gray DOWN.
            b = tk.Button(row, text=f"{name} —", padx=4, pady=1, bd=1, font=("TkDefaultFont", 9, "bold"),
                          command=lambda i=i, n=name: self._do(f"Toggle {n}", "toggle", i))
            b.pack(side="left", expand=True, fill="x", padx=1)
            b.mirror_name = name
            ToolTip(b, f"{name} on {daq_label(self.cfg.flipper_lines[i])}. Click to flip it.")
            self.state_lbls.append(b)
            self.toggle_btns.append(b)

        pf = ttk.Frame(body)
        pf.pack(fill="x", pady=(6, 0))
        self.preset_btns = []
        for j, pr in enumerate(self.cfg.presets):
            # tk buttons, so the preset the mirrors are in now can be colored.
            b = tk.Button(pf, text=pr.label, command=lambda pr=pr: self._do(pr.label, "apply_partial", pr.targets_dict()))
            b.preset_targets = pr.targets_dict()
            b.preset_label = pr.label
            b.normal_look = {"bg": b.cget("bg"), "fg": b.cget("fg"), "font": b.cget("font"),
                             "activebackground": b.cget("activebackground")}
            b.grid(row=j // 2, column=j % 2, sticky="ew", padx=1, pady=1)
            self.preset_btns.append(b)
        pf.columnconfigure(0, weight=1)
        pf.columnconfigure(1, weight=1)

        self.msg_var = StatusLine(self.hub, "Mirrors", self.section)
        self._idle_bg = self.state_lbls[0].cget("bg") if self.state_lbls else None
        self._idle_fg = self.state_lbls[0].cget("fg") if self.state_lbls else None

    def _show_retry(self, show):
        if show and not self.retry_row.winfo_ismapped():
            kids = self.section.body.pack_slaves()
            after_gear = [w for w in kids if w is not self.section._settings]
            self.retry_row.pack(fill="x", pady=(0, 4), before=after_gear[0] if after_gear else None)
        elif not show:
            self.retry_row.pack_forget()

    def reconnect(self):
        self._show_retry(False)
        self.disconnect()
        self.connect()

    def _connected(self):
        return self.controller is not None and self.controller.connected

    def is_up(self, name):
        """True (up), False (down) or None (not connected, busy or unknown mirror)."""
        if self._busy or not self._connected():
            return None
        try:
            level = self.controller.levels[list(self.cfg.flipper_names).index(name)]
        except (ValueError, IndexError):
            return None
        return None if level is None else bool(level)

    def _update_states(self):
        c, busy = self._connected(), self._busy
        on = "normal" if (c and not busy) else "disabled"
        self.connect_btn.configure(state="disabled" if (busy or c) else "normal")
        self.disconnect_btn.configure(state="disabled" if (busy or not c) else "normal")
        for b in (self.sync_btn, self.all_up_btn, self.all_down_btn, *self.toggle_btns, *self.preset_btns):
            b.configure(state=on)

    def _show_levels(self):
        levels = self.controller.levels if self._connected() else [None] * len(self.state_lbls)
        for lbl, lv in zip(self.state_lbls, levels):
            n = lbl.mirror_name
            if lv is None:
                lbl.configure(text=f"{n} —", bg=self._idle_bg, fg=self._idle_fg,
                              activebackground=self._idle_bg)
            else:
                color = GREEN if lv else GRAY
                lbl.configure(text=f"{n} {'↑' if lv else '↓'}", bg=color, fg="white",
                              activebackground=color, activeforeground="white")
        active = self._show_active_preset(levels)
        if self._connected():
            # The chip and the section header name the preset the mirrors are
            # in now (the highlighted button), whatever put them there: a
            # preset button, an automatic switch or toggles. "custom" if none.
            summary = active[0] if active else "custom"
            self.section.set_summary(summary)
            self.set_status(summary, GREEN)
        else:
            self.section.set_summary("not connected")
            self.set_status("off", GRAY)

    def _show_active_preset(self, levels):
        """Color the preset buttons whose mirrors all match the levels now.
        Returns their labels, in button order."""
        matched = []
        for b in self.preset_btns:
            targets = getattr(b, "preset_targets", None) or {}
            active = (self._connected() and bool(targets)
                      and all(i < len(levels) and levels[i] is not None and bool(levels[i]) == bool(v)
                              for i, v in targets.items()))
            if active:
                matched.append(b.preset_label)
                b.configure(bg=C.accent, fg="#000000" if C.dark else "white", activebackground=C.accent,
                            font=("TkDefaultFont", 9, "bold"))
            else:
                b.configure(**b.normal_look)
        return matched

    # -- actions -----------------------------------------------------------
    def connect(self):
        if self._busy or self._connected():
            return
        levels, last_action = load_state(len(self.cfg.flipper_lines))

        def work():
            from qt3utils.hardware.nidaq.digitaloutputs import FlipperMountController  # needs nidaqmx
            ctrl = FlipperMountController(self.cfg.device, line_channels=self.cfg.flipper_lines)
            ctrl.connect(initial_levels=levels)
            return ctrl

        if levels is None:
            self._last_action, label = "all UP", "Connect (no saved state: all UP)"
        else:
            self._last_action, label = last_action or "last state", "Connect (restored last state)"
        self._run(label, work, on_ok=lambda ctrl: setattr(self, "controller", ctrl))

    def disconnect(self):
        if self.controller is not None:
            ctrl, self.controller = self.controller, None
            self.worker.submit("flippers close", ctrl.close, quiet=True)
        self._last_action = ""
        self.msg_var.set("Disconnected.")
        self._show_levels()
        self._update_states()

    def sync_all_up(self):
        lo, hi = self.cfg.sync_pulse_low_ms, self.cfg.sync_pulse_high_ms
        self._do("Initialize (sync UP)", "sync_all_up", lo, hi)

    def _do(self, label, method, *args):
        if self._busy or not self._connected():
            return
        ctrl = self.controller
        self._last_action = label
        self._run(label, lambda: getattr(ctrl, method)(*args))

    AUTO_LABELS = {"camera": "Auto: camera", "counter": "Auto: counter"}

    def auto_switch(self, mode, then=None, label=None):
        """Put the mirrors in the "camera" or "counter" position if automatic
        switching is on, then call then() (after the mirrors have settled).
        Only the mirrors listed for that mode move, so the excitation choice
        stays as it is. then() runs whatever happens, so a scan never hangs."""
        then = then or (lambda: None)
        targets = self.auto_targets.get(mode)
        if not targets or not self.auto_enabled() or not self._connected() or self._closing:
            then()
            return
        if self._busy:  # a button press is still going: try again shortly
            self.section.after(150, lambda: self.auto_switch(mode, then, label))
            return
        current = self.controller.levels
        updates = {i: v for i, v in targets.items() if current[i] != v}
        if not updates:
            then()
            return
        ctrl = self.controller
        self._last_action = label or self.AUTO_LABELS.get(mode, f"Auto: {mode}")
        self._run(self._last_action, lambda: ctrl.apply_partial(updates), after=then)

    def _run(self, label, fn, on_ok=None, after=None):
        self._busy = True
        self._update_states()
        started = time.time()

        def done(ok, result):
            if self._closing:
                return
            if ok and on_ok:
                on_ok(result)
            wait = max(0, int(SETTLE_MS_AFTER_COMMAND - (time.time() - started) * 1000))
            self.section.after(wait, lambda: self._finish(label, ok, result, after))

        self.worker.submit(f"flippers {label}", fn, done)

    def _finish(self, label, ok, result, after=None):
        if self._closing:
            return
        try:
            self._finish_show(label, ok, result)
        finally:
            if after is not None:
                after()

    def _finish_show(self, label, ok, result):
        self._busy = False
        if ok:
            self.msg_var.set(label)
            self._show_retry(False)
            save_state(self.controller.levels, self._last_action)
        else:
            self._last_action = ""
            self.msg_var.set(f"{label} failed: {result}")
            self._show_retry(True)
            self.set_status("error", RED)
        self._show_levels()
        if not ok:
            self.set_status("error", RED)
        self._update_states()

    def close(self):
        self._closing = True
        if self.controller is not None:
            self.worker.submit("flippers close", self.controller.close, quiet=True)
