"""
SuperK panel: the NKT SuperK CHROMATUNE (formerly the qt3chromatune app), on both setups.

- Header toggle: emission ON (green) / OFF (gray), "?" (orange) when unknown.
  Turning it on asks first, naming this microscope, because the same laser's
  fiber moves between the VQLM and the TQLM.
- Body: the filter's center wavelength and bandwidth (read every 2 s), and
  boxes to set them (read back after setting).
- ⚙ (shown by itself while not connected): Connect / Disconnect, and Request
  control while the other microscope holds the SuperK.

The link is the window's one SuperK link (superk_link.py), shared with the
power panel and its calibration sweep. Disconnecting and closing the window
leave emission as it is.
"""

import logging
import tkinter as tk
from tkinter import messagebox, ttk

from qt3utils.applications.qt3microscope.superk_link import get_link
from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, ORANGE, RED, StatusLine, ToolTip

logger = logging.getLogger(__name__)

# CHROMATUNE filter limits (product guide): 400-1000 nm center, 5-50 nm wide.
CENTER_MIN_NM, CENTER_MAX_NM = 400.0, 1000.0
BW_MIN_NM, BW_MAX_NM = 5.0, 50.0


class SuperKPanel:
    def __init__(self, section, hub, cfg, set_status=None, setup=""):
        self.section = section
        self.hub = hub
        self.cfg = dict(cfg or {})
        self.setup = setup or getattr(hub, "setup", "")
        self.set_status = set_status or (lambda value, color=GRAY, color2=None: None)
        self.limits = (float(self.cfg.pop("center_min_nm", CENTER_MIN_NM)),
                       float(self.cfg.pop("center_max_nm", CENTER_MAX_NM)),
                       float(self.cfg.pop("bw_min_nm", BW_MIN_NM)),
                       float(self.cfg.pop("bw_max_nm", BW_MAX_NM)))
        self.link = get_link(hub, section.body, self.cfg, setup=self.setup)
        self._busy = False
        self._auto_gear = False
        self._filled = False
        self._build(section.body)
        self.link.listen(self._changed)
        self._changed()

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        gear = self.section.settings()
        conn = ttk.Frame(gear)
        conn.pack(fill="x")
        self.conn_dot = tk.Canvas(conn, width=14, height=14, highlightthickness=0)
        self.conn_dot.pack(side="left")
        self._dot = self.conn_dot.create_oval(2, 2, 12, 12, fill=GRAY, outline="")
        self.conn_var = tk.StringVar(value="Not connected")
        ttk.Label(conn, textvariable=self.conn_var).pack(side="left", padx=(6, 10))
        self.disconnect_btn = ttk.Button(conn, text="Disconnect", command=self.link.disconnect)
        self.disconnect_btn.pack(side="right")
        self.connect_btn = ttk.Button(conn, text="Connect", command=self._connect)
        self.connect_btn.pack(side="right", padx=(0, 4))
        peer = self.link.peer_name if self.link.peer else ""
        ToolTip(self.connect_btn, "Connects to the SuperK over Ethernet. "
                + (f"First asks the {peer} QT3 Microscope whether it holds the SuperK. " if peer else "")
                + "The SuperK takes one program at a time: close NKT CONTROL's Ethernet link first. "
                "The power panel and its calibration sweep use this same connection.")
        ToolTip(self.disconnect_btn, "Lets go of the SuperK so the other microscope or NKT CONTROL can "
                "connect. Emission is left as it is.")
        self.peer_lbl = tk.Label(gear, text="", fg=C.muted, anchor="w", justify="left")
        self.peer_lbl.pack(fill="x", pady=(4, 0))

        rb = ttk.Frame(body)
        rb.pack(fill="x", pady=(0, 2))
        self.wl_read = tk.Label(rb, text="—", font=("TkDefaultFont", 16, "bold"), fg=C.reading)
        self.wl_read.pack(side="left")
        self.info_read = tk.Label(rb, text="", font=("TkDefaultFont", 11), fg=C.muted)
        self.info_read.pack(side="left", padx=(10, 0), anchor="s", pady=(0, 2))

        grid = ttk.Frame(body)
        grid.pack(fill="x", pady=(2, 0))
        ttk.Label(grid, text="λ").pack(side="left")
        self.wl_entry = ttk.Entry(grid, width=7)
        self.wl_entry.pack(side="left", padx=(4, 2))
        ttk.Label(grid, text="nm").pack(side="left")
        ttk.Label(grid, text="Δλ").pack(side="left", padx=(10, 0))
        self.bw_entry = ttk.Entry(grid, width=5)
        self.bw_entry.pack(side="left", padx=(4, 2))
        ttk.Label(grid, text="nm").pack(side="left")
        self.set_btn = ttk.Button(grid, text="Set", width=4, command=self.set_filter)
        self.set_btn.pack(side="left", padx=(8, 0))
        lo, hi, blo, bhi = self.limits
        ToolTip(self.set_btn, f"Sets the CHROMATUNE filter: center {lo:g}-{hi:g} nm, bandwidth {blo:g}-{bhi:g} nm, "
                "and reads it back. The power panel follows it.")
        for e in (self.wl_entry, self.bw_entry):
            e.bind("<Return>", lambda ev: self.set_btn.invoke())
            e.bind("<KP_Enter>", lambda ev: self.set_btn.invoke())

        self.msg = StatusLine(self.hub, "SuperK", self.section)

        self.em_btn = tk.Button(self.section.quick, text="OFF", width=6, padx=4, pady=0, bd=1,
                                bg=GRAY, fg="white", activebackground=GRAY, activeforeground="white",
                                disabledforeground="#d0d0d0", font=("TkDefaultFont", 9, "bold"),
                                command=self.toggle_emission)
        self.em_btn.pack(side="left", padx=(1, 4))
        ToolTip(self.em_btn, "SuperK emission. Turning it on asks first: the fiber must be on this microscope.")

    def _say(self, text, problem=False):
        self.msg.set(text, "warning" if problem else "info")

    # -- actions -------------------------------------------------------------
    def _connect(self):
        if self.link.status == "held":
            self.link.request_control()
        else:
            self.link.connect()

    def toggle_emission(self):
        st = self.link.state
        if not self.link.connected or st is None or self._busy:
            return
        on = not bool(st.emission_on)
        if on:
            where = f"the {self.setup}" if self.setup else "this microscope"
            if not messagebox.askyesno(
                    "SuperK emission",
                    f"Turn SuperK emission ON?\n\nThe SuperK fiber must be connected to {where}.",
                    parent=self.section.winfo_toplevel()):
                return
        self._busy = True
        self._changed()

        def ok(state):
            self._busy = False
            self._say(f"Emission {'ON' if state.emission_on else 'OFF'}.")
            self._changed()

        def err(e):
            self._busy = False
            self._say(f"Could not turn emission {'on' if on else 'off'}: {e}", True)
            self._changed()
        self.link.set_emission(on, ok, err)

    def set_filter(self):
        if not self.link.connected or self._busy:
            return
        if self.link.paused:
            self._say("Busy: the calibration sweep is setting the filter.", True)
            return
        st = self.link.state
        lo, hi, blo, bhi = self.limits
        try:
            wl = float(self.wl_entry.get()) if self.wl_entry.get().strip() else st.center_nm
            bw = float(self.bw_entry.get()) if self.bw_entry.get().strip() else st.bandwidth_nm
        except (ValueError, AttributeError):
            self._say("The wavelength and bandwidth must be numbers.", True)
            return
        if not (lo <= wl <= hi):
            self._say(f"The center wavelength must be {lo:g} to {hi:g} nm.", True)
            return
        if not (blo <= bw <= bhi):
            self._say(f"The bandwidth must be {blo:g} to {bhi:g} nm.", True)
            return
        self._busy = True
        self._changed()

        def ok(state):
            self._busy = False
            self._say(f"Filter set: {state.center_nm:g} nm, {state.bandwidth_nm:g} nm wide.")
            self._changed()

        def err(e):
            self._busy = False
            self._say(f"Could not set the filter: {e}", True)
            self._changed()
        self.link.set_filter(wl, bw, ok, err)

    # -- display -------------------------------------------------------------
    def _changed(self):
        link, st = self.link, self.link.state
        on = link.connected
        status = link.status
        ready = on and not self._busy and not link.paused
        self.set_btn.configure(state="normal" if ready else "disabled")

        # Connection controls (behind the ⚙; shown by themselves while not connected).
        if not on and not self.section._settings_shown:
            self._auto_gear = True
            self.section.show_settings(True)
        elif on and self._auto_gear:
            self._auto_gear = False
            self.section.show_settings(False)
        waiting = status in ("checking", "connecting", "requesting")
        self.connect_btn.configure(text="Request control" if status == "held" else "Connect",
                                   state="disabled" if (on or waiting) else "normal")
        self.disconnect_btn.configure(text="Cancel" if status in ("checking", "requesting") else "Disconnect",
                                      state="normal" if (on or waiting or status == "error") else "disabled")
        dot = {"connected": GREEN, "error": RED, "held": ORANGE}.get(status, GRAY)
        self.conn_dot.itemconfigure(self._dot, fill=dot)
        self.conn_var.set({
            "connected": "Connected",
            "checking": f"Asking {link.peer_name}...",
            "connecting": "Connecting...",
            "requesting": f"Waiting for {link.peer_name} to let go...",
            "held": f"In use by {link.held_by}",
            "error": "Could not connect",
        }.get(status, "Not connected"))
        if link.peer:
            if link.listener is not None and link.listener.error:
                self.peer_lbl.config(text=f"Can't answer {link.peer_name}: {link.listener.error}", fg=C.red)
            elif link.peer_reachable is False:
                self.peer_lbl.config(text=f"{link.peer_name} ({link.peer.get('ip')}) not answering: not running, "
                                          "or its firewall rule is missing.", fg=C.muted)
            elif link.peer_reachable:
                self.peer_lbl.config(text=f"{link.peer_name} answers ({link.peer.get('ip')}).", fg=C.muted)
            else:
                self.peer_lbl.config(text="")

        # Emission toggle.
        em = st.emission_on if (on and st is not None) else None
        if not on:
            self._paint_em("OFF", GRAY, "disabled")
        elif em is None:
            self._paint_em("?", ORANGE, "disabled")
        else:
            self._paint_em("ON" if em else "OFF", GREEN if em else GRAY,
                           "disabled" if self._busy else "normal")

        # Readout, chip, header summary.
        if on and st is not None:
            self.wl_read.config(text=f"{st.center_nm:g} nm")
            info = f"Δλ {st.bandwidth_nm:g} nm"
            if st.photodiode_mw is not None:
                info += f" · {st.photodiode_mw:.3g} mW"
            if st.moving:
                info += " · moving"
            if link.paused:
                info += " · sweep"
            self.info_read.config(text=info)
            if not self._filled:  # first reading fills the boxes
                self._filled = True
                for e, v in ((self.wl_entry, st.center_nm), (self.bw_entry, st.bandwidth_nm)):
                    if not e.get().strip():
                        e.insert(0, f"{v:g}")
            word = "ON" if em else ("OFF" if em is False else "?")
            self.section.set_summary(f"{st.center_nm:g} nm {word}")
            self.set_status(f"{st.center_nm:g} nm {word}", GREEN if em else (GRAY if em is False else ORANGE))
        else:
            self.wl_read.config(text="—")
            self.info_read.config(text="")
            text = {"held": f"in use by {link.held_by}", "error": "not connected"}.get(status, "")
            text = text or self.conn_var.get().lower()
            self.section.set_summary(text)
            self.set_status(text, ORANGE if status == "error" else GRAY)
            if status == "error" and link.error:
                self._say(f"Could not connect: {link.error}", True)

    def _paint_em(self, text, color, state):
        self.em_btn.configure(text=text, bg=color, activebackground=color, state=state)
