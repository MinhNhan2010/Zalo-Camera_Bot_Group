"""Camera capture adapters: HTTP (Basic/Digest), RTSP/ffmpeg, Frigate, and local files."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Protocol
from urllib.parse import urlparse

import aiohttp

from .config import CameraConfig
from .zalo_api import MAX_FILE_UPLOAD_BYTES, MAX_PHOTO_UPLOAD_BYTES, detect_image_mime

_LOGGER = logging.getLogger(__name__)
_DIGEST_PAIR_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


class CameraError(Exception):
    """Raised when capturing a snapshot or clip from a camera fails."""


@dataclass(slots=True)
class CapturedMedia:
    """In-memory snapshot or video clip captured from a camera."""

    data: bytes
    filename: str
    content_type: str
    camera_id: str
    camera_name: str
    captured_at: float


class CameraAdapter(Protocol):
    """Protocol implemented by all camera adapters."""

    config: CameraConfig

    async def capture_snapshot(self, *, event_id: str | None = None) -> CapturedMedia:
        """Capture a single image frame in memory."""
        ...

    async def capture_clip(
        self, duration: int | None = None, *, event_id: str | None = None
    ) -> CapturedMedia:
        """Capture a short MP4 video clip in memory."""
        ...


def parse_digest_challenge(header_value: str) -> dict[str, str]:
    """Parse a WWW-Authenticate Digest challenge header into a lowercase-key dict."""
    value = header_value.strip()
    if value.lower().startswith("digest "):
        value = value[7:].strip()
    elif value.lower().startswith("digest"):
        return {}

    params: dict[str, str] = {}
    for match in _DIGEST_PAIR_RE.finditer(value):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else match.group(3)
        params[key] = val
    return params


def _hash_hex(algo: str, data: str) -> str:
    if algo.startswith("SHA-256"):
        return hashlib.sha256(data.encode("utf-8")).hexdigest()
    return hashlib.md5(data.encode("utf-8")).hexdigest()  # noqa: S324


def build_digest_header(
    *,
    method: str,
    url: str,
    username: str,
    password: str,
    challenge: dict[str, str],
    nc: int = 1,
    cnonce: str | None = None,
) -> str:
    """Compute an RFC 2617 / RFC 7616 Digest Authorization header."""
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    opaque = challenge.get("opaque")
    algorithm = challenge.get("algorithm", "MD5").upper()
    qop_raw = challenge.get("qop", "")

    parsed = urlparse(url)
    uri = parsed.path or "/"
    if parsed.query:
        uri = f"{uri}?{parsed.query}"

    cnonce_val = cnonce or secrets.token_hex(8)
    nc_val = f"{nc:08x}"

    ha1 = _hash_hex(algorithm, f"{username}:{realm}:{password}")
    if algorithm.endswith("-SESS"):
        ha1 = _hash_hex(algorithm, f"{ha1}:{nonce}:{cnonce_val}")

    ha2 = _hash_hex(algorithm, f"{method.upper()}:{uri}")

    qop_tokens = [tok.strip().lower() for tok in qop_raw.split(",") if tok.strip()]
    selected_qop = "auth" if "auth" in qop_tokens else ""

    if selected_qop:
        response = _hash_hex(
            algorithm, f"{ha1}:{nonce}:{nc_val}:{cnonce_val}:{selected_qop}:{ha2}"
        )
    else:
        response = _hash_hex(algorithm, f"{ha1}:{nonce}:{ha2}")

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'algorithm={algorithm}',
        f'response="{response}"',
    ]
    if selected_qop:
        parts.append(f"qop={selected_qop}")
        parts.append(f"nc={nc_val}")
        parts.append(f'cnonce="{cnonce_val}"')
    if opaque is not None:
        parts.append(f'opaque="{opaque}"')

    return "Digest " + ", ".join(parts)


async def _read_bounded_bytes(resp: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(65536):
        total += len(chunk)
        if total > max_bytes:
            raise CameraError(
                f"Media from camera exceeds {max_bytes // (1024 * 1024)}MB limit."
            )
        chunks.append(chunk)
    return b"".join(chunks)


class HttpSnapshotCamera:
    """HTTP snapshot adapter supporting none, basic, digest, and auto auth."""

    def __init__(self, session: aiohttp.ClientSession, config: CameraConfig) -> None:
        self._session = session
        self.config = config
        self._nc = 0

    async def capture_snapshot(self, *, event_id: str | None = None) -> CapturedMedia:  # noqa: ARG002
        if not self.config.url:
            raise CameraError(f"Camera '{self.config.id}' is missing 'url'.")

        url = self.config.url
        auth_mode = self.config.auth
        ssl_opt = self.config.verify_ssl

        try:
            async with asyncio.timeout(self.config.timeout):
                basic_auth = None
                if auth_mode == "basic" and self.config.username:
                    basic_auth = aiohttp.BasicAuth(
                        self.config.username, self.config.password
                    )

                async with self._session.get(
                    url, auth=basic_auth, ssl=ssl_opt
                ) as resp:
                    if resp.status == 200:
                        data = await _read_bounded_bytes(resp, MAX_PHOTO_UPLOAD_BYTES)
                        return self._wrap_photo(data)

                    if resp.status == 401 and self.config.username and auth_mode in (
                        "digest",
                        "auto",
                    ):
                        www_auth = resp.headers.get("WWW-Authenticate", "")
                        if "digest" in www_auth.lower():
                            challenge = parse_digest_challenge(www_auth)
                            self._nc += 1
                            digest_hdr = build_digest_header(
                                method="GET",
                                url=url,
                                username=self.config.username,
                                password=self.config.password,
                                challenge=challenge,
                                nc=self._nc,
                            )
                            async with self._session.get(
                                url,
                                headers={"Authorization": digest_hdr},
                                ssl=ssl_opt,
                            ) as resp2:
                                if resp2.status != 200:
                                    raise CameraError(
                                        f"Digest auth failed for '{self.config.id}': HTTP {resp2.status}"
                                    )
                                data = await _read_bounded_bytes(
                                    resp2, MAX_PHOTO_UPLOAD_BYTES
                                )
                                return self._wrap_photo(data)

                        if auth_mode == "auto":
                            retry_auth = aiohttp.BasicAuth(
                                self.config.username, self.config.password
                            )
                            async with self._session.get(
                                url, auth=retry_auth, ssl=ssl_opt
                            ) as resp2:
                                if resp2.status != 200:
                                    raise CameraError(
                                        f"Basic auth failed for '{self.config.id}': HTTP {resp2.status}"
                                    )
                                data = await _read_bounded_bytes(
                                    resp2, MAX_PHOTO_UPLOAD_BYTES
                                )
                                return self._wrap_photo(data)

                    raise CameraError(
                        f"HTTP snapshot failed for '{self.config.id}': HTTP {resp.status}"
                    )
        except CameraError:
            raise
        except (TimeoutError, aiohttp.ClientError) as err:
            raise CameraError(
                f"Failed to fetch snapshot for '{self.config.id}': {err}"
            ) from err

    async def capture_clip(
        self, duration: int | None = None, *, event_id: str | None = None  # noqa: ARG002
    ) -> CapturedMedia:
        raise CameraError(
            f"Camera '{self.config.id}' (type=http) does not support video clip recording."
        )

    def _wrap_photo(self, data: bytes) -> CapturedMedia:
        if not data:
            raise CameraError(f"Empty image response from camera '{self.config.id}'.")
        mime, filename = detect_image_mime(data, f"{self.config.id}.jpg")
        return CapturedMedia(
            data=data,
            filename=filename,
            content_type=mime,
            camera_id=self.config.id,
            camera_name=self.config.name,
            captured_at=time.time(),
        )


class RtspFfmpegCamera:
    """RTSP snapshot and MP4 clip recorder backed by ffmpeg."""

    def __init__(self, config: CameraConfig, ffmpeg_bin: str = "ffmpeg") -> None:
        self.config = config
        self._ffmpeg_bin = ffmpeg_bin

    async def _run_ffmpeg(
        self, args: list[str], timeout: int
    ) -> tuple[int, bytes, bytes]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._ffmpeg_bin,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as err:
            raise CameraError(
                "ffmpeg binary not found. Install ffmpeg or use the Docker image."
            ) from err

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except TimeoutError as err:
            proc.kill()
            await proc.wait()
            raise CameraError(
                f"ffmpeg timed out after {timeout}s for camera '{self.config.id}'."
            ) from err

        return proc.returncode or 0, stdout, stderr

    async def capture_snapshot(self, *, event_id: str | None = None) -> CapturedMedia:  # noqa: ARG002
        if not self.config.rtsp_url:
            raise CameraError(f"Camera '{self.config.id}' is missing 'rtsp_url'.")

        args = [
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "tcp",
            "-i",
            self.config.rtsp_url,
            "-frames:v",
            "1",
            "-q:v",
            "2",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]
        rc, stdout, stderr = await self._run_ffmpeg(args, timeout=self.config.timeout)
        if rc != 0 or not stdout:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise CameraError(
                f"RTSP snapshot failed for '{self.config.id}' (rc={rc}): {detail}"
            )
        if len(stdout) > MAX_PHOTO_UPLOAD_BYTES:
            raise CameraError(
                f"RTSP snapshot for '{self.config.id}' exceeds 10MB limit."
            )
        mime, filename = detect_image_mime(stdout, f"{self.config.id}.jpg")
        return CapturedMedia(
            data=stdout,
            filename=filename,
            content_type=mime,
            camera_id=self.config.id,
            camera_name=self.config.name,
            captured_at=time.time(),
        )

    async def capture_clip(
        self, duration: int | None = None, *, event_id: str | None = None  # noqa: ARG002
    ) -> CapturedMedia:
        if not self.config.rtsp_url:
            raise CameraError(f"Camera '{self.config.id}' is missing 'rtsp_url'.")

        dur = max(1, min(60, int(duration or self.config.clip_duration)))
        max_clip_bytes = min(48 * 1024 * 1024, MAX_FILE_UPLOAD_BYTES)
        tmp_path: Path | None = None

        try:
            with tempfile.NamedTemporaryFile(
                suffix=".mp4", prefix=f"{self.config.id}_", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)

            copy_args = [
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-rtsp_transport",
                "tcp",
                "-i",
                self.config.rtsp_url,
                "-t",
                str(dur),
                "-c:v",
                "copy",
                "-an",
                "-movflags",
                "+faststart",
                str(tmp_path),
            ]
            timeout = dur + self.config.timeout + 10
            rc, _, stderr = await self._run_ffmpeg(copy_args, timeout=timeout)

            if rc != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
                transcode_args = [
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-rtsp_transport",
                    "tcp",
                    "-i",
                    self.config.rtsp_url,
                    "-t",
                    str(dur),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-an",
                    "-movflags",
                    "+faststart",
                    str(tmp_path),
                ]
                rc2, _, stderr2 = await self._run_ffmpeg(transcode_args, timeout=timeout)
                if rc2 != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
                    detail = (stderr2 or stderr).decode("utf-8", errors="replace").strip()
                    raise CameraError(
                        f"RTSP clip recording failed for '{self.config.id}': {detail}"
                    )

            size = tmp_path.stat().st_size
            if size > max_clip_bytes:
                raise CameraError(
                    f"Recorded clip for '{self.config.id}' exceeds {max_clip_bytes // (1024 * 1024)}MB limit."
                )
            data = await asyncio.to_thread(tmp_path.read_bytes)
            return CapturedMedia(
                data=data,
                filename=f"{self.config.id}_{int(time.time())}.mp4",
                content_type="video/mp4",
                camera_id=self.config.id,
                camera_name=self.config.name,
                captured_at=time.time(),
            )
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass


class FrigateCamera:
    """Frigate NVR adapter for live snapshots, event snapshots, and event clips."""

    def __init__(self, session: aiohttp.ClientSession, config: CameraConfig) -> None:
        self._session = session
        self.config = config

    async def capture_snapshot(self, *, event_id: str | None = None) -> CapturedMedia:
        if not self.config.frigate_url:
            raise CameraError(f"Camera '{self.config.id}' is missing 'frigate_url'.")
        if event_id:
            url = f"{self.config.frigate_url}/api/events/{event_id}/snapshot.jpg"
        else:
            cam_name = self.config.frigate_camera or self.config.id
            url = f"{self.config.frigate_url}/api/{cam_name}/latest.jpg"

        try:
            async with asyncio.timeout(self.config.timeout):
                async with self._session.get(url, ssl=self.config.verify_ssl) as resp:
                    if resp.status != 200:
                        raise CameraError(
                            f"Frigate snapshot failed ({url}): HTTP {resp.status}"
                        )
                    data = await _read_bounded_bytes(resp, MAX_PHOTO_UPLOAD_BYTES)
        except CameraError:
            raise
        except (TimeoutError, aiohttp.ClientError) as err:
            raise CameraError(f"Failed to contact Frigate ({url}): {err}") from err

        mime, filename = detect_image_mime(data, f"{self.config.id}.jpg")
        return CapturedMedia(
            data=data,
            filename=filename,
            content_type=mime,
            camera_id=self.config.id,
            camera_name=self.config.name,
            captured_at=time.time(),
        )

    async def capture_clip(
        self, duration: int | None = None, *, event_id: str | None = None  # noqa: ARG002
    ) -> CapturedMedia:
        if not self.config.frigate_url:
            raise CameraError(f"Camera '{self.config.id}' is missing 'frigate_url'.")
        if not event_id:
            raise CameraError(
                f"Frigate camera '{self.config.id}' requires an event_id to download a clip."
            )
        url = f"{self.config.frigate_url}/api/events/{event_id}/clip.mp4"
        try:
            async with asyncio.timeout(max(30, self.config.timeout * 2)):
                async with self._session.get(url, ssl=self.config.verify_ssl) as resp:
                    if resp.status != 200:
                        raise CameraError(
                            f"Frigate clip failed ({url}): HTTP {resp.status}"
                        )
                    data = await _read_bounded_bytes(resp, MAX_FILE_UPLOAD_BYTES)
        except CameraError:
            raise
        except (TimeoutError, aiohttp.ClientError) as err:
            raise CameraError(f"Failed to download Frigate clip ({url}): {err}") from err

        return CapturedMedia(
            data=data,
            filename=f"{self.config.id}_{event_id}.mp4",
            content_type="video/mp4",
            camera_id=self.config.id,
            camera_name=self.config.name,
            captured_at=time.time(),
        )


class LocalFileCamera:
    """Read a fixed image file or newest image inside an NVR/FTP directory."""

    def __init__(self, config: CameraConfig) -> None:
        self.config = config

    async def capture_snapshot(self, *, event_id: str | None = None) -> CapturedMedia:  # noqa: ARG002
        if not self.config.file_path:
            raise CameraError(f"Camera '{self.config.id}' is missing 'file_path'.")

        def _load() -> tuple[bytes, str]:
            path = Path(self.config.file_path)
            if path.is_file():
                target = path
            elif path.is_dir():
                candidates = [
                    p
                    for p in path.iterdir()
                    if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES
                ]
                if not candidates:
                    raise CameraError(f"No image files found in directory '{path}'.")
                target = max(candidates, key=lambda p: p.stat().st_mtime)
            else:
                raise CameraError(f"Local camera path not found: '{path}'.")

            if target.stat().st_size > MAX_PHOTO_UPLOAD_BYTES:
                raise CameraError(
                    f"Image '{target}' exceeds 10MB Zalo multipart limit."
                )
            return target.read_bytes(), target.name

        data, src_name = await asyncio.to_thread(_load)
        mime, filename = detect_image_mime(data, src_name)
        return CapturedMedia(
            data=data,
            filename=filename,
            content_type=mime,
            camera_id=self.config.id,
            camera_name=self.config.name,
            captured_at=time.time(),
        )

    async def capture_clip(
        self, duration: int | None = None, *, event_id: str | None = None  # noqa: ARG002
    ) -> CapturedMedia:
        raise CameraError(
            f"Camera '{self.config.id}' (type=file) does not support clip capture."
        )


def build_camera_adapter(
    session: aiohttp.ClientSession, config: CameraConfig
) -> CameraAdapter:
    """Instantiate the concrete adapter for a CameraConfig."""
    if config.type == "http":
        return HttpSnapshotCamera(session, config)
    if config.type == "rtsp":
        return RtspFfmpegCamera(config)
    if config.type == "frigate":
        return FrigateCamera(session, config)
    if config.type == "file":
        return LocalFileCamera(config)
    raise CameraError(f"Unsupported camera type '{config.type}' for '{config.id}'.")


class CameraRegistry:
    """Lookup and concurrent snapshot orchestration across configured cameras."""

    def __init__(self, adapters: list[CameraAdapter]) -> None:
        self._adapters: list[CameraAdapter] = [
            a for a in adapters if a.config.enabled
        ]
        self._lookup: dict[str, CameraAdapter] = {}
        for adapter in self._adapters:
            self._lookup[adapter.config.id.lower()] = adapter
            for alias in adapter.config.aliases:
                self._lookup[alias.lower()] = adapter

    @classmethod
    def from_configs(
        cls, session: aiohttp.ClientSession, configs: list[CameraConfig]
    ) -> "CameraRegistry":
        adapters = [build_camera_adapter(session, cfg) for cfg in configs]
        return cls(adapters)

    def list_cameras(self) -> list[CameraAdapter]:
        """Return enabled camera adapters in configured order."""
        return list(self._adapters)

    def resolve(self, query: str) -> CameraAdapter | None:
        """Resolve a camera by exact id, alias, or substring match on name."""
        key = query.strip().lstrip("/").lower()
        if not key:
            return None
        if key in self._lookup:
            return self._lookup[key]
        for adapter in self._adapters:
            if key in adapter.config.name.lower():
                return adapter
        return None

    async def capture_all(
        self, max_concurrency: int = 4
    ) -> list[tuple[CameraAdapter, CapturedMedia | Exception]]:
        """Capture snapshots from all enabled cameras concurrently."""
        sem = asyncio.Semaphore(max(1, max_concurrency))

        async def _capture_one(
            adapter: CameraAdapter,
        ) -> tuple[CameraAdapter, CapturedMedia | Exception]:
            async with sem:
                try:
                    media = await adapter.capture_snapshot()
                    return adapter, media
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Failed to capture camera '%s': %s", adapter.config.id, err
                    )
                    return adapter, err

        return await asyncio.gather(*[_capture_one(a) for a in self._adapters])
