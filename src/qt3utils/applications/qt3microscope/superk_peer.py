"""
SuperK hand-over between the two microscopes' PCs (VQLM 3.3.44.51, TQLM 3.3.44.52).

The SuperK CHROMATUNE takes one Ethernet client at a time, and its fiber moves
between the microscopes. So that one QT3 Microscope does not fight the other
for the laser, each one runs a tiny listener on the lab network (TCP port
50557). Before connecting to the SuperK, a PC asks the other one whether it
holds the SuperK, and it can ask the other one to let go ("Request control").

Messages are one line of JSON each way:
    {"op": "status"}                    -> {"ok": true, "setup": "TQLM", "holds": true, "busy": false,
                                            "control_running": false (NKT CONTROL open on that PC), ...}
    {"op": "release", "from": "VQLM"}   -> {"ok": true, "accepted": true}   (released soon after)

Windows lets the other PC in only with a firewall rule (admin PowerShell, once):
    VQLM: New-NetFirewallRule -DisplayName "QT3 Microscope SuperK link (from TQLM)" -Direction Inbound
          -Protocol TCP -LocalPort 50557 -RemoteAddress 3.3.44.52 -Action Allow
    TQLM: same with "(from VQLM)" and -RemoteAddress 3.3.44.51

Test the link between the PCs (no SuperK needed, nothing touches the laser):
    on one PC:        python -m qt3utils.applications.qt3microscope.superk_peer listen
    on the other PC:  python -m qt3utils.applications.qt3microscope.superk_peer ask 3.3.44.51
"""

import json
import logging
import queue
import socket
import sys
import threading
import time

logger = logging.getLogger(__name__)

PORT = 50557
ASK_TIMEOUT_S = 2.0
CONTROL_CHECK_S = 3
MAX_LINE = 4096


CONTROL_EXE = "CONTROL.exe"  # NKT CONTROL: C:\Program Files (x86)\NKT Photonics\CONTROL\CONTROL.exe
CONTROL_TITLE = "CONTROL - Version"  # its main window title starts with this


def _control_running_toolhelp():
    """Process list through the Windows API (milliseconds). None if it fails."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        target = CONTROL_EXE.lower()
        while ok:
            if entry.szExeFile.lower() == target:
                return True
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        return False
    finally:
        k32.CloseHandle(snap)


def control_running():
    """True if NKT CONTROL is running on this PC (False off Windows).

    Uses the Windows process list directly; tasklist (which took ~4 s on the
    TQLM) is only the fallback.
    """
    if not sys.platform.startswith("win"):
        return False
    try:
        found = _control_running_toolhelp()
        if found is not None:
            return found
    except Exception as e:
        logger.info("process list failed, using tasklist: %r", e)
    import subprocess
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {CONTROL_EXE}", "/NH", "/FO", "CSV"],
                             capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception as e:
        logger.info("tasklist failed: %r", e)
        return False
    return CONTROL_EXE.lower() in out.lower()


def show_control():
    """Bring NKT CONTROL's window to the front. True if a window was found."""
    if not sys.platform.startswith("win"):
        return False
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value.startswith(CONTROL_TITLE):
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(each, 0)
    if not found:
        return False
    hwnd = found[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True


def ask(ip, message, port=PORT, timeout=ASK_TIMEOUT_S):
    """Send one message to the other PC's listener and return its reply (a dict).

    Raises OSError (refused, timed out, unreachable) or ValueError (bad reply).
    """
    with socket.create_connection((ip, int(port)), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall((json.dumps(message) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n") and len(data) < MAX_LINE:
            chunk = s.recv(MAX_LINE)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data.decode("utf-8"))
    if not isinstance(reply, dict):
        raise ValueError(f"unexpected reply {reply!r}")
    return reply


class PeerListener:
    """Answers the other PC from a background thread.

    status_fn() returns the dict sent for {"op": "status"}; it must be quick and
    thread-safe (e.g. return a dict the Tk thread keeps up to date). Release
    requests are queued; the Tk thread takes them with pop_requests().
    """

    def __init__(self, status_fn, port=PORT, bind=""):
        self.status_fn = status_fn
        self.port = int(port)
        self.bind = bind
        self.requests = queue.Queue()
        self.error = ""
        self._sock = None
        self._stop = False
        self._thread = None
        self._control = False  # NKT CONTROL running here, refreshed in the background

    def start(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if sys.platform.startswith("win"):
                # Do not let a second copy of the program share the port.
                s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", 0x7FFFFFFB), 1)
            s.bind((self.bind, self.port))
            s.listen(4)
            s.settimeout(0.5)
        except OSError as e:
            self.error = f"could not listen on port {self.port}: {e}"
            logger.warning("SuperK peer listener: %s", self.error)
            return False
        self._sock = s
        self._thread = threading.Thread(target=self._loop, name="superk-peer", daemon=True)
        self._thread.start()
        threading.Thread(target=self._watch_control, name="superk-peer-control", daemon=True).start()
        return True

    def _watch_control(self):
        # Checked here, not per request, so a reply never waits on the process list.
        while not self._stop:
            try:
                self._control = control_running()
            except Exception:
                pass
            for _ in range(CONTROL_CHECK_S * 2):
                if self._stop:
                    return
                time.sleep(0.5)

    def stop(self):
        self._stop = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass

    def pop_requests(self):
        out = []
        while True:
            try:
                out.append(self.requests.get_nowait())
            except queue.Empty:
                return out

    def _loop(self):
        while not self._stop:
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(conn, addr)
            except Exception as e:
                logger.warning("SuperK peer: request from %s failed: %r", addr, e)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn, addr):
        conn.settimeout(2.0)
        data = b""
        while not data.endswith(b"\n") and len(data) < MAX_LINE:
            chunk = conn.recv(MAX_LINE)
            if not chunk:
                break
            data += chunk
        try:
            msg = json.loads(data.decode("utf-8"))
            op = msg.get("op")
        except Exception:
            msg, op = {}, None
        if op == "status":
            reply = dict(self.status_fn())
            reply["control_running"] = self._control
            reply["ok"] = True
        elif op == "release":
            self.requests.put({"from": str(msg.get("from", addr[0])), "ip": addr[0], "time": time.time()})
            reply = {"ok": True, "accepted": True}
        else:
            reply = {"ok": False, "error": f"unknown request {op!r}"}
        conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))


def _main(argv):
    usage = ("python -m qt3utils.applications.qt3microscope.superk_peer listen\n"
             "python -m qt3utils.applications.qt3microscope.superk_peer ask <other PC's IP>")
    if len(argv) >= 1 and argv[0] == "listen":
        me = socket.gethostname()
        listener = PeerListener(lambda: {"setup": me, "holds": False, "busy": False, "test": True})
        if not listener.start():
            print("FAILED:", listener.error)
            print("Is QT3 Microscope (or another listen test) already running on this PC?")
            return 1
        print(f"Listening on TCP port {PORT} as '{me}'. Leave this open, run 'ask' on the other PC.")
        print("Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(0.5)
                for r in listener.pop_requests():
                    print(f"  release request from {r['from']} ({r['ip']})")
        except KeyboardInterrupt:
            listener.stop()
            print("Stopped.")
        return 0
    if len(argv) >= 2 and argv[0] == "ask":
        ip = argv[1]
        t0 = time.perf_counter()
        try:
            reply = ask(ip, {"op": "status"}, timeout=3.0)
        except socket.timeout:
            print(f"FAILED: no answer from {ip}:{PORT} within 3 s.")
            print("Most likely the firewall rule is missing on that PC (or 'listen' is not running there).")
            return 1
        except ConnectionRefusedError:
            print(f"FAILED: {ip} refused the connection: the PC is reachable but nothing is listening.")
            print("Start 'listen' on that PC first.")
            return 1
        except OSError as e:
            print(f"FAILED: {e}")
            return 1
        dt = (time.perf_counter() - t0) * 1000
        print(f"OK: {ip} answered in {dt:.0f} ms: {reply}")
        return 0
    print(usage)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
