import asyncio
import io
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx

from fxt2tg.models import MediaAsset, UgoiraFrame, UgoiraMeta
from fxt2tg.ugoira import (
    MAX_UGOIRA_FRAMES,
    FfmpegNotFoundError,
    UgoiraError,
    build_concat_manifest,
    convert_ugoira_to_mp4,
)


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _ugoira_asset(
    url: str = "https://i.pximg.net/img-zip-ugoira/123_ugoira1920x1080.zip",
    *,
    fallback_url: str | None = "https://i.pximg.net/img-zip-ugoira/123_ugoira600x600.zip",
    frames: tuple[UgoiraFrame, ...] = (
        UgoiraFrame("000000.jpg", 100),
        UgoiraFrame("000001.jpg", 33),
    ),
) -> MediaAsset:
    return MediaAsset(
        "animation",
        url,
        width=601,
        height=401,
        referer="https://www.pixiv.net/",
        ugoira=UgoiraMeta(frames=frames, fallback_url=fallback_url),
    )


class UgoiraTests(unittest.IsolatedAsyncioTestCase):
    def test_build_concat_manifest_uses_millisecond_delays_and_repeats_last_frame(self) -> None:
        manifest = build_concat_manifest(
            (
                UgoiraFrame("000000.jpg", 100),
                UgoiraFrame("000001.jpg", 33),
                UgoiraFrame("000002.jpg", 1250),
            )
        )
        self.assertEqual(
            manifest,
            "ffconcat version 1.0\n"
            "file '000000.jpg'\n"
            "duration 0.100\n"
            "file '000001.jpg'\n"
            "duration 0.033\n"
            "file '000002.jpg'\n"
            "duration 1.250\n"
            "file '000002.jpg'\n",
        )

    def test_build_concat_manifest_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(UgoiraError):
            build_concat_manifest(())
        with self.assertRaises(UgoiraError):
            build_concat_manifest((UgoiraFrame("../evil.jpg", 100),))
        with self.assertRaises(UgoiraError):
            build_concat_manifest((UgoiraFrame("000000.jpg\nfile 'x'", 100),))
        with self.assertRaises(UgoiraError):
            build_concat_manifest((UgoiraFrame("000000.jpg", 0),))
        with self.assertRaises(UgoiraError):
            build_concat_manifest(
                tuple(UgoiraFrame(f"{i:06d}.jpg", 50) for i in range(MAX_UGOIRA_FRAMES + 1))
            )

    async def test_convert_ugoira_downloads_extracts_and_runs_ffmpeg(self) -> None:
        zip_bytes = _make_zip({"000000.jpg": b"frame0", "000001.jpg": b"frame1"})
        seen_referers: list[str | None] = []
        captured_cmd: list[str] = []
        captured_manifest: str = ""

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_referers.append(request.headers.get("referer"))
            return httpx.Response(200, content=zip_bytes)

        class FakeProcess:
            returncode = 0

            async def communicate(self):
                return b"", b""

        async def fake_exec(*cmd, **kwargs):
            nonlocal captured_manifest
            captured_cmd.extend(cmd)
            manifest_index = cmd.index("-i") + 1
            manifest_path = Path(cmd[manifest_index])
            captured_manifest = manifest_path.read_text(encoding="utf-8")
            # Verify extracted frames exist alongside manifest.
            self.assertEqual((manifest_path.parent / "000000.jpg").read_bytes(), b"frame0")
            self.assertEqual((manifest_path.parent / "000001.jpg").read_bytes(), b"frame1")
            Path(cmd[-1]).write_bytes(b"mp4-output")
            return FakeProcess()

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "out.mp4"
            with (
                patch("fxt2tg.ugoira.shutil.which", return_value="/usr/bin/ffmpeg"),
                patch("fxt2tg.ugoira.asyncio.create_subprocess_exec", side_effect=fake_exec),
                patch("fxt2tg.ugoira.tempfile.TemporaryDirectory", wraps=tempfile.TemporaryDirectory),
            ):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    await convert_ugoira_to_mp4(
                        client,
                        _ugoira_asset(),
                        output,
                        max_bytes=1024 * 1024,
                    )
            self.assertEqual(output.read_bytes(), b"mp4-output")

        self.assertEqual(seen_referers, ["https://www.pixiv.net/"])
        self.assertIn("-an", captured_cmd)
        self.assertIn("libx264", captured_cmd)
        self.assertIn("yuv420p", captured_cmd)
        self.assertIn("+faststart", captured_cmd)
        self.assertIn("pad=ceil(iw/2)*2:ceil(ih/2)*2", captured_cmd)
        self.assertIn("duration 0.100", captured_manifest)
        self.assertIn("duration 0.033", captured_manifest)

    async def test_convert_ugoira_falls_back_to_src_when_original_exceeds_limit(self) -> None:
        small_zip = _make_zip({"000000.jpg": b"f0", "000001.jpg": b"f1"})
        requested_urls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if "1920x1080" in str(request.url):
                return httpx.Response(200, headers={"content-length": "999999999"})
            return httpx.Response(200, content=small_zip)

        class FakeProcess:
            returncode = 0

            async def communicate(self):
                return b"", b""

        async def fake_exec(*cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"mp4-data")
            return FakeProcess()

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "out.mp4"
            with (
                patch("fxt2tg.ugoira.shutil.which", return_value="/usr/bin/ffmpeg"),
                patch("fxt2tg.ugoira.asyncio.create_subprocess_exec", side_effect=fake_exec),
            ):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    await convert_ugoira_to_mp4(
                        client,
                        _ugoira_asset(),
                        output,
                        max_bytes=100_000,
                    )
            self.assertEqual(output.read_bytes(), b"mp4-data")

        self.assertEqual(
            requested_urls,
            [
                "https://i.pximg.net/img-zip-ugoira/123_ugoira1920x1080.zip",
                "https://i.pximg.net/img-zip-ugoira/123_ugoira600x600.zip",
            ],
        )

    async def test_convert_ugoira_rejects_missing_ffmpeg_before_downloading(self) -> None:
        downloaded = False

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal downloaded
            downloaded = True
            return httpx.Response(200, content=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "out.mp4"
            with patch("fxt2tg.ugoira.shutil.which", return_value=None):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(FfmpegNotFoundError):
                        await convert_ugoira_to_mp4(
                            client,
                            _ugoira_asset(),
                            output,
                            max_bytes=100_000,
                        )
            self.assertFalse(output.exists())
        self.assertFalse(downloaded)

    async def test_convert_ugoira_rejects_path_traversal_symlink_and_malformed_zip(self) -> None:
        # 1. Path traversal
        traversal_zip = _make_zip({"../escape.jpg": b"evil", "000000.jpg": b"a", "000001.jpg": b"b"})
        # 2. Symlink entry
        symlink_buf = io.BytesIO()
        with zipfile.ZipFile(symlink_buf, "w") as zf:
            info = zipfile.ZipInfo("000000.jpg")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
            zf.writestr("000001.jpg", b"b")
        symlink_zip = symlink_buf.getvalue()
        # 3. Malformed ZIP
        malformed_zip = b"not-a-zip-file"
        # 4. Missing referenced frame
        missing_frame_zip = _make_zip({"000000.jpg": b"only-one"})
        # 5. Uncompressed size exceeds limit
        oversized_zip = _make_zip({"000000.jpg": b"x" * 2000, "000001.jpg": b"y" * 2000})

        cases = [
            ("traversal", traversal_zip, 100_000),
            ("symlink", symlink_zip, 100_000),
            ("malformed", malformed_zip, 100_000),
            ("missing_frame", missing_frame_zip, 100_000),
            ("oversized", oversized_zip, 1000),
        ]

        for label, payload, limit in cases:
            with self.subTest(case=label):
                async def handler(request: httpx.Request, data: bytes = payload) -> httpx.Response:
                    return httpx.Response(200, content=data)

                with tempfile.TemporaryDirectory() as temp_dir:
                    output = Path(temp_dir) / "out.mp4"
                    with patch("fxt2tg.ugoira.shutil.which", return_value="/usr/bin/ffmpeg"):
                        async with httpx.AsyncClient(
                            transport=httpx.MockTransport(handler)
                        ) as client:
                            with self.assertRaises(UgoiraError):
                                await convert_ugoira_to_mp4(
                                    client,
                                    _ugoira_asset(fallback_url=None),
                                    output,
                                    max_bytes=limit,
                                )
                    self.assertFalse(output.exists())

    async def test_convert_ugoira_kills_subprocess_on_timeout_and_cleans_up(self) -> None:
        zip_bytes = _make_zip({"000000.jpg": b"f0", "000001.jpg": b"f1"})
        killed = False

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=zip_bytes)

        class HangingProcess:
            returncode = None

            async def communicate(self):
                await asyncio.sleep(10)
                return b"", b""

            def kill(self):
                nonlocal killed
                killed = True

            async def wait(self):
                return -9

        async def fake_exec(*cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"partial")
            return HangingProcess()

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "out.mp4"
            with (
                patch("fxt2tg.ugoira.shutil.which", return_value="/usr/bin/ffmpeg"),
                patch("fxt2tg.ugoira.asyncio.create_subprocess_exec", side_effect=fake_exec),
            ):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaisesRegex(UgoiraError, "timed out"):
                        await convert_ugoira_to_mp4(
                            client,
                            _ugoira_asset(),
                            output,
                            max_bytes=100_000,
                            timeout=0.02,
                        )
            self.assertTrue(killed)
            self.assertFalse(output.exists())

    async def test_convert_ugoira_bounds_concurrency_with_semaphore(self) -> None:
        zip_bytes = _make_zip({"000000.jpg": b"f0", "000001.jpg": b"f1"})
        active = 0
        peak = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=zip_bytes)

        class SlowProcess:
            returncode = 0

            async def communicate(self):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                try:
                    await asyncio.sleep(0.05)
                finally:
                    active -= 1
                return b"", b""

        async def fake_exec(*cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"mp4")
            return SlowProcess()

        semaphore = asyncio.Semaphore(1)
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("fxt2tg.ugoira.shutil.which", return_value="/usr/bin/ffmpeg"),
                patch("fxt2tg.ugoira.asyncio.create_subprocess_exec", side_effect=fake_exec),
            ):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    await asyncio.gather(
                        convert_ugoira_to_mp4(
                            client,
                            _ugoira_asset(),
                            Path(temp_dir) / "a.mp4",
                            max_bytes=100_000,
                            semaphore=semaphore,
                        ),
                        convert_ugoira_to_mp4(
                            client,
                            _ugoira_asset(),
                            Path(temp_dir) / "b.mp4",
                            max_bytes=100_000,
                            semaphore=semaphore,
                        ),
                    )
        self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
