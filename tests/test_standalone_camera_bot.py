"""Tests for standalone Camera Bot service: Digest auth, RTSP, Frigate, commands, HTTP routes."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
import pytest

from zalo_camera_bot.bot_app import ZaloCameraBotApp
from zalo_camera_bot.cameras import (
    CameraError,
    CameraRegistry,
    CapturedMedia,
    HttpSnapshotCamera,
    LocalFileCamera,
    RtspFfmpegCamera,
    build_digest_header,
    parse_digest_challenge,
)
from zalo_camera_bot.config import (
    AppConfig,
    BotConfig,
    CameraConfig,
    CooldownConfig,
    SecurityConfig,
    load_config,
)
from zalo_camera_bot.cooldown import AlertGate
from zalo_camera_bot.server import create_web_app
from zalo_camera_bot.zalo_api import WEBHOOK_SECRET_HEADER

JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 16


class _FakeResp:
    def __init__(self, status: int, headers: dict | None = None, body: bytes = b""):
        self.status = status
        self.headers = headers or {}
        self._body = body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def iter_chunked(self, size: int):
        if self._body:
            yield self._body


def test_digest_auth_header_computation() -> None:
    hdr = 'Digest realm="Hikvision IP Camera", qop="auth", nonce="abc123", opaque="op99", algorithm=MD5'
    challenge = parse_digest_challenge(hdr)
    assert challenge["realm"] == "Hikvision IP Camera"
    assert challenge["qop"] == "auth"
    assert challenge["nonce"] == "abc123"

    auth_hdr = build_digest_header(
        method="GET",
        url="http://192.168.1.50/ISAPI/Streaming/channels/101/picture?snap=1",
        username="admin",
        password="secret",
        challenge=challenge,
        nc=1,
        cnonce="deadbeef",
    )
    ha1 = hashlib.md5(b"admin:Hikvision IP Camera:secret").hexdigest()
    ha2 = hashlib.md5(b"GET:/ISAPI/Streaming/channels/101/picture?snap=1").hexdigest()
    expected = hashlib.md5(f"{ha1}:abc123:00000001:deadbeef:auth:{ha2}".encode()).hexdigest()
    assert f'response="{expected}"' in auth_hdr
    assert 'opaque="op99"' in auth_hdr


@pytest.mark.asyncio
async def test_http_camera_digest_challenge_flow() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    challenge = 'Digest realm="Dahua", qop="auth", nonce="n123", algorithm=MD5'
    session.get = MagicMock(
        side_effect=[
            _FakeResp(401, headers={"WWW-Authenticate": challenge}),
            _FakeResp(200, body=JPEG_BYTES),
        ]
    )
    cam = HttpSnapshotCamera(
        session,
        CameraConfig(
            id="cong",
            name="Cổng Trước",
            type="http",
            url="http://192.168.1.51/cgi-bin/snapshot.cgi?channel=1",
            username="admin",
            password="pw",
            auth="auto",
        ),
    )
    media = await cam.capture_snapshot()
    assert media.data == JPEG_BYTES
    assert media.content_type == "image/jpeg"
    assert session.get.call_count == 2
    assert "Authorization" in session.get.call_args_list[1].kwargs["headers"]
    assert session.get.call_args_list[1].kwargs["headers"]["Authorization"].startswith("Digest ")


@pytest.mark.asyncio
async def test_rtsp_camera_snapshot_and_timeout_kill() -> None:
    cfg = CameraConfig(
        id="pk",
        name="Phòng Khách",
        type="rtsp",
        rtsp_url="rtsp://127.0.0.1:554/stream",
        timeout=1,
    )
    cam = RtspFfmpegCamera(cfg)

    mock_proc = MagicMock()
    mock_proc.returncode = 0
    mock_proc.communicate = AsyncMock(return_value=(JPEG_BYTES, b""))

    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)):
        media = await cam.capture_snapshot()
        assert media.data == JPEG_BYTES
        assert media.filename == "pk.jpg"

    # Timeout triggers proc.kill() and proc.wait()
    slow_proc = MagicMock()
    slow_proc.kill = MagicMock()
    slow_proc.wait = AsyncMock()

    async def _hang():
        await asyncio.sleep(5)
        return b"", b""

    slow_proc.communicate = AsyncMock(side_effect=_hang)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=slow_proc)):
        with pytest.raises(CameraError):
            await cam.capture_snapshot()
        slow_proc.kill.assert_called_once()
        slow_proc.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_file_camera_picks_newest(tmp_path: Path) -> None:
    old_img = tmp_path / "old.jpg"
    new_img = tmp_path / "new.jpg"
    old_img.write_bytes(b"\xff\xd8\xff\xe0old")
    new_img.write_bytes(JPEG_BYTES)
    import os

    os.utime(old_img, (1000, 1000))
    os.utime(new_img, (2000, 2000))

    cam = LocalFileCamera(
        CameraConfig(id="kho", name="Kho", type="file", file_path=str(tmp_path))
    )
    media = await cam.capture_snapshot()
    assert media.data == JPEG_BYTES
    assert media.filename == "new.jpg"


@pytest.mark.asyncio
async def test_group_commands_and_mute_cooldown() -> None:
    cfg = AppConfig(
        bot=BotConfig(token="123:tok", mode="polling"),
        security=SecurityConfig(
            allowed_chat_ids=["grp_1"], admin_user_ids=["admin_1"], discovery_mode=True
        ),
        cooldown=CooldownConfig(default_seconds=60),
    )
    client = MagicMock()
    client.bot_id = "123"
    client.send_message = AsyncMock(return_value=[{"message_id": "m1"}])
    client.send_photo = AsyncMock(return_value={"message_id": "p1"})
    client.send_file = AsyncMock(return_value={"message_id": "f1"})
    client.try_send_chat_action = AsyncMock()

    adapter = MagicMock()
    adapter.config = CameraConfig(
        id="cong_truoc", name="Cổng Trước", aliases=["cong", "cam1"]
    )
    adapter.capture_snapshot = AsyncMock(
        return_value=CapturedMedia(
            data=JPEG_BYTES,
            filename="cong_truoc.jpg",
            content_type="image/jpeg",
            camera_id="cong_truoc",
            camera_name="Cổng Trước",
            captured_at=0.0,
        )
    )
    registry = CameraRegistry([adapter])
    app = ZaloCameraBotApp(cfg, client, registry, gate=AlertGate(default_cooldown_seconds=60))
    app.bot_name = "Bot Camera"

    # /id allowed in unknown chat while discovery_mode=True
    await app.handle_raw_update(
        {
            "message": {
                "message_id": "u_id",
                "chat": {"id": "new_grp", "chat_type": "GROUP"},
                "from": {"id": "user_x"},
                "text": "@Bot Camera /id",
            }
        }
    )
    assert "new_grp" in client.send_message.call_args.kwargs["text"]

    # Shorthand alias /cong via @Bot Camera mention
    await app.handle_raw_update(
        {
            "message": {
                "message_id": "u_alias",
                "chat": {"id": "grp_1", "chat_type": "GROUP"},
                "from": {"id": "user_x"},
                "text": "@Bot Camera /cong",
            }
        }
    )
    client.send_photo.assert_awaited_once()

    # Non-admin cannot /mute
    client.send_message.reset_mock()
    await app.handle_raw_update(
        {
            "message": {
                "message_id": "u_mute_deny",
                "chat": {"id": "grp_1", "chat_type": "GROUP"},
                "from": {"id": "user_x"},
                "text": "/mute 10",
            }
        }
    )
    assert "quản trị viên" in client.send_message.call_args.kwargs["text"]
    assert app.gate.is_muted("grp_1") is False

    # Admin can /mute and alerts are suppressed
    await app.handle_raw_update(
        {
            "message": {
                "message_id": "u_mute_ok",
                "chat": {"id": "grp_1", "chat_type": "GROUP"},
                "from": {"id": "admin_1"},
                "text": "/mute 10",
            }
        }
    )
    assert app.gate.is_muted("grp_1") is True
    alert_res = await app.send_motion_alert(camera_id="cong_truoc")
    assert alert_res["sent_count"] == 0
    assert alert_res["results"][0]["reason"] == "muted"

    # Admin /unmute re-enables alerts
    await app.handle_raw_update(
        {
            "message": {
                "message_id": "u_unmute",
                "chat": {"id": "grp_1", "chat_type": "GROUP"},
                "from": {"id": "admin_1"},
                "text": "/unmute",
            }
        }
    )
    assert app.gate.is_muted("grp_1") is False
    alert_ok = await app.send_motion_alert(camera_id="cong_truoc")
    assert alert_ok["sent_count"] == 1
    # Second alert immediately suppressed by cooldown
    alert_cd = await app.send_motion_alert(camera_id="cong_truoc")
    assert alert_cd["sent_count"] == 0
    assert alert_cd["results"][0]["reason"] == "cooldown"


@pytest.mark.asyncio
async def test_web_server_routes_health_webhook_alert_frigate() -> None:
    cfg = AppConfig(
        bot=BotConfig(
            token="123:tok",
            mode="webhook",
            webhook_public_url="https://bot.example.com",
            webhook_secret="my-secret-webhook-123",
        ),
        security=SecurityConfig(
            allowed_chat_ids=["grp_1"], alert_api_token="alert-tok-99"
        ),
        cooldown=CooldownConfig(default_seconds=0),
    )
    client = MagicMock()
    client.bot_id = "123"
    client.send_message = AsyncMock(return_value=[{"message_id": "m1"}])
    client.send_photo = AsyncMock(return_value={"message_id": "p1"})
    client.send_file = AsyncMock(return_value={"message_id": "f1"})
    client.try_send_chat_action = AsyncMock()

    adapter = MagicMock()
    adapter.config = CameraConfig(id="garage", name="Nhà Xe", type="frigate")
    adapter.capture_snapshot = AsyncMock(
        return_value=CapturedMedia(
            data=JPEG_BYTES,
            filename="garage.jpg",
            content_type="image/jpeg",
            camera_id="garage",
            camera_name="Nhà Xe",
            captured_at=0.0,
        )
    )
    adapter.capture_clip = AsyncMock(
        return_value=CapturedMedia(
            data=b"mp4bytes",
            filename="garage_ev1.mp4",
            content_type="video/mp4",
            camera_id="garage",
            camera_name="Nhà Xe",
            captured_at=0.0,
        )
    )
    bot_app = ZaloCameraBotApp(cfg, client, CameraRegistry([adapter]))
    web_app = create_web_app(bot_app)

    async with TestClient(TestServer(web_app)) as tc:
        # /health
        r = await tc.get("/health")
        assert r.status == 200
        body = await r.json()
        assert body["ok"] is True
        assert body["cameras"] == ["garage"]

        # /zalo/webhook rejects bad secret
        r = await tc.post(
            "/zalo/webhook",
            headers={WEBHOOK_SECRET_HEADER: "wrong"},
            json={"message": {}},
        )
        assert r.status == 403

        # /zalo/webhook accepts valid secret
        r = await tc.post(
            "/zalo/webhook",
            headers={WEBHOOK_SECRET_HEADER: "my-secret-webhook-123"},
            json={"message": {"chat": {"id": "grp_1"}, "text": "/cams"}},
        )
        assert r.status == 200
        await bot_app.stop()

        # /api/alert requires token
        r = await tc.post("/api/alert", json={"camera": "garage"})
        assert r.status == 401

        r = await tc.post(
            "/api/alert",
            headers={"X-Alert-Token": "alert-tok-99"},
            json={"camera": "garage", "level": "critical"},
        )
        assert r.status == 200
        assert (await r.json())["sent_count"] == 1

        # /api/frigate new -> snapshot, end -> clip
        r = await tc.post(
            "/api/frigate",
            headers={"Authorization": "Bearer alert-tok-99"},
            json={
                "type": "new",
                "after": {"camera": "garage", "id": "ev1", "label": "person", "top_score": 0.91},
            },
        )
        assert r.status == 200
        assert client.send_photo.await_count == 2

        r = await tc.post(
            "/api/frigate",
            headers={"Authorization": "Bearer alert-tok-99"},
            json={
                "type": "end",
                "after": {"camera": "garage", "id": "ev1", "label": "person", "top_score": 0.91},
            },
        )
        assert r.status == 200
        client.send_file.assert_awaited_once()


def test_load_config_expands_env_vars(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_ZALO_TOKEN", "bot999:secret")
    monkeypatch.setenv("TEST_CAM_PASS", "p@ss")
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
bot:
  token: "${TEST_ZALO_TOKEN}"
  mode: "${UNSET_MODE:-polling}"
cameras:
  - id: cam1
    name: Gate
    type: http
    url: "http://192.168.1.2/snap.jpg"
    password: "${TEST_CAM_PASS}"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.bot.token == "999:secret"
    assert cfg.bot.mode == "polling"
    assert cfg.cameras[0].password == "p@ss"
