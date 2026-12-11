"""
The one link to the SuperK CHROMATUNE in a QT3 Microscope window.

The SuperK takes one Ethernet client at a time, so the SuperK section, the
power panel (which reads its wavelength and linewidth) and the power
calibration sweep (which sets the filter) all share this one link
(``hub.superk_link``). Connect anywhere and every part sees the readings.

The same laser is moved by fiber between the VQLM and the TQLM. Each window
runs a small listener (superk_peer.py) so the other PC can ask "do you hold
the SuperK?" before it connects, and "please let go" (Request control).
Without the firewall rule for that listener the PCs can't ask each other,
and a PC finds the SuperK busy only when the laser refuses the connection.

Profile (hardware: superk:):
    superk:
      host_ip: "3.3.44.52"          this PC's address on the laser's network
      laser_ip: "3.3.44.56"         the SuperK (as in NKT CONTROL); "SIM" for a simulated laser
      peer: {name: VQLM, ip: "3.3.44.51"}   the other microscope's PC (optional)
      listen: true                  answer the other PC (default true)
"""

import logging
import threading
import time
from tkinter import messagebox

logger = logging.getLogger(__name__)

SUPERK_POLL_MS = 2000
SUPERK_STATE_KEY = "qt3microscope_superk_connected"
PEER_TICK_MS = 300
HELD_RECHECK_MS = 5000
REQUEST_WAIT_S = 15
RETRY_MS = 3000  # a failed Connect tries once more after this (the 2nd try often works).0


def _save_superk_connected(on):
    try:
        from qt3utils.applications.qt3power import calibration as cal
        cal.update_settings({SUPERK_STATE_KEY: bool(on)})
    except Exception:
        pass


def was_connected():
    """True if the SuperK was connected when the window last closed."""
    try:
        from qt3utils.applications.qt3power import calibration as cal
        return bool(cal.load_settings().get(SUPERK_STATE_KEY))
    except Exception:
        return False


class SuperKLink:
    """One link to the SuperK CHROMATUNE, shared by every panel in the window.

    status: "not connected", "checking" (asking the other PC), "connecting",
    "connected", "held" (the other microscope holds it; held_by names it),
    "requesting" (asked the other PC to let go), "blocked" (the laser refused or did
    not answer; blocker says why: control_here, control_peer, off, or unsure = off or
    CONTROL on the other PC, whose QT3 Microscope didn't answer), or "error"
    (the link was lost while connected).

    While connected it is read every couple of seconds; ``state`` is the last
    qt3power SuperKFilterState (center_nm, bandwidth_nm, power, emission...).
    The calibration sweep sets ``paused`` while it drives the filter.
    """

    def __init__(self, widget, connection=None, setup="", hub=None):
        from qt3utils.applications.qt3power import superk
        self._widget = widget
        self.hub = hub
        conn = dict(connection or {})
        self.setup = setup or ""
        self.peer = conn.pop("peer", None) or None
        listen = conn.pop("listen", True)
        self.peer_port = int(conn.pop("peer_port", 50557))
        sim = str(conn.get("laser_ip", "")).upper() == "SIM"
        self.laser_ip = None if sim else str(conn.get("laser_ip", "3.3.44.56"))
        self.laser_port = int(conn.get("laser_port", 10001))
        self.control = (superk.SimulatedSuperKFilterControl if sim else superk.SuperKFilterControl)(conn)
        self.state = None
        self.error = ""
        self.status = "not connected"
        self.held_by = ""
        self.paused = False  # the sweep pauses polling while it drives the filter
        self.peer_reachable = None  # None: not asked yet
        self.peer_control = False  # NKT CONTROL open on the other PC (as it last said)
        self.blocker = ""  # with status "blocked": control_here, control_peer or off
        self.retrying = False  # waiting to try a failed Connect once more
        self._retried = False
        self._listeners = []
        self._polling = False
        self._closed = False
        self._snapshot = {"setup": self.setup, "holds": False, "busy": False}
        self.listener = None
        if self.peer and listen:
            from qt3utils.applications.qt3microscope import superk_peer
            self.listener = superk_peer.PeerListener(lambda: dict(self._snapshot), port=self.peer_port,
                                                     laser_ip=self.laser_ip, laser_port=self.laser_port)
            if self.listener.start():
                self._widget.after(PEER_TICK_MS, self._peer_tick)
            else:
                logger.warning("SuperK: %s", self.listener.error)

    # -- state ---------------------------------------------------------------
    @property
    def connected(self):
        return self.status == "connected"

    @property
    def peer_name(self):
        return str((self.peer or {}).get("name") or "the other microscope")

    def listen(self, fn):
        self._listeners.append(fn)

    def _notify(self):
        st = self.state
        self._snapshot = {
            "setup": self.setup,
            "holds": self.status in ("connected", "connecting"),
            "busy": bool(self.paused),
            "center_nm": getattr(st, "center_nm", None) if self.connected else None,
            "emission_on": getattr(st, "emission_on", None) if self.connected else None,
        }
        for fn in list(self._listeners):
            try:
                fn()
            except Exception as e:
                logger.warning("SuperK listener failed: %r", e)

    def _say(self, text, level="info"):
        post = getattr(self.hub, "post", None)
        if post is not None:
            post("SuperK", text, level)

    def run(self, future, on_ok, what, on_error=None):
        """Wait (on the Tk thread) for a control future; on_ok(result) or on_error(exc)."""
        def check():
            if not future.done():
                self._widget.after(50, check)
                return
            try:
                result = future.result()
            except Exception as e:
                logger.warning("SuperK %s failed: %r", what, e)
                self.error = str(e)
                if what == "connect":
                    self.control.close()
                elif what == "read":
                    self.status = "error"
                    self.control.close()
                    self._notify()
                    self._say(f"Lost the SuperK link: {e}", "warning")
                if on_error is not None:
                    on_error(e)
                elif what != "read":
                    self._notify()
                return
            on_ok(result)
        self._widget.after(50, check)

    _call = run  # old name (the power panel's Calibrate window)

    # -- asking the other PC -----------------------------------------------------
    def _ask_peer(self, message, on_reply):
        """Ask the other PC on a short thread; on_reply(reply_dict or None) on the Tk thread."""
        if not self.peer:
            on_reply(None)
            return
        from qt3utils.applications.qt3microscope import superk_peer
        box = {}

        def work():
            try:
                box["reply"] = superk_peer.ask(self.peer["ip"], message, port=self.peer_port)
            except Exception as e:
                box["error"] = e
            box["done"] = True

        threading.Thread(target=work, name="superk-peer-ask", daemon=True).start()

        def check():
            if not box.get("done"):
                self._widget.after(50, check)
                return
            if "error" in box:
                self.peer_reachable = False
                logger.info("SuperK: %s (%s) did not answer: %r", self.peer_name, self.peer.get("ip"), box["error"])
                on_reply(None)
            else:
                self.peer_reachable = True
                on_reply(box["reply"])
        self._widget.after(50, check)

    # -- connect / disconnect ----------------------------------------------------
    def connect(self):
        """Ask the other PC first; connect only if it does not hold the SuperK."""
        if self._closed or self.status in ("connected", "connecting", "checking", "requesting"):
            return
        self.blocker = ""
        self._retried = False
        self.retrying = False
        if not self.peer:
            self._open_unless_control()
            return
        self.status, self.error = "checking", ""
        self._notify()

        def got(reply):
            if self.status != "checking":
                return  # disconnected meanwhile
            # Prefer "CONTROL is connected to the SuperK" over "CONTROL is open" (older peers send only that).
            holds = reply.get("control_holds") if reply else None
            self.peer_control = bool(holds) if holds is not None else bool(reply and reply.get("control_running"))
            if reply and reply.get("holds"):
                self._set_held()
            elif holds:  # CONTROL there is connected: don't knock (the slider still can)
                self._set_blocked("control_peer", self._control_peer_text(sure=True))
            else:
                self._open_unless_control()
        self._ask_peer({"op": "status"}, got)

    def _open_unless_control(self):
        """Connect, unless NKT CONTROL on this PC is connected to the SuperK (then say so
        without trying, so CONTROL's link is not disturbed)."""
        from qt3utils.applications.qt3microscope import superk_peer
        if superk_peer.control_holds(self.laser_ip, self.laser_port):
            self._set_blocked("control_here", self._control_here_text())
        else:
            self._open()

    @staticmethod
    def _control_here_text():
        return ("NKT CONTROL on this PC holds the SuperK. Click Show CONTROL, close its "
                "Ethernet connection (or CONTROL), then Connect again.")

    def _control_peer_text(self, sure=False):
        return (f"NKT CONTROL on the {self.peer_name} holds the SuperK{'' if sure else ' (or it is off)'}. "
                "Close CONTROL's link there, then Connect (or slide to try again).")

    def _set_held(self):
        self.status, self.held_by = "held", self.peer_name
        self.error = ""
        self._notify()
        self._say(f"The {self.held_by} QT3 Microscope has the SuperK. Slide to take control.", "warning")
        self._widget.after(HELD_RECHECK_MS, self._recheck_held)

    def _recheck_held(self):
        """While the other PC holds it, check now and then whether it let go."""
        if self.status != "held" or self._closed:
            return

        def got(reply):
            if self.status != "held":
                return
            if reply is not None and not reply.get("holds"):
                self.status, self.held_by = "not connected", ""
                self._notify()
                self._say(f"The {self.peer_name} QT3 Microscope let go of the SuperK. Press Connect to use it.")
            else:
                self._widget.after(HELD_RECHECK_MS, self._recheck_held)
        self._ask_peer({"op": "status"}, got)

    def _open(self):
        self.status, self.error, self.held_by = "connecting", "", ""
        self._notify()

        def ok(state):
            if self.status != "connecting":  # disconnected while it opened
                self.control.close()
                return
            self.status, self.state = "connected", state
            _save_superk_connected(True)
            self._notify()
            if not self._polling:
                self._polling = True
                self._widget.after(SUPERK_POLL_MS, self._poll)
        self.run(self.control.open(), ok, "connect", self._open_failed)

    def _open_failed(self, error):
        """The laser refused or did not answer: find out why (CONTROL here, CONTROL there, or off)."""
        if self.status != "connecting":
            return
        from qt3utils.applications.qt3microscope import superk_peer
        box = {}

        def work():
            holds = superk_peer.control_holds(self.laser_ip, self.laser_port)
            box["here"] = holds if holds is not None else superk_peer.control_running()

        t = threading.Thread(target=work, name="superk-control-check", daemon=True)
        t.start()

        def check():
            if t.is_alive():
                self._widget.after(50, check)
                return
            if self.status != "connecting":
                return
            if box.get("here"):
                self._set_blocked("control_here", self._control_here_text())
            elif self.peer_control:
                self._set_blocked("control_peer", self._control_peer_text())
            elif not getattr(self, "_retried", True):
                # Right after CONTROL lets go the first try often fails and the second works
                # (TQLM 2026-12-03): try once more before saying it is off.
                self._retried = True
                self.retrying = True
                logger.info("SuperK: no answer (%s); trying once more in %g s", error, RETRY_MS / 1000)
                self._notify()

                def again():
                    if self.status == "connecting" and not self._closed:
                        self.retrying = False
                        self._open()
                self._widget.after(RETRY_MS, again)
            elif self.peer and self.peer_reachable is False:
                # The other PC's QT3 Microscope didn't answer, so CONTROL there can't be ruled out.
                self.retrying = False
                self._set_blocked("unsure",
                                  f"The SuperK isn't answering. It may be off, or NKT CONTROL on the {self.peer_name} "
                                  f"may have it (QT3 Microscope isn't running there, so it can't check). "
                                  f"Slide to try again. ({error})")
            else:
                self.retrying = False
                self._set_blocked("off",
                                  "The SuperK isn't answering. Is it turned on (power switch and key)? "
                                  f"({error})")
        self._widget.after(50, check)

    def _set_blocked(self, blocker, text):
        self.status, self.blocker, self.error = "blocked", blocker, text
        self._notify()
        self._say(text, "warning")

    def dismiss(self):
        """The × next to a connection message: forget a failed Connect or a lost link
        (back to "not connected"); nothing is sent to the laser or the other PC."""
        if self.status == "error":
            self.disconnect(remember=False)
        elif self.status == "blocked":
            self.status, self.blocker, self.error = "not connected", "", ""
            self._notify()

    def take_over(self):
        """The slide-to-take-control: from the other QT3 Microscope (it lets go), or try past CONTROL there."""
        if self.status == "held":
            self.request_control()
        elif self.status == "blocked":
            self._open()

    def show_control(self):
        """Bring CONTROL to the front; Connect then tries again (after CONTROL lets go)."""
        from qt3utils.applications.qt3microscope import superk_peer
        if superk_peer.show_control():
            self._say("Close CONTROL's Ethernet connection (or CONTROL), then press Connect.")
        else:
            self._say("Could not find NKT CONTROL's window on this PC. If it is closed, press Connect.")
        self.status, self.blocker = "not connected", ""
        self._notify()

    def request_control(self):
        """Ask the other PC to let go of the SuperK, then connect once it has."""
        if not self.peer or self.status in ("connected", "connecting", "requesting"):
            return
        self.status, self.error = "requesting", ""
        self._notify()
        self._say(f"Asked the {self.peer_name} QT3 Microscope to let go of the SuperK...")
        start = time.monotonic()

        def sent(reply):
            if self.status != "requesting":
                return
            if reply is None:
                # Not reachable: it is not running, or its firewall blocks us. Just try.
                self._open()
                return
            self._widget.after(500, wait)

        def wait():
            if self.status != "requesting":
                return

            def got(reply):
                if self.status != "requesting":
                    return
                if reply is None or not reply.get("holds"):
                    self._open()
                elif time.monotonic() - start > REQUEST_WAIT_S:
                    self.status, self.held_by = "held", self.peer_name
                    self._notify()
                    why = " (it is running a calibration sweep)" if reply.get("busy") else ""
                    self._say(f"The {self.peer_name} QT3 Microscope kept the SuperK{why}.", "warning")
                    self._widget.after(HELD_RECHECK_MS, self._recheck_held)
                else:
                    self._widget.after(1000, wait)
            self._ask_peer({"op": "status"}, got)
        self._ask_peer({"op": "release", "from": self.setup}, sent)

    def disconnect(self, remember=True):
        """Let go of the SuperK. Emission is left as it is."""
        was = self.status
        self.status = "not connected"
        self.state = None
        self.held_by = ""
        self.blocker = ""
        if remember:
            _save_superk_connected(False)
        if was in ("connected", "connecting", "error"):
            self.control.close()
        self._notify()

    def _poll(self):
        if not self.connected or self._closed:
            self._polling = False
            return
        if not self.paused:
            def ok(state):
                if self.connected:
                    self.state = state
                    self._notify()
            self.run(self.control.read_state(), ok, "read")
        self._widget.after(SUPERK_POLL_MS, self._poll)

    # -- requests from the other PC ------------------------------------------
    def _peer_tick(self):
        if self._closed or self.listener is None:
            return
        for req in self.listener.pop_requests():
            self._release_for(req)
        self._widget.after(PEER_TICK_MS, self._peer_tick)

    def _release_for(self, req):
        who = req.get("from") or req.get("ip") or self.peer_name
        if self.status not in ("connected", "connecting", "error"):
            return
        if self.paused:
            ok = messagebox.askyesno(
                "SuperK requested",
                f"The {who} QT3 Microscope asks for the SuperK, but a calibration sweep is using it here.\n\n"
                "Stop using the SuperK here and let it go?",
                parent=self._widget.winfo_toplevel())
            if not ok:
                self._say(f"Kept the SuperK for the sweep ({who} asked for it).")
                return
        # Remembered as disconnected, so the next launch here does not reconnect.
        self.disconnect()
        self._say(f"The {who} QT3 Microscope took the SuperK at {time.strftime('%H:%M')}. "
                  "Emission was left as it was.", "warning")

    # -- writes (SuperK section) -------------------------------------------------
    def _write(self, future, what, on_ok=None, on_error=None):
        def ok(state):
            self.state = state
            self._notify()
            if on_ok:
                on_ok(state)
        self.run(future, ok, what, on_error)

    def set_filter(self, center_nm, bandwidth_nm, on_ok=None, on_error=None):
        self._write(self.control.set_filter(center_nm, bandwidth_nm, None), "set filter", on_ok, on_error)

    def set_emission(self, on, on_ok=None, on_error=None):
        self._write(self.control.set_emission(on), "set emission", on_ok, on_error)

    def set_shutter(self, open_, on_ok=None, on_error=None):
        self._write(self.control.set_shutter(open_), "set shutter", on_ok, on_error)

    def set_power(self, power_mw, on_ok=None, on_error=None):
        self._write(self.control.set_power(power_mw), "set power", on_ok, on_error)

    def set_picker_ratio(self, ratio, on_ok=None, on_error=None):
        self._write(self.control.set_picker_ratio(ratio), "set rep rate", on_ok, on_error)

    def close(self):
        """Window closing: let go of the SuperK (emission untouched) and stop listening."""
        if self._closed:
            return
        self._closed = True
        if self.listener is not None:
            self.listener.stop()
        if self.status not in ("not connected", "held"):
            self.status = "not connected"
            try:
                self.control.close().result(timeout=3)
            except Exception:
                pass


def get_link(hub, widget, connection=None, setup=""):
    """The window's SuperK link (made on first use and kept as hub.superk_link)."""
    link = getattr(hub, "superk_link", None)
    if link is None:
        link = SuperKLink(widget, connection, setup=setup, hub=hub)
        hub.superk_link = link
        hub.on_close(link.close)
        if was_connected():
            widget.after(800, link.connect)
    return link
