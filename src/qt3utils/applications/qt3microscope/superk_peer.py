"""
SuperK hand-over between the two microscopes' PCs (VQLM 3.3.44.51, TQLM 3.3.44.52).

The SuperK CHROMATUNE takes one Ethernet client at a time, and its fiber moves
between the microscopes. So that one QT3 Microscope does not fight the other
for the laser, each one runs a tiny listener on the lab network (TCP port
50557). Before connecting to the SuperK, a PC asks the other one whether it
holds the SuperK, and it can ask the other one to let go ("Request control").

Messages are one line of JSON each way:
    {"op": "status"}                    -> {"ok": true, "setup": "TQLM", "holds": true, "busy": false,
                                            "control_running": false (NKT CONTROL open on that PC),
                                            "control_holds": false (CONTROL connected to the SuperK; null = unknown), ...}
    {"op": "release", "from": "VQLM"}   -> {"ok": true, "accepted": true}   (released soon after)

Windows lets the other PC in only with a firewall rule (admin PowerShell, once):
    VQLM: New-NetFirewallRule -DisplayName "QT3 Microscope SuperK link (from TQLM)" -Direction Inbound
          -Protocol TCP -LocalPort 50557 -RemoteAddress 3.3.44.52 -Action Allow
    TQLM: same with "(from VQLM)" and -RemoteAddress 3.3.44.51

Test the link between the PCs (no SuperK needed, nothing touches the laser):
    on one PC:        python -m qt3utils.applications.qt3microscope.superk_peer listen
    on the other PC:  python -m qt3utils.applications.qt3microscope.superk_peer ask 3.3.44.51
Check whether NKT CONTROL on this PC is connected to the SuperK:
    python -m qt3utils.applications.qt3microscope.superk_peer control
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
    """Process list through the Windows API (milliseconds)."""
    return CONTROL_EXE.lower() in _process_names().values()


def control_running():
    """True if NKT CONTROL is running on this PC (False off Windows).

    Uses the Windows process list directly; tasklist (which took ~4 s on the
    TQLM) is only the fallback.
    """
    if not sys.platform.startswith("win"):
        return False
    try:
        return _control_running_toolhelp()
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


def _process_names():
    """{pid: exe name lower case} from the Windows process list."""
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
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise OSError("no process snapshot")
    names = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            names[entry.th32ProcessID] = entry.szExeFile.lower()
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return names


def _tcp_owners(remote_ip, remote_port):
    """PIDs with an ESTABLISHED IPv4 TCP connection to remote_ip:remote_port (GetExtendedTcpTable)."""
    import ctypes
    import struct
    from ctypes import wintypes
    iphlp = ctypes.WinDLL("iphlpapi")
    fn = iphlp.GetExtendedTcpTable
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG,
                   ctypes.c_int, wintypes.ULONG]
    fn.restype = wintypes.DWORD
    size = wintypes.DWORD(0)
    buf = None
    for _ in range(5):
        buf = ctypes.create_string_buffer(max(size.value, 4))
        # AF_INET = 2, TCP_TABLE_OWNER_PID_ALL = 5
        res = fn(buf, ctypes.byref(size), False, 2, 5, 0)
        if res == 0:
            break
        if res != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise OSError(f"GetExtendedTcpTable error {res}")
    else:
        raise OSError("GetExtendedTcpTable: table kept growing")
    raw = buf.raw
    (n,) = struct.unpack_from("<I", raw, 0)
    want_ip = socket.inet_aton(remote_ip)
    pids = set()
    for i in range(n):
        # MIB_TCPROW_OWNER_PID: state, local addr, local port, remote addr, remote port, pid (6 DWORDs)
        state, _la, _lp, ra, rp, pid = struct.unpack_from("<I4sI4sII", raw, 4 + 24 * i)
        port = ((rp & 0xFF) << 8) | ((rp >> 8) & 0xFF)  # network byte order in the low 16 bits
        if state == 5 and ra == want_ip and port == int(remote_port):  # 5 = ESTABLISHED
            pids.add(pid)
    return pids


def control_holds(laser_ip, laser_port=10001):
    """True if NKT CONTROL on this PC has an open connection to the SuperK (seen on the
    TQLM 2026-12-03: CONTROL keeps a TCP connection to 3.3.44.56:10001 while linked).
    None if it can't be checked (not Windows, or the Windows calls failed)."""
    if not sys.platform.startswith("win") or not laser_ip or str(laser_ip).upper() == "SIM":
        return None
    try:
        pids = _tcp_owners(str(laser_ip), laser_port)
        if not pids:
            return False
        names = _process_names()
        return any(names.get(pid) == CONTROL_EXE.lower() for pid in pids)
    except Exception as e:
        logger.info("could not check CONTROL's SuperK connection: %r", e)
        return None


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

    def __init__(self, status_fn, port=PORT, bind="", laser_ip=None, laser_port=10001):
        self.status_fn = status_fn
        self.port = int(port)
        self.bind = bind
        self.requests = queue.Queue()
        self.error = ""
        self._sock = None
        self._stop = False
        self._thread = None
        self._control = False  # NKT CONTROL running here, refreshed in the background
        self._holds = None  # CONTROL connected to the SuperK here (None: unknown)
        self.laser_ip, self.laser_port = laser_ip, laser_port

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
                self._holds = control_holds(self.laser_ip, self.laser_port) if self.laser_ip else None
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
            reply["control_holds"] = self._holds
            reply["ok"] = True
        elif op == "release":
            self.requests.put({"from": str(msg.get("from", addr[0])), "ip": addr[0], "time": time.time()})
            reply = {"ok": True, "accepted": True}
        else:
            reply = {"ok": False, "error": f"unknown request {op!r}"}
        conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))


def _main(argv):
    usage = ("python -m qt3utils.applications.qt3microscope.superk_peer listen\n"
             "python -m qt3utils.applications.qt3microscope.superk_peer ask <other PC's IP>\n"
             "python -m qt3utils.applications.qt3microscope.superk_peer control [SuperK IP]")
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
    if len(argv) >= 1 and argv[0] == "control":
        ip = argv[1] if len(argv) >= 2 else "3.3.44.56"
        t0 = time.perf_counter()
        running = control_running()
        holds = control_holds(ip)
        dt = (time.perf_counter() - t0) * 1000
        print(f"NKT CONTROL running: {running}. Connected to the SuperK at {ip}: {holds}. ({dt:.0f} ms)")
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
