from __future__ import annotations

import asyncio
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path, PurePosixPath

import httpx

from .models import MediaAsset, UgoiraFrame

MAX_UGOIRA_FRAMES = 1000
FFMPEG_CONCURRENCY = 2
FFMPEG_TIMEOUT_SECONDS = 60.0
_ZIP_READ_CHUNK_BYTES = 64 * 1024

_FFMPEG_SEMAPHORE = asyncio.Semaphore(FFMPEG_CONCURRENCY)


class UgoiraError(RuntimeError):
    pass


class FfmpegNotFoundError(UgoiraError):
    pass


class _ArchiveTooLargeError(UgoiraError):
    pass


def _validate_frame_filename(name: str) -> str:
    if (
        not name
        or "\x00" in name
        or "\r" in name
        or "\n" in name
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
    ):
        raise UgoiraError("Ugoira frame filename is invalid")
    return name


def build_concat_manifest(frames: Sequence[UgoiraFrame]) -> str:
    if not frames:
        raise UgoiraError("Ugoira has no frames")
    if len(frames) > MAX_UGOIRA_FRAMES:
        raise UgoiraError("Ugoira exceeds maximum frame count")
    lines = ["ffconcat version 1.0"]
    for frame in frames:
        filename = _validate_frame_filename(frame.file)
        if frame.delay <= 0:
            raise UgoiraError("Ugoira frame delay must be positive")
        safe_name = filename.replace("'", "'\\''")
        lines.append(f"file '{safe_name}'")
        lines.append(f"duration {frame.delay / 1000:.3f}")
    # Repeat the last frame without a duration so ffmpeg honors the last frame's delay.
    last_name = _validate_frame_filename(frames[-1].file).replace("'", "'\\''")
    lines.append(f"file '{last_name}'")
    return "\n".join(lines) + "\n"


def _extract_ugoira_zip(
    zip_path: Path,
    frames_dir: Path,
    frames: Sequence[UgoiraFrame],
    *,
    max_bytes: int,
) -> None:
    if not frames:
        raise UgoiraError("Ugoira has no frames")
    if len(frames) > MAX_UGOIRA_FRAMES:
        raise UgoiraError("Ugoira exceeds maximum frame count")
    expected_files = {_validate_frame_filename(frame.file) for frame in frames}
    root = frames_dir.resolve()

    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_UGOIRA_FRAMES:
                raise UgoiraError("Ugoira archive contains too many entries")

            total_uncompressed = 0
            for info in infos:
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise UgoiraError("Ugoira archive contains a symlink")

                raw_name = info.filename
                if (
                    not raw_name
                    or "\\" in raw_name
                    or raw_name.startswith("/")
                    or PurePosixPath(raw_name).is_absolute()
                ):
                    raise UgoiraError("Ugoira archive contains an unsafe path")

                posix_path = PurePosixPath(raw_name)
                if any(part in {"", ".", ".."} for part in posix_path.parts):
                    raise UgoiraError("Ugoira archive contains a path traversal entry")
                if info.is_dir():
                    raise UgoiraError("Ugoira archive contains unexpected directory entries")
                if len(posix_path.parts) != 1:
                    raise UgoiraError("Ugoira archive contains nested paths")

                target = (root / posix_path.name).resolve()
                if target.parent != root:
                    raise UgoiraError("Ugoira archive entry escapes extraction directory")

                if info.file_size < 0 or total_uncompressed + info.file_size > max_bytes:
                    raise UgoiraError("Ugoira uncompressed size exceeds limit")

                with archive.open(info, "r") as source, target.open("wb") as dest:
                    while True:
                        chunk = source.read(_ZIP_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_uncompressed += len(chunk)
                        if total_uncompressed > max_bytes:
                            raise UgoiraError("Ugoira uncompressed size exceeds limit")
                        dest.write(chunk)
    except zipfile.BadZipFile as exc:
        raise UgoiraError("Malformed ugoira ZIP archive") from exc
    except OSError as exc:
        raise UgoiraError("Could not extract ugoira ZIP archive") from exc

    for filename in expected_files:
        if not (root / filename).is_file():
            raise UgoiraError(f"Ugoira archive is missing frame {filename}")


async def _download_archive(
    client: httpx.AsyncClient,
    url: str,
    destination: Path,
    *,
    referer: str | None,
    max_bytes: int,
) -> None:
    total = 0
    headers = {"Referer": referer} if referer else None
    async with client.stream("GET", url, headers=headers) as response:
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise _ArchiveTooLargeError("Ugoira archive exceeds size limit")
        with destination.open("wb") as output:
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise _ArchiveTooLargeError("Ugoira archive exceeds size limit")
                output.write(chunk)


async def convert_ugoira_to_mp4(
    client: httpx.AsyncClient,
    asset: MediaAsset,
    destination: Path,
    *,
    max_bytes: int,
    timeout: float = FFMPEG_TIMEOUT_SECONDS,
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    ugoira = asset.ugoira
    if ugoira is None:
        raise UgoiraError("MediaAsset has no ugoira metadata")

    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise FfmpegNotFoundError("ffmpeg is not installed on this host")

    manifest_text = build_concat_manifest(ugoira.frames)
    sem = semaphore if semaphore is not None else _FFMPEG_SEMAPHORE

    with tempfile.TemporaryDirectory(prefix="fxt2tg-ugoira-") as work_dir:
        work_path = Path(work_dir)
        zip_path = work_path / "frames.zip"
        frames_dir = work_path / "frames"
        frames_dir.mkdir()

        try:
            await _download_archive(
                client,
                asset.url,
                zip_path,
                referer=asset.referer,
                max_bytes=max_bytes,
            )
        except _ArchiveTooLargeError:
            if not ugoira.fallback_url:
                raise
            with suppress(OSError):
                zip_path.unlink()
            await _download_archive(
                client,
                ugoira.fallback_url,
                zip_path,
                referer=asset.referer,
                max_bytes=max_bytes,
            )

        _extract_ugoira_zip(zip_path, frames_dir, ugoira.frames, max_bytes=max_bytes)

        manifest_path = frames_dir / "frames.ffconcat"
        manifest_path.write_text(manifest_text, encoding="utf-8")

        cmd = [
            ffmpeg_path,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(manifest_path),
            "-vsync",
            "vfr",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(destination),
        ]

        async with sem:
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise FfmpegNotFoundError("ffmpeg is not installed on this host") from exc

            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            except TimeoutError as exc:
                with suppress(ProcessLookupError):
                    process.kill()
                with suppress(Exception):
                    await process.wait()
                with suppress(OSError):
                    destination.unlink()
                raise UgoiraError("ffmpeg conversion timed out") from exc

        if process.returncode != 0:
            with suppress(OSError):
                destination.unlink()
            detail = stderr.decode("utf-8", "replace").strip() if stderr else ""
            raise UgoiraError(
                f"ffmpeg failed with exit code {process.returncode}"
                + (f": {detail}" if detail else "")
            )

        if not destination.is_file() or destination.stat().st_size == 0:
            with suppress(OSError):
                destination.unlink()
            raise UgoiraError("ffmpeg produced an empty MP4 file")

        if destination.stat().st_size > max_bytes:
            with suppress(OSError):
                destination.unlink()
            raise UgoiraError("Converted ugoira MP4 exceeds upload size limit")
