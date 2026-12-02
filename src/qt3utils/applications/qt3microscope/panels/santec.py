"""
Santec panel: the TQLM's Santec TSL lasers behind the OSU-110 optical switch.

Same laser control as the standalone qt3santec app's Initialization and
Manual Control parts, placed in a drawer section, and driven by qt3santec's
own SantecController (so the laser choice, the :ROUT switch routing and the
legacy command mode are exactly qt3santec's):

- Connect / Disconnect. Disconnecting (and closing the window) turns the
  laser output off, as closing qt3santec does.
- The TSL-1/2/3 list in qt3santec's colors: gray not connected, plain
  connected, yellow routed by the switch with output off, green routed and
  lasing, red when Connect found no laser at all.
- Set wavelength (nm): picks the laser whose range covers it best, routes the
  switch there and turns its output on (qt3santec's rule).
- Set power (dBm, -15 to +13) and Laser ON/OFF for the routed laser.
- A readback of the routed laser's wavelength, power and output, every few
  seconds, which also feeds the status chip and the section header.

Each Santec unit serves one program at a time: close the standalone
qt3santec (and qt3power's Read Santec) before connecting here. The panel
reconnects at launch if it was connected when the window last closed.

All instrument calls run on the hub's "santec" worker, one at a time.
"""

import json
import logging
import os
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, ORANGE, StatusLine, ToolTip
from qt3utils.applications.qt3microscope.theme import C

logger = logging.getLogger(__name__)

STATE_PATH = os.path.join(os.path.expanduser("~"), ".qt3utils", "qt3microscope_santec.json")
READBACK_MS = 3000
POWER_MIN_DBM, POWER_MAX_DBM = -15.0, 13.0


def _load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(values):
    try:
        d = _load_state()
        d.update(values)
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        logger.warning("could not save Santec state: %r", e)


def _number(reply):
    return float(str(reply).strip().lstrip("+"))


def wavelength_nm(reply):
    """:WAV? answers in nm in legacy mode; in SCPI mode it answers meters."""
    v = _number(reply)
    return v * 1e9 if 0 < v < 1e-3 else v


class SantecPanel:
    def __init__(self, section, hub, cfg, set_status=None):
        self.section = section
        self.hub = hub
        self.cfg = cfg or {}
        self.worker = hub.worker("santec")
        self.set_status = set_status or (lambda value, color=GRAY, color2=None: None)
        self.ctrl = None
        self._qs = None  # the qt3santec module
        self._busy = False
        self._closing = False
        self._tried = False
        self._poll_job = None
        # Latest readback of the routed laser, for the power panel and the chip:
        # {"laser": "TSL-2", "wavelength_nm": 1550.0, "power": 1.0, "power_unit": "dBm",
        #  "on": True, "time": epoch}
        self.reading = None
        self.saved = _load_state()
        self._build(section.body)
        hub.on_close(self.close)
        hub.santec = self  # other panels (power) read self.reading
        self._show_summary()
        if self.cfg.get("auto_connect", True) and self.saved.get("connected"):
            section.after(800, self.connect)

    # -- configuration -----------------------------------------------------
    def _laser_configs(self):
        lasers = self.cfg.get("lasers")
        if lasers:
            return [{"name": l["name"], "ip": l["ip"], "switch_port": int(l["switch_port"]),
                     "socket_port": int(l.get("socket_port", 5000))} for l in lasers]
        try:
            from qt3utils.applications.qt3santec import main as qs
            return [dict(c) for c in qs.LASER_CONFIG]
        except Exception:
            return []

    def _module(self):
        """qt3santec's module, with the profile's addresses put in."""
        if self._qs is None:
            from qt3utils.applications.qt3santec import main as qs
            self._qs = qs
        qs = self._qs
        sw = self.cfg.get("switch") or {}
        if sw.get("ip"):
            qs.SWITCH_IP = sw["ip"]
        if sw.get("port"):
            qs.SWITCH_PORT = int(sw["port"])
        if self.cfg.get("lasers"):
            qs.LASER_CONFIG[:] = self._laser_configs()
        return qs

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        scale = max(1.0, body.winfo_fpixels("1i") / 96.0)
        wrap = int(330 * scale)

        # Simplified 2026-12-02: connection and the laser list are behind the ⚙
        # (shown by themselves while not connected); the body is the routed
        # laser, wavelength and power on one line, then the Set boxes on one
        # line. The one ON/OFF is the colored toggle in the header.
        gear = self.section.settings()
        conn = ttk.Frame(gear)
        conn.pack(fill="x")
        self.conn_dot = tk.Canvas(conn, width=14, height=14, highlightthickness=0)
        self.conn_dot.pack(side="left")
        self._dot = self.conn_dot.create_oval(2, 2, 12, 12, fill=GRAY, outline="")
        self.conn_var = tk.StringVar(value="Not connected")
        ttk.Label(conn, textvariable=self.conn_var).pack(side="left", padx=(6, 10))
        self.disconnect_btn = ttk.Button(conn, text="Disconnect", command=self.disconnect)
        self.disconnect_btn.pack(side="right")
        self.connect_btn = ttk.Button(conn, text="Connect", command=self.connect)
        self.connect_btn.pack(side="right", padx=(0, 4))
        ToolTip(self.connect_btn, "Connects to the optical switch and the three lasers, as qt3santec's "
                "'Initialize lasers & optical switch'. Close the qt3santec app first: each laser "
                "answers one program at a time.")
        ToolTip(self.disconnect_btn, "Turns the laser output off and lets go of the lasers, so the "
                "qt3santec app can connect. Closing the window does the same.")

        lst = ttk.Frame(gear)
        lst.pack(fill="x", pady=(6, 0))
        self.laser_labels = {}
        self.range_labels = {}
        for col, cfg in enumerate(self._laser_configs()):
            lst.columnconfigure(col, weight=1, uniform="lasers")
            lbl = tk.Label(lst, text=cfg["name"], font=("TkDefaultFont", 10, "bold"), fg=C.faint)
            lbl.grid(row=0, column=col, sticky="w")
            rng = tk.Label(lst, text="", fg=C.muted)
            rng.grid(row=1, column=col, sticky="w")
            tip = (f"{cfg['name']}: IP {cfg['ip']}:{cfg['socket_port']}, switch port {cfg['switch_port']}.\n"
                   "Gray not connected, plain connected, yellow routed with output off, green lasing.")
            ToolTip(lbl, tip)
            ToolTip(rng, tip)
            self.laser_labels[cfg["name"]] = lbl
            self.range_labels[cfg["name"]] = rng

        # Readback of the routed laser.
        rb = ttk.Frame(body)
        rb.pack(fill="x", pady=(0, 2))
        self.laser_read = tk.Label(rb, text="", font=("TkDefaultFont", 10, "bold"), fg=C.accent)
        self.laser_read.pack(side="left", anchor="s", pady=(0, 2))
        self.wl_read = tk.Label(rb, text="—", font=("TkDefaultFont", 16, "bold"), fg=C.reading)
        self.wl_read.pack(side="left", padx=(8, 0))
        self.pw_read = tk.Label(rb, text="", font=("TkDefaultFont", 11), fg=C.muted)
        self.pw_read.pack(side="left", padx=(10, 0), anchor="s", pady=(0, 2))

        grid = ttk.Frame(body)
        grid.pack(fill="x", pady=(2, 0))
        ttk.Label(grid, text="λ").pack(side="left")
        self.wl_entry = ttk.Entry(grid, width=10)
        self.wl_entry.pack(side="left", padx=(4, 2))
        ttk.Label(grid, text="nm").pack(side="left")
        self.wl_btn = ttk.Button(grid, text="Set", width=4, command=self.set_wavelength)
        self.wl_btn.pack(side="left", padx=(4, 12))
        ttk.Label(grid, text="P").pack(side="left")
        self.pw_entry = ttk.Entry(grid, width=6)
        self.pw_entry.pack(side="left", padx=(4, 2))
        ttk.Label(grid, text="dBm").pack(side="left")
        self.pw_btn = ttk.Button(grid, text="Set", width=4, command=self.set_power)
        self.pw_btn.pack(side="left", padx=(4, 0))
        ToolTip(self.wl_btn, "Picks the laser whose range covers this wavelength best, routes the "
                "switch to it and turns its output on (the previous laser's output goes off).")
        ToolTip(self.pw_btn, f"Power for every connected laser, {POWER_MIN_DBM:g} to +{POWER_MAX_DBM:g} dBm, "
                "so switching lasers keeps it. Turns the routed laser's output on.")
        if self.saved.get("wavelength"):
            self.wl_entry.insert(0, str(self.saved.get("wavelength_text") or self.saved["wavelength"]))
        if self.saved.get("power") is not None:
            self.pw_entry.insert(0, str(self.saved["power"]))
        for entry, btn in ((self.wl_entry, self.wl_btn), (self.pw_entry, self.pw_btn)):
            entry.bind("<Return>", lambda e, b=btn: b.invoke())
            entry.bind("<KP_Enter>", lambda e, b=btn: b.invoke())

        self.msg = StatusLine(self.hub, "Santec", self.section)

        # The one output toggle, in the header so it works while folded:
        # green ON, gray OFF (same look as the VQLM laser).
        self.out_btn = tk.Button(self.section.quick, text="OFF", width=6, padx=4, pady=0, bd=1,
                                 bg=GRAY, fg="white", activebackground=GRAY, activeforeground="white", disabledforeground="#d0d0d0",
                                 font=("TkDefaultFont", 9, "bold"), command=self.toggle_output)
        self.out_btn.pack(side="left", padx=(1, 4))
        ToolTip(self.out_btn, "Turns the routed laser's output on or off (:POW:STAT). "
                "Setting a wavelength or a power turns it on, as in qt3santec.")
        self._auto_gear = False
        self._update_controls()
        self._refresh_list()

    def _say(self, text, problem=False):
        self.msg.set(text, "warning" if problem else "info")

    def connected(self):
        return bool(self.ctrl is not None and self.ctrl.is_connected and self.ctrl.lasers)

    def _update_controls(self):
        on = self.connected()
        ready = on and not self._busy
        for w in (self.wl_btn, self.pw_btn):
            w.configure(state="normal" if ready else "disabled")
        self.out_btn.configure(state="normal" if ready else "disabled")
        # Connection controls show by themselves while not connected.
        if not on and not self._busy and not self.section._settings_shown:
            self._auto_gear = True
            self.section.show_settings(True)
        elif on and self._auto_gear:
            self._auto_gear = False
            self.section.show_settings(False)
        self.connect_btn.configure(state="disabled" if (on or self._busy) else "normal")
        self.disconnect_btn.configure(state="normal" if (on and not self._busy) else "disabled")
        self.conn_dot.itemconfigure(self._dot, fill=GREEN if on else GRAY)
        if on:
            n = len(self.ctrl.lasers)
            self.conn_var.set(f"Connected ({n} laser{'s' if n != 1 else ''})")
        elif self._busy:
            self.conn_var.set("Working...")
        else:
            self.conn_var.set("Not connected")

    def _refresh_list(self):
        ctrl = self.ctrl
        lasers = {l["name"]: l for l in (ctrl.lasers if ctrl else [])}
        active = ctrl.active_laser if ctrl else None
        for name, lbl in self.laser_labels.items():
            laser = lasers.get(name)
            if laser is None:
                fg = C.red if (self._tried and not lasers) else C.faint
                text = name
            elif laser is active:
                fg = C.green if laser.get("lasing") else C.amber
                text = f"{name} ◀"
            else:
                fg, text = C.text, name
            if lbl["fg"] != fg or lbl["text"] != text:
                lbl.config(fg=fg, text=text)
            rng = self.range_labels[name]
            rtext = f"{laser['min']:.0f}-{laser['max']:.0f} nm" if laser else (
                "not found" if self._tried else "")
            if rng["text"] != rtext:
                rng.config(text=rtext)

    def _show_output(self, on):
        if on:
            self.out_btn.config(text="ON", bg=GREEN, activebackground=GREEN)
        else:
            self.out_btn.config(text="OFF", bg=GRAY, activebackground=GRAY)

    def _wl_decimals(self):
        """Decimals in the last wavelength set (e.g. 1550.25 -> 2), else 0."""
        text = str(self.saved.get("wavelength_text", ""))
        if "." in text:
            return min(4, len(text.split(".", 1)[1].strip()))
        return 0

    def _show_summary(self):
        r = self.reading
        if not self.connected():
            self.section.set_summary("not connected")
            self.set_status("—", GRAY)
            self.wl_read.config(text="—")
            self.pw_read.config(text="")
            self.laser_read.config(text="")
            self._show_output(False)
            return
        if r is None or r.get("laser") is None:
            self.section.set_summary("connected, no laser routed")
            self.set_status("no laser routed", ORANGE)
            self.wl_read.config(text="—")
            self.pw_read.config(text="")
            self.laser_read.config(text="no laser routed")
            self._show_output(False)
            return
        wl = r.get("wavelength_nm")
        wl_text = f"{wl:.3f} nm" if wl is not None else "? nm"
        # Chip and header: whole nm, or as many decimals as the last wavelength typed.
        short = f"{wl:.{self._wl_decimals()}f} nm" if wl is not None else "? nm"
        pw = r.get("power")
        pw_text = f"{pw:+.2f} {r.get('power_unit', 'dBm')}" if pw is not None else ""
        state = "ON" if r.get("on") else "OFF"
        self.wl_read.config(text=wl_text)
        self.laser_read.config(text=r["laser"])
        self.pw_read.config(text=pw_text)
        self._show_output(bool(r.get("on")))
        self.section.set_summary(f"{r['laser']} {short}")
        self.set_status(f"{short} {state}", GREEN if r.get("on") else C.amber)

    # -- jobs --------------------------------------------------------------
    def _submit(self, name, fn, on_ok=None, busy_text="", quiet=False):
        if self._busy and not quiet:
            return
        if not quiet:
            self._busy = True
            self._update_controls()
            if busy_text:
                self._say(busy_text)

        def done(ok, result):
            if not quiet:
                self._busy = False
            if self._closing:
                return
            if ok:
                if on_ok:
                    on_ok(result)
            elif not quiet:
                self._say(str(result) or type(result).__name__, problem=True)
            self._refresh_list()
            self._update_controls()
            self._show_summary()

        self.worker.submit(f"santec {name}", fn, done, quiet=quiet)

    def connect(self):
        if self.connected() or self._closing:
            return
        self._tried = True
        try:
            qs = self._module()
        except Exception as e:  # pyvisa, nidaqmx or scipy missing
            self._say(f"Could not load qt3santec: {e!r}", problem=True)
            return

        def job():
            ctrl = qs.SantecController()
            try:
                msg = ctrl.connect()
            except Exception:
                try:
                    ctrl.close()
                except Exception:
                    pass
                raise
            self.ctrl = ctrl
            unit = "dBm"
            try:
                if ctrl.active_laser is not None:
                    unit = "mW" if ctrl.active_laser["obj"].query(":POW:UNIT?").strip().lstrip("+") == "1" else "dBm"
            except Exception:
                pass
            self._unit = unit
            return msg, self._read()

        def ok(result):
            msg, reading = result
            self.reading = reading
            _save_state({"connected": True})
            missing = [n for n in self.laser_labels if self.ctrl.laser_by_name(n) is None]
            note = f" {', '.join(missing)} did not answer." if missing else ""
            self._say(f"{msg}.{note}", problem=bool(missing))
            self._schedule_poll()

        self._submit("connect", job, ok, busy_text="Connecting to the switch and lasers...")

    def disconnect(self):
        if not self.connected():
            return
        ctrl = self.ctrl

        def job():
            ctrl.close()  # qt3santec's close: output off, then close each connection
            return True

        def ok(_):
            self.ctrl = None
            self.reading = None
            self._tried = False
            _save_state({"connected": False})
            self._say("Disconnected. Laser output turned off.")

        self._submit("disconnect", job, ok, busy_text="Turning output off and disconnecting...")

    def _read(self):
        """Read the routed laser (worker thread). None if nothing is routed."""
        ctrl = self.ctrl
        if ctrl is None or ctrl.active_laser is None:
            return {"laser": None, "time": time.time()}
        laser = ctrl.active_laser
        inst = laser["obj"]
        on = inst.query(":POW:STAT?").strip().lstrip("+") == "1"
        laser["lasing"] = on
        reading = {"laser": laser["name"], "on": on, "time": time.time(),
                   "power_unit": getattr(self, "_unit", "dBm")}
        try:
            reading["wavelength_nm"] = wavelength_nm(inst.query(":WAV?"))
        except Exception as e:
            logger.debug("Santec :WAV? failed: %r", e)
        try:
            reading["power"] = _number(inst.query(":POW?"))
        except Exception as e:
            logger.debug("Santec :POW? failed: %r", e)
        return reading

    def _schedule_poll(self):
        if self._poll_job is not None:
            try:
                self.section.after_cancel(self._poll_job)
            except tk.TclError:
                pass
        self._poll_job = self.section.after(READBACK_MS, self._poll)

    def _poll(self):
        self._poll_job = None
        if self._closing or not self.connected():
            return
        if not self._busy and self.worker.pending() == 0:
            def ok(reading):
                self.reading = reading
            self._submit("read", self._read, ok, quiet=True)
        self._schedule_poll()

    def _after_change(self, text):
        def ok(reading):
            self.reading = reading
            self._say(text)
        return ok

    def set_wavelength(self):
        try:
            nm = float(self.wl_entry.get())
        except ValueError:
            self._say("Type a wavelength in nm.", problem=True)
            return
        ctrl = self.ctrl
        if ctrl is None:
            return
        if not any(l["min"] <= nm <= l["max"] for l in ctrl.lasers):
            self._say(f"{nm:g} nm is outside every connected laser's range.", problem=True)
            return
        text = self.wl_entry.get().strip()
        self.saved["wavelength_text"] = text
        _save_state({"wavelength": nm, "wavelength_text": text})

        def job():
            ctrl.set_wavelength(nm)
            return self._read()

        self._submit("set wavelength", job, self._after_change(f"Wavelength set to {nm:g} nm."),
                     busy_text=f"Setting {nm:g} nm...")

    def set_power(self):
        try:
            dbm = float(self.pw_entry.get())
        except ValueError:
            self._say("Type a power in dBm.", problem=True)
            return
        if not POWER_MIN_DBM <= dbm <= POWER_MAX_DBM:
            self._say(f"Power must be {POWER_MIN_DBM:g} to +{POWER_MAX_DBM:g} dBm.", problem=True)
            return
        ctrl = self.ctrl
        if ctrl is None:
            return
        _save_state({"power": dbm})

        def job():
            # Every connected laser gets the power, so a wavelength that switches
            # lasers keeps it. Only the routed laser's output is turned on.
            failed = []
            for laser in ctrl.lasers:
                if laser is not ctrl.active_laser:
                    try:
                        laser["obj"].write(f":POW {dbm}")
                    except Exception as e:
                        logger.warning("Santec %s :POW failed: %r", laser["name"], e)
                        failed.append(laser["name"])
            ctrl.set_power(dbm)
            reading = self._read()
            reading["power_failed"] = failed
            return reading

        def ok(reading):
            self.reading = reading
            failed = reading.get("power_failed") or []
            n = len(ctrl.lasers)
            if failed:
                self._say(f"Power set to {dbm:+g} dBm, but {', '.join(failed)} did not take it.", problem=True)
            else:
                self._say(f"Power set to {dbm:+g} dBm on all {n} lasers." if n > 1
                          else f"Power set to {dbm:+g} dBm.")

        self._submit("set power", job, ok,
                     busy_text=f"Setting {dbm:+g} dBm...")

    def set_output(self, on):
        ctrl = self.ctrl
        if ctrl is None:
            return

        def job():
            ctrl.set_output(on)
            return self._read()

        self._submit("output", job, self._after_change(f"Laser output {'on' if on else 'off'}."),
                     busy_text=f"Turning output {'on' if on else 'off'}...")

    def toggle_output(self):
        r = self.reading or {}
        self.set_output(not r.get("on"))

    def close(self):
        """Window closing: output off and connections closed, as closing qt3santec does.
        Remember whether it was connected, so the next launch reconnects."""
        self._closing = True
        ctrl = self.ctrl
        if ctrl is not None:
            _save_state({"connected": True})
            self.worker.submit("santec close", ctrl.close, None, quiet=True)
