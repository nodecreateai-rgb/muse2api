"""Offline tests for HTTP quota fetching, exhaustion tracking, and speech/voice endpoints."""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

_VALID_RSC_BODY = (
    '0:["$@1",["development",null]]\n'
    '1:'
    + json.dumps(
        {
            "subscription": {
                "tier": {"name": "Muse Free"},
                "usage": {"percentUsed": 100, "resetsAt": "2026-12-15T00:00:00Z"},
                "usageRowLabel": "Free plan",
                "statusSubtitle": "Weekly limit resets on Dec 15",
                "topupTotal": 100,
                "topupBalance": 54,
                "topupRowValueLabel": "46% used (1B tokens left)",
            }
        }
    )
    + "\n"
)


class _FakeResp:
    def __init__(self, status_code: int = 200, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.cookies = []
        self.raw = None

    def json(self):
        return json.loads(self.text)


def _pcm_wav_bytes(duration_ms: int = 120, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    nframes = int(sr * duration_ms / 1000)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x10\x00" * nframes)
    return buf.getvalue()


class QuotaAndSpeechTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_file = Path(self._tmp.name) / "test-quota-speech.db"
        media_dir = Path(self._tmp.name) / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
        os.environ["ADMIN_PASSWORD"] = "test-admin-pw"
        os.environ["MUSE_PROXY_KEY"] = "test-qs-key"
        os.environ["ENGINE_MEDIA_DIR"] = str(media_dir)

        from fastapi.testclient import TestClient

        from app.config import reload_settings
        from app.db import init_db
        from app.main import app
        from app.muse_engine import quota_http, service

        self._orig_qid = quota_http._QUOTA_NEXT_ACTION_ID
        quota_http._NEXT_ACTION_CACHE["fetchSubscriptionAction"] = self._orig_qid
        quota_http._NEXT_ACTION_FAILED_AT.clear()
        service._cfg = None
        service._sticky_id = None
        reload_settings()
        init_db()
        self.media_dir = media_dir
        self._media_patch = patch.object(
            service,
            "media_path",
            side_effect=lambda name: str(self.media_dir / name),
        )
        self._media_patch.start()
        self.client = TestClient(app)
        self.api_headers = {"Authorization": "Bearer test-qs-key"}
        login = self.client.post("/api/login", json={"user": "admin", "password": "test-admin-pw"})
        self.assertEqual(login.status_code, 200)

    def tearDown(self) -> None:
        from app.config import reload_settings
        from app.muse_engine import quota_http, service

        quota_http._QUOTA_NEXT_ACTION_ID = self._orig_qid
        quota_http._NEXT_ACTION_CACHE["fetchSubscriptionAction"] = self._orig_qid
        quota_http._NEXT_ACTION_FAILED_AT.clear()
        self._media_patch.stop()
        service._cfg = None
        service._sticky_id = None
        self._tmp.cleanup()
        for k in ("DATABASE_URL", "ADMIN_PASSWORD", "MUSE_PROXY_KEY", "ENGINE_MEDIA_DIR"):
            os.environ.pop(k, None)
        reload_settings()

    @patch("app.muse_engine.quota_http.requests.Session")
    @patch("app.muse_engine.quota_http.requests.post")
    def test_fetch_quota_http_and_409_next_action_discovery(self, mock_post, mock_sess_cls) -> None:
        from app.muse_engine import quota_http
        from app.muse_engine.engine import MuseAuthError, MuseGenerationError

        # 1. Valid 200 parse
        mock_post.return_value = _FakeResp(status_code=200, text=_VALID_RSC_BODY)
        q = quota_http.fetch_quota_http({"hatch_sess": "s1"})
        self.assertTrue(q["found"])
        self.assertEqual(q["plan"], "Muse Free")
        self.assertEqual(q["weekly_used_pct"], 100)
        self.assertEqual(q["weekly_pct"], 100)
        self.assertEqual(q["extra_used_pct"], 46)
        self.assertEqual(q["extra_left"], "46% used (1B tokens left)")
        self.assertEqual(q["resets_at"], "2026-12-15T00:00:00Z")

        # 2. 401 raises MuseAuthError
        mock_post.return_value = _FakeResp(status_code=401, text='{"error":"auth"}')
        with self.assertRaises(MuseAuthError):
            quota_http.fetch_quota_http({"hatch_sess": "expired"})

        # 3. 409 triggers JS chunk scan & caches discovered Next-Action ID
        old_id = quota_http.get_next_action_id("fetchSubscriptionAction")
        new_id = "40aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        posted_ids: list[str] = []

        def _post_side(url, headers=None, **kwargs):
            aid = (headers or {}).get("next-action")
            posted_ids.append(aid)
            if aid == old_id:
                return _FakeResp(
                    status_code=409,
                    headers={"x-nextjs-action-not-found": "1"},
                    text="Server Action unavailable",
                )
            if aid == new_id:
                return _FakeResp(status_code=200, text=_VALID_RSC_BODY)
            return _FakeResp(status_code=500, text="unexpected")

        mock_post.side_effect = _post_side
        sess = MagicMock()
        mock_sess_cls.return_value = sess

        def _get_side(url, **kwargs):
            if url == "https://muse.ai/thread/new":
                return _FakeResp(
                    200,
                    '<script src="/_next/static/immutable/chunks/init.js"></script>',
                )
            if url == "https://muse.ai/_next/static/immutable/chunks/init.js":
                return _FakeResp(200, 'var x="static/immutable/chunks/lazy.js";')
            if url == "https://muse.ai/_next/static/immutable/chunks/lazy.js":
                return _FakeResp(
                    200,
                    f'let n=(0,t.createServerReference)("{new_id}",t.callServer,void 0,t.findSourceMapURL,"fetchSubscriptionAction");',
                )
            return _FakeResp(404)

        sess.get.side_effect = _get_side
        q1 = quota_http.fetch_quota_http({"hatch_sess": "s1"})
        self.assertEqual(q1["weekly_used_pct"], 100)
        self.assertEqual(posted_ids, [old_id, new_id])
        self.assertEqual(quota_http.get_next_action_id("fetchSubscriptionAction"), new_id)

        sess.get.reset_mock()
        q2 = quota_http.fetch_quota_http({"hatch_sess": "s1"})
        self.assertEqual(q2["plan"], "Muse Free")
        self.assertEqual(posted_ids, [old_id, new_id, new_id])
        sess.get.assert_not_called()

        # 4. success=false raises MuseGenerationError
        mock_post.side_effect = None
        mock_post.return_value = _FakeResp(200, '1:{"success":false,"error":"Billing unavailable"}\n')
        with self.assertRaises(MuseGenerationError):
            quota_http.fetch_quota_http({"hatch_sess": "s1"})

    def test_exhaustion_tracking_accounts_routes_and_pick_skip(self) -> None:
        from app.muse_engine import service
        from app.muse_engine.engine import MuseGenerationError
        from app.pool import store as pool_store

        a_exhaust = pool_store.add_account(
            cookies={"hatch_sess": "s_exh"},
            email="exh@example.com",
            assigned=True,
        )
        a_bonus = pool_store.add_account(
            cookies={"hatch_sess": "s_bon"},
            email="bon@example.com",
            assigned=True,
        )
        pool_store.update(
            a_exhaust["id"],
            ok=True,
            assigned=True,
            quota={"found": True, "plan": "Muse Free", "weekly_used_pct": 100},
        )
        pool_store.update(
            a_bonus["id"],
            ok=True,
            assigned=True,
            quota={"found": True, "plan": "Muse Free", "weekly_used_pct": 100, "extra_used_pct": 46, "topup_balance": 54},
        )
        pub_exh = pool_store.get_public(a_exhaust["id"])
        pub_bon = pool_store.get_public(a_bonus["id"])
        self.assertEqual(pub_exh["status"], "no_quota")
        self.assertEqual(pub_bon["status"], "ok")
        self.assertEqual(pool_store.stats()["no_quota"], 1)

        picked = pool_store.pick_account()
        self.assertEqual(picked["id"], a_bonus["id"])

        # Runtime failure with quota message marks account exhausted
        service._note_account_failure(a_bonus["id"], MuseGenerationError("Weekly limit reached / quota exceeded"))
        self.assertEqual(pool_store.get_public(a_bonus["id"])["status"], "no_quota")
        self.assertIsNone(pool_store.pick_account())

        # Reset quota via mocked fetch_quota_with_cookies and test admin routes
        fresh_quota = {
            "found": True,
            "plan": "Muse Pro",
            "weekly_used_pct": 15,
            "weekly_pct": 15,
            "weekly_reset": "Resets Dec 20",
            "source": "http",
        }
        pool_store.update(a_bonus["id"], ok=True, assigned=True, quota=None)
        with patch(
            "app.muse_engine.quota_http.fetch_quota_with_cookies",
            return_value=(fresh_quota, {"hatch_sess": "s_bon"}, {}, False),
        ):
            r_one = self.client.post(f"/api/accounts/{a_bonus['id']}/quota")
            self.assertEqual(r_one.status_code, 200)
            body = r_one.json()
            self.assertTrue(body["found"])
            self.assertEqual(body["plan"], "Muse Pro")
            self.assertEqual(body["weekly_used_pct"], 15)

            r_batch = self.client.post(
                "/api/accounts/batch",
                json={"ids": [a_bonus["id"], a_exhaust["id"]], "action": "credits"},
            )
            self.assertEqual(r_batch.status_code, 200)
            self.assertEqual(r_batch.json()["valid"], 2)
            self.assertEqual(pool_store.get_public(a_exhaust["id"])["status"], "ok")

            r_all = self.client.post("/api/accounts/quota")
            self.assertEqual(r_all.status_code, 200)
            self.assertEqual(r_all.json()["refreshed"], 2)

    def test_voice_catalog_preprocess_audio_format_and_protocol_kind(self) -> None:
        from app.muse_engine.audio_format import (
            detect_audio_format,
            find_ffmpeg,
            process_speech_audio,
        )
        from app.muse_engine.model_aliases import model_card, model_catalog, resolve_model
        from app.muse_engine.protocol_engine import ProtocolEngine, _resource_kind
        from app.muse_engine.voice_speech import (
            build_speech_prompt,
            preprocess_speech_text,
            sanitize_output_filename,
        )
        from app.muse_engine.voices import list_voices, resolve_voice

        # TTS aliases resolve cleanly (never trapped by gpt-4* text pattern)
        for alias in ("muse-tts", "tts-1", "tts-1-hd", "gpt-4o-mini-tts", "muse-speech"):
            self.assertEqual(resolve_model(alias), "muse-tts")
        self.assertEqual(resolve_model("gpt-4o-mini"), "muse-spark")
        cat_ids = {m["id"] for m in model_catalog(include_aliases=True)["data"]}
        self.assertIn("muse-tts", cat_ids)
        self.assertIn("tts-1", cat_ids)
        self.assertIsNotNone(model_card("tts-1"))

        # Voices resolution & OpenAI aliases
        all_voices = list_voices()
        self.assertGreater(len(all_voices), 10)
        alloy = resolve_voice("alloy")
        self.assertIsNotNone(alloy)
        self.assertEqual(alloy["id"], "avocado_v2:vdc_NOID25")
        self.assertEqual(resolve_voice("fable")["id"], "avocado_v2:isabella")
        self.assertIsNone(resolve_voice("definitely-unknown-voice-xyz"))

        # Preprocessing tags & CJK normalization
        self.assertEqual(preprocess_speech_text("[whispers] [sad]", "en"), "")
        en = preprocess_speech_text("Hello [laughs] world [pause] done.", "en")
        self.assertIn("haha", en)
        self.assertNotIn("[laughs]", en)
        ja = preprocess_speech_text("こんにちは！今日は５月３日（金）…", "ja")
        self.assertIn("5月3日", ja)
        self.assertEqual(sanitize_output_filename("clip", "wav"), "clip.wav")

        prompt = build_speech_prompt(
            text="Hello world",
            voice_id=alloy["id"],
            voice_name=alloy["name"],
            speed=1.25,
            language="en",
            output_format="mp3",
            output_filename="demo.mp3",
        )
        self.assertIn('/opt/hatch/bin/tts speak --voice "avocado_v2:vdc_NOID25"', prompt)
        self.assertIn("--speed 125 --format mp3", prompt)
        self.assertIn("--output ~/workspace/your_files/demo.mp3", prompt)

        # ProtocolEngine resource kind & audio validation
        self.assertEqual(_resource_kind({"path": "workspace/your_files/demo.mp3"}), "audio")
        self.assertEqual(_resource_kind({"mime_type": "audio/wav", "path": "sandbox://a.bin"}), "audio")
        from app.muse_engine.config import load_engine_config
        from app.muse_engine.engine import MuseGenerationError

        pe = ProtocolEngine(load_engine_config())

        with self.assertRaises(MuseGenerationError):
            pe.generate({"hatch_sess": "s"}, "hi", expect="unknown")

        # Real ffmpeg WAV -> MP3 / normalized WAV check when ffmpeg present
        wav_path = self.media_dir / "tone.wav"
        wav_path.write_bytes(_pcm_wav_bytes())
        if find_ffmpeg():
            mp3_path, converted, _norm = process_speech_audio(str(wav_path), "mp3", normalize=True)
            self.assertTrue(converted)
            self.assertTrue(mp3_path.endswith(".mp3"))
            self.assertEqual(detect_audio_format(Path(mp3_path).read_bytes()), "mp3")

    def test_v1_audio_voices_and_speech_and_chat_routing(self) -> None:
        from app.muse_engine import service

        # /v1/models & /v1/audio/voices
        rm = self.client.get("/v1/models?include_aliases=1", headers=self.api_headers)
        self.assertEqual(rm.status_code, 200)
        ids = {m["id"] for m in rm.json()["data"]}
        self.assertIn("muse-tts", ids)
        self.assertIn("tts-1", ids)

        rv = self.client.get("/v1/audio/voices", headers=self.api_headers)
        self.assertEqual(rv.status_code, 200)
        vbody = rv.json()
        self.assertEqual(vbody["object"], "list")
        self.assertGreater(vbody["total"], 10)
        self.assertIn("preview_url", vbody["data"][0])

        # Validation errors -> 400
        bad_txt = self.client.post(
            "/v1/audio/speech",
            headers=self.api_headers,
            json={"model": "tts-1", "input": "   ", "voice": "alloy"},
        )
        self.assertEqual(bad_txt.status_code, 400)
        bad_voice = self.client.post(
            "/v1/audio/speech",
            headers=self.api_headers,
            json={"model": "tts-1", "input": "Hello", "voice": "missing_voice_xyz"},
        )
        self.assertEqual(bad_voice.status_code, 400)
        bad_fmt = self.client.post(
            "/v1/audio/speech",
            headers=self.api_headers,
            json={"model": "tts-1", "input": "Hello", "voice": "alloy", "response_format": "avi"},
        )
        self.assertEqual(bad_fmt.status_code, 400)

        # Successful binary WAV + JSON URL + cross-modal chat routing
        def _fake_run_gen(prompt: str, expect: str, timeout=None, **kwargs):
            self.assertEqual(expect, "audio")
            self.assertIn("/opt/hatch/bin/tts speak", prompt)
            out_file = self.media_dir / "aud_mock.wav"
            out_file.write_bytes(_pcm_wav_bytes())
            return {
                "path": str(out_file),
                "filename": "aud_mock.wav",
                "size": out_file.stat().st_size,
                "kind": "audio",
            }, "acc_mock"

        with patch.object(service, "run_generation", side_effect=_fake_run_gen):
            r_wav = self.client.post(
                "/v1/audio/speech",
                headers=self.api_headers,
                json={"model": "tts-1", "input": "Hello world", "voice": "nova", "response_format": "wav", "normalize": False},
            )
            self.assertEqual(r_wav.status_code, 200)
            self.assertEqual(r_wav.headers["content-type"], "audio/wav")
            self.assertTrue(r_wav.content.startswith(b"RIFF"))
            self.assertIn("/v1/media/aud_mock.wav", r_wav.headers["x-muse-media-url"])

            r_json = self.client.post(
                "/v1/audio/speech",
                headers=self.api_headers,
                json={"model": "gpt-4o-mini-tts", "input": "Say hi", "voice": "alloy", "response_format": "url", "normalize": False},
            )
            self.assertEqual(r_json.status_code, 200)
            jb = r_json.json()
            self.assertEqual(jb["kind"], "audio")
            self.assertEqual(jb["voice"], "avocado_v2:vdc_NOID25")
            self.assertIn("/v1/media/", jb["url"])

            r_chat = self.client.post(
                "/v1/chat/completions",
                headers=self.api_headers,
                json={"model": "tts-1", "messages": [{"role": "user", "content": "Read this aloud"}], "voice": "alloy"},
            )
            self.assertEqual(r_chat.status_code, 200)
            cb = r_chat.json()
            self.assertEqual(cb["resolved_model"], "muse-tts")
            self.assertIn("[audio](", cb["choices"][0]["message"]["content"])

    def test_stream_immediate_role_frame_and_prewarm_protocol_pool(self) -> None:
        from app.muse_engine import protocol_pool, service
        from app.pool import store as pool_store

        # Immediate opening role SSE chunk before upstream content
        def _fake_stream(prompt: str, **kwargs):
            yield "hello"
            yield " world"

        with patch.object(service, "_sync_chat_stream", side_effect=_fake_stream):
            res = self.client.post(
                "/v1/chat/completions",
                headers=self.api_headers,
                json={"model": "deepseek-chat", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(res.status_code, 200)
        lines = [ln for ln in res.text.splitlines() if ln.startswith("data: ") and ln != "data: [DONE]"]
        self.assertGreaterEqual(len(lines), 4)
        first_chunk = json.loads(lines[0][6:])
        self.assertEqual(first_chunk["choices"][0]["delta"], {"role": "assistant", "content": ""})
        joined = "".join(json.loads(ln[6:])["choices"][0]["delta"].get("content", "") for ln in lines)
        self.assertEqual(joined, "hello world")

        # prewarm_protocol_pool warms eligible assigned accounts and skips exhausted/unassigned ones
        ok_acc = pool_store.add_account(cookies={"hatch_sess": "s_ok"}, email="ok@example.com", assigned=True)
        pool_store.update(ok_acc["id"], ok=True, assigned=True)
        exh_acc = pool_store.add_account(cookies={"hatch_sess": "s_exh"}, email="exh2@example.com", assigned=True)
        pool_store.update(exh_acc["id"], ok=True, assigned=True, quota={"found": True, "weekly_used_pct": 100})
        pend_acc = pool_store.add_account(cookies={"hatch_sess": "s_pend"}, email="pend@example.com", assigned=False)
        pool_store.update(pend_acc["id"], ok=True, assigned=False)

        fake_worker = MagicMock()

        async def _noop_release():
            return None

        async def _noop_acquire(ck, px):
            return None

        fake_worker.acquire.side_effect = _noop_acquire
        fake_worker.release.side_effect = _noop_release

        def _call_coro(coro, timeout=45):
            return asyncio.run(coro)

        fake_worker.call.side_effect = _call_coro

        with (
            patch.object(service, "engine_backend", return_value="protocol"),
            patch.object(service, "_renew_if_needed", return_value=({"hatch_sess": "s_ok"}, {})),
            patch.object(protocol_pool, "has_warm_worker", return_value=False),
            patch.object(protocol_pool, "get_worker", return_value=fake_worker) as mock_gw,
        ):
            out = service.prewarm_protocol_pool()
        self.assertTrue(out["ok"])
        self.assertEqual(out["warmed"], 1)
        mock_gw.assert_called_once_with(ok_acc["id"])


if __name__ == "__main__":
    unittest.main()
