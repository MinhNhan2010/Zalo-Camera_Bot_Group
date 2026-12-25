"""Config flow and options flow for the Zalo Camera Bot integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    ZaloBotApiClient,
    ZaloBotApiError,
    ZaloBotAuthError,
    ZaloBotConnectionError,
    ZaloBotError,
    extract_bot_id,
    extract_chat_id_from_update,
)
from .const import (
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_COOLDOWN_SECONDS,
    CONF_ENABLE_CAMERA_COMMANDS,
    CONF_ENABLE_POLLING,
    CONF_MODE,
    CONF_NAME,
    CONF_PARSE_MODE,
    CONF_VISION_API_KEY,
    CONF_VISION_BASE_URL,
    CONF_VISION_MODEL,
    CONF_WEBHOOK_SECRET,
    CONF_WEBHOOK_URL,
    DEFAULT_VISION_BASE_URL,
    DEFAULT_VISION_MODEL,
    DOMAIN,
    MODE_POLLING,
    MODE_WEBHOOK,
    PARSE_MODE_HTML,
    PARSE_MODE_MARKDOWN,
    PARSE_MODE_NONE,
    SECRET_TOKEN_MAX_LEN,
    SECRET_TOKEN_MIN_LEN,
)

_LOGGER = logging.getLogger(__name__)

PARSE_MODE_OPTIONS = [
    SelectOptionDict(value=PARSE_MODE_NONE, label="Plain text"),
    SelectOptionDict(value=PARSE_MODE_MARKDOWN, label="Markdown"),
    SelectOptionDict(value=PARSE_MODE_HTML, label="HTML"),
]

MODE_OPTIONS = [
    SelectOptionDict(value=MODE_POLLING, label="Long Polling (getUpdates)"),
    SelectOptionDict(value=MODE_WEBHOOK, label="Webhook (HTTPS)"),
]


class ZaloBotConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Zalo Camera Bot."""

    VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial setup step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            bot_token = user_input[CONF_BOT_TOKEN].strip()
            chat_id = user_input.get(CONF_CHAT_ID, "").strip()
            name = user_input.get(CONF_NAME, "").strip()
            parse_mode = user_input.get(CONF_PARSE_MODE, PARSE_MODE_NONE)

            session = async_get_clientsession(self.hass)
            client = ZaloBotApiClient(session, bot_token)
            bot_info: dict[str, Any] = {}

            try:
                bot_info = await client.get_me()
                if not chat_id:
                    if bot_info.get("can_join_groups") is False:
                        _LOGGER.warning(
                            "Zalo Bot %s has can_join_groups=False",
                            bot_info.get("account_name"),
                        )
                    try:
                        updates = await client.get_updates(timeout=15)
                    except ZaloBotApiError as err:
                        _LOGGER.warning("Zalo Bot getUpdates failed: %s", err)
                        if err.error_code == 409 or "webhook" in str(err).lower():
                            errors["base"] = "webhook_conflict"
                        else:
                            errors["base"] = "no_chat_id_found"
                    else:
                        detected = extract_chat_id_from_update(updates)
                        if not detected:
                            if bot_info.get("can_join_groups") is False:
                                errors["base"] = "bot_cannot_join_groups"
                            else:
                                errors["base"] = "no_chat_id_found"
                        else:
                            chat_id = detected
            except ZaloBotAuthError:
                errors["base"] = "invalid_auth"
            except ZaloBotConnectionError:
                errors["base"] = "cannot_connect"
            except ZaloBotError as err:
                _LOGGER.warning("Zalo Bot config validation failed: %s", err)
                errors["base"] = "unknown"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected error during Zalo Bot config flow")
                errors["base"] = "unknown"

            if not errors:
                bot_id = str(bot_info.get("id") or extract_bot_id(bot_token) or "bot")
                account_name = bot_info.get("account_name") or "Zalo Bot"
                title = name or f"{account_name} ({chat_id})"

                await self.async_set_unique_id(f"{bot_id}_{chat_id}")
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_BOT_TOKEN: bot_token,
                        CONF_CHAT_ID: chat_id,
                        CONF_NAME: title,
                        CONF_PARSE_MODE: parse_mode,
                        CONF_MODE: MODE_POLLING,
                        CONF_ENABLE_POLLING: True,
                        CONF_ENABLE_CAMERA_COMMANDS: False,
                        CONF_COOLDOWN_SECONDS: 0,
                    },
                )

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_BOT_TOKEN, default=defaults.get(CONF_BOT_TOKEN, "")
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_CHAT_ID, default=defaults.get(CONF_CHAT_ID, "")
                ): str,
                vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
                vol.Optional(
                    CONF_PARSE_MODE,
                    default=defaults.get(CONF_PARSE_MODE, PARSE_MODE_NONE),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=PARSE_MODE_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow."""
        return ZaloBotOptionsFlow(config_entry)


class ZaloBotOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Zalo Camera Bot."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage integration options including webhook mode, camera commands, and AI Vision."""
        errors: dict[str, str] = {}

        if user_input is not None:
            mode = user_input.get(CONF_MODE, MODE_POLLING)
            webhook_url = str(user_input.get(CONF_WEBHOOK_URL, "")).strip()
            webhook_secret = str(user_input.get(CONF_WEBHOOK_SECRET, "")).strip()

            if mode == MODE_WEBHOOK:
                if webhook_url and not webhook_url.startswith("https://"):
                    errors["base"] = "invalid_webhook_url"
                elif webhook_secret and not (
                    SECRET_TOKEN_MIN_LEN <= len(webhook_secret) <= SECRET_TOKEN_MAX_LEN
                ):
                    errors["base"] = "invalid_webhook_secret"
                elif not webhook_secret:
                    errors["base"] = "invalid_webhook_secret"

            if not errors:
                cleaned = dict(user_input)
                cleaned[CONF_WEBHOOK_URL] = webhook_url
                cleaned[CONF_WEBHOOK_SECRET] = webhook_secret
                cleaned[CONF_VISION_API_KEY] = str(
                    user_input.get(CONF_VISION_API_KEY, "")
                ).strip()
                cleaned[CONF_VISION_BASE_URL] = (
                    str(
                        user_input.get(CONF_VISION_BASE_URL, DEFAULT_VISION_BASE_URL)
                    ).strip()
                    or DEFAULT_VISION_BASE_URL
                )
                cleaned[CONF_VISION_MODEL] = (
                    str(user_input.get(CONF_VISION_MODEL, DEFAULT_VISION_MODEL)).strip()
                    or DEFAULT_VISION_MODEL
                )
                return self.async_create_entry(title="", data=cleaned)

        current_chat_id = self._config_entry.options.get(
            CONF_CHAT_ID, self._config_entry.data.get(CONF_CHAT_ID, "")
        )
        current_parse_mode = self._config_entry.options.get(
            CONF_PARSE_MODE,
            self._config_entry.data.get(CONF_PARSE_MODE, PARSE_MODE_NONE),
        )
        current_mode = self._config_entry.options.get(
            CONF_MODE,
            self._config_entry.data.get(CONF_MODE, MODE_POLLING),
        )
        current_polling = self._config_entry.options.get(
            CONF_ENABLE_POLLING,
            self._config_entry.data.get(CONF_ENABLE_POLLING, True),
        )
        current_webhook_url = self._config_entry.options.get(
            CONF_WEBHOOK_URL,
            self._config_entry.data.get(CONF_WEBHOOK_URL, ""),
        )
        current_webhook_secret = self._config_entry.options.get(
            CONF_WEBHOOK_SECRET,
            self._config_entry.data.get(CONF_WEBHOOK_SECRET, ""),
        )
        current_cam_cmds = self._config_entry.options.get(
            CONF_ENABLE_CAMERA_COMMANDS,
            self._config_entry.data.get(CONF_ENABLE_CAMERA_COMMANDS, False),
        )
        current_cooldown = self._config_entry.options.get(
            CONF_COOLDOWN_SECONDS,
            self._config_entry.data.get(CONF_COOLDOWN_SECONDS, 0),
        )
        current_vision_key = self._config_entry.options.get(
            CONF_VISION_API_KEY,
            self._config_entry.data.get(CONF_VISION_API_KEY, ""),
        )
        current_vision_url = self._config_entry.options.get(
            CONF_VISION_BASE_URL,
            self._config_entry.data.get(CONF_VISION_BASE_URL, DEFAULT_VISION_BASE_URL),
        )
        current_vision_model = self._config_entry.options.get(
            CONF_VISION_MODEL,
            self._config_entry.data.get(CONF_VISION_MODEL, DEFAULT_VISION_MODEL),
        )

        schema = vol.Schema(
            {
                vol.Required(CONF_CHAT_ID, default=current_chat_id): str,
                vol.Optional(
                    CONF_PARSE_MODE, default=current_parse_mode
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=PARSE_MODE_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_MODE, default=current_mode): SelectSelector(
                    SelectSelectorConfig(
                        options=MODE_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_ENABLE_POLLING, default=current_polling): bool,
                vol.Optional(CONF_WEBHOOK_URL, default=current_webhook_url): str,
                vol.Optional(
                    CONF_WEBHOOK_SECRET, default=current_webhook_secret
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_ENABLE_CAMERA_COMMANDS, default=current_cam_cmds
                ): bool,
                vol.Optional(
                    CONF_COOLDOWN_SECONDS, default=current_cooldown
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=3600, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_VISION_API_KEY, default=current_vision_key
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_VISION_BASE_URL, default=current_vision_url
                ): str,
                vol.Optional(
                    CONF_VISION_MODEL, default=current_vision_model
                ): str,
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )
