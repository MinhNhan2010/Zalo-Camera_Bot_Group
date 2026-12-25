"""Pytest configuration and Home Assistant stubs for standalone testing."""

from __future__ import annotations

from pathlib import Path
import sys
import types
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if "voluptuous" not in sys.modules:
    vol = types.ModuleType("voluptuous")
    vol.Schema = lambda *a, **kw: (lambda x: x)
    vol.Required = lambda *a, **kw: a[0]
    vol.Optional = lambda *a, **kw: a[0]
    vol.In = lambda *a, **kw: (lambda x: x)
    vol.All = lambda *a, **kw: (lambda x: x)
    vol.Coerce = lambda *a, **kw: (lambda x: x)
    vol.Range = lambda *a, **kw: (lambda x: x)
    sys.modules["voluptuous"] = vol

if "homeassistant" not in sys.modules:
    ha = types.ModuleType("homeassistant")
    ha_ce = types.ModuleType("homeassistant.config_entries")
    ha_const = types.ModuleType("homeassistant.const")
    ha_core = types.ModuleType("homeassistant.core")
    ha_def = types.ModuleType("homeassistant.data_entry_flow")
    ha_exc = types.ModuleType("homeassistant.exceptions")
    ha_components = types.ModuleType("homeassistant.components")
    ha_notify = types.ModuleType("homeassistant.components.notify")
    ha_switch = types.ModuleType("homeassistant.components.switch")
    ha_sensor = types.ModuleType("homeassistant.components.sensor")
    ha_camera = types.ModuleType("homeassistant.components.camera")
    ha_webhook = types.ModuleType("homeassistant.components.webhook")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_aio = types.ModuleType("homeassistant.helpers.aiohttp_client")
    ha_cv = types.ModuleType("homeassistant.helpers.config_validation")
    ha_ep = types.ModuleType("homeassistant.helpers.entity_platform")
    ha_sel = types.ModuleType("homeassistant.helpers.selector")
    ha_storage = types.ModuleType("homeassistant.helpers.storage")

    class _Dummy:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __class_getitem__(cls, item: Any) -> type:
            return cls

    class _ConfigFlow:
        def __init_subclass__(cls, **kwargs: Any) -> None:
            super().__init_subclass__()

    class _OptionsFlow:
        pass

    class _Platform:
        NOTIFY = "notify"
        SWITCH = "switch"
        SENSOR = "sensor"

    class _SensorStateClass:
        TOTAL_INCREASING = "total_increasing"
        MEASUREMENT = "measurement"

    class _HomeAssistantError(Exception):
        pass

    class _ServiceValidationError(Exception):
        pass

    class _SupportsResponse:
        OPTIONAL = "optional"
        ONLY = "only"

    class _FakeImage:
        def __init__(self, content: bytes, content_type: str = "image/jpeg") -> None:
            self.content = content
            self.content_type = content_type

    async def _default_async_get_image(
        hass: Any, entity_id: str, timeout: int = 10
    ) -> _FakeImage:
        return _FakeImage(b"\xff\xd8\xff\xe0" + f"{entity_id}".encode("utf-8"))

    class _FakeStore:
        def __init__(self, hass: Any, version: int, key: str) -> None:
            self.hass = hass
            self.version = version
            self.key = key
            self._data: Any = None

        async def async_load(self) -> Any:
            return self._data

        async def async_save(self, data: Any) -> None:
            self._data = dict(data) if isinstance(data, dict) else data

    _webhook_registry: dict[str, Any] = {}

    def _wh_register(
        hass: Any, domain: str, name: str, webhook_id: str, handler: Any
    ) -> None:
        _webhook_registry[webhook_id] = handler

    def _wh_unregister(hass: Any, webhook_id: str) -> None:
        _webhook_registry.pop(webhook_id, None)

    ha_ce.ConfigEntry = _Dummy
    ha_ce.ConfigFlow = _ConfigFlow
    ha_ce.OptionsFlow = _OptionsFlow
    ha_const.Platform = _Platform
    ha_core.HomeAssistant = _Dummy
    ha_core.ServiceCall = _Dummy
    ha_core.ServiceResponse = dict
    ha_core.SupportsResponse = _SupportsResponse
    ha_core.callback = lambda fn: fn
    ha_def.FlowResult = dict
    ha_exc.HomeAssistantError = _HomeAssistantError
    ha_exc.ServiceValidationError = _ServiceValidationError
    ha_notify.NotifyEntity = _Dummy
    ha_switch.SwitchEntity = _Dummy
    ha_sensor.SensorEntity = _Dummy
    ha_sensor.SensorStateClass = _SensorStateClass
    ha_camera.async_get_image = _default_async_get_image
    ha_camera.Image = _FakeImage
    ha_webhook.async_register = _wh_register
    ha_webhook.async_unregister = _wh_unregister
    ha_webhook._registry = _webhook_registry
    ha_aio.async_get_clientsession = lambda hass: None
    ha_cv.string = str
    ha_ep.AddEntitiesCallback = _Dummy
    ha_sel.NumberSelector = _Dummy
    ha_sel.NumberSelectorConfig = _Dummy
    ha_sel.NumberSelectorMode = types.SimpleNamespace(BOX="box")
    ha_sel.SelectOptionDict = dict
    ha_sel.SelectSelector = _Dummy
    ha_sel.SelectSelectorConfig = _Dummy
    ha_sel.SelectSelectorMode = types.SimpleNamespace(DROPDOWN="dropdown")
    ha_sel.TextSelector = _Dummy
    ha_sel.TextSelectorConfig = _Dummy
    ha_sel.TextSelectorType = types.SimpleNamespace(PASSWORD="password")
    ha_storage.Store = _FakeStore

    ha_components.webhook = ha_webhook
    ha_components.camera = ha_camera
    ha_components.notify = ha_notify
    ha_components.switch = ha_switch
    ha_components.sensor = ha_sensor

    modules = {
        "homeassistant": ha,
        "homeassistant.config_entries": ha_ce,
        "homeassistant.const": ha_const,
        "homeassistant.core": ha_core,
        "homeassistant.data_entry_flow": ha_def,
        "homeassistant.exceptions": ha_exc,
        "homeassistant.components": ha_components,
        "homeassistant.components.notify": ha_notify,
        "homeassistant.components.switch": ha_switch,
        "homeassistant.components.sensor": ha_sensor,
        "homeassistant.components.camera": ha_camera,
        "homeassistant.components.webhook": ha_webhook,
        "homeassistant.helpers": ha_helpers,
        "homeassistant.helpers.aiohttp_client": ha_aio,
        "homeassistant.helpers.config_validation": ha_cv,
        "homeassistant.helpers.entity_platform": ha_ep,
        "homeassistant.helpers.selector": ha_sel,
        "homeassistant.helpers.storage": ha_storage,
    }
    sys.modules.update(modules)
