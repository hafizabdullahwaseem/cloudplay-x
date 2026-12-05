"""Browser (OAuth) authorization driven by rclone itself.

The app starts ``rclone config create <remote> <type>``.  rclone starts its
loopback web server, opens the system browser, waits for the redirect and
writes the token straight into its own config: the token never passes through
this process, the API or the frontend.  This module only watches rclone's
output for the sign-in URL and reports honest state.
"""
from __future__ import annotations

import collections
import re
import subprocess
import threading
import time

from src.core import rclone
from src.core.redact import redact

AUTH_TIMEOUT_S = 300
AUTH_PORT = 53682
_URL = re.compile(r"http://127\.0\.0\.1:\d{2,5}/auth\?state=[A-Za-z0-9_\-]+")


class AuthSession:
    def __init__(self, session_id, account_id, remote, rtype, params, verify, timeout=AUTH_TIMEOUT_S, mode="create"):
        self.session_id, self.account_id = session_id, account_id
        self.remote, self.rtype, self.params = remote, rtype, params
        self.mode = mode                           # "create" a new remote | "reconnect" an existing one
        self.verify = verify                       # callable(remote) -> bool (token present)
        self.state = "starting"
        self.message = "Starting the sign-in helper…"
        self.auth_url = None
        self.expires_at = time.time() + timeout
        self.timeout = timeout
        self.proc = None
        self.tail = collections.deque(maxlen=12)
        self._lock = threading.Lock()
        self._cancel = False
        self.on_end = None

    # ---- lifecycle -----------------------------------------------------
    def start(self):
        exe = rclone._find_rclone()
        if exe is None:
            self._finish("failed", "rclone is not installed.")
            return
        if self.mode == "reconnect":
            args = [exe, "--ask-password=false", "config", "reconnect", f"{self.remote}:"]
        else:
            args = [exe, "--ask-password=false", "config", "create", self.remote, self.rtype,
                    *[f"{k}={v}" for k, v in self.params.items()]]
        reconnect = self.mode == "reconnect"
        try:
            self.proc = subprocess.Popen(args, stdin=subprocess.PIPE if reconnect else subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                         start_new_session=True)
        except OSError as exc:
            self._finish("failed", f"Could not start rclone ({type(exc).__name__}).")
            return
        if reconnect:
            threading.Thread(target=self._answer_prompts, name="cloud-auth-in", daemon=True).start()
        threading.Thread(target=self._pump, name="cloud-auth", daemon=True).start()
        threading.Thread(target=self._watchdog, name="cloud-auth-wd", daemon=True).start()

    def _answer_prompts(self):
        """`rclone config reconnect` asks two fixed yes/no questions ("refresh the token?", "use auto
        config?").  Answer yes to both, one line at a time (rclone discards read-ahead), then leave stdin open."""
        try:
            for _ in range(2):
                time.sleep(1.0)
                if self.proc.poll() is not None or self._cancel:
                    return
                self.proc.stdin.write("y\n")
                self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def _pump(self):
        for line in self.proc.stdout:
            line = line.rstrip()
            m = _URL.search(line)
            with self._lock:
                if m and not self.auth_url:
                    self.auth_url = m.group(0)
                    if self.state == "starting":
                        self.state = "waiting_for_browser"
                        self.message = "Waiting for you to sign in and allow access in your browser."
                self.tail.append(redact(_URL.sub("<sign-in link>", line)))
        rc = self.proc.wait()
        with self._lock:
            if self.state in ("cancelled", "timeout"):
                return
        if rc == 0 and self.verify(self.remote):
            self._finish("succeeded", "Signed in. rclone stored the authorization.")
        elif rc == 0:
            self._finish("failed", "The sign-in finished but no authorization was stored.")
        else:
            reason = next((l for l in reversed(self.tail) if "ERROR" in l or "Failed" in l or "failed" in l),
                          None) or (self.tail[-1] if self.tail else f"rclone exited with code {rc}")
            if "address already in use" in reason.lower():
                reason = (f"Port {AUTH_PORT} is busy (another sign-in is running). "
                          "Close it or wait a minute, then try again.")
            self._finish("failed", reason[:300])

    def _watchdog(self):
        end = time.time() + self.timeout
        while time.time() < end:
            if self.state not in ("starting", "waiting_for_browser"):
                return
            time.sleep(0.5)
        if self.state in ("starting", "waiting_for_browser"):
            self._kill()
            self._finish("timeout", "Sign-in timed out. Start again when you are ready.")

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:                 # our own child only
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    def cancel(self):
        self._cancel = True
        self._kill()
        self._finish("cancelled", "Sign-in cancelled.")

    def _finish(self, state, message):
        with self._lock:
            if self.state in ("succeeded", "failed", "cancelled", "timeout"):
                return
            self.state, self.message = state, message
        if self.on_end:
            try:
                self.on_end(self)
            except Exception:                       # noqa: BLE001 - never kill the pump thread
                pass

    @property
    def running(self):
        return self.state in ("starting", "waiting_for_browser")

    def view(self):
        with self._lock:
            return {"session_id": self.session_id, "state": self.state, "auth_url": self.auth_url,
                    "message": self.message, "expires_at": int(self.expires_at)}
