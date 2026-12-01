"""
Aether Desktop - Optional LAN Companion Deck Server (aiohttp)
Serves the mobile-first Browser PWA, REST snapshot/action endpoints, and real-time
WebSocket fan-out over local Wi-Fi when enabled in Settings.
"""

import asyncio
import hmac
import json
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Set, Tuple

from aiohttp import WSCloseCode, WSMsgType, web

from core.logger import get_logger
from core.paths import resource_path

logger = get_logger("CompanionServer")

COMPANION_COOKIE_NAME = "aether_companion_session"
ALLOWED_ACTIONS = frozenset(
    {
        "set_active_plotter_route",
        "copy_next_system",
        "refresh_snapshot",
        "trigger_macro",
    }
)
DEBOUNCED_EVENTS = frozenset(
    {
        "game_telemetry_update",
        "ed_plotter_update",
        "project_update",
    }
)
DEBOUNCE_WINDOW_SEC = 0.5


def detect_lan_ipv4() -> str:
    """
    Detects the host PC's primary LAN IPv4 address using a non-transmitting
    outbound UDP socket probe to 8.8.8.8:80. Falls back to 127.0.0.1.
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
        return ip or "127.0.0.1"
    except OSError:
        return "127.0.0.1"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class CompanionServer:
    """Lightweight background aiohttp HTTP + WebSocket server for the LAN Companion Deck."""

    def __init__(
        self,
        snapshot_provider: Callable[[], Dict[str, Any]],
        action_handler: Callable[[str, Dict[str, Any]], Dict[str, Any]],
        pin: str,
        session_token: str,
        static_dir: Optional[str] = None,
        assets_dir: Optional[str] = None,
        on_client_count_changed: Optional[Callable[[int], None]] = None,
    ):
        self._snapshot_provider = snapshot_provider
        self._action_handler = action_handler
        self._pin = str(pin or "")
        self._session_token = str(session_token or "")
        self._static_dir = static_dir or resource_path("ui", "static")
        self._assets_dir = assets_dir or resource_path("assets")
        self._on_client_count_changed = on_client_count_changed

        self._lifecycle_lock = threading.RLock()
        self._auth_lock = threading.RLock()

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._clients: Set[web.WebSocketResponse] = set()
        self._debounce_handles: Dict[str, asyncio.TimerHandle] = {}
        self._debounce_payloads: Dict[str, Dict[str, Any]] = {}
        self._last_debounced_sent: Dict[str, float] = {}

        self._running = False
        self._host = "0.0.0.0"
        self._bound_port: Optional[int] = None
        self._pin_failures: Dict[str, list] = {}

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._running

    @property
    def connected_count(self) -> int:
        return len(self._clients)

    @property
    def bound_port(self) -> Optional[int]:
        with self._lifecycle_lock:
            return self._bound_port

    @property
    def host(self) -> str:
        with self._lifecycle_lock:
            return self._host

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, port: int = 8765, host: str = "0.0.0.0") -> Tuple[bool, Optional[str]]:
        """Starts the companion server on a dedicated background thread/event loop."""
        with self._lifecycle_lock:
            if self._running:
                return True, None

            ready_evt = threading.Event()
            start_error: Dict[str, Optional[str]] = {"err": None}
            bound_info: Dict[str, Optional[int]] = {"port": None}

            loop = asyncio.new_event_loop()
            self._loop = loop
            self._host = host

            async def _boot():
                app = self._build_app()
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                site = web.TCPSite(runner, host, int(port), reuse_address=True)
                await site.start()
                self._runner = runner
                self._site = site
                actual_port = int(port)
                if site._server and site._server.sockets:
                    actual_port = int(site._server.sockets[0].getsockname()[1])
                bound_info["port"] = actual_port

            def _thread_main():
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(_boot())
                except Exception as exc:
                    start_error["err"] = str(exc)
                    ready_evt.set()
                    try:
                        loop.close()
                    except Exception:
                        pass
                    return

                with self._lifecycle_lock:
                    self._bound_port = bound_info["port"]
                    self._running = True
                ready_evt.set()

                try:
                    loop.run_forever()
                finally:
                    try:
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    except Exception:
                        pass
                    try:
                        loop.close()
                    except Exception:
                        pass

            thread = threading.Thread(
                target=_thread_main,
                daemon=True,
                name="Aether-CompanionServer",
            )
            self._thread = thread
            thread.start()

        if not ready_evt.wait(timeout=5.0):
            self.stop()
            return False, "Timed out starting LAN Companion server."

        if start_error["err"]:
            with self._lifecycle_lock:
                self._running = False
                self._loop = None
                self._thread = None
                self._runner = None
                self._site = None
                self._bound_port = None
            return False, start_error["err"]

        lan_ip = detect_lan_ipv4()
        logger.info(
            f"[COMPANION] LAN Companion server listening on {host}:{self._bound_port} "
            f"(LAN URL host: http://{lan_ip}:{self._bound_port}/companion)"
        )
        return True, None

    def stop(self) -> None:
        """Cleanly closes active WebSockets, stops the server, and releases the bound port."""
        with self._lifecycle_lock:
            loop = self._loop
            thread = self._thread
            runner = self._runner
            was_running = self._running
            self._running = False
            self._bound_port = None

        if loop is not None and not loop.is_closed():
            done_evt = threading.Event()

            async def _shutdown():
                try:
                    # Cancel pending debounce timers
                    for handle in list(self._debounce_handles.values()):
                        try:
                            handle.cancel()
                        except Exception:
                            pass
                    self._debounce_handles.clear()
                    self._debounce_payloads.clear()
                    self._last_debounced_sent.clear()

                    # Close every open WebSocket BEFORE runner.cleanup() so cleanup never hangs
                    clients = list(self._clients)
                    self._clients.clear()
                    for ws in clients:
                        try:
                            if not ws.closed:
                                await ws.close(code=WSCloseCode.GOING_AWAY, message=b"Server stopped")
                        except Exception:
                            pass

                    if runner is not None:
                        try:
                            await asyncio.wait_for(runner.cleanup(), timeout=2.5)
                        except Exception:
                            pass
                finally:
                    done_evt.set()
                    loop.stop()

            try:
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_shutdown()))
                done_evt.wait(timeout=3.5)
            except RuntimeError:
                pass

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)

        with self._lifecycle_lock:
            self._loop = None
            self._thread = None
            self._runner = None
            self._site = None

        if was_running:
            self._notify_client_count(0)
            logger.info("[COMPANION] LAN Companion server stopped.")

    def update_auth(self, pin: str, session_token: str, disconnect_existing: bool = True) -> None:
        """Atomically updates PIN and session token, optionally disconnecting existing clients."""
        with self._auth_lock:
            self._pin = str(pin or "")
            self._session_token = str(session_token or "")

        if disconnect_existing:
            loop = self._loop
            if self.is_running and loop is not None and not loop.is_closed():
                async def _drop_clients():
                    clients = list(self._clients)
                    self._clients.clear()
                    for ws in clients:
                        try:
                            if not ws.closed:
                                await ws.close(code=WSCloseCode.POLICY_VIOLATION, message=b"Auth regenerated")
                        except Exception:
                            pass
                    self._notify_client_count(0)

                try:
                    loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_drop_clients()))
                except RuntimeError:
                    pass

    # ------------------------------------------------------------------
    # Broadcast & Debounce
    # ------------------------------------------------------------------

    def broadcast(self, event_type: str, data: Any) -> None:
        """
        Thread-safe, non-blocking fan-out to connected WebSocket clients.
        Does zero work when the server is stopped or no phones are connected.
        """
        if not self._running or not self._clients:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        payload_data = data if data is not None else {}
        if event_type in DEBOUNCED_EVENTS:
            try:
                loop.call_soon_threadsafe(self._schedule_debounced, event_type, payload_data)
            except RuntimeError:
                pass
            return

        message = json.dumps({"type": event_type, "data": payload_data}, default=str)
        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._send_to_all(message)))
        except RuntimeError:
            pass

    def _schedule_debounced(self, event_type: str, data: Any) -> None:
        if not self._running or not self._clients or self._loop is None:
            return

        now = time.monotonic()
        last_sent = self._last_debounced_sent.get(event_type, 0.0)
        elapsed = now - last_sent

        if elapsed >= DEBOUNCE_WINDOW_SEC and event_type not in self._debounce_handles:
            self._last_debounced_sent[event_type] = now
            message = json.dumps({"type": event_type, "data": data}, default=str)
            asyncio.ensure_future(self._send_to_all(message))
            return

        self._debounce_payloads[event_type] = data
        if event_type in self._debounce_handles:
            return

        delay = max(0.05, DEBOUNCE_WINDOW_SEC - elapsed)

        def _flush():
            self._debounce_handles.pop(event_type, None)
            latest = self._debounce_payloads.pop(event_type, None)
            if latest is None or not self._running or not self._clients:
                return
            self._last_debounced_sent[event_type] = time.monotonic()
            msg = json.dumps({"type": event_type, "data": latest}, default=str)
            asyncio.ensure_future(self._send_to_all(msg))

        self._debounce_handles[event_type] = self._loop.call_later(delay, _flush)

    async def _send_to_all(self, message: str) -> None:
        if not self._clients:
            return
        stale: list[web.WebSocketResponse] = []
        for ws in list(self._clients):
            if ws.closed:
                stale.append(ws)
                continue
            try:
                await ws.send_str(message)
            except Exception:
                stale.append(ws)
        if stale:
            for ws in stale:
                self._clients.discard(ws)
            self._notify_client_count(len(self._clients))

    def _notify_client_count(self, count: int) -> None:
        cb = self._on_client_count_changed
        if callable(cb):
            try:
                cb(int(count))
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Authentication Helpers
    # ------------------------------------------------------------------

    def _verify_token(self, candidate: Optional[str]) -> bool:
        if not candidate:
            return False
        with self._auth_lock:
            expected = self._session_token
        if not expected:
            return False
        return hmac.compare_digest(str(candidate), expected)

    def _verify_pin(self, candidate: Optional[str]) -> bool:
        if not candidate:
            return False
        with self._auth_lock:
            expected = self._pin
        if not expected:
            return False
        return hmac.compare_digest(str(candidate).strip(), expected)

    def _is_authenticated(self, request: web.Request) -> bool:
        # 1. Query token (QR 1-tap login)
        if self._verify_token(request.query.get("token")):
            return True
        # 2. HttpOnly session cookie
        if self._verify_token(request.cookies.get(COMPANION_COOKIE_NAME)):
            return True
        # 3. Header token / Bearer
        if self._verify_token(request.headers.get("X-Companion-Token")):
            return True
        auth_hdr = request.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            if self._verify_token(auth_hdr[7:].strip()):
                return True
        return False

    @staticmethod
    def _get_client_ip(request: web.Request) -> str:
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip:
            return cf_ip.strip()
        xff = request.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
        return str(request.remote or "unknown")

    @staticmethod
    def _is_https_request(request: Optional[web.Request]) -> bool:
        if request is None:
            return False
        if request.scheme == "https":
            return True
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return proto == "https"

    def _set_session_cookie(
        self,
        response: web.StreamResponse,
        request: Optional[web.Request] = None,
    ) -> None:
        with self._auth_lock:
            token = self._session_token
        response.set_cookie(
            COMPANION_COOKIE_NAME,
            token,
            httponly=True,
            secure=self._is_https_request(request),
            samesite="Lax",
            path="/",
            max_age=60 * 60 * 24 * 7,
        )

    # ------------------------------------------------------------------
    # App & Routes
    # ------------------------------------------------------------------

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._handle_root_redirect)
        app.router.add_get("/companion", self._handle_companion_html)
        app.router.add_get("/companion/", self._handle_companion_html)
        app.router.add_get("/companion/companion.css", self._handle_companion_css)
        app.router.add_get("/companion/companion.js", self._handle_companion_js)
        app.router.add_get("/companion/manifest.json", self._handle_manifest)
        app.router.add_get("/companion/icon.png", self._handle_icon)
        app.router.add_post("/api/companion/auth", self._handle_auth)
        app.router.add_get("/api/companion/snapshot", self._handle_snapshot)
        app.router.add_post("/api/companion/action", self._handle_action)
        app.router.add_get("/ws/companion", self._handle_ws)
        return app

    async def _handle_root_redirect(self, request: web.Request) -> web.Response:
        raise web.HTTPFound("/companion")

    def _read_static_file(self, filename: str) -> Optional[bytes]:
        target = os.path.realpath(os.path.join(self._static_dir, filename))
        base = os.path.realpath(self._static_dir)
        if not target.startswith(base + os.sep) and target != base:
            return None
        if not os.path.isfile(target):
            return None
        with open(target, "rb") as f:
            return f.read()

    async def _handle_companion_html(self, request: web.Request) -> web.Response:
        raw = self._read_static_file("companion.html")
        if raw is None:
            return web.Response(status=404, text="Companion UI not found.")
        resp = web.Response(
            body=raw,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )
        if self._verify_token(request.query.get("token")):
            self._set_session_cookie(resp, request)
        return resp

    async def _handle_companion_css(self, request: web.Request) -> web.Response:
        raw = self._read_static_file("companion.css")
        if raw is None:
            return web.Response(status=404, text="companion.css not found.")
        return web.Response(body=raw, content_type="text/css", charset="utf-8")

    async def _handle_companion_js(self, request: web.Request) -> web.Response:
        raw = self._read_static_file("companion.js")
        if raw is None:
            return web.Response(status=404, text="companion.js not found.")
        return web.Response(body=raw, content_type="application/javascript", charset="utf-8")

    async def _handle_manifest(self, request: web.Request) -> web.Response:
        manifest = {
            "name": "Aether Companion Deck",
            "short_name": "Aether Deck",
            "start_url": "/companion",
            "scope": "/companion",
            "display": "standalone",
            "orientation": "any",
            "background_color": "#0b0f19",
            "theme_color": "#0b0f19",
            "icons": [
                {
                    "src": "/companion/icon.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any maskable",
                }
            ],
        }
        return web.json_response(manifest)

    async def _handle_icon(self, request: web.Request) -> web.Response:
        icon_path = os.path.realpath(os.path.join(self._assets_dir, "icon.png"))
        base = os.path.realpath(self._assets_dir)
        if not icon_path.startswith(base + os.sep) or not os.path.isfile(icon_path):
            return web.Response(status=404, text="Icon not found.")
        with open(icon_path, "rb") as f:
            return web.Response(body=f.read(), content_type="image/png")

    async def _handle_auth(self, request: web.Request) -> web.Response:
        client_ip = self._get_client_ip(request)
        now = time.monotonic()
        with self._auth_lock:
            recent = [ts for ts in self._pin_failures.get(client_ip, []) if now - ts < 60.0]
            self._pin_failures[client_ip] = recent
            if len(recent) >= 5:
                return web.json_response(
                    {"ok": False, "error": "Too many PIN attempts. Wait 60 seconds."},
                    status=429,
                )

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)

        pin = str(body.get("pin") or "") if isinstance(body, dict) else ""
        if not self._verify_pin(pin):
            with self._auth_lock:
                fails = [ts for ts in self._pin_failures.get(client_ip, []) if now - ts < 60.0]
                fails.append(now)
                self._pin_failures[client_ip] = fails
            return web.json_response({"ok": False, "error": "Invalid PIN"}, status=401)

        with self._auth_lock:
            self._pin_failures.pop(client_ip, None)

        resp = web.json_response({"ok": True})
        self._set_session_cookie(resp, request)
        return resp

    async def _handle_snapshot(self, request: web.Request) -> web.Response:
        if not self._is_authenticated(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        try:
            snap = self._snapshot_provider()
        except Exception as exc:
            logger.warning(f"[COMPANION] Snapshot error: {exc}")
            return web.json_response({"error": "Snapshot unavailable"}, status=500)
        return web.json_response(snap)

    async def _handle_action(self, request: web.Request) -> web.Response:
        if not self._is_authenticated(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)

        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "Invalid action payload"}, status=400)

        action = str(body.get("action") or "").strip()
        if action not in ALLOWED_ACTIONS:
            return web.json_response({"ok": False, "error": f"Action '{action}' is not allowed"}, status=400)

        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        try:
            result = self._action_handler(action, payload)
        except Exception as exc:
            logger.warning(f"[COMPANION] Action '{action}' error: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        return web.json_response(result if isinstance(result, dict) else {"ok": True})

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        # Must reject BEFORE ws.prepare(request) so unauthenticated upgrade returns HTTP 401
        if not self._is_authenticated(request):
            return web.Response(status=401, text="Unauthorized")

        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)

        self._clients.add(ws)
        self._notify_client_count(len(self._clients))

        try:
            try:
                snap = self._snapshot_provider()
                await ws.send_str(json.dumps({"type": "full_snapshot", "data": snap}, default=str))
            except Exception as exc:
                logger.warning(f"[COMPANION] Initial snapshot push failed: {exc}")

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        parsed = json.loads(msg.data)
                    except Exception:
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    mtype = parsed.get("type")
                    if mtype == "ping":
                        await ws.send_str(json.dumps({"type": "pong", "ts": time.time()}))
                    elif mtype == "request_snapshot":
                        snap = self._snapshot_provider()
                        await ws.send_str(json.dumps({"type": "full_snapshot", "data": snap}, default=str))
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._clients.discard(ws)
            self._notify_client_count(len(self._clients))

        return ws


# ------------------------------------------------------------------
# Normalized Declarative Data-Source Resolver
# ------------------------------------------------------------------

def _extract_cargo_source(
    game_mgr: Any = None,
    gui_bridge: Any = None,
    game_id: Optional[str] = None,
    adapter_state: Optional[dict] = None,
) -> Dict[str, Any]:
    st = adapter_state
    if st is None and game_mgr is not None:
        adapter = getattr(game_mgr, "active_telemetry_adapter", None)
        if adapter is not None and hasattr(adapter, "get_state"):
            try:
                st = adapter.get_state()
            except Exception:
                st = None

    # Fallback: read declarative native_file Cargo.json on disk when game isn't actively running yet
    if st is None and game_mgr is not None:
        try:
            gid = str(game_id or (getattr(game_mgr, "data", {}) or {}).get("active_profile") or "").strip()
            prof = game_mgr.get_profile(gid) if (gid and hasattr(game_mgr, "get_profile")) else None
            if gid:
                from core.game_modules import get_module_for_game
                mod = get_module_for_game(gid, profile=prof) or {}
                tel = mod.get("telemetry") if isinstance(mod.get("telemetry"), dict) else {}
                tel_dir = str(tel.get("dir") or "").strip()
                comp_files = [str(f) for f in (tel.get("companion_files") or [])]
                if tel_dir and "Cargo.json" in comp_files:
                    cargo_path = os.path.join(os.path.expandvars(tel_dir), "Cargo.json")
                    if os.path.isfile(cargo_path):
                        with open(cargo_path, "r", encoding="utf-8") as cf:
                            cdata = json.load(cf)
                        if isinstance(cdata, dict):
                            st = {
                                "cargo_count": cdata.get("Count", 0),
                                "cargo_items": cdata.get("Inventory") or [],
                            }
                            plotter = getattr(game_mgr, "ed_plotter", None)
                            if plotter is not None and hasattr(plotter, "get_snapshot"):
                                psnap = plotter.get_snapshot() or {}
                                cap = (psnap.get("telemetry") or {}).get("cargo_capacity")
                                if cap is not None:
                                    st["cargo_capacity"] = cap
        except Exception:
            pass

    if isinstance(st, dict) and (
        st.get("cargo_items") is not None
        or st.get("cargo_count") is not None
        or st.get("cargo_capacity") is not None
    ):
        raw_items = st.get("cargo_items") or []
        items = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or it.get("Name_Localised") or it.get("Name") or "").strip()
            if not name:
                continue
            try:
                cnt = max(0, int(it.get("count") or it.get("Count") or 0))
            except (TypeError, ValueError):
                cnt = 0
            items.append({
                "name": name,
                "count": cnt,
                "stolen": bool(it.get("stolen", False)),
            })
        try:
            cap = max(0, int(st.get("cargo_capacity") or 0))
        except (TypeError, ValueError):
            cap = 0
        try:
            cnt_total = max(0, int(st.get("cargo_count") or sum(x["count"] for x in items)))
        except (TypeError, ValueError):
            cnt_total = sum(x["count"] for x in items)
        return {
            "source": "cargo",
            "used": cnt_total,
            "max": cap,
            "count": cnt_total,
            "capacity": cap,
            "items": items,
        }

    # Optional TTRPG campaign fallback ONLY when actively in a TTRPG campaign workspace
    eng = (getattr(gui_bridge, "_engine", None) or getattr(gui_bridge, "engine", None)) if gui_bridge is not None else None
    ws_type = getattr(eng, "active_workspace_type", None) if eng is not None else None
    ttrpg = getattr(gui_bridge, "ttrpg_service", None) if gui_bridge is not None else None
    if ws_type == "campaign" and ttrpg is not None and getattr(ttrpg, "active_campaign_id", None):
        state = getattr(ttrpg, "active_state", None) or {}
        chars = state.get("characters") or {}
        if isinstance(chars, dict) and chars:
            focused_id = state.get("focused_speaker_id") or state.get("party_caller_id")
            char_obj = chars.get(focused_id) if focused_id in chars else next(iter(chars.values()))
            if isinstance(char_obj, dict):
                raw_inv = char_obj.get("inventory") or []
                t_items = []
                for entry in raw_inv:
                    if isinstance(entry, dict):
                        nm = str(entry.get("name") or "").strip()
                        if not nm:
                            continue
                        try:
                            qty = max(1, int(entry.get("qty") or entry.get("count") or 1))
                        except (TypeError, ValueError):
                            qty = 1
                        t_items.append({"name": nm, "count": qty})
                    elif isinstance(entry, str) and entry.strip():
                        t_items.append({"name": entry.strip(), "count": 1})
                cnt_t = sum(x["count"] for x in t_items)
                return {
                    "source": "ttrpg",
                    "character_name": str(char_obj.get("name") or "Character"),
                    "used": cnt_t,
                    "max": 0,
                    "count": cnt_t,
                    "capacity": 0,
                    "items": t_items,
                }

    return {"source": "cargo", "used": 0, "max": 0, "count": 0, "capacity": 0, "items": []}


def _extract_construction_sites_source(
    game_mgr: Any = None,
    game_id: Optional[str] = None,
    adapter_state: Optional[dict] = None,
) -> Dict[str, Any]:
    if game_mgr is None:
        return {"projects": []}

    gid = str(game_id or (getattr(game_mgr, "data", {}) or {}).get("active_profile") or "").strip()
    prof = game_mgr.get_profile(gid) if (gid and hasattr(game_mgr, "get_profile")) else None

    st = adapter_state
    if st is None:
        adapter = getattr(game_mgr, "active_telemetry_adapter", None)
        if adapter is not None and hasattr(adapter, "get_state"):
            try:
                st = adapter.get_state()
            except Exception:
                st = None

    merged: Dict[str, Dict[str, Any]] = {}
    if isinstance(prof, dict) and isinstance(prof.get("tracked_projects"), dict):
        for pid, pdata in prof["tracked_projects"].items():
            if isinstance(pdata, dict):
                merged[str(pid)] = dict(pdata)

    if isinstance(st, dict) and isinstance(st.get("active_projects"), dict):
        for pid, pdata in st["active_projects"].items():
            if isinstance(pdata, dict):
                merged[str(pid)] = dict(pdata)

    known_pois = prof.get("known_pois") if isinstance(prof, dict) and isinstance(prof.get("known_pois"), dict) else {}

    projects_out = []
    for idx, (pid, pdata) in enumerate(
        sorted(merged.items(), key=lambda kv: -float((kv[1] or {}).get("updated_at") or 0.0)),
        1,
    ):
        eid = str(pdata.get("entity_id") or "").strip()
        site_num = idx
        aliases = []
        for pv in known_pois.values():
            if not isinstance(pv, dict):
                continue
            if eid and str(pv.get("entity_id") or "").strip() == eid:
                if pv.get("site_number"):
                    site_num = int(pv["site_number"])
                aliases = [str(a) for a in (pv.get("aliases") or []) if str(a).strip()]
                break

        resources_out = []
        total_req = 0
        total_deliv = 0
        for r in (pdata.get("resources") or []):
            if not isinstance(r, dict):
                continue
            rname = str(r.get("name") or "").strip()
            if not rname:
                continue
            req = max(0, int(r.get("required") or 0))
            deliv = max(0, int(r.get("delivered", r.get("provided", 0)) or 0))
            rem = max(0, int(r.get("remaining") if r.get("remaining") is not None else (req - deliv)))
            total_req += req
            total_deliv += min(req, deliv) if req > 0 else deliv
            resources_out.append({
                "name": rname,
                "required": req,
                "delivered": deliv,
                "remaining": rem,
            })

        rem_total = int(pdata.get("remaining_total") if pdata.get("remaining_total") is not None else sum(x["remaining"] for x in resources_out))
        pct = pdata.get("progress_pct")
        if pct is None:
            pct = round((total_deliv / float(total_req)) * 100.0, 1) if total_req > 0 else 0.0

        projects_out.append({
            "id": pid,
            "label": str(pdata.get("label") or "Construction Site"),
            "site_number": site_num,
            "aliases": aliases,
            "name": str(pdata.get("name") or pid),
            "system": str(pdata.get("system") or ""),
            "progress_pct": float(pct),
            "complete": bool(pdata.get("complete", False)),
            "total_required": total_req,
            "total_delivered": total_deliv,
            "remaining_total": rem_total,
            "resources": resources_out,
        })

    return {"projects": projects_out}


def _extract_quests_and_scratchpad_source(
    game_mgr: Any = None,
    game_id: Optional[str] = None,
) -> Dict[str, Any]:
    if game_mgr is None:
        return {
            "active_quest": "",
            "objectives": [],
            "notes": [],
            "scratchpad_raw": "",
            "updated_at": None,
        }

    gid = str(game_id or (getattr(game_mgr, "data", {}) or {}).get("active_profile") or "").strip()
    prof = game_mgr.get_profile(gid) if (gid and hasattr(game_mgr, "get_profile")) else None
    if not isinstance(prof, dict):
        return {
            "active_quest": "",
            "objectives": [],
            "notes": [],
            "scratchpad_raw": "",
            "updated_at": None,
        }

    sp = prof.get("scratchpad") if isinstance(prof.get("scratchpad"), dict) else {}
    raw_sp = str(prof.get("scratchpad_raw") or "").strip()
    active_quests = [str(q).strip() for q in (sp.get("active_quests") or []) if str(q).strip()]
    sp_notes = [str(n).strip() for n in (sp.get("notes") or []) if str(n).strip()]

    objectives = []
    notes = list(sp_notes)
    active_quest = active_quests[0] if active_quests else ""
    if len(active_quests) > 1:
        objectives.extend(active_quests[1:])

    if raw_sp:
        for raw_line in raw_sp.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(("-", "*", "•")):
                cleaned = line.lstrip("-*• ").strip()
                if cleaned and cleaned not in objectives:
                    objectives.append(cleaned)
            elif not active_quest:
                active_quest = line
            elif line not in notes and line != active_quest:
                notes.append(line)

    # Pull recent quest/vision/milestone co-pilot log entries if any
    latest_ts = prof.get("updated_at") or None
    copilot_log = prof.get("copilot_log") if isinstance(prof.get("copilot_log"), list) else []
    for entry in reversed(copilot_log[-10:]):
        if not isinstance(entry, dict):
            continue
        summary = str(entry.get("summary") or "").strip()
        if summary and summary not in notes:
            notes.append(summary)
        if not latest_ts and entry.get("timestamp"):
            latest_ts = entry.get("timestamp")

    return {
        "active_quest": active_quest,
        "objectives": objectives,
        "notes": notes[:15],
        "scratchpad_raw": raw_sp,
        "updated_at": latest_ts,
    }


def _get_ttrpg_context(gui_bridge: Any = None) -> Tuple[Optional[str], Dict[str, Any], Dict[str, Any]]:
    ttrpg = getattr(gui_bridge, "ttrpg_service", None) if gui_bridge is not None else None
    if ttrpg is None:
        return None, {}, {}
    cid = getattr(ttrpg, "active_campaign_id", None)
    if not cid:
        manifest = getattr(ttrpg, "manifest", None) or {}
        cid = manifest.get("active_campaign")
    if not cid:
        return None, {}, {}
    manifest = getattr(ttrpg, "manifest", None) or {}
    meta = (manifest.get("campaigns") or {}).get(cid, {})
    state = getattr(ttrpg, "active_state", None) or {}
    return str(cid), (meta if isinstance(meta, dict) else {}), (state if isinstance(state, dict) else {})


def _extract_ttrpg_party_source(gui_bridge: Any = None) -> Dict[str, Any]:
    cid, meta, state = _get_ttrpg_context(gui_bridge)
    if not cid:
        return {"campaign_title": "TTRPG", "characters": [], "initiative_order": [], "current_round": 1, "active_turn_index": 0}

    chars_map = state.get("characters") if isinstance(state.get("characters"), dict) else {}
    focused_id = state.get("focused_speaker_id") or state.get("party_caller_id")
    characters_out = []
    for char_id, c in chars_map.items():
        if not isinstance(c, dict):
            continue
        cur_hp = int(c.get("current_health") if c.get("current_health") is not None else c.get("hp", 0) or 0)
        max_hp = int(c.get("max_health") if c.get("max_health") is not None else c.get("max_hp", cur_hp) or cur_hp)
        temp_hp = int(c.get("temp_hp") or 0)
        ac = c.get("armor_class") if c.get("armor_class") is not None else c.get("guard", 10)
        slots_summary = []
        raw_slots = c.get("spell_slots") if isinstance(c.get("spell_slots"), dict) else {}
        for sk, sv in sorted(raw_slots.items()):
            if isinstance(sv, dict):
                tot = int(sv.get("total") or sv.get("max") or 0)
                rem = int(sv.get("remaining") if sv.get("remaining") is not None else max(0, tot - int(sv.get("used") or 0)))
                if tot > 0:
                    lvl = str(sk).replace("level_", "L")
                    slots_summary.append(f"{lvl}: {rem}/{tot}")
        characters_out.append({
            "id": str(char_id),
            "name": str(c.get("name") or char_id),
            "player_name": str(c.get("player_name") or ""),
            "class_and_level": str(c.get("class_and_level") or c.get("archetype") or ""),
            "species": str(c.get("species") or ""),
            "current_health": cur_hp,
            "max_health": max(1, max_hp) if max_hp > 0 else max(1, cur_hp),
            "temp_hp": temp_hp,
            "armor_class": int(ac or 10),
            "speed": str(c.get("speed") or ""),
            "initiative": str(c.get("initiative") or ""),
            "conditions": [str(cond) for cond in (c.get("conditions") or []) if str(cond).strip()],
            "spell_slots": slots_summary,
            "is_focused": (str(char_id) == str(focused_id)),
        })

    return {
        "campaign_id": cid,
        "campaign_title": str(meta.get("title") or cid),
        "dice_mode": str(meta.get("dice_mode") or "digital"),
        "current_round": int(state.get("current_round") or 1),
        "active_turn_index": int(state.get("active_turn_index") or 0),
        "initiative_order": list(state.get("initiative_order") or []),
        "characters": characters_out,
    }


def _extract_ttrpg_inventory_source(gui_bridge: Any = None) -> Dict[str, Any]:
    cid, meta, state = _get_ttrpg_context(gui_bridge)
    if not cid:
        return {"source": "ttrpg", "characters": [], "stored_items": []}

    chars_map = state.get("characters") if isinstance(state.get("characters"), dict) else {}
    focused_id = state.get("focused_speaker_id") or state.get("party_caller_id")
    characters_inv = []
    for char_id, c in chars_map.items():
        if not isinstance(c, dict):
            continue
        raw_inv = c.get("inventory") or []
        items = []
        for entry in raw_inv:
            if isinstance(entry, dict):
                nm = str(entry.get("name") or "").strip()
                if not nm:
                    continue
                try:
                    qty = max(1, int(entry.get("qty") or entry.get("count") or 1))
                except (TypeError, ValueError):
                    qty = 1
                items.append({
                    "name": nm,
                    "count": qty,
                    "weight": entry.get("weight"),
                    "notes": str(entry.get("notes") or ""),
                })
            elif isinstance(entry, str) and entry.strip():
                items.append({"name": entry.strip(), "count": 1})
        characters_inv.append({
            "id": str(char_id),
            "name": str(c.get("name") or char_id),
            "currency": c.get("currency") if isinstance(c.get("currency"), dict) else {},
            "weight_carried": c.get("weight_carried"),
            "items": items,
            "is_focused": (str(char_id) == str(focused_id)),
        })

    return {
        "source": "ttrpg",
        "campaign_title": str(meta.get("title") or cid),
        "focused_character_id": str(focused_id or (characters_inv[0]["id"] if characters_inv else "")),
        "characters": characters_inv,
        "stored_items": list(state.get("stored_items") or []),
    }


def _extract_ttrpg_journal_source(gui_bridge: Any = None) -> Dict[str, Any]:
    cid, meta, state = _get_ttrpg_context(gui_bridge)
    if not cid:
        return {"campaign_title": "TTRPG", "active_quest": "", "current_location": "", "latest_recap": "", "clues": [], "journal": []}

    journal_raw = state.get("journal") if isinstance(state.get("journal"), list) else []
    journal_entries = []
    for item in journal_raw[-12:]:
        if isinstance(item, dict):
            journal_entries.append({
                "title": str(item.get("title") or item.get("summary") or "Session Note"),
                "text": str(item.get("content") or item.get("text") or item.get("summary") or ""),
                "timestamp": item.get("timestamp"),
            })
        elif isinstance(item, str) and item.strip():
            journal_entries.append({"title": "Note", "text": item.strip(), "timestamp": None})

    return {
        "campaign_title": str(meta.get("title") or cid),
        "active_quest": str(state.get("active_quest") or ""),
        "current_location": str(state.get("current_location") or ""),
        "latest_recap": str(state.get("latest_recap") or ""),
        "clues": [str(x) for x in (state.get("discovered_clues") or []) if str(x).strip()][:20],
        "journal": list(reversed(journal_entries)),
    }


def resolve_companion_tab_data(
    source: str,
    game_mgr: Any = None,
    gui_bridge: Any = None,
    game_id: Optional[str] = None,
    adapter_state: Optional[dict] = None,
) -> Dict[str, Any]:
    """
    Normalized data-source resolver for declarative `companion_tabs`.
    Only computes data for the requested `source` key.
    """
    src = str(source or "").strip().lower()
    if src in ("", "live_hud"):
        return {}
    if src == "cargo":
        return _extract_cargo_source(
            game_mgr=game_mgr,
            gui_bridge=gui_bridge,
            game_id=game_id,
            adapter_state=adapter_state,
        )
    if src == "ed_plotter":
        if gui_bridge is not None and hasattr(gui_bridge, "get_ed_plotter_state"):
            try:
                res = gui_bridge.get_ed_plotter_state()
                return res if isinstance(res, dict) else {}
            except Exception as exc:
                logger.debug(f"[COMPANION] ed_plotter resolver error: {exc}")
                return {}
        return {}
    if src == "construction_sites":
        return _extract_construction_sites_source(
            game_mgr=game_mgr,
            game_id=game_id,
            adapter_state=adapter_state,
        )
    if src == "active_quests_and_scratchpad":
        return _extract_quests_and_scratchpad_source(game_mgr=game_mgr, game_id=game_id)
    if src == "ttrpg_party":
        return _extract_ttrpg_party_source(gui_bridge=gui_bridge)
    if src == "ttrpg_inventory":
        return _extract_ttrpg_inventory_source(gui_bridge=gui_bridge)
    if src == "ttrpg_journal":
        return _extract_ttrpg_journal_source(gui_bridge=gui_bridge)
    return {}
