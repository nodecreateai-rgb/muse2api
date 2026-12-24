"""Offline tests for video continuation (previous_video_id, /extend, videos_first, ffmpeg concat)."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII="
)


def _make_mp4(path: Path, *, duration: float = 1.0, size: str = "160x120", audio: bool = True, color: str = "blue") -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required for video concat tests"
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d={duration}",
    ]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "64k", "-shortest"]
    else:
        cmd += ["-an"]
    cmd += [str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path.read_bytes()


class VideoExtendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        db_file = self.tmp_path / "test-extend.db"
        self.media_dir = self.tmp_path / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
        os.environ["MUSE_PROXY_KEY"] = "test-ext-key"
        os.environ["ENGINE_MEDIA_DIR"] = str(self.media_dir)

        from fastapi.testclient import TestClient

        from app.config import reload_settings
        from app.db import init_db
        from app.main import app
        from app.muse_engine import service
        from app.muse_engine import tasks as task_store

        service._cfg = None
        reload_settings()
        init_db()
        self._orig_tasks_path = task_store._path
        task_store._TASKS.clear()
        task_store._LOADED = True
        self._tasks_patch = patch.object(
            task_store, "_path", return_value=self.tmp_path / "engine_tasks.json"
        )
        self._media_patch = patch.object(
            service,
            "media_path",
            side_effect=lambda name: str(self.media_dir / name),
        )
        self._tasks_patch.start()
        self._media_patch.start()
        self.client = TestClient(app)
        self.headers = {"Authorization": "Bearer test-ext-key"}

    def tearDown(self) -> None:
        from app.config import reload_settings
        from app.muse_engine import service
        from app.muse_engine import tasks as task_store

        self._media_patch.stop()
        self._tasks_patch.stop()
        task_store._TASKS.clear()
        task_store._LOADED = False
        service._cfg = None
        reload_settings()
        self._tmp.cleanup()

    def test_mode_helpers_and_ffmpeg_concat_copy_and_reencode(self) -> None:
        from app.muse_engine.video_concat import concat_videos, is_edit_mode, is_extend_mode, should_videos_first

        self.assertTrue(is_edit_mode("edit"))
        self.assertTrue(is_edit_mode("编辑"))
        self.assertTrue(is_extend_mode("extend"))
        self.assertTrue(is_extend_mode("continue"))
        self.assertTrue(is_extend_mode("续拍"))
        self.assertTrue(should_videos_first("edit"))
        self.assertTrue(should_videos_first("extend"))
        self.assertFalse(should_videos_first(""))

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")

        # 1) Matching H.264/AAC clips -> copy path
        a = self.tmp_path / "a.mp4"
        b = self.tmp_path / "b.mp4"
        out_copy = self.tmp_path / "out_copy.mp4"
        _make_mp4(a, duration=1.0, size="160x120", audio=True, color="blue")
        _make_mp4(b, duration=1.0, size="160x120", audio=True, color="red")
        info_copy = concat_videos(str(a), str(b), str(out_copy))
        self.assertEqual(info_copy["mode"], "copy")
        self.assertTrue(out_copy.is_file())
        self.assertGreater(info_copy["duration"] or 0, 1.8)

        # 2) Mismatched resolution + silent/audio -> normalized reencode path
        c = self.tmp_path / "c.mp4"
        d = self.tmp_path / "d.mp4"
        out_re = self.tmp_path / "out_re.mp4"
        _make_mp4(c, duration=1.0, size="160x120", audio=False, color="green")
        _make_mp4(d, duration=1.0, size="240x180", audio=True, color="yellow")
        info_re = concat_videos(str(c), str(d), str(out_re))
        self.assertEqual(info_re["mode"], "reencode")
        self.assertTrue(out_re.is_file())
        self.assertGreater(info_re["duration"] or 0, 1.8)
        self.assertEqual((info_re["width"], info_re["height"]), (160, 120))

    def test_previous_video_id_extend_route_concat_and_chat(self) -> None:
        from app.muse_engine import service
        from app.muse_engine import tasks as task_store

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")

        base_path = self.media_dir / "base_clip.mp4"
        _make_mp4(base_path, duration=1.0, size="160x120", audio=True, color="blue")
        src_task = task_store.create_task("video", "first clip")
        task_store.update_task(
            src_task["id"],
            status="completed",
            progress=100,
            url="/v1/media/base_clip.mp4",
            result={"filename": "base_clip.mp4", "url": "/v1/media/base_clip.mp4", "kind": "video"},
        )

        # Missing / invalid / image / incomplete tasks
        self.assertEqual(
            self.client.post("/v1/videos/task_missing/extend", headers=self.headers, json={"prompt": "go"}).status_code,
            404,
        )
        t_img = task_store.create_task("image", "img")
        task_store.update_task(t_img["id"], status="completed", result={"filename": "base_clip.mp4"})
        self.assertEqual(
            self.client.post(f"/v1/videos/{t_img['id']}/extend", headers=self.headers, json={"prompt": "go"}).status_code,
            400,
        )
        t_run = task_store.create_task("video", "pending")
        self.assertEqual(
            self.client.post(f"/v1/videos/{t_run['id']}/extend", headers=self.headers, json={"prompt": "go"}).status_code,
            400,
        )

        # E2E /v1/videos/{id}/extend with image ref + concat=True
        img_uri = "data:image/png;base64," + base64.b64encode(PNG_1X1).decode()
        captured_calls: list[dict] = []

        def fake_gen(api_prompt: str, expect: str, timeout=None, *, reference_images=None, **kwargs):
            captured_calls.append({"api_prompt": api_prompt, "refs": list(reference_images or [])})
            seg_path = self.media_dir / "seg_next.mp4"
            _make_mp4(seg_path, duration=1.0, size="160x120", audio=True, color="red")
            return {"filename": "seg_next.mp4", "size": seg_path.stat().st_size, "kind": "video", "path": str(seg_path)}, "acc1"

        with patch.object(service, "run_generation", side_effect=fake_gen):
            r = self.client.post(
                f"/v1/videos/{src_task['id']}/extend",
                headers=self.headers,
                json={
                    "model": "muse-video-2.0",
                    "prompt": "人物转身走向海边，参考 @Image1 穿搭",
                    "images": [img_uri],
                    "duration": 10,
                    "concat": True,
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["source_video_id"], src_task["id"])
            self.assertEqual(body["video_mode"], "extend")
            self.assertTrue(body["concat"])
            new_tid = body["id"]

            # Wait for background worker thread
            deadline = time.time() + 10.0
            view = None
            while time.time() < deadline:
                vr = self.client.get(f"/v1/videos/{new_tid}", headers=self.headers)
                self.assertEqual(vr.status_code, 200)
                view = vr.json()
                if view["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)

            self.assertIsNotNone(view)
            self.assertEqual(view["status"], "completed", view)
            self.assertTrue(view["concatenated"], view)
            self.assertEqual(view["source_video_id"], src_task["id"])
            self.assertIn("/v1/media/vid_ext_", view["url"])
            self.assertIn("/v1/media/seg_next.mp4", view["segment_url"])
            self.assertGreater(view["duration_sec"] or 0, 1.8)

            # /content returns merged file
            rc = self.client.get(f"/v1/videos/{new_tid}/content", headers=self.headers)
            self.assertEqual(rc.status_code, 200)
            self.assertEqual(rc.headers["content-type"], "video/mp4")
            self.assertGreater(len(rc.content), 500)

            # Mixed refs ordered with previous video FIRST (@Video1)
            self.assertTrue(captured_calls[0]["refs"][0].startswith("data:video/mp4;"))
            self.assertTrue(captured_calls[0]["refs"][1].startswith("data:image/png;"))
            self.assertIn("Continue seamlessly from the end of @Video1", captured_calls[0]["api_prompt"])

            # /v1/chat/completions with previous_video_id + concat
            rc_chat = self.client.post(
                "/v1/chat/completions",
                headers=self.headers,
                json={
                    "model": "muse-video-2.0",
                    "previous_video_id": src_task["id"],
                    "concat": True,
                    "messages": [{"role": "user", "content": "镜头继续向前推进"}],
                },
            )
            self.assertEqual(rc_chat.status_code, 200, rc_chat.text)
            self.assertIn("/v1/media/vid_ext_", rc_chat.json()["choices"][0]["message"]["content"])

        # Multipart previous_video_id + concat=true + image upload
        with patch.object(service, "queue_video_task") as mock_q:
            mock_q.return_value = {"id": "task_m", "task_id": "task_m", "status": "queued"}
            rm = self.client.post(
                "/v1/videos",
                headers=self.headers,
                data={
                    "model": "muse-video-2.0",
                    "prompt": "接尾续拍",
                    "previous_video_id": src_task["id"],
                    "concat": "true",
                },
                files=[("image", ("f.png", PNG_1X1, "image/png"))],
            )
            self.assertEqual(rm.status_code, 200, rm.text)
            kw = mock_q.call_args.kwargs
            self.assertEqual(kw["previous_video_id"], src_task["id"])
            self.assertEqual(kw["video_mode"], "extend")
            self.assertTrue(kw["concat"])
            self.assertTrue(kw["reference_images"][0].startswith("data:video/mp4;"))
            self.assertTrue(kw["reference_images"][1].startswith("data:image/png;"))

        # Corrupt source clip on concat=True preserves generated segment cleanly
        bad_src = self.media_dir / "bad.mp4"
        bad_src.write_bytes(b"not-a-valid-mp4")
        t_bad = task_store.create_task("video", "bad")
        task_store.update_task(
            t_bad["id"], status="completed", url="/v1/media/bad.mp4",
            result={"filename": "bad.mp4", "kind": "video"},
        )
        with patch.object(service, "run_generation", side_effect=fake_gen):
            r_fb = service.queue_video_task(
                prompt="fallback",
                api_prompt="fallback",
                reference_images=[],
                previous_video_id=t_bad["id"],
                source_video_path=str(bad_src),
                video_mode="extend",
                concat=True,
            )
            deadline = time.time() + 10.0
            fb_view = None
            while time.time() < deadline:
                fb_view = service.get_video_task_view(r_fb["id"])
                if fb_view and fb_view["status"] == "completed":
                    break
                time.sleep(0.05)
            self.assertIsNotNone(fb_view)
            self.assertEqual(fb_view["status"], "completed")
            self.assertFalse(fb_view["concatenated"])
            self.assertTrue(fb_view.get("concat_error"))
            self.assertIn("/v1/media/seg_next.mp4", fb_view["url"])

    def test_static_ui_contains_extend_controls(self) -> None:
        js = Path("/root/domiex/muse2api/static/app.js").read_text(encoding="utf-8")
        html = Path("/root/domiex/muse2api/static/index.html").read_text(encoding="utf-8")
        for needle in ("vextbox", "vprev", "vprevpill", "vconcat", "startExtendFromJob", "extvid", "previous_video_id", "dlseg"):
            self.assertIn(needle, js, f"missing {needle}")
        self.assertIn("20261224a", html)


if __name__ == "__main__":
    unittest.main()
