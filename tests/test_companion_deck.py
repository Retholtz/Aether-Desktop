"""
Tests for Phase 2: Phone / Tablet LAN Companion Deck (Browser PWA)
Covers:
1. Auth Guardrails (401 on missing/invalid token, QR token cookie, 4-digit PIN auth, action whitelist)
2. Real-Time HUD Sync (<100ms delivery of status & chat_event with speaker roster metadata)
3. Snapshot Completeness & No Secret Leakage (inventory, plotter, construction_projects)
4. Clean Lifecycle (enable/disable toggles, WebSocket close, immediate port release)
5. Offline QR SVG Generation & Auth Regeneration
"""

import asyncio
import json
import os
import shutil
import socket
import tempfile
import time
import unittest
from unittest.mock import MagicMock

import aiohttp

from core.companion_server import COMPANION_COOKIE_NAME
from core.config_manager import mask_sensitive_config, sync_config_schema
from core.game_manager import GameManager
from core.gui_bridge import GuiBridge
from core.qr_svg import generate_qr_svg


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _DummyTelemetryAdapter:
    def __init__(self, state: dict):
        self._state = state

    def get_state(self) -> dict:
        return dict(self._state)


class _DummyGameManager:
    def __init__(self):
        self.game_mode_enabled = True
        self.data = {
            "active_profile": "elite_dangerous",
            "profiles": {
                "elite_dangerous": {
                    "display_name": "Elite Dangerous",
                    "process_name": "EliteDangerous64.exe",
                    "known_pois": {
                        "construction_site_101": {
                            "name": "Orbital Construction Site Alpha",
                            "system": "Colonia",
                            "entity_id": "101",
                            "site_number": 1,
                            "aliases": ["construction site #1", "construction site 1"],
                            "source": "telemetry",
                        }
                    },
                    "tracked_projects": {},
                    "sequences": {
                        "deploy_heatsink": {
                            "description": "Deploy Heat Sink",
                            "steps": [{"key": "v"}],
                        }
                    },
                },
                "crimson_desert": {
                    "display_name": "Crimson Desert",
                    "process_name": "CrimsonDesert.exe",
                    "scratchpad": {
                        "active_quests": ["Defend Hernand Square"],
                        "notes": ["Kliff needs stamina tonic"],
                    },
                    "scratchpad_raw": "- Speak with Oongka at the tavern\n- Gather Blackblood shards",
                    "copilot_log": [
                        {"summary": "Entered Hernand Keep courtyard", "timestamp": 1700000000.0}
                    ],
                },
                "generic_indie_game": {
                    "display_name": "Generic Indie Game",
                    "process_name": "GenericGame.exe",
                },
            },
        }
        self.active_telemetry_adapter = _DummyTelemetryAdapter(
            {
                "star_system": "Colonia",
                "station": "Orbital Construction Site Alpha",
                "cargo_capacity": 720,
                "cargo_count": 240,
                "cargo_items": [
                    {"name": "Steel", "count": 180, "stolen": False},
                    {"name": "Titanium", "count": 60, "stolen": False},
                ],
                "active_projects": {
                    "colonisation_101": {
                        "id": "colonisation_101",
                        "label": "Construction Site",
                        "entity_id": "101",
                        "name": "Orbital Construction Site Alpha",
                        "system": "Colonia",
                        "progress_pct": 50.0,
                        "complete": False,
                        "remaining_total": 500,
                        "resources": [
                            {"name": "Steel", "required": 600, "provided": 300, "remaining": 300},
                            {"name": "Titanium", "required": 400, "provided": 200, "remaining": 200},
                        ],
                        "updated_at": 1000.0,
                    }
                },
            }
        )
        self.ed_plotter = MagicMock()
        self.ed_plotter.get_snapshot.return_value = {
            "active_route_type": "neutron",
            "active_route_label": "Neutron Superhighway",
            "telemetry": {"current_system": "Colonia", "jump_range": 62.5},
            "routes": {
                "neutron": {
                    "route_type": "neutron",
                    "current_hop_index": 0,
                    "hops": [
                        {"system": "Eol Prou LW-L c8-138", "distance_ly": 120.4, "remaining_ly": 300.0, "neutron": True},
                        {"system": "Sol", "distance_ly": 180.0, "remaining_ly": 0.0, "neutron": False},
                    ],
                },
                "cargo": None,
                "xeno": None,
            },
        }
        self.ed_plotter.set_active_route.return_value = {"success": True, "active_route_type": "cargo"}
        self.ed_plotter.copy_system_name.return_value = {"success": True, "system": "Eol Prou LW-L c8-138"}
        self.ed_plotter.copy_next_hop.return_value = {"success": True, "system": "Eol Prou LW-L c8-138"}
        self.on_game_mode_changed = None
        self.on_game_added = None
        self.on_telemetry_event = None

    def get_profile(self, game_id: str):
        return self.data["profiles"].get(game_id)

    def is_game_running(self, game_id: str) -> bool:
        return game_id in ("elite_dangerous", "crimson_desert")

    def set_active_profile(self, game_id: str) -> bool:
        if game_id and game_id not in self.data["profiles"]:
            return False
        self.data["active_profile"] = game_id
        return True

    def get_companion_tabs(self, game_id=None):
        return GameManager.get_companion_tabs(self, game_id=game_id)


class TestCompanionDeck(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.test_dir, "config.json")
        base_cfg = {
            "agent_name": "Aether",
            "api": {
                "api_key_encrypted": "SENSITIVE_ENCRYPTED_BLOB",
            },
            "companion_deck": {
                "enabled": False,
                "port": _find_free_port(),
                "pin": "4829",
                "session_token": "tok_TestSessionToken1234",
            },
        }
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(base_cfg, f, indent=2)

        self.dummy_game_mgr = _DummyGameManager()
        mock_engine = MagicMock()
        mock_engine.game_mgr = self.dummy_game_mgr
        mock_engine.program_mgr = MagicMock()
        mock_engine.project_service = None
        mock_engine.notebooklm_service = None
        mock_engine.ttrpg_service = None
        mock_engine.is_running = True

        self.bridge = GuiBridge(config_path=self.config_path, engine=mock_engine)

    def tearDown(self):
        try:
            self.bridge.stop_companion_deck()
        except Exception:
            pass
        try:
            self.bridge._is_shutting_down = True
            self.bridge._js_event_queue.put_nowait(None)
        except Exception:
            pass
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_config_schema_and_masking(self):
        cfg = sync_config_schema({})
        cd = cfg["companion_deck"]
        self.assertFalse(cd["enabled"])
        self.assertEqual(cd["port"], 8765)
        self.assertEqual(len(cd["pin"]), 4)
        self.assertTrue(cd["pin"].isdigit())
        self.assertGreaterEqual(len(cd["session_token"]), 16)

        masked = mask_sensitive_config(cfg)
        self.assertNotIn("session_token", masked["companion_deck"])

    def test_qr_svg_offline_generation(self):
        url = "http://192.168.50.172:8765/companion?token=tok_TestSessionToken1234"
        svg = generate_qr_svg(url)
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn("</svg>", svg)
        # Only the standard SVG XML namespace URI should appear (no external CDN/script links)
        stripped = svg.replace('xmlns="http://www.w3.org/2000/svg"', "")
        self.assertNotIn("http://", stripped)
        self.assertNotIn("https://", stripped)

        # Full ISO/IEC 18004 roundtrip verification on the generated matrix
        from core.qr_svg import _VERSION_SPECS_M, _build_base_matrix, _mask_cond, _rs_encode, encode_qr_matrix

        mat = encode_qr_matrix(url)
        size = len(mat)
        version = (size - 17) // 4
        self.assertEqual(mat[size - 8][8], 1)  # Dark module preserved
        for idx in range(8, size - 8):
            expected_t = 1 if (idx % 2 == 0) else 0
            self.assertEqual(mat[6][idx], expected_t)
            self.assertEqual(mat[idx][6], expected_t)

        # Read format info Copy 1 & Copy 2 (MSB -> LSB)
        c1_coords = [(8, i) for i in range(6)] + [(8, 7), (8, 8), (7, 8)] + [(14 - i, 8) for i in range(9, 15)]
        c2_coords = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 15 + i) for i in range(7, 15)]
        f1 = 0
        f2 = 0
        for r, c in c1_coords:
            f1 = (f1 << 1) | mat[r][c]
        for r, c in c2_coords:
            f2 = (f2 << 1) | mat[r][c]
        self.assertEqual(f1, f2)
        unmasked_fmt = f1 ^ 0x5412
        ec_level = (unmasked_fmt >> 13) & 0b11
        mask_id = (unmasked_fmt >> 10) & 0b111
        self.assertEqual(ec_level, 0b00)  # EC Level M

        # Extract unmasked data bits in standard zigzag order
        _, func = _build_base_matrix(version)
        bits = []
        col = size - 1
        upward = True
        while col > 0:
            if col == 6:
                col -= 1
            for r in (range(size - 1, -1, -1) if upward else range(size)):
                for dc in (0, -1):
                    c = col + dc
                    if not func[r][c]:
                        b = mat[r][c] ^ (1 if _mask_cond(mask_id, r, c) else 0)
                        bits.append(b)
            upward = not upward
            col -= 2

        total_cw, ec_per_block, groups, _ = _VERSION_SPECS_M[version]
        cw = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, total_cw * 8, 8)]
        blocks = []
        for count, dlen in groups:
            for _ in range(count):
                blocks.append({"data": [], "ec": [], "dlen": dlen})
        pos = 0
        max_d = max(b["dlen"] for b in blocks)
        for i in range(max_d):
            for b in blocks:
                if i < b["dlen"]:
                    b["data"].append(cw[pos])
                    pos += 1
        for i in range(ec_per_block):
            for b in blocks:
                b["ec"].append(cw[pos])
                pos += 1
        for b in blocks:
            self.assertEqual(_rs_encode(b["data"], ec_per_block), b["ec"])

        data_bits = []
        for b in blocks:
            for byte_val in b["data"]:
                for shift in range(7, -1, -1):
                    data_bits.append((byte_val >> shift) & 1)
        mode = sum(data_bits[k] << (3 - k) for k in range(4))
        self.assertEqual(mode, 0b0100)  # Byte mode
        cc_len = 8 if version < 10 else 16
        nbytes = sum(data_bits[4 + k] << (cc_len - 1 - k) for k in range(cc_len))
        decoded = bytes(
            sum(data_bits[4 + cc_len + j * 8 + k] << (7 - k) for k in range(8))
            for j in range(nbytes)
        ).decode("utf-8")
        self.assertEqual(decoded, url)

    def test_auth_guardrails_and_actions(self):
        port = _find_free_port()
        status = self.bridge.set_companion_deck_enabled(True, port=port)
        self.assertTrue(status["running"])
        base = f"http://127.0.0.1:{status['port']}"
        token = self.bridge._config["companion_deck"]["session_token"]
        pin = self.bridge._config["companion_deck"]["pin"]

        async def _run():
            jar = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar) as session:
                # 1. Missing token -> 401 on REST & WebSocket
                async with session.get(f"{base}/api/companion/snapshot") as r:
                    self.assertEqual(r.status, 401)
                with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
                    async with session.ws_connect(f"{base}/ws/companion"):
                        pass
                self.assertEqual(ctx.exception.status, 401)

                # 2. Invalid token -> 401
                async with session.get(f"{base}/api/companion/snapshot?token=wrong_token") as r:
                    self.assertEqual(r.status, 401)

                # 3. Valid QR token on /companion sets HttpOnly cookie
                async with session.get(f"{base}/companion?token={token}") as r:
                    self.assertEqual(r.status, 200)
                    cookie = r.cookies.get(COMPANION_COOKIE_NAME)
                    self.assertIsNotNone(cookie)
                    self.assertTrue(cookie["httponly"])

                # Subsequent request uses cookie automatically
                async with session.get(f"{base}/api/companion/snapshot") as r:
                    self.assertEqual(r.status, 200)

                # Action whitelist enforcement
                async with session.post(
                    f"{base}/api/companion/action",
                    json={"action": "run_shell", "payload": {}},
                ) as r:
                    self.assertEqual(r.status, 400)

                async with session.post(
                    f"{base}/api/companion/action",
                    json={"action": "set_active_plotter_route", "payload": {"route_type": "cargo"}},
                ) as r:
                    self.assertEqual(r.status, 200)
                    res_data = await r.json()
                    self.assertTrue(res_data["ok"])

            # 4. Separate fresh session: PIN auth flow
            jar2 = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar2) as session2:
                async with session2.post(f"{base}/api/companion/auth", json={"pin": "0000"}) as r:
                    self.assertEqual(r.status, 401)
                async with session2.post(f"{base}/api/companion/auth", json={"pin": pin}) as r:
                    self.assertEqual(r.status, 200)
                    cookie2 = r.cookies.get(COMPANION_COOKIE_NAME)
                    self.assertIsNotNone(cookie2)
                    self.assertTrue(cookie2["httponly"])
                async with session2.get(f"{base}/api/companion/snapshot") as r:
                    self.assertEqual(r.status, 200)

        asyncio.run(_run())

    def test_realtime_hud_sync_and_snapshot_completeness(self):
        port = _find_free_port()
        status = self.bridge.set_companion_deck_enabled(True, port=port)
        base = f"http://127.0.0.1:{status['port']}"
        ws_base = f"ws://127.0.0.1:{status['port']}"
        token = self.bridge._config["companion_deck"]["session_token"]

        async def _run():
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(f"{ws_base}/ws/companion?token={token}") as ws:
                    # 1. Immediate full_snapshot
                    first_raw = await asyncio.wait_for(ws.receive_str(), timeout=1.0)
                    first_msg = json.loads(first_raw)
                    self.assertEqual(first_msg["type"], "full_snapshot")
                    snap = first_msg["data"]
                    self.assertIn("engine_status", snap)
                    self.assertIn("active_game", snap)
                    self.assertIn("recent_transcript", snap)
                    self.assertIn("companion_tabs", snap)
                    self.assertIn("tab_data", snap)

                    tab_ids = [t["id"] for t in snap["companion_tabs"]]
                    self.assertEqual(tab_ids, ["hud", "inventory", "plotter", "projects"])

                    tab_data = snap["tab_data"]
                    self.assertEqual(tab_data["inventory"]["count"], 240)
                    self.assertEqual(tab_data["inventory"]["capacity"], 720)
                    self.assertEqual(tab_data["plotter"]["active_route_type"], "neutron")
                    self.assertEqual(len(tab_data["projects"]["projects"]), 1)
                    self.assertEqual(tab_data["projects"]["projects"][0]["remaining_total"], 500)

                    # Verify zero secret leakage
                    serialized = json.dumps(snap)
                    self.assertNotIn("SENSITIVE_ENCRYPTED_BLOB", serialized)
                    self.assertNotIn(token, serialized)
                    self.assertNotIn("4829", serialized)

                    # 2. Real-time status + chat_event within <100ms
                    t0 = time.monotonic()
                    self.bridge.notify("status", {"state": "speaking", "message": "Speaking"})
                    msg_status = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=0.1))
                    elapsed_status = time.monotonic() - t0
                    self.assertLess(elapsed_status, 0.1)
                    self.assertEqual(msg_status["type"], "status")
                    self.assertEqual(msg_status["data"]["state"], "speaking")

                    t1 = time.monotonic()
                    self.bridge.notify(
                        "chat_event",
                        {
                            "type": "assistant",
                            "content": "Course laid in, Commander.",
                            "speaker_name": "Seraphina",
                            "speaker_position": "First Officer",
                        },
                    )
                    msg_chat = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=0.1))
                    elapsed_chat = time.monotonic() - t1
                    self.assertLess(elapsed_chat, 0.1)
                    self.assertEqual(msg_chat["type"], "chat_event")
                    self.assertEqual(msg_chat["data"]["speaker_name"], "Seraphina")
                    self.assertEqual(msg_chat["data"]["speaker_position"], "First Officer")
                    self.assertEqual(msg_chat["data"]["text"], "Course laid in, Commander.")

                    # 3. Manifest endpoint check
                    async with session.get(f"{base}/companion/manifest.json") as mr:
                        self.assertEqual(mr.status, 200)
                        mjson = await mr.json()
                        self.assertEqual(mjson["display"], "standalone")
                        self.assertEqual(mjson["theme_color"], "#0b0f19")

        asyncio.run(_run())

    def test_clean_lifecycle_and_auth_regeneration(self):
        port = _find_free_port()
        self.bridge.set_companion_deck_enabled(True, port=port)
        ws_url = f"ws://127.0.0.1:{port}/ws/companion"
        old_token = self.bridge._config["companion_deck"]["session_token"]
        old_pin = self.bridge._config["companion_deck"]["pin"]

        async def _run():
            async with aiohttp.ClientSession() as session:
                ws = await session.ws_connect(f"{ws_url}?token={old_token}")
                _ = await asyncio.wait_for(ws.receive_str(), timeout=1.0)
                self.assertEqual(self.bridge._companion_server.connected_count, 1)

                # Disable server -> WebSocket closes cleanly & port is released
                self.bridge.set_companion_deck_enabled(False)
                self.assertFalse(self.bridge._companion_server.is_running)

                closed_msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                self.assertIn(closed_msg.type, (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED))
                await ws.close()

        asyncio.run(_run())

        # Verify TCP port is immediately free to re-bind
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))

        # Verify auth regeneration rotates PIN and token and invalidates old token
        regen = self.bridge.regenerate_companion_deck_auth()
        self.assertNotEqual(regen["pin"], old_pin)
        new_token = self.bridge._config["companion_deck"]["session_token"]
        self.assertNotEqual(new_token, old_token)

        self.bridge.set_companion_deck_enabled(True, port=port)

        async def _verify_old_rejected():
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port}/api/companion/snapshot?token={old_token}") as r:
                    self.assertEqual(r.status, 401)
                async with session.get(f"http://127.0.0.1:{port}/api/companion/snapshot?token={new_token}") as r:
                    self.assertEqual(r.status, 200)

        asyncio.run(_verify_old_rejected())

    def test_elite_dangerous_companion_tabs_resolution(self):
        profiles_path = os.path.join(self.test_dir, "gm_profiles_ed.json")
        with open(profiles_path, "w", encoding="utf-8") as f:
            json.dump({"active_profile": "", "profiles": {}}, f)
        gm = GameManager(profiles_path=profiles_path)
        tabs = gm.get_companion_tabs("elite_dangerous")
        self.assertEqual([t["id"] for t in tabs], ["hud", "inventory", "plotter", "projects"])
        self.assertEqual([t["widget"] for t in tabs], ["hud", "inventory", "plotter", "projects"])

    def test_crimson_desert_companion_tabs_resolution(self):
        profiles_path = os.path.join(self.test_dir, "gm_profiles_cd.json")
        with open(profiles_path, "w", encoding="utf-8") as f:
            json.dump({"active_profile": "", "profiles": {}}, f)
        gm = GameManager(profiles_path=profiles_path)
        tabs = gm.get_companion_tabs("crimson_desert")
        self.assertEqual([t["id"] for t in tabs], ["hud", "quest"])
        self.assertEqual(tabs[1]["widget"], "objectives")
        self.assertEqual(tabs[1]["source"], "active_quests_and_scratchpad")

    def test_generic_game_fallback_skips_unconfigured_sources(self):
        profiles_path = os.path.join(self.test_dir, "gm_profiles_gen.json")
        with open(profiles_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "active_profile": "generic_indie_game",
                    "profiles": {
                        "generic_indie_game": {
                            "display_name": "Generic Indie Game",
                            "process_name": "GenericGame.exe",
                        }
                    },
                },
                f,
            )
        gm = GameManager(profiles_path=profiles_path)
        tabs = gm.get_companion_tabs("generic_indie_game")
        self.assertEqual([t["id"] for t in tabs], ["hud"])

        self.dummy_game_mgr.data["active_profile"] = "generic_indie_game"
        self.dummy_game_mgr.ed_plotter.get_snapshot.reset_mock()
        snap = self.bridge._build_companion_snapshot()
        self.assertEqual([t["id"] for t in snap["companion_tabs"]], ["hud"])
        self.assertEqual(snap["tab_data"], {})
        self.dummy_game_mgr.ed_plotter.get_snapshot.assert_not_called()

    def test_live_game_switch_broadcasts_tabs_updated(self):
        port = _find_free_port()
        self.bridge.set_companion_deck_enabled(True, port=port)
        ws_base = f"ws://127.0.0.1:{port}"
        token = self.bridge._config["companion_deck"]["session_token"]

        async def _run():
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(f"{ws_base}/ws/companion?token={token}") as ws:
                    first_msg = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=1.0))
                    self.assertEqual(first_msg["type"], "full_snapshot")
                    self.assertEqual(
                        [t["id"] for t in first_msg["data"]["companion_tabs"]],
                        ["hud", "inventory", "plotter", "projects"],
                    )

                    # Switch active game from Elite Dangerous to Crimson Desert
                    self.bridge.set_active_game_profile("crimson_desert")
                    evt = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=1.0))
                    self.assertEqual(evt["type"], "tabs_updated")
                    self.assertEqual(evt["data"]["active_game"]["game_id"], "crimson_desert")
                    self.assertEqual([t["id"] for t in evt["data"]["companion_tabs"]], ["hud", "quest"])
                    quest_data = evt["data"]["tab_data"]["quest"]
                    self.assertEqual(quest_data["active_quest"], "Defend Hernand Square")
                    self.assertIn("Speak with Oongka at the tavern", quest_data["objectives"])

        asyncio.run(_run())

    def test_cargo_source_does_not_leak_ttrpg_inventory_when_in_game_workspace(self):
        from core.companion_server import resolve_companion_tab_data

        mock_ttrpg = MagicMock()
        mock_ttrpg.active_campaign_id = "camp_1"
        mock_ttrpg.active_state = {
            "focused_speaker_id": "joe",
            "characters": {
                "joe": {
                    "name": "Joe",
                    "inventory": [{"name": "Rations", "qty": 10}, {"name": "Torch", "qty": 10}],
                }
            },
        }
        self.bridge.ttrpg_service = mock_ttrpg
        self.bridge._engine.active_workspace_type = "game"
        self.dummy_game_mgr.active_telemetry_adapter = None

        res = resolve_companion_tab_data(
            "cargo",
            game_mgr=self.dummy_game_mgr,
            gui_bridge=self.bridge,
            game_id="elite_dangerous",
            adapter_state=None,
        )
        self.assertEqual(res["source"], "cargo")
        self.assertNotEqual(res.get("character_name"), "Joe")
        item_names = {it["name"] for it in res.get("items", [])}
        self.assertNotIn("Rations", item_names)
        self.assertNotIn("Torch", item_names)

    def test_mode_adaptive_chat_ttrpg_and_game_switching(self):
        mock_ttrpg = MagicMock()
        mock_ttrpg.active_campaign_id = "camp_strahd"
        mock_ttrpg.manifest = {
            "active_campaign": "camp_strahd",
            "campaigns": {"camp_strahd": {"title": "Curse of Strahd", "dice_mode": "digital"}},
        }
        mock_ttrpg.active_state = {
            "focused_speaker_id": "joe",
            "current_round": 2,
            "active_turn_index": 0,
            "initiative_order": [{"name": "Joe", "initiative": 18}],
            "active_quest": "Escape Barovia",
            "current_location": "Village of Barovia",
            "latest_recap": "Met Ismark at the tavern.",
            "discovered_clues": ["Strahd letter"],
            "journal": [{"title": "Session 1", "text": "Arrived in the mists."}],
            "characters": {
                "joe": {
                    "name": "Joe",
                    "species": "Human",
                    "class_and_level": "Fighter 3",
                    "current_health": 24,
                    "max_health": 28,
                    "armor_class": 16,
                    "conditions": ["Blessed"],
                    "currency": {"gp": 45},
                    "inventory": [{"name": "Rations", "qty": 10}, {"name": "Longsword", "qty": 1}],
                }
            },
        }
        self.bridge.ttrpg_service = mock_ttrpg

        # 1. Chat mode -> HUD only
        self.dummy_game_mgr.game_mode_enabled = False
        self.bridge._engine.active_workspace_type = "general"
        self.bridge._engine.is_ttrpg_session_active.return_value = False
        chat_snap = self.bridge._build_companion_snapshot()
        self.assertEqual(chat_snap["active_game"]["mode"], "chat")
        self.assertEqual([t["id"] for t in chat_snap["companion_tabs"]], ["hud"])
        self.assertEqual(chat_snap["tab_data"], {})

        # 2. TTRPG mode -> dedicated TTRPG tabs + live WS tabs_updated & ttrpg_update
        port = _find_free_port()
        self.bridge.set_companion_deck_enabled(True, port=port)
        ws_base = f"ws://127.0.0.1:{port}"
        token = self.bridge._config["companion_deck"]["session_token"]

        async def _run():
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(f"{ws_base}/ws/companion?token={token}") as ws:
                    first = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=1.0))
                    self.assertEqual(first["type"], "full_snapshot")
                    self.assertEqual([t["id"] for t in first["data"]["companion_tabs"]], ["hud"])

                    # Switch to campaign workspace
                    def _switch_ws(ws_type, ctx_id, disp=None):
                        self.bridge._engine.active_workspace_type = ws_type
                        self.bridge._engine.active_workspace_context_id = ctx_id
                        return []

                    self.bridge._engine.set_active_workspace.side_effect = _switch_ws
                    self.bridge.set_active_workspace("campaign", "camp_strahd", "Curse of Strahd")

                    evt = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=1.0))
                    self.assertEqual(evt["type"], "tabs_updated")
                    self.assertEqual(evt["data"]["active_game"]["mode"], "ttrpg")
                    self.assertEqual(
                        [t["id"] for t in evt["data"]["companion_tabs"]],
                        ["hud", "ttrpg_party", "ttrpg_gear", "ttrpg_journal"],
                    )
                    self.assertEqual(evt["data"]["tab_data"]["ttrpg_party"]["characters"][0]["name"], "Joe")
                    self.assertEqual(evt["data"]["tab_data"]["ttrpg_gear"]["characters"][0]["currency"]["gp"], 45)
                    self.assertEqual(evt["data"]["tab_data"]["ttrpg_journal"]["active_quest"], "Escape Barovia")

                    # Live TTRPG state update pushes ttrpg_update
                    mock_ttrpg.active_state["characters"]["joe"]["current_health"] = 19
                    self.bridge.notify("ttrpg_state_updated", {"status": "success"})
                    t_evt = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=1.0))
                    self.assertEqual(t_evt["type"], "ttrpg_update")
                    self.assertEqual(t_evt["data"]["tab_data"]["ttrpg_party"]["characters"][0]["current_health"], 19)

                    # Switch to Games workspace -> Elite Dangerous tabs
                    self.bridge.set_active_workspace("game", "elite_dangerous", "Elite Dangerous")
                    g_evt = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=1.0))
                    self.assertEqual(g_evt["type"], "tabs_updated")
                    self.assertEqual(g_evt["data"]["active_game"]["mode"], "game")
                    self.assertEqual(
                        [t["id"] for t in g_evt["data"]["companion_tabs"]],
                        ["hud", "inventory", "plotter", "projects"],
                    )

        asyncio.run(_run())

    def test_pin_rate_limiting_blocks_brute_force(self):
        port = _find_free_port()
        self.bridge.set_companion_deck_enabled(True, port=port, connection_mode="lan")
        base = f"http://127.0.0.1:{port}"

        async def _run():
            async with aiohttp.ClientSession() as session:
                for _ in range(5):
                    async with session.post(f"{base}/api/companion/auth", json={"pin": "0000"}) as r:
                        self.assertEqual(r.status, 401)
                async with session.post(f"{base}/api/companion/auth", json={"pin": "0000"}) as r:
                    self.assertEqual(r.status, 429)

        asyncio.run(_run())

    def test_https_forwarded_proto_sets_secure_cookie(self):
        port = _find_free_port()
        self.bridge.set_companion_deck_enabled(True, port=port, connection_mode="lan")
        base = f"http://127.0.0.1:{port}"
        token = self.bridge._config["companion_deck"]["session_token"]

        async def _run():
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{base}/companion?token={token}",
                    headers={"X-Forwarded-Proto": "https"},
                ) as r:
                    self.assertEqual(r.status, 200)
                    cookie = r.cookies.get(COMPANION_COOKIE_NAME)
                    self.assertIsNotNone(cookie)
                    self.assertTrue(cookie["httponly"])
                    self.assertTrue(cookie["secure"])

        asyncio.run(_run())

    def test_tunnel_mode_config_lifecycle_and_qr_url(self):
        port = _find_free_port()
        fake_tun_url = "https://test-aether-deck.trycloudflare.com"

        fake_tun = MagicMock()
        fake_tun.is_running = False
        fake_tun.status = "stopped"

        def _fake_start(local_port, on_state_changed=None):
            fake_tun.is_running = True
            fake_tun.status = "running"
            fake_tun.get_info.return_value = {
                "status": "running",
                "message": "Encrypted HTTPS tunnel connected",
                "public_url": fake_tun_url,
                "error": None,
            }
            if callable(on_state_changed):
                on_state_changed()

        def _fake_stop():
            fake_tun.is_running = False
            fake_tun.status = "stopped"
            fake_tun.get_info.return_value = {
                "status": "stopped",
                "message": "",
                "public_url": None,
                "error": None,
            }

        fake_tun.get_info.return_value = {
            "status": "stopped",
            "message": "",
            "public_url": None,
            "error": None,
        }
        fake_tun.start_async.side_effect = _fake_start
        fake_tun.stop.side_effect = _fake_stop
        self.bridge._companion_tunnel = fake_tun

        status = self.bridge.set_companion_deck_enabled(True, port=port, connection_mode="tunnel")
        self.assertTrue(status["running"])
        self.assertEqual(status["connection_mode"], "tunnel")
        self.assertEqual(self.bridge._companion_server.host, "127.0.0.1")
        token = self.bridge._config["companion_deck"]["session_token"]
        expected_url = f"{fake_tun_url}/companion?token={token}"
        self.assertEqual(status["url"], expected_url)
        self.assertTrue(status["qr_svg"].startswith("<svg"))
        self.assertFalse(status["firewall"]["supported"])

        # Disabling stops both tunnel and local server
        off_status = self.bridge.set_companion_deck_enabled(False)
        self.assertFalse(off_status["running"])
        fake_tun.stop.assert_called()


if __name__ == "__main__":
    unittest.main()
