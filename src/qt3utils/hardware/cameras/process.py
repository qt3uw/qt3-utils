"""
Run a camera driver in its own helper process.

Some camera SDKs (NIT's NITLibrary) hold Python's interpreter lock while
they open the camera, which freezes QT3 Microscope's whole window for a few
seconds even though the open runs on a background thread. With
own_process: true in the profile's camera: section, the driver runs in a
helper process instead, and the window only waits on a pipe, which doesn't
hold the lock. The SDK's frame callbacks also run there, off the window.

ProcessCamera offers the same calls as any Camera; each call is sent over a
local named pipe (or a socket on 127.0.0.1 outside Windows) and answered by
the helper. read() returns the helper's newest frame. The helper exits when
the camera is closed or when QT3 Microscope goes away.

The helper is started as: python -m qt3utils.hardware.cameras.process
"""

import logging
import os
import secrets
import subprocess
import sys
import threading
import time
import traceback

from multiprocessing.connection import Client, Listener

from qt3utils.hardware.cameras.base import Camera

logger = logging.getLogger(__name__)

AUTHKEY_ENV = "QT3_CAMERA_AUTHKEY"
ADDRESS_ENV = "QT3_CAMERA_ADDRESS"
START_TIMEOUT_S = 60.0   # helper start-up (imports) before it connects back


class CameraProcessError(RuntimeError):
    pass


def no_busy_cursor():
    """Windows shows the 'working in background' cursor for a few seconds
    after starting a program that never opens a window. STARTF_FORCEOFFFEEDBACK
    turns that off for the helper (and nit.py's hidden console)."""
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= 0x00000080  # STARTF_FORCEOFFFEEDBACK
    return si


class ProcessCamera(Camera):
    """A Camera whose driver runs in a helper process (see module docstring)."""

    def __init__(self, cfg):
        self.cfg = dict(cfg)
        self.model = str(self.cfg.get("driver", "camera"))
        self.bit_depth = 16
        self._proc = None
        self._conn = None
        self._lock = threading.Lock()

    # ----- helper process -----
    def _start(self):
        family = "AF_PIPE" if sys.platform == "win32" else "AF_INET"
        authkey = secrets.token_bytes(16)
        listener = Listener(("127.0.0.1", 0) if family == "AF_INET" else None,
                            family=family, authkey=authkey)
        env = dict(os.environ)
        env[AUTHKEY_ENV] = authkey.hex()
        addr = listener.address
        env[ADDRESS_ENV] = addr if isinstance(addr, str) else f"{addr[0]}:{addr[1]}"
        # The helper must import qt3utils the same way this program did.
        # (Not the launching script's own folder: its modules could shadow others.)
        script_dir = os.path.dirname(os.path.abspath(sys.argv[0])) if sys.argv and sys.argv[0] else None
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p and os.path.abspath(p) != script_dir)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen([sys.executable, "-m", "qt3utils.hardware.cameras.process"],
                                      env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, creationflags=flags,
                                      startupinfo=no_busy_cursor())
        # Accept with a deadline: if the helper dies before connecting, say why.
        result = {}

        def accept():
            try:
                result["conn"] = listener.accept()
            except Exception as e:  # listener closed below
                result["error"] = e

        t = threading.Thread(target=accept, daemon=True)
        t.start()
        deadline = time.time() + START_TIMEOUT_S
        while t.is_alive() and time.time() < deadline and self._proc.poll() is None:
            t.join(0.1)
        if "conn" not in result:
            err = ""
            if self._proc.poll() is not None:
                err = (self._proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            self._kill()
            listener.close()
            raise CameraProcessError("the camera helper process did not start"
                                     + (f": {err.splitlines()[-1]}" if err else ""))
        listener.close()
        self._conn = result["conn"]
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self):
        """Pass the helper's own error output to our log (and keep its pipe from filling)."""
        proc = self._proc
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    logger.debug("camera helper: %s", text)
        except Exception:
            pass

    def _call(self, method, *args):
        with self._lock:
            if self._conn is None:
                raise CameraProcessError("the camera helper process is not running")
            try:
                self._conn.send((method, args))
                status, value = self._conn.recv()
            except (EOFError, OSError, BrokenPipeError) as e:
                self._conn = None
                self._kill()
                raise CameraProcessError(f"the camera helper process stopped ({e!r})") from e
        if status == "ok":
            return value
        message, tb = value
        logger.debug("camera helper %s failed:\n%s", method, tb)
        raise RuntimeError(message)

    def _kill(self):
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    # ----- Camera interface -----
    def open(self):
        if self._conn is None:
            self._start()
        attrs = self._call("open", self.cfg)
        self.model = attrs.get("model", self.model)
        self.bit_depth = attrs.get("bit_depth", self.bit_depth)

    def close(self):
        if self._conn is not None:
            try:
                self._call("close")
            except Exception as e:
                logger.debug("camera helper close: %r", e)
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None
        proc = self._proc
        if proc is not None:
            try:
                proc.wait(3.0)
            except subprocess.TimeoutExpired:
                pass
        self._kill()

    def info(self):
        return self._call("info")

    def exposure_range_ms(self):
        return self._call("exposure_range_ms")

    def get_exposure_ms(self):
        return self._call("get_exposure_ms")

    def set_exposure_ms(self, ms):
        return self._call("set_exposure_ms", ms)

    def gain_range_db(self):
        return self._call("gain_range_db")

    def get_gain_db(self):
        return self._call("get_gain_db")

    def set_gain_db(self, db):
        return self._call("set_gain_db", db)

    def mode_names(self):
        return self._call("mode_names")

    def get_mode(self):
        return self._call("get_mode")

    def set_mode(self, name):
        return self._call("set_mode", name)

    def start(self):
        if self._conn is None:  # the helper stopped (crash): Play starts a new one
            logger.warning("camera helper process gone: reopening the camera")
            self.open()
        return self._call("start")

    def stop(self):
        return self._call("stop")

    def read(self, timeout_s=0.5):
        return self._call("read", timeout_s)


# ----- helper side -----
ALLOWED = {"info", "exposure_range_ms", "get_exposure_ms", "set_exposure_ms", "gain_range_db",
           "get_gain_db", "set_gain_db", "mode_names", "get_mode", "set_mode", "start", "stop",
           "read"}


def _serve(conn):
    from qt3utils.hardware.cameras.base import make_camera
    cam = None
    try:
        while True:
            try:
                method, args = conn.recv()
            except (EOFError, OSError):
                return  # QT3 Microscope closed the pipe or went away
            try:
                if method == "open":
                    cfg = dict(args[0])
                    cfg.pop("own_process", None)
                    cam = make_camera(cfg)
                    cam.open()
                    value = {"model": cam.model, "bit_depth": getattr(cam, "bit_depth", 16)}
                elif method == "close":
                    if cam is not None:
                        c, cam = cam, None
                        c.close()
                    conn.send(("ok", None))
                    return
                elif method in ALLOWED:
                    if cam is None:
                        raise RuntimeError("the camera is not open")
                    value = getattr(cam, method)(*args)
                else:
                    raise RuntimeError(f"unknown camera call {method!r}")
                conn.send(("ok", value))
            except Exception as e:
                conn.send(("error", (str(e) or repr(e), traceback.format_exc())))
    finally:
        if cam is not None:
            try:
                cam.close()
            except Exception:
                pass


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    address = os.environ[ADDRESS_ENV]
    if sys.platform != "win32":
        host, port = address.rsplit(":", 1)
        address = (host, int(port))
    conn = Client(address, authkey=bytes.fromhex(os.environ[AUTHKEY_ENV]))
    try:
        _serve(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
