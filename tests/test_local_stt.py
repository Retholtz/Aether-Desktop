"""Unit tests and real CPU latency benchmark for Phase 1 LocalGameSTT (sherpa-onnx)."""

import io
import pathlib
import unittest
import wave

import numpy as np

from core.local_stt import LocalGameSTT, _resolve_stt_model_dir


class TestLocalGameSTT(unittest.TestCase):
    def test_model_dir_and_cpu_transcription_benchmark(self):
        mdir = _resolve_stt_model_dir()
        self.assertIsNotNone(mdir, "Expected models/stt/sherpa-onnx-moonshine-tiny-en-int8 to be present")

        stt = LocalGameSTT(num_threads=2)
        if not stt.is_available():
            self.skipTest("sherpa_onnx not installed in this interpreter (run with .venv\\Scripts\\python.exe)")

        self.assertTrue(stt.ensure_loaded())
        self.assertEqual(stt.model_info["provider"], "cpu")
        self.assertIn(stt.model_info["model_kind"], ("parakeet_tdt_int8", "moonshine_v1_int8", "moonshine_v2_int8"))

        # Transcribe real bundled English speech sample 0.wav & verify accuracy + speed
        wav_path = mdir / "test_wavs" / "0.wav"
        self.assertTrue(wav_path.is_file())
        wav_bytes = wav_path.read_bytes()

        # Warm call + timed call
        text1, ms1 = stt.transcribe_wav_bytes(wav_bytes)
        text2, ms2 = stt.transcribe_wav_bytes(wav_bytes)
        print(f"\n[BENCHMARK] {stt.model_info['model_kind']} 0.wav -> '{text2}' | cold={ms1:.1f}ms | warm={ms2:.1f}ms")

        self.assertTrue(len(text2) > 10, f"Unexpected empty/short transcript: '{text2}'")
        # CPU inference on 6.6s sample should stay well under 1500ms
        self.assertLess(ms2, 1500.0)

        # Also verify raw PCM16 silence returns cleanly without crashing
        silence = np.zeros(16000, dtype=np.int16).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(silence)
        s_txt, s_ms = stt.transcribe_wav_bytes(buf.getvalue())
        self.assertIsInstance(s_txt, str)
        self.assertGreaterEqual(s_ms, 0.0)

    def test_phase2_engine_isolation_game_mode_only(self):
        """
        Verifies Phase 2 isolation:
        - `_should_use_local_game_stt()` returns False in Chat Windows, Projects, and TTRPG.
        - Returns True ONLY when Game Mode is active (and PTT mode when `require_ptt=True`).
        """
        from unittest.mock import MagicMock, patch
        from core.engine import AetherEngine

        with patch("core.engine.DesktopNotificationWatcher", return_value=MagicMock()), \
             patch("core.engine.LiveStreamService", return_value=MagicMock()), \
             patch("core.engine.SteamService", return_value=MagicMock()), \
             patch("core.engine.GameEngine", return_value=MagicMock()):
            eng = AetherEngine(config_getter=lambda: {"audio": {"mode": "ptt"}})

        eng.game_engine.is_game_mode_active.return_value = False
        eng.game_mgr = MagicMock()
        eng.game_mgr.is_game_mode_active.return_value = False

        # 1. Desktop Chat / Projects (Game Mode OFF) -> MUST be False!
        self.assertFalse(eng._should_use_local_game_stt(require_ptt=False))
        self.assertFalse(eng._should_use_local_game_stt(require_ptt=True))

        # 2. TTRPG active (even if game_mode_active mocked True) -> MUST be False!
        eng._ttrpg_session_active = True
        eng.game_engine.is_game_mode_active.return_value = True
        self.assertFalse(eng._should_use_local_game_stt(require_ptt=False))
        self.assertFalse(eng._should_use_local_game_stt(require_ptt=True))

        # 3. Game Mode active + PTT -> True whenever local STT is available in this venv
        eng._ttrpg_session_active = False
        from core.local_stt import get_local_game_stt
        expected = get_local_game_stt().is_available()
        self.assertEqual(eng._should_use_local_game_stt(require_ptt=True), expected)
        self.assertEqual(eng._should_use_local_game_stt(require_ptt=False), expected)

        # 4. Modular / Economy mode must never open a Live WebSocket on PTT/speech_detected
        eng.is_running = True
        eng._active_pipeline_mode = "modular"
        eng._loop = MagicMock(is_running=MagicMock(return_value=True))
        eng._ensure_live_connected = MagicMock()
        eng.request_live_session_connect(reason="Speech detected")
        eng._ensure_live_connected.assert_not_called()

    def test_ptt_preroll_trailing_silence_keyclick_and_quiet_mic(self):
        """Regression test for real PTT WAVs: 1.5s pre-roll + key click + quiet speech + 4.5s trailing silence."""
        mdir = _resolve_stt_model_dir()
        stt = LocalGameSTT(num_threads=4)
        if not stt.is_available():
            self.skipTest("sherpa_onnx not installed in this interpreter")
        self.assertTrue(stt.ensure_loaded())

        wav_path = mdir / "test_wavs" / "0.wav"
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            x = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

        short = x[: int(sr * 1.5)]
        ref_txt, _ = stt.transcribe_samples(short, sr)
        ref_words = [w.strip(".,!?;:'\"").lower() for w in ref_txt.split() if len(w.strip(".,!?;:'\"")) >= 3]
        self.assertTrue(len(ref_words) >= 1, f"Expected reference words from short clip, got '{ref_txt}'")
        key_word = ref_words[0]
        rng = np.random.default_rng(7)

        # Case A: 1.5s pre-roll (with a 20ms key-click spike) + 1.5s speech + 4.5s trailing silence
        padded = np.concatenate([
            np.zeros(int(sr * 1.5), np.float32),
            short,
            np.zeros(int(sr * 4.5), np.float32),
        ])
        padded[int(sr * 0.20) : int(sr * 0.215)] = 0.35  # sharp PTT button click
        txt_a, ms_a = stt.transcribe_samples(padded, sr)
        print(f"\n[PTT REGRESSION A] 7.5s padded + keyclick -> '{txt_a}' ({ms_a:.1f}ms)")
        self.assertIn(key_word, txt_a.lower())
        self.assertLess(ms_a, 800.0)

        # Case B: Quiet VR headset mic (~0.04 RMS) + room noise + 2.0s leading & trailing silence
        quiet = np.concatenate([
            np.zeros(int(sr * 2.0), np.float32),
            short * 0.15,
            np.zeros(int(sr * 3.5), np.float32),
        ]) + rng.normal(0.0, 0.002, int(sr * 7.0)).astype(np.float32)
        txt_b, ms_b = stt.transcribe_samples(quiet, sr)
        print(f"[PTT REGRESSION B] 7.0s quiet VR mic -> '{txt_b}' ({ms_b:.1f}ms)")
        self.assertIn(key_word, txt_b.lower())

        # Case C: Two speech bursts separated by a 2.5s internal pause
        part1 = x[: int(sr * 1.5)]
        part2 = x[int(sr * 1.6) : int(sr * 3.1)]
        ref2_txt, _ = stt.transcribe_samples(part2, sr)
        ref2_words = [w.strip(".,!?;:'\"").lower() for w in ref2_txt.split() if len(w.strip(".,!?;:'\"")) >= 4]
        two_burst = np.concatenate([
            np.zeros(int(sr * 1.2), np.float32),
            part1,
            np.zeros(int(sr * 2.5), np.float32),
            part2,
            np.zeros(int(sr * 1.5), np.float32),
        ])
        txt_c, ms_c = stt.transcribe_samples(two_burst, sr)
        print(f"[PTT REGRESSION C] two bursts w/ 2.5s pause -> '{txt_c}' ({ms_c:.1f}ms)")
        self.assertIn(key_word, txt_c.lower())
        if ref2_words:
            self.assertTrue(any(w in txt_c.lower() for w in ref2_words), f"Expected one of {ref2_words} in '{txt_c}'")

    def test_fuzzy_macro_matcher_accuracy_and_safety(self):
        from core.game_macro_runner import _fuzzy_match_phrase

        cands = {
            "night vision": "nv",
            "engage frame shift drive": "fsd",
            "request docking": "dock",
            "landing gear": "gear",
        }
        # Minor STT slips should match
        hit1 = _fuzzy_match_phrase("night version", cands)
        self.assertIsNotNone(hit1)
        self.assertEqual(hit1[0], "night vision")

        hit2 = _fuzzy_match_phrase("engage home shift drive", cands)
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2[0], "engage frame shift drive")

        # Unrelated conversational queries MUST NOT match
        self.assertIsNone(_fuzzy_match_phrase("what is my current fuel level", cands))
        self.assertIsNone(_fuzzy_match_phrase("find the nearest station with steel", cands))
        self.assertIsNone(_fuzzy_match_phrase("hello there", cands))


if __name__ == "__main__":
    unittest.main()
