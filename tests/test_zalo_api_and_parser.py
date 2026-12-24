"""Tests for Zalo Bot API client, UTF-16 text_styles, media detection, and group mention parsing."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.zalo_bot import api as ha_api
from custom_components.zalo_bot.cooldown import build_alert_message, utf16_len
from zalo_camera_bot import zalo_api as sa_api

JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32


class _FakeAsyncResp:
    def __init__(self, status: int, json_data: dict | None = None, body: bytes = b""):
        self.status = status
        self._json = json_data or {}
        self._body = body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        return self._json

    async def iter_chunked(self, size: int):
        if self._body:
            yield self._body


@pytest.mark.parametrize("mod", [ha_api, sa_api])
def test_token_normalization_and_bot_id(mod) -> None:
    assert mod.normalize_bot_token("  bot123456:abc_def  ") == "123456:abc_def"
    assert mod.normalize_bot_token("123456:abc_def") == "123456:abc_def"
    assert mod.normalize_bot_token("bot_nonnumeric:secret") == "bot_nonnumeric:secret"
    assert mod.extract_bot_id("bot98765:xyz") == "98765"


@pytest.mark.parametrize("mod", [ha_api, sa_api])
def test_is_public_https_url(mod) -> None:
    assert mod.is_public_https_url("https://cdn.example.com/cam.jpg") is True
    assert mod.is_public_https_url("https://cdn.example.com:443/cam.jpg") is True
    assert mod.is_public_https_url("http://cdn.example.com/cam.jpg") is False
    assert mod.is_public_https_url("https://cdn.example.com:8443/cam.jpg") is False
    assert mod.is_public_https_url("http://192.168.1.50/ISAPI/picture") is False
    assert mod.is_public_https_url("https://192.168.1.50/snapshot.jpg") is False
    assert mod.is_public_https_url("https://10.0.0.5/snap.jpg") is False
    assert mod.is_public_https_url("https://localhost/snap.jpg") is False
    assert mod.is_public_https_url("https://frigate.local/snap.jpg") is False
    assert mod.is_public_https_url("https://frigate/api/cam/latest.jpg") is False


@pytest.mark.parametrize("mod", [ha_api, sa_api])
def test_detect_image_mime_magic_bytes(mod) -> None:
    mime, name = mod.detect_image_mime(JPEG_BYTES, "cam1.bin")
    assert (mime, name) == ("image/jpeg", "cam1.jpg")

    mime, name = mod.detect_image_mime(PNG_BYTES, "cam1.jpg")
    assert (mime, name) == ("image/png", "cam1.png")

    mime, name = mod.detect_image_mime(WEBP_BYTES, "cam1")
    assert (mime, name) == ("image/webp", "cam1.webp")


def test_utf16_text_styles_with_emoji_surrogate_pair() -> None:
    title = "🚨 Cảnh báo cổng"
    assert len(title) == 15
    assert utf16_len(title) == 16  # 🚨 counts as 2 UTF-16 code units

    text, styles = build_alert_message(title, "Phát hiện người", "critical")
    assert text == f"{title}\nPhát hiện người"
    assert styles == [{"start": 0, "len": 16, "st": ["b", "f_18", "c_db342e"]}]

    # Standalone module matches identically
    sa_text, sa_styles = sa_api.build_alert_message(title, "Phát hiện người", "critical")
    assert sa_text == text
    assert sa_styles == styles


@pytest.mark.parametrize("mod", [ha_api, sa_api])
def test_parse_incoming_group_mention_commands(mod) -> None:
    update_mention = {
        "event_name": "message.text.received",
        "message": {
            "message_id": "m1",
            "chat": {"id": "grp_99", "chat_type": "GROUP"},
            "from": {"id": "u1", "display_name": "Minh"},
            "text": "@Bot Camera /snap cong_truoc",
        },
    }
    parsed = mod.parse_incoming_message(update_mention, bot_name="Bot Camera")
    assert parsed is not None
    assert parsed["command"] == "/snap"
    assert parsed["args"] == "cong_truoc"
    assert parsed["is_group"] is True

    # Even without knowing bot_name, heuristic strips leading @Bot Name prefix
    parsed_unknown_bot = mod.parse_incoming_message(update_mention, bot_name=None)
    assert parsed_unknown_bot is not None
    assert parsed_unknown_bot["command"] == "/snap"
    assert parsed_unknown_bot["args"] == "cong_truoc"

    # Trailing mention & Telegram-style /cmd@Bot
    update_trailing = {
        "message": {
            "chat": {"id": "grp_99", "chat_type": "GROUP"},
            "text": "/cam1@BotCamera cong @Bot Camera",
        }
    }
    parsed_t = mod.parse_incoming_message(update_trailing, bot_name="Bot Camera")
    assert parsed_t is not None
    assert parsed_t["command"] == "/cam1"
    assert parsed_t["args"] == "cong"


@pytest.mark.asyncio
async def test_get_updates_408_and_send_message_style_exclusivity() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = MagicMock(
        return_value=_FakeAsyncResp(408, {"ok": False, "error_code": 408})
    )
    client = sa_api.ZaloBotApiClient(session, "123:secret")
    assert await client.get_updates(timeout=5) is None

    # When both parse_mode and text_styles are supplied, parse_mode wins exclusively
    session.post = MagicMock(
        return_value=_FakeAsyncResp(200, {"ok": True, "result": {"message_id": "1"}})
    )
    await client.send_message(
        "grp_1",
        "🚨 Hello",
        parse_mode="markdown",
        text_styles=[{"start": 0, "len": 2, "st": ["b"]}],
    )
    sent_payload = session.post.call_args.kwargs["json"]
    assert sent_payload["parse_mode"] == "markdown"
    assert "text_styles" not in sent_payload


@pytest.mark.asyncio
async def test_send_photo_lan_http_downloads_and_uploads_multipart() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get = MagicMock(return_value=_FakeAsyncResp(200, body=PNG_BYTES))
    session.post = MagicMock(
        return_value=_FakeAsyncResp(200, {"ok": True, "result": {"message_id": "p1"}})
    )
    client = sa_api.ZaloBotApiClient(session, "123:secret")

    res = await client.send_photo(
        "grp_1", "http://192.168.1.50/ISAPI/Streaming/channels/101/picture", caption="Gate"
    )
    assert res["message_id"] == "p1"
    session.get.assert_called_once()
    form = session.post.call_args.kwargs["data"]
    assert isinstance(form, aiohttp.FormData)
    photo_field = [f for f in form._fields if f[0]["name"] == "photo"][0]
    assert photo_field[1]["Content-Type"] == "image/png"
    assert photo_field[0]["filename"].endswith(".png")


@pytest.mark.asyncio
async def test_send_file_validation_and_error_codes(tmp_path: Path) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    client = sa_api.ZaloBotApiClient(session, "123:secret")

    with pytest.raises(sa_api.ZaloBotApiError) as exc:
        await client.send_file("grp_1", file_bytes=b"abc", file_name="bad.exe")
    assert exc.value.error_code == 432

    session.post = MagicMock(
        return_value=_FakeAsyncResp(
            200, {"ok": False, "error_code": 433, "description": "Too big"}
        )
    )
    with pytest.raises(sa_api.ZaloBotApiError) as exc2:
        await client.send_file("grp_1", file_bytes=b"mp4data", file_name="clip.mp4")
    assert exc2.value.error_code == 433
    assert "433" in str(exc2.value)

    mp4 = tmp_path / "event.mp4"
    mp4.write_bytes(b"fake_mp4")
    session.post = MagicMock(
        return_value=_FakeAsyncResp(200, {"ok": True, "result": {"message_id": "f1"}})
    )
    res = await client.send_file("grp_1", str(mp4), caption="Clip")
    assert res["message_id"] == "f1"


@pytest.mark.asyncio
async def test_set_webhook_validation() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = MagicMock(
        return_value=_FakeAsyncResp(200, {"ok": True, "result": {"url": "https://a.com"}})
    )
    client = sa_api.ZaloBotApiClient(session, "123:secret")

    with pytest.raises(sa_api.ZaloBotApiError):
        await client.set_webhook("http://a.com/hook", "12345678")
    with pytest.raises(sa_api.ZaloBotApiError):
        await client.set_webhook("https://a.com/hook", "short")

    res = await client.set_webhook("https://a.com/hook", "valid-secret-123")
    assert res["url"] == "https://a.com"
