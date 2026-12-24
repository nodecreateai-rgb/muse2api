"""Offline regressions for Muse Image 2.0 / Muse Video 2.0 and full media parameter coverage."""

from __future__ import annotations

import base64
import io
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch


def _mp4(seconds: float = 5.0) -> bytes:
    def box(kind: bytes, body: bytes) -> bytes:
        return (8 + len(body)).to_bytes(4, "big") + kind + body

    mvhd = box(
        b"mvhd",
        b"\0" * 12 + (1000).to_bytes(4, "big") + int(seconds * 1000).to_bytes(4, "big") + b"\0" * 80,
    )
    return (
        box(b"ftyp", b"isom\0\0\2\0isommp41")
        + box(b"moov", mvhd)
        + box(b"mdat", b"x" * 16)
    )


def _wav(duration_ms: int = 100, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x01\x00" * int(sr * duration_ms / 1000))
    return buf.getvalue()


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII="
)


class MuseV2ModelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_file = Path(self._tmp.name) / "test-v2.db"
        media_dir = Path(self._tmp.name) / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
        os.environ["MUSE_PROXY_KEY"] = "test-v2-key"
        os.environ["ENGINE_MEDIA_DIR"] = str(media_dir)

        from fastapi.testclient import TestClient

        from app.config import reload_settings
        from app.db import init_db
        from app.main import app
        from app.muse_engine import service

        service._cfg = None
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
        self.headers = {"Authorization": "Bearer test-v2-key"}

    def tearDown(self) -> None:
        from app.config import reload_settings
        from app.muse_engine import service

        self._media_patch.stop()
        service._cfg = None
        reload_settings()
        self._tmp.cleanup()

    def test_v2_models_catalog_and_alias_resolution(self) -> None:
        from app.muse_engine.model_aliases import resolve_model

        r = self.client.get("/v1/models", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        ids = {m["id"] for m in r.json()["data"]}
        self.assertTrue({"muse-image", "muse-image-2.0", "muse-video", "muse-video-2.0"}.issubset(ids))

        for m_id in ("muse-image-2.0", "muse-video-2.0"):
            single = self.client.get(f"/v1/models/{m_id}", headers=self.headers)
            self.assertEqual(single.status_code, 200, m_id)
            self.assertEqual(single.json()["id"], m_id)

        for vid_alias in ("muse-video-2.0", "muse-video-2", "Muse-Video-2.0", "muse-video2", "muse_video_2"):
            self.assertEqual(resolve_model(vid_alias), "muse-video", vid_alias)
        for img_alias in ("muse-image-2.0", "muse-image-2", "Muse-Image-2.0", "muse-image2", "muse_image_2"):
            self.assertEqual(resolve_model(img_alias), "muse-image", img_alias)

    def test_video_seconds_ratios_tags_modes_and_order(self) -> None:
        from app.muse_engine.prompts import (
            build_image_prompt,
            build_video_prompt,
            video_ratio,
            video_seconds,
            videos_first,
        )

        self.assertEqual(
            [video_seconds(x) for x in (None, 0, 2, 4, 10, 25, 30, 45)],
            [6, 6, 4, 4, 10, 25, 30, 30],
        )

        cases = {
            "21:9": "21:9",
            "16:9": "16:9",
            "4:3": "4:3",
            "1:1": "1:1",
            "3:4": "3:4",
            "9:16": "9:16",
            "square": "1:1",
            "portrait": "9:16",
            "landscape": "16:9",
            "1280x720": "16:9",
            "720x1280": "9:16",
            "1080x1080": "1:1",
            "1440x1080": "4:3",
            "1080x1440": "3:4",
            "2560x1080": "21:9",
            "3:2": "4:3",
            "": None,
            "auto": None,
        }
        for raw, expected in cases.items():
            self.assertEqual(video_ratio(raw, raw), expected, f"raw={raw!r}")

        img_p = build_image_prompt(
            "Make @Image1 wear red",
            aspect_ratio="21:9",
            resolution="2K",
            quality="hd",
            negative_prompt="watermark, blurry",
            extra="studio lighting",
            kinds=["image", "image"],
            ref_count=2,
        )
        self.assertIn("21:9 超宽银幕画幅", img_p)
        self.assertIn("[图1] / @Image1 是第 1 个附件（图片）", img_p)
        self.assertIn("画质规格：2K", img_p)
        self.assertIn("细节品质：hd", img_p)
        self.assertIn("避免出现：watermark, blurry", img_p)
        self.assertIn("studio lighting", img_p)

        edit_p = build_video_prompt(
            "把 @Video1 的天空改成黄昏",
            duration=25,
            aspect_ratio="21:9",
            resolution="1080p",
            video_mode="edit",
            audio=True,
            negative_prompt="flicker",
            kinds=["video", "audio"],
            ref_count=2,
        )
        self.assertIn("21:9超宽银幕横屏", edit_p)
        self.assertIn("时长严格为 25 秒", edit_p)
        self.assertIn("Edit @Video1, do not continue it", edit_p)
        self.assertIn("这是视频编辑任务", edit_p)
        self.assertIn("[视频1] / @Video1 是第 1 个附件（视频）", edit_p)
        self.assertIn("[音频1] / @Audio1", edit_p)
        self.assertIn("原生音画同步", edit_p)
        self.assertIn("画质规格：1080p", edit_p)
        self.assertIn("避免出现：flicker", edit_p)

        extend_p = build_video_prompt(
            "镜头继续向前推进",
            duration=12,
            aspect_ratio="16:9",
            video_mode="extend",
            audio=False,
            kinds=["video"],
            ref_count=1,
        )
        self.assertIn("Continue seamlessly from the end of @Video1", extend_p)
        self.assertIn("静音无声画面", extend_p)

        # Plain video mode without edit/extend must omit mode instructions
        plain_p = build_video_prompt("参考 @Video1 跳舞", kinds=["video"], ref_count=1)
        self.assertNotIn("do not continue it", plain_p)
        self.assertNotIn("Continue seamlessly", plain_p)

        # Image-only refs even with video_mode="edit" must omit video edit instructions
        img_only_p = build_video_prompt("animate @Image1", video_mode="edit", kinds=["image"], ref_count=1)
        self.assertNotIn("do not continue it", img_only_p)

        re_refs, re_kinds = videos_first(["img", "vid", "aud"], ["image", "video", "audio"])
        self.assertEqual(re_refs, ["vid", "img", "aud"])
        self.assertEqual(re_kinds, ["video", "image", "audio"])

    def test_v1_images_videos_and_chat_v2_params_and_edit_order(self) -> None:
        from app.muse_engine import service
        from app.muse_engine import tasks as task_store

        img_uri = "data:image/png;base64," + base64.b64encode(PNG_1X1).decode()
        vid_uri = "data:video/mp4;base64," + base64.b64encode(_mp4(5.0)).decode()
        wav_uri = "data:audio/wav;base64," + base64.b64encode(_wav()).decode()

        gen_calls: list[dict] = []

        def fake_gen(api_prompt: str, expect: str, timeout=None, *, reference_images=None, **kwargs):
            gen_calls.append({"api_prompt": api_prompt, "expect": expect, "refs": list(reference_images or [])})
            fname = "v2.mp4" if expect == "video" else "i2.png"
            (self.media_dir / fname).write_bytes(b"fake-out")
            return {"filename": fname, "size": 8, "kind": expect}, "acc1"

        vid_calls: list[dict] = []

        def fake_queue_video(*, prompt, api_prompt, reference_images, timeout=None, base_url=None, **kwargs):
            vid_calls.append({"prompt": prompt, "api_prompt": api_prompt, "refs": list(reference_images)})
            t = task_store.create_task("video", prompt)
            return {
                "id": t["id"],
                "task_id": t["id"],
                "object": "video.task",
                "status": "queued",
                "progress": 10,
                "created_at": t["created_at"],
            }

        with patch.object(service, "run_generation", side_effect=fake_gen), patch.object(
            service, "queue_video_task", side_effect=fake_queue_video
        ):
            # 1) /v1/images/generations with muse-image-2.0 + 21:9 + resolution + quality + negative_prompt
            ri = self.client.post(
                "/v1/images/generations",
                headers=self.headers,
                json={
                    "model": "muse-image-2.0",
                    "prompt": "霓虹城市夜景，海报标题 MUSE 2.0",
                    "aspect_ratio": "21:9",
                    "resolution": "4K",
                    "quality": "hd",
                    "negative_prompt": "blurry",
                },
            )
            self.assertEqual(ri.status_code, 200, ri.text)

            # 2) /v1/images/edits JSON with multi-image + muse-image-2.0
            rie = self.client.post(
                "/v1/images/edits",
                headers=self.headers,
                json={
                    "model": "muse-image-2",
                    "prompt": "融合 @Image1 和 @Image2",
                    "images": [img_uri, img_uri],
                    "aspect_ratio": "3:4",
                    "quality": "ultra",
                },
            )
            self.assertEqual(rie.status_code, 200, rie.text)

            # 3) /v1/videos JSON edit mode: img sent BEFORE vid+wav -> videos_first puts vid at index 0 (@Video1)
            rv1 = self.client.post(
                "/v1/videos",
                headers=self.headers,
                json={
                    "model": "muse-video-2.0",
                    "prompt": "按 @Image1 的穿搭风格重绘 @Video1，并搭配 @Audio1 节奏",
                    "images": [img_uri],
                    "videos": [vid_uri],
                    "audios": [wav_uri],
                    "video_mode": "edit",
                    "duration": 25,
                    "aspect_ratio": "21:9",
                    "resolution": "1080p",
                    "audio": True,
                    "negative_prompt": "watermark",
                },
            )
            self.assertEqual(rv1.status_code, 200, rv1.text)

            # 4) /v1/videos multipart extend mode with muted audio=false
            rv2 = self.client.post(
                "/v1/videos",
                headers=self.headers,
                data={
                    "model": "muse-video-2",
                    "prompt": "续拍 @Video1 结尾画面",
                    "video_mode": "extend",
                    "duration": "12",
                    "aspect_ratio": "4:3",
                    "audio": "false",
                    "negative_prompt": "subtitles",
                },
                files=[
                    ("image", ("frame.png", io.BytesIO(PNG_1X1), "image/png")),
                    ("video", ("base.mp4", io.BytesIO(_mp4(6.0)), "video/mp4")),
                    ("audio", ("bgm.wav", io.BytesIO(_wav()), "audio/wav")),
                ],
            )
            self.assertEqual(rv2.status_code, 200, rv2.text)

            # 5) /v1/chat/completions with muse-video-2.0 + edit mode + image_url + video_url
            rc = self.client.post(
                "/v1/chat/completions",
                headers=self.headers,
                json={
                    "model": "muse-video-2.0",
                    "video_mode": "edit",
                    "duration": 15,
                    "aspect_ratio": "21:9",
                    "audio": True,
                    "negative_prompt": "shake",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "编辑 @Video1 的配色，参考 @Image1"},
                                {"type": "image_url", "image_url": {"url": img_uri}},
                                {"type": "video_url", "video_url": {"url": vid_uri}},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(rc.status_code, 200, rc.text)
            self.assertEqual(rc.json()["resolved_model"], "muse-video")

        # Validate image calls
        self.assertEqual(len(gen_calls), 3)
        self.assertIn("21:9 超宽银幕画幅", gen_calls[0]["api_prompt"])
        self.assertIn("画质规格：4K", gen_calls[0]["api_prompt"])
        self.assertIn("细节品质：hd", gen_calls[0]["api_prompt"])
        self.assertIn("避免出现：blurry", gen_calls[0]["api_prompt"])
        self.assertEqual(len(gen_calls[1]["refs"]), 2)
        self.assertIn("3:4 竖向画幅", gen_calls[1]["api_prompt"])

        # Validate chat video call with videos_first + 15s + audio + edit mode
        chat_vid_call = gen_calls[2]
        self.assertEqual(chat_vid_call["expect"], "video")
        self.assertTrue(chat_vid_call["refs"][0].startswith("data:video/mp4;"))
        self.assertTrue(chat_vid_call["refs"][1].startswith("data:image/png;"))
        self.assertIn("Edit @Video1, do not continue it", chat_vid_call["api_prompt"])
        self.assertIn("时长严格为 15 秒", chat_vid_call["api_prompt"])
        self.assertIn("原生音画同步", chat_vid_call["api_prompt"])
        self.assertIn("避免出现：shake", chat_vid_call["api_prompt"])

        # Validate /v1/videos JSON & multipart calls
        self.assertEqual(len(vid_calls), 2)
        self.assertTrue(vid_calls[0]["refs"][0].startswith("data:video/mp4;"))
        self.assertTrue(vid_calls[0]["refs"][1].startswith("data:image/png;"))
        self.assertTrue(vid_calls[0]["refs"][2].startswith("data:audio/wav;"))
        self.assertIn("Edit @Video1, do not continue it", vid_calls[0]["api_prompt"])
        self.assertIn("[视频1] / @Video1 是第 1 个附件（视频）", vid_calls[0]["api_prompt"])
        self.assertIn("时长严格为 25 秒", vid_calls[0]["api_prompt"])

        self.assertEqual(len(vid_calls[1]["refs"]), 3)
        self.assertIn("Continue seamlessly from the end of @Video1", vid_calls[1]["api_prompt"])
        self.assertIn("静音无声画面", vid_calls[1]["api_prompt"])
        self.assertIn("避免出现：subtitles", vid_calls[1]["api_prompt"])

    def test_static_ui_exposes_v2_models_and_media_controls(self) -> None:
        js_text = Path("/root/domiex/muse2api/static/app.js").read_text(encoding="utf-8")
        css_text = Path("/root/domiex/muse2api/static/app.css").read_text(encoding="utf-8")
        html_text = Path("/root/domiex/muse2api/static/index.html").read_text(encoding="utf-8")

        for needle in (
            "muse-image-2.0",
            "muse-video-2.0",
            "muse-tts",
            "video_mode",
            "negative_prompt",
            "computeRefTags",
            "@Video",
            "@Audio",
            "@Image",
            "tfmt",
            "tinst",
            "tinst_preset",
            "renderVoices",
            "getVoiceVal",
            "optgroup",
            "tprev",
            "clear_vcool",
            "reset_vm",
            "视频冷却至",
            "额度/限流",
        ):
            self.assertIn(needle, js_text, f"missing {needle} in static/app.js")
        self.assertNotIn('<datalist id="tvoices">', js_text)
        self.assertIn("20261224a", html_text)
        self.assertIn("repeat(5,1fr)", css_text)
        self.assertIn(".split.gen>.card.genform{display:block;overflow-y:auto;", css_text)
        self.assertNotIn(".split.gen>.card{margin-bottom:0;min-height:0;display:flex;flex-direction:column;overflow:hidden}", css_text)
        self.assertIn("grid-template-rows:minmax(0,1fr)", css_text)
        self.assertIn("20261219a", html_text)


if __name__ == "__main__":
    unittest.main()
