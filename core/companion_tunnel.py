"""
Aether Desktop - Ephemeral HTTPS Tunnel Manager (Cloudflare Quick Tunnel)
Provides zero-router-config, zero-firewall-prompt HTTPS access for the Companion Deck
when local Wi-Fi-to-Wi-Fi traffic is blocked by AP Isolation, Wi-Fi 7 MLO, or AiMesh.
"""

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, Tuple

import requests

from core.logger import get_logger
from core.paths import resource_path, user_data_path

logger = get_logger("CompanionTunnel")

CLOUDFLARED_WIN64_URL = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
)
TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


class CompanionTunnelManager:
    """Manages an optional ephemeral cloudflared Quick Tunnel targeting local loopback."""

    def __init__(self, binary_dir: Optional[str] = None):
        self._binary_dir = binary_dir
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._worker: Optional[threading.Thread] = None

        self._status: str = "stopped"
        self._status_message: str = ""
        self._public_url: Optional[str] = None
        self._error: Optional[str] = None

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def status_message(self) -> str:
        with self._lock:
            return self._status_message

    @property
    def public_url(self) -> Optional[str]:
        with self._lock:
            return self._public_url

    @property
    def error(self) -> Optional[str]:
        with self._lock:
            return self._error

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._status == "running" and bool(self._public_url)

    def get_info(self) -> dict:
        with self._lock:
            return {
                "status": self._status,
                "message": self._status_message,
                "public_url": self._public_url,
                "error": self._error,
            }

    def _target_binary_path(self) -> str:
        exe_name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
        if self._binary_dir:
            return os.path.join(self._binary_dir, exe_name)
        return user_data_path("data", "bin", exe_name)

    def find_binary(self) -> Optional[str]:
        """Locates an existing cloudflared binary in PATH, user data dir, or bundled assets."""
        on_path = shutil.which("cloudflared")
        if on_path and os.path.isfile(on_path):
            return on_path

        exe_name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
        candidates = [
            self._target_binary_path(),
            resource_path("assets", "bin", exe_name),
        ]
        for cand in candidates:
            if cand and os.path.isfile(cand) and os.path.getsize(cand) > 1_000_000:
                return cand
        return None

    def ensure_binary(
        self,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Finds or downloads the official cloudflared binary atomically."""
        existing = self.find_binary()
        if existing:
            return existing, None

        if sys.platform != "win32":
            return None, "Automatic cloudflared download is currently configured for Windows x64."

        dest_path = self._target_binary_path()
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        tmp_path = f"{dest_path}.{os.getpid()}.tmp"

        try:
            if callable(on_status):
                on_status("Downloading Cloudflare Tunnel helper (one-time ~55 MB)...")

            with requests.get(CLOUDFLARED_WIN64_URL, stream=True, timeout=(10, 60), allow_redirects=True) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length") or 0)
                downloaded = 0
                last_pct = -1
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=131072):
                        if self._stop_event.is_set():
                            return None, "Tunnel download cancelled."
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0 and callable(on_status):
                            pct = int((downloaded * 100) / total)
                            if pct >= last_pct + 10 or pct == 100:
                                last_pct = pct
                                on_status(f"Downloading Cloudflare Tunnel helper ({pct}%)...")

            with open(tmp_path, "rb") as vf:
                magic = vf.read(2)
            if magic != b"MZ" or os.path.getsize(tmp_path) < 5_000_000:
                return None, "Downloaded cloudflared binary failed integrity check."

            os.replace(tmp_path, dest_path)
            logger.info(f"[COMPANION_TUNNEL] Installed cloudflared helper at {dest_path}")
            return dest_path, None
        except Exception as exc:
            logger.warning(f"[COMPANION_TUNNEL] Failed downloading cloudflared: {exc}")
            return None, f"Failed downloading Cloudflare Tunnel helper: {exc}"
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def start_async(
        self,
        local_port: int,
        on_state_changed: Optional[Callable[[], None]] = None,
    ) -> None:
        """Starts the ephemeral HTTPS tunnel asynchronously without blocking the UI thread."""
        self.stop()

        with self._lock:
            self._stop_event.clear()
            self._status = "starting"
            self._status_message = "Preparing HTTPS tunnel..."
            self._public_url = None
            self._error = None

        def _notify():
            if callable(on_state_changed):
                try:
                    on_state_changed()
                except Exception:
                    pass

        def _set_state(status: str, message: str = "", url: Optional[str] = None, err: Optional[str] = None):
            with self._lock:
                self._status = status
                self._status_message = message
                if url is not None:
                    self._public_url = url
                self._error = err
            _notify()

        def _worker():
            exe_path, err = self.ensure_binary(
                on_status=lambda msg: _set_state("downloading", msg)
            )
            if self._stop_event.is_set():
                return
            if err or not exe_path:
                _set_state("error", "Tunnel unavailable", err=err or "cloudflared unavailable")
                return

            _set_state("starting", "Establishing encrypted HTTPS tunnel...")
            cmd = [
                exe_path,
                "tunnel",
                "--no-autoupdate",
                "--protocol",
                "http2",
                "--url",
                f"http://127.0.0.1:{int(local_port)}",
            ]
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
            except Exception as exc:
                _set_state("error", "Failed to launch tunnel", err=str(exc))
                return

            with self._lock:
                if self._stop_event.is_set():
                    self._terminate_proc(proc)
                    return
                self._proc = proc

            found_url: Optional[str] = None
            recent_lines = []
            deadline = time.monotonic() + 25.0

            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    line = raw_line.strip()
                    if line:
                        recent_lines.append(line)
                        if len(recent_lines) > 12:
                            recent_lines.pop(0)
                    match = TRYCLOUDFLARE_RE.search(line)
                    if match and not found_url:
                        found_url = match.group(0).rstrip("/")
                        logger.info(f"[COMPANION_TUNNEL] HTTPS tunnel active: {found_url}")
                        _set_state("running", "Encrypted HTTPS tunnel connected", url=found_url)
                    if not found_url and time.monotonic() > deadline:
                        _set_state("error", "Timed out waiting for tunnel URL", err="Timed out establishing HTTPS tunnel.")
                        self._terminate_proc(proc)
                        return
            except Exception as exc:
                if not self._stop_event.is_set():
                    _set_state("error", "Tunnel stream error", err=str(exc))
                return

            if not self._stop_event.is_set():
                code = proc.poll()
                if not found_url:
                    tail = recent_lines[-1] if recent_lines else f"Exit code {code}"
                    _set_state("error", "HTTPS tunnel exited unexpectedly", err=tail)
                else:
                    _set_state("error", "HTTPS tunnel disconnected", url=None, err=f"Tunnel process exited ({code}).")

        t = threading.Thread(target=_worker, daemon=True, name="Aether-CompanionTunnel")
        with self._lock:
            self._worker = t
        t.start()
        _notify()

    @staticmethod
    def _terminate_proc(proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass

    def stop(self) -> None:
        """Stops any active cloudflared subprocess and resets state cleanly."""
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            self._proc = None
            worker = self._worker
            self._worker = None
            self._public_url = None
            self._error = None
            self._status = "stopped"
            self._status_message = ""

        self._terminate_proc(proc)
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=2.0)
