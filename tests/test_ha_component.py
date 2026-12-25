"""Tests for the Home Assistant custom component (coordinator, services, webhook)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
import pytest

from custom_components.zalo_bot import (
    async_setup_entry,
    async_unload_entry,
)
from custom_components.zalo_bot.const import (
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_ENABLE_CAMERA_COMMANDS,
    CONF_MODE,
    CONF_NAME,
    CONF_WEBHOOK_SECRET,
    DATA_COORDINATORS,
    DOMAIN,
    EVENT_ZALO_BOT_MESSAGE,
    MODE_WEBHOOK,
    SERVICE_SEND_CAMERA_SNAPSHOT,
    SERVICE_SEND_PHOTO,
    WEBHOOK_SECRET_HEADER,
)
from custom_components.zalo_bot.coordinator import ZaloBotCoordinator
from homeassistant.components import webhook as ha_webhook
from homeassistant.exceptions import ServiceValidationError


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def async_fire(self, event_type: str, event_data: dict) -> None:
        self.events.append((event_type, event_data))


class _FakeServices:
    def __init__(self) -> None:
        self._handlers: dict[tuple[str, str], object] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self._handlers

    def async_register(self, domain: str, service: str, handler, **kwargs) -> None:
        self._handlers[(domain, service)] = handler

    def async_remove(self, domain: str, service: str) -> None:
        self._handlers.pop((domain, service), None)

    async def call(self, domain: str, service: str, data: dict):
        handler = self._handlers[(domain, service)]
        return await handler(SimpleNamespace(data=data))


class _FakeConfigEntries:
    async def async_forward_entry_setups(self, entry, platforms) -> bool:
        return True

    async def async_unload_platforms(self, entry, platforms) -> bool:
        return True

    async def async_reload(self, entry_id: str) -> None:
        pass


class _FakeStates:
    def __init__(self, states: list[SimpleNamespace]) -> None:
        self._states = states

    def async_all(self, domain: str) -> list[SimpleNamespace]:
        return [s for s in self._states if s.entity_id.startswith(f"{domain}.")]


class _FakeHass:
    def __init__(self, allowed_paths: set[str] | None = None) -> None:
        self.data: dict = {}
        self.bus = _FakeBus()
        self.services = _FakeServices()
        self.config_entries = _FakeConfigEntries()
        self.config = SimpleNamespace(
            is_allowed_path=lambda p: p in (allowed_paths or set())
        )
        self.states = _FakeStates(
            [
                SimpleNamespace(
                    entity_id="camera.front_gate",
                    state="idle",
                    attributes={"friendly_name": "Cổng Trước"},
                )
            ]
        )
        self.tasks: list[asyncio.Task] = []

    def async_create_task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task


def _make_entry(entry_id: str, token: str, chat_id: str, **extra) -> SimpleNamespace:
    data = {
        CONF_BOT_TOKEN: token,
        CONF_CHAT_ID: chat_id,
        CONF_NAME: f"Group {chat_id}",
        **extra,
    }
    created_tasks: list[asyncio.Task] = []

    def _create_bg_task(hass, coro, name=None):
        task = asyncio.create_task(coro, name=name)
        created_tasks.append(task)
        return task

    return SimpleNamespace(
        entry_id=entry_id,
        title=f"Group {chat_id}",
        data=data,
        options={},
        created_tasks=created_tasks,
        async_create_background_task=_create_bg_task,
        async_on_unload=lambda cb: None,
        add_update_listener=lambda cb: cb,
    )


@pytest.mark.asyncio
async def test_shared_coordinator_single_poller_for_multiple_groups() -> None:
    hass = _FakeHass()
    entry1 = _make_entry("e1", "111222:secret", "grp_A")
    entry2 = _make_entry("e2", "bot111222:secret", "grp_B")

    with patch(
        "custom_components.zalo_bot.ZaloBotApiClient"
    ) as mock_client_cls:
        client = MagicMock()
        client.bot_id = "111222"
        client.get_me = AsyncMock(
            return_value={"id": "111222", "account_name": "Bot Camera"}
        )

        async def _blocking_updates(timeout=25, offset=None):
            await asyncio.sleep(10)
            return None

        client.get_updates = AsyncMock(side_effect=_blocking_updates)
        mock_client_cls.return_value = client

        await async_setup_entry(hass, entry1)
        await async_setup_entry(hass, entry2)

        coords = hass.data[DOMAIN][DATA_COORDINATORS]
        assert list(coords.keys()) == ["111222"]
        coord: ZaloBotCoordinator = coords["111222"]
        assert len(coord.entries) == 2
        assert coord.poll_task is not None
        assert len(entry1.created_tasks) == 1
        assert len(entry2.created_tasks) == 0

        # Dispatch event for grp_B -> matching_entry_ids only includes e2
        await coord.async_handle_raw_update(
            {
                "event_name": "message.text.received",
                "message": {
                    "message_id": "msg_b1",
                    "chat": {"id": "grp_B", "chat_type": "GROUP"},
                    "text": "@Bot Camera hello",
                },
            }
        )
        assert len(hass.bus.events) == 1
        evt_name, evt_data = hass.bus.events[0]
        assert evt_name == EVENT_ZALO_BOT_MESSAGE
        assert evt_data["matching_entry_ids"] == ["e2"]

        # Unload entry1 -> coordinator stays alive for entry2
        await async_unload_entry(hass, entry1)
        assert "111222" in hass.data[DOMAIN][DATA_COORDINATORS]

        # Unload entry2 -> coordinator and poller tear down cleanly
        await async_unload_entry(hass, entry2)
        assert hass.data[DOMAIN][DATA_COORDINATORS] == {}
        assert not hass.services.has_service(DOMAIN, SERVICE_SEND_CAMERA_SNAPSHOT)


@pytest.mark.asyncio
async def test_send_camera_snapshot_cooldown_and_allowlist() -> None:
    hass = _FakeHass(allowed_paths={"/config/www/ok.jpg"})
    entry = _make_entry("e1", "333444:secret", "grp_cam")

    with patch(
        "custom_components.zalo_bot.ZaloBotApiClient"
    ) as mock_client_cls:
        client = MagicMock()
        client.bot_id = "333444"
        client.get_me = AsyncMock(return_value={"account_name": "Bot Camera"})

        async def _blocking_updates(timeout=25, offset=None):
            await asyncio.sleep(10)
            return None

        client.get_updates = AsyncMock(side_effect=_blocking_updates)
        client.try_send_chat_action = AsyncMock()
        client.send_photo = AsyncMock(return_value={"message_id": "cam_p1"})
        mock_client_cls.return_value = client

        await async_setup_entry(hass, entry)

        # First snapshot succeeds
        res1 = await hass.services.call(
            DOMAIN,
            SERVICE_SEND_CAMERA_SNAPSHOT,
            {"entity_id": "camera.front_gate", "cooldown_seconds": 60, "caption": "Gate"},
        )
        assert res1["sent"] is True
        client.try_send_chat_action.assert_awaited_once_with("grp_cam", "typing")
        client.send_photo.assert_awaited_once()

        # Immediate second snapshot is suppressed by cooldown
        res2 = await hass.services.call(
            DOMAIN,
            SERVICE_SEND_CAMERA_SNAPSHOT,
            {"entity_id": "camera.front_gate", "cooldown_seconds": 60},
        )
        assert res2["sent"] is False
        assert res2["suppressed"] is True
        assert client.send_photo.await_count == 1

        # Disallowed local path raises ServiceValidationError
        with pytest.raises(ServiceValidationError):
            await hass.services.call(
                DOMAIN, SERVICE_SEND_PHOTO, {"photo": "/etc/passwd"}
            )

        await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_ha_webhook_secret_verification_and_camera_command() -> None:
    hass = _FakeHass()
    entry = _make_entry(
        "e1",
        "555666:secret",
        "grp_wh",
        **{
            CONF_MODE: MODE_WEBHOOK,
            CONF_WEBHOOK_SECRET: "super-secret-token-123",
            CONF_ENABLE_CAMERA_COMMANDS: True,
        },
    )
    ha_webhook._registry.clear()

    with patch(
        "custom_components.zalo_bot.ZaloBotApiClient"
    ) as mock_client_cls:
        client = MagicMock()
        client.bot_id = "555666"
        client.get_me = AsyncMock(return_value={"account_name": "Bot Camera"})
        client.try_send_chat_action = AsyncMock()
        client.send_photo = AsyncMock(return_value={"message_id": "wh_p1"})
        client.delete_webhook = AsyncMock()
        mock_client_cls.return_value = client

        await async_setup_entry(hass, entry)
        assert "zalo_bot_555666" in ha_webhook._registry
        coord: ZaloBotCoordinator = hass.data[DOMAIN][DATA_COORDINATORS]["555666"]

        # Bad secret -> 403
        bad_req = SimpleNamespace(
            headers={WEBHOOK_SECRET_HEADER: "wrong"},
            json=AsyncMock(return_value={}),
        )
        resp_bad = await coord.async_handle_webhook(hass, "zalo_bot_555666", bad_req)
        assert resp_bad.status == 403

        # Valid secret + @Bot Camera /snap -> 200 and sends camera photo
        good_req = SimpleNamespace(
            headers={WEBHOOK_SECRET_HEADER: "super-secret-token-123"},
            json=AsyncMock(
                return_value={
                    "event_name": "message.text.received",
                    "message": {
                        "message_id": "wh_m1",
                        "chat": {"id": "grp_wh", "chat_type": "GROUP"},
                        "text": "@Bot Camera /snap front_gate",
                    },
                }
            ),
        )
        resp_ok = await coord.async_handle_webhook(hass, "zalo_bot_555666", good_req)
        assert resp_ok.status == 200
        await asyncio.gather(*hass.tasks)

        client.send_photo.assert_awaited_once()
        sent_chat_id = (
            client.send_photo.call_args.kwargs.get("chat_id")
            or client.send_photo.call_args.args[0]
        )
        assert sent_chat_id == "grp_wh"

        # Unload MUST NOT call delete_webhook in webhook mode
        await async_unload_entry(hass, entry)
        client.delete_webhook.assert_not_awaited()
        assert "zalo_bot_555666" not in ha_webhook._registry
