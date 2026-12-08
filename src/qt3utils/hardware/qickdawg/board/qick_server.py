"""
QICK-DAWG board server: Pyro4 name server + QICK daemon in one process.

This script runs ON THE QICK-DAWG BOARD (the PYNQ Linux on the RFSoC), not on
the lab PC. It replaces the two notebooks from qick-dawg's run_server folder
(name_server.ipynb and qick_daemon.ipynb) and keeps the same names, so
existing notebooks that call ``qickdawg.start_client(...)`` keep working.

What it does differently from the notebooks:

* Runs as a systemd service: it starts when the board boots and systemd
  restarts it within seconds if it crashes or stops answering.
* Waits for the board's network address to exist before binding (the USB
  network link can come up late after a reboot).
* Uses a bigger Pyro4 thread pool (200 instead of 40). Every client
  connection holds one server thread; connections from notebooks or apps that
  crashed, slept, or lost the link pile up until the pool is full, after
  which the board refuses new connections with "no free workers".
* Turns on aggressive TCP keepalive (see --install) so the kernel notices a
  dead client within about two minutes and frees its thread.
* A watchdog checks the name server and the QICK object every 30 s and exits
  (so systemd restarts everything) if either stops answering.
* Keeps track of the laser gate pin (added 2026-12-08). The pin can't be read
  back, but every QICK program reaches the board through load_bin_program, so
  the server reads the program and works out where it leaves the laser pin.
  laser_on/laser_off, PL intensity, ODMR or any notebook sequence all count.
  The result goes to laser_state.json next to this script (it survives
  restarts) and to the journal, and clients ask for it with soc.laser_state().
  Loading the firmware at service start sets the pin low, so that is recorded
  as OFF.

Install on the board (once, over ssh, as the xilinx user):

    sudo python3 qick_server.py --install --host 192.168.2.99 --bitfile /home/xilinx/jupyter_notebooks/qick-dawg/firmware/photon_counting/qick_4x2.bit

Then:

    sudo systemctl status qick-server
    sudo journalctl -u qick-server -f
    sudo systemctl restart qick-server
    sudo python3 qick_server.py --uninstall

Run by hand (for testing, after stopping the service and the notebooks):

    sudo -E /usr/local/share/pynq-venv/bin/python qick_server.py --host 192.168.2.99 --bitfile ...
"""

import argparse
import logging
import os
import shlex
import socket
import subprocess
import sys
import threading
import time

logger = logging.getLogger("qick_server")

SERVICE_NAME = "qick-server"
SERVICE_PATH = f"/etc/systemd/system/{SERVICE_NAME}.service"
SYSCTL_PATH = "/etc/sysctl.d/90-qick-server-keepalive.conf"
INSTALL_DIR = "/home/xilinx/qick_server"
PYNQ_PYTHON = "/usr/local/share/pynq-venv/bin/python"

DEFAULT_HOST = "192.168.2.99"
DEFAULT_PORT = 8888
DEFAULT_NAME = "myqick"
DEFAULT_BOARD = "RFSoC4x2"
DEFAULT_BOOT_SETTLE_S = 120
DEFAULT_LASER_PIN = 0  # NVConfiguration.laser_gate_pmod on the VQLM
LASER_STATE_PATH = os.path.join(INSTALL_DIR, "laser_state.json")
DEFAULT_BITFILE = "/home/xilinx/jupyter_notebooks/qick-dawg/firmware/photon_counting/qick_4x2.bit"

# Kernel TCP keepalive: first probe after 60 s idle, then every 10 s, give up
# after 6 failed probes. A client that vanished is dropped after ~2 minutes
# instead of the Linux default of more than 2 hours.
SYSCTL_TEXT = (
    "# Installed by qick_server.py: drop dead Pyro4 client connections quickly\n"
    "net.ipv4.tcp_keepalive_time = 60\n"
    "net.ipv4.tcp_keepalive_intvl = 10\n"
    "net.ipv4.tcp_keepalive_probes = 6\n"
)

WATCHDOG_PERIOD_S = 30
WATCHDOG_FAILURES_BEFORE_EXIT = 3


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

def configure_pyro():
    import Pyro4
    Pyro4.config.REQUIRE_EXPOSE = False
    Pyro4.config.SERIALIZER = "pickle"
    Pyro4.config.SERIALIZERS_ACCEPTED = set(["pickle"])
    Pyro4.config.PICKLE_PROTOCOL_VERSION = 4
    Pyro4.config.SERVERTYPE = "thread"
    Pyro4.config.THREADPOOL_SIZE = 200
    Pyro4.config.THREADPOOL_SIZE_MIN = 8
    # No server COMMTIMEOUT on purpose: an idle notebook must not be cut off.
    # Dead clients are removed by TCP keepalive instead.
    return Pyro4


def wait_for_address(host, timeout_s=None):
    """Block until `host` can be bound on this machine (the interface is up)."""
    t0 = time.time()
    warned = False
    while True:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((host, 0))
            return
        except OSError as e:
            if not warned:
                logger.warning("Address %s is not up yet (%s); waiting...", host, e)
                warned = True
        finally:
            s.close()
        if timeout_s is not None and time.time() - t0 > timeout_s:
            raise RuntimeError(f"Address {host} never came up")
        time.sleep(2)


def start_name_server(Pyro4, host, port):
    import Pyro4.naming
    while True:
        try:
            ns_uri, ns_daemon, bc_server = Pyro4.naming.startNS(
                host=host, port=port, enableBroadcast=False)
            break
        except OSError as e:
            # Usually "address already in use": an old notebook is still
            # running the name server. Keep retrying so it recovers on its own.
            logger.warning("Cannot start name server on %s:%s (%s); retrying in 5 s",
                           host, port, e)
            time.sleep(5)
    thread = threading.Thread(target=ns_daemon.requestLoop, name="pyro-ns", daemon=True)
    thread.start()
    logger.info("Name server running at %s", ns_uri)
    return ns_daemon, thread


# ---------------------------------------------------------------------------
# Laser pin tracking
# ---------------------------------------------------------------------------

# tProc v1 machine code (qick 0.2.x, qick/asm_v1.py): one 64-bit word per
# instruction, opcode in bits 56-63.
OP_SETI = 0b00010011    # seti ch, p, $r, t: output port ch <- register p/r
OP_REGWI = 0b00011001   # regwi p, $r, imm: register p/r <- imm
# Instructions that write a register, with the page in bits 53-55 and the
# destination register in bits 41-45: pushi, popi, mathi, bitwi, memri, regwi,
# loopnz, math, read, bitw, memr. Only regwi gives a value we can know.
OPS_WRITING_REG = {0b00010000, 0b00010001, 0b00010010, 0b00010110, 0b00010111,
                   OP_REGWI, 0b00110000, 0b01010000, 0b01010011, 0b01010101,
                   0b01010110}
UNTOUCHED = "untouched"


def final_pin_level(binprog, port, bit):
    """
    Where a tProc v1 program leaves one output pin.

    Returns True (high) or False (low) from the program's last write to the
    pin's port, None if that write uses a register whose value can't be known
    from the program, or UNTOUCHED if the program never writes the port.
    """
    regs = {}
    result = UNTOUCHED
    for word in binprog:
        w = int(word)
        op = (w >> 56) & 0xFF
        if op == OP_SETI:
            if (w >> 50) & 0x7 != port:
                continue
            page, reg = (w >> 53) & 0x7, (w >> 36) & 0x1F
            if (page, reg) in regs:
                value = regs[(page, reg)]
            else:
                value = 0 if reg == 0 else None  # register 0 reads as zero
            result = None if value is None else bool((value >> bit) & 1)
        elif op in OPS_WRITING_REG:
            page, reg = (w >> 53) & 0x7, (w >> 41) & 0x1F
            regs[(page, reg)] = (w & 0x7FFFFFFF) if op == OP_REGWI else None
    return result


def _now_text(t=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def _client_text():
    try:
        import Pyro4
        addr = Pyro4.current_context.client_sock_addr
        return str(addr[0]) if addr else "the board"
    except Exception:
        return "unknown client"


class LaserTracker:
    """Remembers where the last program run left the laser gate pin."""

    def __init__(self, path, pin, after_start):
        self.path = path
        self.pin = pin
        self.after_start = after_start  # True/False/None after a firmware load
        self.port = self.bit = None
        self.pending = None  # result of the last loaded program
        self.lock = threading.Lock()
        self.server_started = time.time()
        self.state = self._read() or {"on": None, "since": "", "since_epoch": None,
                                      "source": "none", "detail": "no record yet"}

    def _read(self):
        try:
            import json
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else None
        except (OSError, ValueError):
            return None

    def _record(self, on, source, detail):
        import json
        old = self.state.get("on")
        now = time.time()
        self.state = {"on": on, "since": _now_text(now), "since_epoch": now,
                      "source": source, "detail": detail}
        word = {True: "ON", False: "OFF", None: "UNKNOWN"}[on]
        if on != old or source == "service start":
            logger.info("Laser pin -> %s (%s)", word, detail)
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.path)
        except OSError as e:
            logger.warning("Could not save laser state to %s: %r", self.path, e)

    def firmware_loaded(self, soc):
        """Called once QickSoc is up: find the pin and record the reset."""
        try:
            _, self.port, self.bit, name = soc['tprocs'][0]['output_pins'][self.pin]
            logger.info("Tracking laser pin %d (%s, port %d bit %d)",
                        self.pin, name, self.port, self.bit)
        except Exception as e:
            logger.error("Cannot find output pin %d, laser state not tracked: %r", self.pin, e)
        prev = self.state.get("on")
        prev_word = {True: "ON", False: "OFF", None: "unknown"}[prev]
        with self.lock:
            self._record(self.after_start, "service start",
                         f"firmware loaded at service start (was {prev_word} before)")

    def loaded(self, binprog):
        if self.port is None:
            return
        try:
            if isinstance(binprog, dict):  # tProc v2: not decoded
                level = None
            else:
                level = final_pin_level(binprog, self.port, self.bit)
            n = len(binprog)
        except Exception as e:
            logger.warning("Could not read program for laser state: %r", e)
            level, n = None, 0
        with self.lock:
            self.pending = (level, _client_text(), n)

    def started(self):
        with self.lock:
            if self.pending is None:
                return
            level, client, n = self.pending
            if level == UNTOUCHED:
                return
            detail = f"set by a program from {client}"
            if level is None:
                detail += " (pin value not readable from the program)"
            self._record(level, "program", detail)

    def snapshot(self):
        with self.lock:
            d = dict(self.state)
        d["server_started"] = _now_text(self.server_started)
        d["server_started_epoch"] = self.server_started
        return d


def tracked_soc_class(QickSoc, tracker):
    """QickSoc that reports every program it runs to the laser tracker."""

    class TrackedQickSoc(QickSoc):
        def load_bin_program(self, binprog, *args, **kwargs):
            tracker.loaded(binprog)
            return super().load_bin_program(binprog, *args, **kwargs)

        def start_tproc(self, *args, **kwargs):
            tracker.started()
            return super().start_tproc(*args, **kwargs)

        def start_readout(self, *args, **kwargs):
            tracker.started()
            return super().start_readout(*args, **kwargs)

        def laser_state(self):
            """Last known laser pin state, as a plain dict (see LaserTracker)."""
            return tracker.snapshot()

    TrackedQickSoc.__name__ = QickSoc.__name__
    return TrackedQickSoc


def start_qick_daemon(Pyro4, host, port, server_name, bitfile, tracker=None):
    logger.info("Environment: BOARD=%s XILINX_XRT=%s",
                os.environ.get("BOARD"), os.environ.get("XILINX_XRT"))
    from qick import QickConfig
    try:
        # Import from the submodule so a failure shows the real reason;
        # `from qick import QickSoc` hides it behind a generic ImportError.
        from qick.qick import QickSoc
    except Exception:
        logger.exception("Cannot import QickSoc. PYNQ needs BOARD and XILINX_XRT, which "
                         "normally come from /etc/environment and /etc/profile.d.")
        raise

    ns = Pyro4.locateNS(host=host, port=port)
    daemon = Pyro4.Daemon(host=host)

    logger.info("Loading QICK firmware %s", bitfile)
    if tracker is not None:
        QickSoc = tracked_soc_class(QickSoc, tracker)
    soc = QickSoc(bitfile=bitfile, force_init_clks=True)
    if tracker is not None:
        tracker.firmware_loaded(soc)
    logger.info("QICK initialized:\n%s", QickConfig(soc.get_cfg()))

    # Remove a stale registration from a previous run before re-registering.
    try:
        ns.remove(server_name)
    except Exception:
        pass
    ns.register(server_name, daemon.register(soc))
    for obj in soc.autoproxy:
        daemon.register(obj)
        logger.info("Registered member %s", obj)
    logger.info("Registered QICK as '%s'", server_name)

    thread = threading.Thread(target=daemon.requestLoop, name="pyro-qick", daemon=True)
    thread.start()
    return daemon, thread


def watchdog_ok(Pyro4, host, port, server_name, threads):
    if not all(t.is_alive() for t in threads):
        logger.error("A server thread has stopped")
        return False
    try:
        with Pyro4.locateNS(host=host, port=port) as ns:
            uri = ns.lookup(server_name)
        with Pyro4.Proxy(uri) as soc:
            soc._pyroTimeout = 10
            soc.get_cfg()
        return True
    except Exception as e:
        logger.error("Watchdog check failed: %r", e)
        return False


def wait_for_boot_to_settle(settle_s):
    """
    At boot, PYNQ sets up the USB gadget and the FPGA in the background. Loading
    QICK in the middle of that knocked the board's USB network link off the
    Windows PC (seen 2026-11-06). Wait until the board has been up `settle_s`
    seconds. Restarts after that are not delayed.
    """
    try:
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return
    if uptime < settle_s:
        logger.info("Board booted %.0f s ago; waiting %.0f s for PYNQ to finish booting",
                    uptime, settle_s - uptime)
        time.sleep(settle_s - uptime)


def serve(args):
    wait_for_boot_to_settle(args.boot_settle)
    Pyro4 = configure_pyro()
    wait_for_address(args.host)
    ns_daemon, ns_thread = start_name_server(Pyro4, args.host, args.port)
    after_start = {"off": False, "on": True, "unknown": None}[args.laser_after_start]
    tracker = LaserTracker(LASER_STATE_PATH, args.laser_pin, after_start)
    qick_daemon, qick_thread = start_qick_daemon(
        Pyro4, args.host, args.port, args.name, args.bitfile, tracker)
    logger.info("Ready: clients connect with qickdawg.start_client('%s')", args.host)

    failures = 0
    while True:
        time.sleep(WATCHDOG_PERIOD_S)
        if watchdog_ok(Pyro4, args.host, args.port, args.name, [ns_thread, qick_thread]):
            failures = 0
            continue
        failures += 1
        if failures >= WATCHDOG_FAILURES_BEFORE_EXIT:
            logger.error("Watchdog failed %d times in a row; exiting so systemd restarts us",
                         failures)
            # os._exit: don't wait on threads that may be stuck in hardware calls
            os._exit(1)


# ---------------------------------------------------------------------------
# Install / uninstall as a systemd service
# ---------------------------------------------------------------------------

def unit_text(args, script_path):
    run_args = " ".join(shlex.quote(a) for a in [
        script_path, "--host", args.host, "--port", str(args.port),
        "--name", args.name, "--bitfile", args.bitfile,
        "--boot-settle", str(args.boot_settle),
        "--laser-pin", str(args.laser_pin), "--laser-after-start", args.laser_after_start])
    # The PYNQ venv and XRT environment are normally set up by login shells;
    # a systemd service has to source them itself.
    shell_cmd = (
        "for f in /etc/profile.d/*.sh; do . \"$f\" || true; done; "
        f"exec {PYNQ_PYTHON} -u {run_args}"
    )
    # systemd expands $VAR and %x itself; escape them so bash sees them.
    shell_cmd = shell_cmd.replace("$", "$$").replace("%", "%%")
    return (
        "[Unit]\n"
        "Description=QICK-DAWG Pyro4 name server and QICK daemon\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "StartLimitIntervalSec=0\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "User=root\n"
        # BOARD, XILINX_XRT etc. live here on PYNQ images; logins and Jupyter
        # get them through PAM, but systemd services don't.
        "EnvironmentFile=-/etc/environment\n"
        # qick needs BOARD to import QickSoc. Set it explicitly: on some PYNQ
        # images it is neither in /etc/environment nor in profile.d.
        f"Environment=BOARD={args.board}\n"
        "Environment=XILINX_XRT=/usr\n"
        f"WorkingDirectory={INSTALL_DIR}\n"
        f"ExecStart=/bin/bash -c {shlex.quote(shell_cmd)}\n"
        "Restart=always\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def run(cmd):
    print("+ " + " ".join(cmd))
    subprocess.run(cmd, check=True)


def install(args):
    if os.geteuid() != 0:
        sys.exit("Run the install with sudo.")
    if not os.path.exists(args.bitfile):
        sys.exit(f"Bitfile not found: {args.bitfile}\n"
                 "Use the qick_path from your qick_daemon notebook with --bitfile.")
    if not os.path.exists(PYNQ_PYTHON):
        sys.exit(f"{PYNQ_PYTHON} not found. Is this a PYNQ 3.x image?")

    os.makedirs(INSTALL_DIR, exist_ok=True)
    script_path = os.path.join(INSTALL_DIR, "qick_server.py")
    with open(os.path.abspath(__file__), "r") as src:
        text = src.read()
    with open(script_path, "w", newline="\n") as dst:
        dst.write(text.replace("\r\n", "\n"))
    print(f"Copied server script to {script_path}")

    with open(SYSCTL_PATH, "w", newline="\n") as f:
        f.write(SYSCTL_TEXT)
    run(["sysctl", "-p", SYSCTL_PATH])

    with open(SERVICE_PATH, "w", newline="\n") as f:
        f.write(unit_text(args, script_path))
    print(f"Wrote {SERVICE_PATH}")

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", SERVICE_NAME])
    run(["systemctl", "restart", SERVICE_NAME])
    print("\nInstalled. Do NOT run name_server.ipynb or qick_daemon.ipynb any more.")
    print(f"Watch the log with:  sudo journalctl -u {SERVICE_NAME} -f")


def uninstall(args):
    if os.geteuid() != 0:
        sys.exit("Run the uninstall with sudo.")
    subprocess.run(["systemctl", "disable", "--now", SERVICE_NAME])
    for path in (SERVICE_PATH, SYSCTL_PATH):
        if os.path.exists(path):
            os.remove(path)
            print(f"Removed {path}")
    run(["systemctl", "daemon-reload"])
    print("Uninstalled. You can go back to the run_server notebooks.")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default=DEFAULT_HOST,
                   help="Board IP address the lab PC connects to (default %(default)s)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help="Name server port (default %(default)s)")
    p.add_argument("--name", default=DEFAULT_NAME,
                   help="Name the QICK object is registered under (default %(default)s)")
    p.add_argument("--bitfile", default=DEFAULT_BITFILE, help="QICK firmware .bit file")
    p.add_argument("--boot-settle", type=float, default=DEFAULT_BOOT_SETTLE_S,
                   help="Don't start until the board has been up this many seconds "
                        "(default %(default)s)")
    p.add_argument("--board", default=DEFAULT_BOARD,
                   help="PYNQ board name for the BOARD variable (default %(default)s)")
    p.add_argument("--laser-pin", type=int, default=DEFAULT_LASER_PIN,
                   help="Output pin the laser gate is on, laser_gate_pmod (default %(default)s)")
    p.add_argument("--laser-after-start", choices=["off", "on", "unknown"], default="off",
                   help="Laser state to record after the firmware loads (default %(default)s)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true",
                   help="Install and start as a systemd service (needs sudo)")
    g.add_argument("--uninstall", action="store_true",
                   help="Stop and remove the systemd service (needs sudo)")
    return p.parse_args(argv)


def main(argv=None):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parse_args(argv)
    if args.install:
        install(args)
    elif args.uninstall:
        uninstall(args)
    else:
        serve(args)


if __name__ == "__main__":
    main()
