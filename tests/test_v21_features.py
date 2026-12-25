"""Tests for v2.1 features: collage, bounding boxes, quota guard, schedule, monitor, vision, and HA entities."""

from __future__ import annotations

import asyncio
from datetime import datetime
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from PIL import Image
import pytest

from custom_components.zalo_bot import async_setup_entry, async_unload_entry
from custom_components.zalo_bot.const import (
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_NAME,
    CONF_VISION_API_KEY,
    DATA_COORDINATORS,
    DATA_ENTRIES,
    DOMAIN,
    SERVICE_ASK_CAMERA,
    SERVICE_SEND_CAMERA_COLLAGE,
    SERVICE_SEND_CAMERA_SNAPSHOT,
)
from custom_components.zalo_bot.sensor import ZaloBotMonthlySentSensor
from custom_components.zalo_bot.switch import ZaloBotAlertsSwitch
from zalo_camera_bot.bot_app import ZaloCameraBotApp
from zalo_camera_bot.cameras import CameraError, CameraRegistry, CapturedMedia
from zalo_camera_bot.collage import annotate_snapshot, compose_collage
from zalo_camera_bot.config import (
    AppConfig,
    BotConfig,
    CameraConfig,
    CooldownConfig,
    QuotaConfig,
    ScheduleConfig,
    SecurityConfig,
)
from zalo_camera_bot.cooldown import AlertGate
from zalo_camera_bot.monitor import CameraHealthMonitor
from zalo_camera_bot.state_store import StateStore, is_within_schedule
from zalo_camera_bot.vision import VisionAnalyzer, VisionConfig


def _make_jpeg(width: int = 320, height: int = 180, color=(30, 144, 255)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _FakeVisionResp:
    def __init__(self, text: str, status: int = 200) -> None:
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        return {"choices": [{"message": {"content": self._text}}]}

    async def text(self) -> str:
        return self._text


def test_compose_collage_and_annotate_snapshot_vietnamese() -> None:
    cam1 = _make_jpeg(640, 360, (16, 185, 129))
    cam2 = _make_jpeg(640, 360, (59, 130, 246))

    collage_bytes = compose_collage(
        [
            ("Cổng Trước", cam1),
            ("Phòng Khách", cam2),
            ("Sân Sau (Đứt cáp)", None),
        ],
        tile_width=320,
        tile_height=180,
        timestamp_text="22:15:00 25/12/2026",
    )
    with Image.open(io.BytesIO(collage_bytes)) as img:
        assert img.format == "JPEG"
        # 2x2 grid with 6px gaps
        assert img.width == 2 * 320 + 3 * 6
        assert img.height == 2 * 180 + 3 * 6

    big_4k = _make_jpeg(2560, 1440, (20, 40, 80))
    annotated = annotate_snapshot(
        big_4k,
        label="Cổng Trước",
        timestamp_text="22:15:00",
        boxes=[
            {"box": [0.2, 0.3, 0.8, 0.7], "label": "person 94%"},
            {"box": [10, 20, 100, 120], "label": "xe máy"},
        ],
        max_dimension=1280,
    )
    with Image.open(io.BytesIO(annotated)) as img2:
        assert img2.format == "JPEG"
        assert max(img2.width, img2.height) <= 1280


def test_state_store_monthly_rollover_and_quota_guard_and_schedule(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    store = StateStore(state_file, timezone="Asia/Ho_Chi_Minh")
    store.data["month"] = "2026-11"
    store.data["messages_sent"] = 99
    store.data["warned_80"] = True
    store.save()

    reloaded = StateStore(state_file, timezone="Asia/Ho_Chi_Minh")
    # load() automatically rolls 2026-11 -> current month (2026-12)
    assert reloaded.data["month"] == "2026-12"
    assert reloaded.data["messages_sent"] == 0
    assert reloaded.data["warned_80"] is False
    assert reloaded.roll_month_if_needed("2026-12") is False
    reloaded.data["messages_sent"] = 42
    assert reloaded.roll_month_if_needed("2027-01") is True
    assert reloaded.data["month"] == "2027-01"
    assert reloaded.data["messages_sent"] == 0
    reloaded.data["month"] = "2026-12"
    reloaded.save()

    # Overnight window 22:00 - 06:00
    assert is_within_schedule(datetime(2026, 12, 25, 23, 30), "22:00", "06:00") is True
    assert is_within_schedule(datetime(2026, 12, 25, 5, 59), "22:00", "06:00") is True
    assert is_within_schedule(datetime(2026, 12, 25, 14, 0), "22:00", "06:00") is False
    # Same-day window 08:00 - 17:00
    assert is_within_schedule(datetime(2026, 12, 25, 9, 0), "08:00", "17:00") is True
    assert is_within_schedule(datetime(2026, 12, 25, 19, 0), "08:00", "17:00") is False

    # Quota guard 80% warning & 85% economy mode
    fake_now = datetime(2026, 12, 25, 23, 0)
    gate = AlertGate(
        default_cooldown_seconds=60,
        state_store=reloaded,
        schedule=ScheduleConfig(enabled=True, active_start="22:00", active_end="06:00"),
        quota=QuotaConfig(monthly_limit=100, warn_threshold_pct=80, economy_threshold_pct=85),
        now_fn=lambda: fake_now,
    )
    reloaded.data["photos_sent"] = 80
    assert gate.should_emit_quota_warning() is True
    assert gate.should_emit_quota_warning() is False  # emits only once

    reloaded.data["photos_sent"] = 86  # >= 85% economy mode
    allowed_warn, reason_warn, _ = gate.check_alert("g1", "cam1", level="warning")
    assert (allowed_warn, reason_warn) == (False, "economy_mode")
    allowed_crit, reason_crit, _ = gate.check_alert("g1", "cam1", level="critical")
    assert (allowed_crit, reason_crit) == (True, "ok")

    # Outside schedule in auto mode -> disarmed; manual armed overrides
    fake_now = datetime(2026, 12, 25, 12, 0)
    ok_sched, reason_sched, _ = gate.check_alert("g1", "cam2", level="critical")
    assert (ok_sched, reason_sched) == (False, "disarmed")
    gate.set_arm_mode("armed")
    ok_armed, reason_armed, _ = gate.check_alert("g1", "cam2", level="critical")
    assert (ok_armed, reason_armed) == (True, "ok")


@pytest.mark.asyncio
async def test_camera_health_monitor_offline_and_recovery_transitions() -> None:
    events: list[tuple[str, bool, str]] = []
    adapter = MagicMock()
    adapter.config = CameraConfig(id="cong", name="Cổng Trước")
    adapter.capture_snapshot = AsyncMock(
        side_effect=[
            CameraError("timeout 1"),
            CameraError("timeout 2"),
            CapturedMedia(
                data=_make_jpeg(),
                filename="cong.jpg",
                content_type="image/jpeg",
                camera_id="cong",
                camera_name="Cổng Trước",
                captured_at=0.0,
            ),
        ]
    )

    async def _on_change(ad, is_online: bool, err: str, media):
        events.append((ad.config.id, is_online, err))

    monitor = CameraHealthMonitor(
        CameraRegistry([adapter]), _on_change, interval_seconds=60, failure_threshold=2
    )
    await monitor.check_once()
    assert events == []  # 1 failure < threshold=2

    await monitor.check_once()
    assert len(events) == 1
    assert events[0][0] == "cong" and events[0][1] is False

    await monitor.check_once()
    assert len(events) == 2
    assert events[1][0] == "cong" and events[1][1] is True


@pytest.mark.asyncio
async def test_vision_analyzer_no_deprecated_params_and_false_alarm_filter() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = MagicMock(
        side_effect=[
            _FakeVisionResp("Có một người mặc áo xanh đang đứng trước cổng."),
            _FakeVisionResp("IGNORE: Chỉ có cây rung do gió mạnh."),
        ]
    )
    analyzer = VisionAnalyzer(
        session,
        VisionConfig(
            enabled=True,
            api_key="test-key",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-3.6-flash",
            describe_alerts=True,
            filter_false_alarms=True,
        ),
    )
    img = _make_jpeg()
    answer = await analyzer.ask_image(img, "image/jpeg", "Có ai trước cổng không?", "Cổng")
    assert "áo xanh" in answer

    sent_payload = session.post.call_args_list[0].kwargs["json"]
    assert sent_payload["model"] == "gemini-3.6-flash"
    assert "temperature" not in sent_payload
    assert "top_p" not in sent_payload
    assert "top_k" not in sent_payload

    cfg = AppConfig(
        bot=BotConfig(token="123:tok"),
        security=SecurityConfig(allowed_chat_ids=["grp_1"]),
        cooldown=CooldownConfig(default_seconds=0),
        vision=analyzer.config,
    )
    client = MagicMock()
    client.bot_id = "123"
    client.send_photo = AsyncMock(return_value={"message_id": "p1"})
    client.send_message = AsyncMock(return_value=[{"message_id": "m1"}])
    client.try_send_chat_action = AsyncMock()
    adapter = MagicMock()
    adapter.config = CameraConfig(id="cong", name="Cổng Trước", aliases=["cong"])
    adapter.capture_snapshot = AsyncMock(
        return_value=CapturedMedia(
            data=img,
            filename="cong.jpg",
            content_type="image/jpeg",
            camera_id="cong",
            camera_name="Cổng Trước",
            captured_at=0.0,
        )
    )
    app = ZaloCameraBotApp(cfg, client, CameraRegistry([adapter]), vision=analyzer)
    res = await app.send_motion_alert(camera_id="cong")
    assert res["sent_count"] == 0
    assert res["filtered_by_ai"] is True
    client.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_standalone_all_collage_and_arm_disarm_commands() -> None:
    cfg = AppConfig(
        bot=BotConfig(token="123:tok"),
        security=SecurityConfig(allowed_chat_ids=["grp_1"], admin_user_ids=["adm1"]),
        cooldown=CooldownConfig(default_seconds=0),
    )
    client = MagicMock()
    client.bot_id = "123"
    client.send_photo = AsyncMock(return_value={"message_id": "p1"})
    client.send_message = AsyncMock(return_value=[{"message_id": "m1"}])
    client.try_send_chat_action = AsyncMock()

    ad1 = MagicMock()
    ad1.config = CameraConfig(id="c1", name="Cổng Trước")
    ad1.capture_snapshot = AsyncMock(
        return_value=CapturedMedia(_make_jpeg(), "c1.jpg", "image/jpeg", "c1", "Cổng Trước", 0.0)
    )
    ad2 = MagicMock()
    ad2.config = CameraConfig(id="c2", name="Sân Sau")
    ad2.capture_snapshot = AsyncMock(side_effect=CameraError("offline"))

    app = ZaloCameraBotApp(cfg, client, CameraRegistry([ad1, ad2]))
    app.bot_name = "Bot Camera"

    await app.handle_raw_update(
        {"message": {"message_id": "1", "chat": {"id": "grp_1"}, "text": "@Bot Camera /all"}}
    )
    # Only ONE collage photo sent for 2 cameras (saving quota)
    assert client.send_photo.await_count == 1
    assert "Offline: Sân Sau" in client.send_photo.call_args.kwargs["caption"]

    await app.handle_raw_update(
        {
            "message": {
                "message_id": "2",
                "chat": {"id": "grp_1"},
                "from": {"id": "adm1"},
                "text": "/disarm",
            }
        }
    )
    blocked = await app.send_motion_alert(camera_id="c1")
    assert blocked["sent_count"] == 0
    assert blocked["results"][0]["reason"] == "disarmed"

    await app.handle_raw_update(
        {
            "message": {
                "message_id": "3",
                "chat": {"id": "grp_1"},
                "from": {"id": "adm1"},
                "text": "/arm",
            }
        }
    )
    ok = await app.send_motion_alert(camera_id="c1")
    assert ok["sent_count"] == 1


@pytest.mark.asyncio
async def test_ha_switch_sensor_collage_and_ask_camera() -> None:
    hass = SimpleNamespace(
        data={},
        bus=SimpleNamespace(events=[], async_fire=lambda e, d: None),
        services=None,
        config_entries=SimpleNamespace(
            async_forward_entry_setups=AsyncMock(return_value=True),
            async_unload_platforms=AsyncMock(return_value=True),
            async_reload=AsyncMock(),
        ),
        config=SimpleNamespace(is_allowed_path=lambda p: True),
        states=SimpleNamespace(
            async_all=lambda d: [
                SimpleNamespace(
                    entity_id="camera.gate",
                    state="idle",
                    attributes={"friendly_name": "Cổng Trước"},
                ),
                SimpleNamespace(
                    entity_id="camera.yard",
                    state="idle",
                    attributes={"friendly_name": "Sân Sau"},
                ),
            ]
        ),
    )
    handlers: dict = {}

    class _Svc:
        def has_service(self, d, s):
            return (d, s) in handlers

        def async_register(self, d, s, h, **kw):
            handlers[(d, s)] = h

        def async_remove(self, d, s):
            handlers.pop((d, s), None)

    hass.services = _Svc()

    entry = SimpleNamespace(
        entry_id="ha_e1",
        title="Home Group",
        data={
            CONF_BOT_TOKEN: "777888:secret",
            CONF_CHAT_ID: "grp_ha",
            CONF_NAME: "Home Group",
            CONF_VISION_API_KEY: "gem-key",
        },
        options={},
        async_create_background_task=lambda h, coro, name=None: asyncio.create_task(coro),
        async_on_unload=lambda cb: None,
        add_update_listener=lambda cb: cb,
    )

    with (
        patch("custom_components.zalo_bot.ZaloBotApiClient") as mock_cli_cls,
        patch(
            "custom_components.zalo_bot.async_get_image",
            AsyncMock(return_value=SimpleNamespace(content=_make_jpeg())),
        ),
        patch(
            "custom_components.zalo_bot.coordinator.VisionAnalyzer.ask_image",
            AsyncMock(return_value="Không có ai trước cổng."),
        ),
    ):
        client = MagicMock()
        client.bot_id = "777888"
        client.get_me = AsyncMock(return_value={"account_name": "Bot Camera"})

        async def _blocking_updates(timeout=25, offset=None):
            await asyncio.sleep(10)
            return None

        client.get_updates = AsyncMock(side_effect=_blocking_updates)
        client.try_send_chat_action = AsyncMock()
        client.send_photo = AsyncMock(return_value={"message_id": "ok1"})
        mock_cli_cls.return_value = client

        await async_setup_entry(hass, entry)
        runtime = hass.data[DOMAIN][DATA_ENTRIES]["ha_e1"]
        coord = hass.data[DOMAIN][DATA_COORDINATORS]["777888"]

        sw = ZaloBotAlertsSwitch(entry, runtime)
        sen = ZaloBotMonthlySentSensor(entry, coord)
        assert sw.is_on is True
        assert sen.native_value == 0

        # Collage sends 1 photo and bumps sensor
        res_col = await handlers[(DOMAIN, SERVICE_SEND_CAMERA_COLLAGE)](
            SimpleNamespace(data={"entity_ids": ["camera.gate", "camera.yard"]})
        )
        assert res_col["sent"] is True
        assert sen.native_value == 1

        # Turning off switch suppresses send_camera_snapshot
        await sw.async_turn_off()
        res_snap = await handlers[(DOMAIN, SERVICE_SEND_CAMERA_SNAPSHOT)](
            SimpleNamespace(data={"entity_id": "camera.gate"})
        )
        assert res_snap["sent"] is False
        assert res_snap["reason"] == "alerts_disabled"

        # ask_camera calls AI Vision and sends photo + bumps sensor to 2
        res_ask = await handlers[(DOMAIN, SERVICE_ASK_CAMERA)](
            SimpleNamespace(
                data={"entity_id": "camera.gate", "question": "Có ai không?"}
            )
        )
        assert res_ask["sent"] is True
        assert "Không có ai" in res_ask["answer"]
        assert sen.native_value == 2

        await async_unload_entry(hass, entry)
