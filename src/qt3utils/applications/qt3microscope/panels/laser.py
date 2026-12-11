"""
Laser panel: turns the VQLM laser on and off through the QICK-DAWG board.

Same behavior as the standalone qt3laser app, placed in a drawer section.
The section header has the one ON/OFF toggle (green ON, gray OFF, orange
unknown), so it works while the section is folded.
"""

import json
import logging
import os
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, ORANGE, RED, StatusLine

logger = logging.getLogger(__name__)

# Last state the laser was set to, so an "unknown" state can say what it was
# last (Kendall, 2026-11-09).
STATE_PATH = os.path.join(os.path.expanduser("~"), ".qt3utils", "qt3microscope_laser.json")


def load_last_state():
    """(True/False/None, "time text") of the last state the laser was set to."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        state = d.get("state")
        return (state if isinstance(state, bool) else None), str(d.get("time", ""))
    except (OSError, ValueError, AttributeError):
        return None, ""


def save_last_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"state": bool(state), "time": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        logger.warning("could not save laser state: %r", e)


class LaserPanel:
    def __init__(self, section, hub, client, health_check_s=30, set_status=None):
        self.section = section
        self.client = client
        self.worker = hub.worker("qickdawg")
        self.health_check_ms = int(health_check_s * 1000)
        self.set_status = set_status or (lambda value, color, color2=None: None)
        self.hub = hub
        self._busy = False
        self._closing = False
        self._after_switch = None  # callback(ok, error) for switch() (power Calibrate's dark)
        self._build(section.body)
        hub.laser = self  # power Calibrate turns the laser off for its dark reading
        hub.on_close(self.close)
        self._submit("connect", self.client.connect)
        section.after(self.health_check_ms, self._health_tick)

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        """Simplified 2026-12-02: one colored ON/OFF toggle in the section
        header (green ON, gray OFF, orange unknown), usable while folded. The
        body (folded by default) is just the connection line and Reconnect;
        the section opens by itself when the connection is lost. Messages go
        to the status bar and Log."""
        conn = ttk.Frame(body)
        conn.pack(fill="x")
        self.conn_dot = tk.Canvas(conn, width=14, height=14, highlightthickness=0)
        self.conn_dot.pack(side="left")
        self._dot = self.conn_dot.create_oval(2, 2, 12, 12, fill=GRAY, outline="")
        self.conn_var = tk.StringVar(value=f"Connecting to {self.client.host}...")
        ttk.Label(conn, textvariable=self.conn_var).pack(side="left", padx=(6, 10))
        self.reconnect_btn = ttk.Button(conn, text="Reconnect", command=self.reconnect)
        self.reconnect_btn.pack(side="right")
        self._auto_shown = False  # section opened by a lost connection
        # Where the state came from (board record), only seen when unfolded.
        self.detail_var = tk.StringVar(value="")
        ttk.Label(body, textvariable=self.detail_var, foreground="gray",
                  wraplength=260, justify="left").pack(fill="x", pady=(2, 0))

        self.msg_var = StatusLine(self.hub, "Laser", self.section)

        # The one ON/OFF control, in the header so it works while folded.
        self.q_toggle = tk.Button(self.section.quick, text="…", width=9, padx=4, pady=0, bd=1,
                                  relief="raised", font=("TkDefaultFont", 9, "bold"),
                                  fg="white", activeforeground="white", disabledforeground="#d0d0d0",
                                  command=self._toggle)
        self.q_toggle.pack(side="left", padx=(1, 4))
        self._unknown_menu = tk.Menu(self.q_toggle, tearoff=0)
        self._unknown_menu.add_command(label="Turn laser ON", command=self.laser_on)
        self._unknown_menu.add_command(label="Turn laser OFF", command=self.laser_off)
        self._state = None
        self._show_state(None)

    def _paint_toggle(self, text, color):
        # Dark text on the orange "unknown" color, white on green and gray.
        fg = "#000000" if color == ORANGE else "white"
        self.q_toggle.configure(text=text, bg=color, activebackground=color, fg=fg, activeforeground=fg)

    def _toggle(self):
        if self._state is True:
            self.laser_off()
        elif self._state is False:
            self.laser_on()
        else:  # unknown: ask which, rather than guess
            x, y = self.q_toggle.winfo_rootx(), self.q_toggle.winfo_rooty() + self.q_toggle.winfo_height()
            self._unknown_menu.tk_popup(x, y)

    def _set_connection(self, ok, text):
        self.conn_dot.itemconfigure(self._dot, fill=GREEN if ok else RED)
        self.conn_var.set(text)
        if not ok and not self.section.is_open:
            self._auto_shown = True
            self.section.set_open(True)
        elif ok and self._auto_shown:
            self._auto_shown = False
            self.section.set_open(False)
            self.section.set_alert(None)

    def _show_state(self, state, note=""):
        self._state = state
        if state is True:
            self._paint_toggle("ON", GREEN)
            self.section.set_summary("")
            self.set_status("ON", GREEN)
        elif state is False:
            self._paint_toggle("OFF", GRAY)
            self.section.set_summary("")
            self.set_status("OFF", GRAY)
        else:
            last, when = load_last_state()
            if last is None:  # never set from here: plain orange
                self._paint_toggle("?", ORANGE)
                self.section.set_summary("unknown")
                self.set_status("?", ORANGE)
            else:
                word = "ON" if last else "OFF"
                color = GREEN if last else GRAY
                self._paint_toggle(f"? {word} last", ORANGE)
                self.section.set_summary("")
                self.set_status(f"? {word} last", ORANGE, color)
                if when:
                    last_note = f"Last set {word} at {when}."
                    note = f"{note} {last_note}" if note else last_note
        if note:
            self.msg_var.set(note)

    def _set_busy(self, busy):
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.q_toggle.configure(state=state)
        self.reconnect_btn.configure(state=state)

    def _update_detail(self):
        self.detail_var.set(self.client.board_state_text())

    def _board_says(self):
        """True/False from the board's laser record, or None if it has none."""
        st = self.client.board_state
        return st["on"] if st and isinstance(st.get("on"), bool) else None

    # -- actions -----------------------------------------------------------
    def laser_on(self):
        self._submit("laser_on", self.client.laser_on)

    def laser_off(self):
        self._submit("laser_off", self.client.laser_off)

    @property
    def laser_state(self):
        """True (on), False (off) or None (unknown or not connected)."""
        return self.client.laser_state if self.client.connected else None

    def switch(self, on, then):
        """Turn the laser on or off for another panel; then(ok, error_text) when done."""
        if self._busy or self._closing:
            then(False, "the laser panel is busy")
            return
        self._after_switch = then
        self._submit("laser_on" if on else "laser_off", self.client.laser_on if on else self.client.laser_off)

    def reconnect(self):
        self._submit("connect", self.client.connect)

    def _health_tick(self):
        if self._closing:
            return
        if not self._busy:
            if self.client.connected:
                self._submit("ping", self.client.ping, quiet=True)
            else:
                self._submit("connect", self.client.connect, quiet=True)
        self.section.after(self.health_check_ms, self._health_tick)

    def _submit(self, name, fn, quiet=False):
        if self._busy:
            return
        if not quiet:
            self._set_busy(True)
            self.msg_var.set({"connect": f"Connecting to {self.client.host}...",
                              "laser_on": "Turning laser on...",
                              "laser_off": "Turning laser off..."}.get(name, ""))
        self.worker.submit(name, fn, lambda ok, res: self._done(name, ok, res, quiet), quiet=quiet)

    # -- results (on the Tk thread) -----------------------------------------
    def _done(self, name, ok, result, quiet):
        if self._closing:
            return
        then, self._after_switch = (self._after_switch, None) if name in ("laser_on", "laser_off") \
            else (None, self._after_switch)
        if then is not None:
            self.section.after(1, lambda: then(ok, None if ok else str(result)))
        if not quiet:
            self._set_busy(False)
        restart_note = ("The board server restarted, so the laser pin may "
                        "have reset. Click the orange ? in the header to set it.")
        if name == "ping":
            self._update_detail()
            if ok and result:
                self._set_connection(True, f"Connected to {self.client.host}")
                on = self._board_says()
                if on is not None and on != self._state:
                    # Changed by something else (a notebook, a measurement).
                    save_last_state(on)
                    self._show_state(on)
                    logger.info("Laser %s: %s", "ON" if on else "OFF",
                                self.client.board_state_text())
            elif self.client.server_restarted:
                self.client.server_restarted = False
                self._set_connection(False, "Board server restarted, reconnecting")
                self._show_state(None, restart_note)
                # Reconnect now: a board that tracks the laser then says where it is.
                self.section.after(1, lambda: self._submit("connect", self.client.connect, quiet=True))
            else:
                self._set_connection(False, "Lost connection, retrying")
                self.msg_var.set("Board stopped answering. Retrying every "
                                 f"{self.health_check_ms // 1000} s.")
            return
        if not ok:
            self._set_connection(self.client.connected,
                                 f"Connected to {self.client.host}" if self.client.connected
                                 else "Not connected, retrying")
            if not quiet:
                self.msg_var.set(f"{name.replace('_', ' ')} failed: {result}", "warning")
            return
        self._set_connection(True, f"Connected to {self.client.host}")
        self._update_detail()
        if name == "connect":
            on = self._board_says()
            if on is not None:
                save_last_state(on)
                self._show_state(on, "Connected")
            elif self.client.server_restarted:
                self.client.server_restarted = False
                self._show_state(None, restart_note)
            elif self.client.laser_state is None:
                self._show_state(None, "Connected. Click the orange ? in the header to set the laser.")
            else:
                save_last_state(self.client.laser_state)
                self._show_state(self.client.laser_state, "Reconnected")
        elif name == "laser_on":
            self.client.server_restarted = False
            save_last_state(True)
            self._show_state(True, "Laser on")
        elif name == "laser_off":
            self.client.server_restarted = False
            save_last_state(False)
            self._show_state(False, "Laser off")

    def close(self):
        self._closing = True
        try:
            self.client.close()
        except Exception:
            pass
