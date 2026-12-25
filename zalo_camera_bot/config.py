"""YAML + environment variable configuration loader for Zalo Camera Bot."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any

import yaml

from .vision import VisionConfig
from .zalo_api import (
    API_BASE_URL,
    SECRET_TOKEN_MAX_LEN,
    SECRET_TOKEN_MIN_LEN,
    normalize_bot_token,
)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env_vars(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} placeholders in YAML values."""
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2)
            env_val = os.environ.get(var_name)
            if env_val is not None and env_val != "":
                return env_val
            return default if default is not None else ""

        return _ENV_VAR_RE.sub(_replace, value)
    if isinstance(value, list):
        return [expand_env_vars(item) for item in value]
    if isinstance(value, dict):
        return {k: expand_env_vars(v) for k, v in value.items()}
    return value


@dataclass(slots=True)
class BotConfig:
    """Zalo Bot connection and transport configuration."""

    token: str
    mode: str = "polling"
    api_base_url: str = API_BASE_URL
    poll_timeout: int = 25
    webhook_public_url: str = ""
    webhook_secret: str = ""
    webhook_path: str = "/zalo/webhook"
    clear_webhook_on_polling: bool = False


@dataclass(slots=True)
class SecurityConfig:
    """Access control configuration for groups, admins, and alert API."""

    allowed_chat_ids: list[str] = field(default_factory=list)
    admin_user_ids: list[str] = field(default_factory=list)
    discovery_mode: bool = True
    alert_api_token: str = ""


@dataclass(slots=True)
class CooldownConfig:
    """Anti-spam cooldown settings to protect monthly Zalo Bot quota."""

    default_seconds: int = 60
    per_camera: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class CollageConfig:
    """Multi-camera grid collage and snapshot compression settings."""

    enabled: bool = True
    tile_width: int = 640
    tile_height: int = 360
    stamp_overlay: bool = True
    max_dimension: int = 1920
    jpeg_quality: int = 85


@dataclass(slots=True)
class QuotaConfig:
    """Persistent monthly quota guard settings."""

    state_file: str = ""
    monthly_limit: int = 0
    warn_threshold_pct: int = 80
    economy_threshold_pct: int = 85


@dataclass(slots=True)
class ScheduleConfig:
    """Automatic arm/disarm active window configuration."""

    enabled: bool = False
    active_start: str = "22:00"
    active_end: str = "06:00"
    timezone: str = "Asia/Ho_Chi_Minh"


@dataclass(slots=True)
class HealthMonitorConfig:
    """Background camera online/offline probe settings."""

    enabled: bool = False
    interval_seconds: int = 180
    failure_threshold: int = 2


@dataclass(slots=True)
class ServerConfig:
    """Inbound aiohttp HTTP server configuration."""

    host: str = "0.0.0.0"
    port: int = 8080


@dataclass(slots=True)
class CameraConfig:
    """Camera source definition supporting http, rtsp, frigate, and file types."""

    id: str
    name: str
    type: str = "http"
    url: str = ""
    rtsp_url: str = ""
    frigate_url: str = ""
    frigate_camera: str = ""
    file_path: str = ""
    username: str = ""
    password: str = ""
    auth: str = "auto"
    verify_ssl: bool = True
    timeout: int = 12
    clip_duration: int = 8
    aliases: list[str] = field(default_factory=list)
    enabled: bool = True


@dataclass(slots=True)
class AppConfig:
    """Top-level standalone application configuration."""

    bot: BotConfig
    security: SecurityConfig = field(default_factory=SecurityConfig)
    cooldown: CooldownConfig = field(default_factory=CooldownConfig)
    collage: CollageConfig = field(default_factory=CollageConfig)
    quota: QuotaConfig = field(default_factory=QuotaConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    health_monitor: HealthMonitorConfig = field(default_factory=HealthMonitorConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    cameras: list[CameraConfig] = field(default_factory=list)

    def validate(self) -> None:
        """Validate configuration invariants and raise ValueError on mistakes."""
        if not self.bot.token:
            raise ValueError("bot.token (or ZALO_BOT_TOKEN) is required.")
        if self.bot.mode not in ("polling", "webhook"):
            raise ValueError(
                f"bot.mode must be 'polling' or 'webhook', got '{self.bot.mode}'."
            )
        if not self.bot.webhook_path.startswith("/"):
            self.bot.webhook_path = f"/{self.bot.webhook_path}"
        if self.bot.mode == "webhook":
            if not self.bot.webhook_public_url.startswith("https://"):
                raise ValueError(
                    "bot.webhook_public_url must start with https:// in webhook mode."
                )
            if not (
                SECRET_TOKEN_MIN_LEN
                <= len(self.bot.webhook_secret)
                <= SECRET_TOKEN_MAX_LEN
            ):
                raise ValueError(
                    f"bot.webhook_secret must be {SECRET_TOKEN_MIN_LEN}-{SECRET_TOKEN_MAX_LEN} characters."
                )
        for cam in self.cameras:
            if cam.type not in ("http", "rtsp", "frigate", "file"):
                raise ValueError(
                    f"Camera '{cam.id}' has unsupported type '{cam.type}'."
                )
            if cam.auth not in ("none", "basic", "digest", "auto"):
                raise ValueError(
                    f"Camera '{cam.id}' has unsupported auth '{cam.auth}'."
                )


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load configuration from YAML file (if provided/present) or env vars."""
    data: dict[str, Any] = {}
    if config_path is not None:
        path = Path(config_path)
        if path.is_file():
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                raise ValueError(f"Config file '{path}' must be a YAML mapping.")
            data = expand_env_vars(raw)
        elif str(config_path):
            raise FileNotFoundError(f"Config file not found: {path}")

    bot_raw = data.get("bot") or {}
    token = normalize_bot_token(
        str(bot_raw.get("token") or os.environ.get("ZALO_BOT_TOKEN") or "")
    )
    bot_cfg = BotConfig(
        token=token,
        mode=str(bot_raw.get("mode") or os.environ.get("ZALO_BOT_MODE") or "polling")
        .strip()
        .lower(),
        api_base_url=str(
            bot_raw.get("api_base_url")
            or os.environ.get("ZALO_API_BASE_URL")
            or API_BASE_URL
        ).rstrip("/"),
        poll_timeout=int(
            bot_raw.get("poll_timeout") or os.environ.get("ZALO_POLL_TIMEOUT") or 25
        ),
        webhook_public_url=str(
            bot_raw.get("webhook_public_url")
            or os.environ.get("ZALO_WEBHOOK_URL")
            or ""
        ).strip(),
        webhook_secret=str(
            bot_raw.get("webhook_secret")
            or os.environ.get("ZALO_WEBHOOK_SECRET")
            or ""
        ).strip(),
        webhook_path=str(bot_raw.get("webhook_path") or "/zalo/webhook").strip(),
        clear_webhook_on_polling=bool(
            bot_raw.get("clear_webhook_on_polling", False)
        ),
    )

    sec_raw = data.get("security") or {}
    allowed_chats = sec_raw.get("allowed_chat_ids")
    if allowed_chats is None:
        allowed_chats = _split_csv(os.environ.get("ZALO_CHAT_IDS", ""))
    admin_users = sec_raw.get("admin_user_ids")
    if admin_users is None:
        admin_users = _split_csv(os.environ.get("ZALO_ADMIN_USER_IDS", ""))
    sec_cfg = SecurityConfig(
        allowed_chat_ids=[str(c).strip() for c in allowed_chats if str(c).strip()],
        admin_user_ids=[str(u).strip() for u in admin_users if str(u).strip()],
        discovery_mode=bool(sec_raw.get("discovery_mode", True)),
        alert_api_token=str(
            sec_raw.get("alert_api_token")
            or os.environ.get("ALERT_API_TOKEN")
            or ""
        ).strip(),
    )

    cd_raw = data.get("cooldown") or {}
    cd_cfg = CooldownConfig(
        default_seconds=int(
            cd_raw.get("default_seconds", os.environ.get("ALERT_COOLDOWN_SECONDS", 60))
        ),
        per_camera={
            str(k): int(v) for k, v in (cd_raw.get("per_camera") or {}).items()
        },
    )

    col_raw = data.get("collage") or {}
    col_cfg = CollageConfig(
        enabled=bool(col_raw.get("enabled", True)),
        tile_width=int(col_raw.get("tile_width", 640)),
        tile_height=int(col_raw.get("tile_height", 360)),
        stamp_overlay=bool(col_raw.get("stamp_overlay", True)),
        max_dimension=int(col_raw.get("max_dimension", 1920)),
        jpeg_quality=int(col_raw.get("jpeg_quality", 85)),
    )

    q_raw = data.get("quota") or {}
    q_cfg = QuotaConfig(
        state_file=str(
            q_raw.get("state_file") or os.environ.get("STATE_FILE") or ""
        ).strip(),
        monthly_limit=int(
            q_raw.get("monthly_limit", os.environ.get("MONTHLY_QUOTA_LIMIT", 0))
        ),
        warn_threshold_pct=int(q_raw.get("warn_threshold_pct", 80)),
        economy_threshold_pct=int(q_raw.get("economy_threshold_pct", 85)),
    )

    sch_raw = data.get("schedule") or {}
    sch_cfg = ScheduleConfig(
        enabled=bool(sch_raw.get("enabled", False)),
        active_start=str(sch_raw.get("active_start") or "22:00").strip(),
        active_end=str(sch_raw.get("active_end") or "06:00").strip(),
        timezone=str(sch_raw.get("timezone") or "Asia/Ho_Chi_Minh").strip(),
    )

    hm_raw = data.get("health_monitor") or {}
    hm_cfg = HealthMonitorConfig(
        enabled=bool(hm_raw.get("enabled", False)),
        interval_seconds=int(hm_raw.get("interval_seconds", 180)),
        failure_threshold=int(hm_raw.get("failure_threshold", 2)),
    )

    vis_raw = data.get("vision") or {}
    vis_key = str(
        vis_raw.get("api_key") or os.environ.get("GEMINI_API_KEY") or ""
    ).strip()
    vis_cfg = VisionConfig(
        enabled=bool(vis_raw.get("enabled", False)),
        api_key=vis_key,
        base_url=str(
            vis_raw.get("base_url")
            or os.environ.get("VISION_BASE_URL")
            or "https://generativelanguage.googleapis.com/v1beta/openai"
        )
        .strip()
        .rstrip("/"),
        model=str(
            vis_raw.get("model")
            or os.environ.get("VISION_MODEL")
            or "gemini-3.6-flash"
        ).strip(),
        describe_alerts=bool(vis_raw.get("describe_alerts", False)),
        filter_false_alarms=bool(vis_raw.get("filter_false_alarms", False)),
        timeout=int(vis_raw.get("timeout", 20)),
    )

    srv_raw = data.get("server") or {}
    srv_cfg = ServerConfig(
        host=str(srv_raw.get("host") or os.environ.get("SERVER_HOST") or "0.0.0.0"),
        port=int(srv_raw.get("port") or os.environ.get("SERVER_PORT") or 8080),
    )

    cameras: list[CameraConfig] = []
    for idx, cam_raw in enumerate(data.get("cameras") or [], start=1):
        if not isinstance(cam_raw, dict):
            continue
        cam_id = str(cam_raw.get("id") or f"cam{idx}").strip()
        cam_name = str(cam_raw.get("name") or cam_id).strip()
        cam_type = str(cam_raw.get("type") or "http").strip().lower()
        cameras.append(
            CameraConfig(
                id=cam_id,
                name=cam_name,
                type=cam_type,
                url=str(cam_raw.get("url") or "").strip(),
                rtsp_url=str(cam_raw.get("rtsp_url") or "").strip(),
                frigate_url=str(cam_raw.get("frigate_url") or "").strip().rstrip("/"),
                frigate_camera=str(cam_raw.get("frigate_camera") or cam_id).strip(),
                file_path=str(cam_raw.get("file_path") or "").strip(),
                username=str(cam_raw.get("username") or "").strip(),
                password=str(cam_raw.get("password") or ""),
                auth=str(cam_raw.get("auth") or "auto").strip().lower(),
                verify_ssl=bool(cam_raw.get("verify_ssl", True)),
                timeout=int(cam_raw.get("timeout", 12)),
                clip_duration=int(cam_raw.get("clip_duration", 8)),
                aliases=[
                    str(a).strip() for a in (cam_raw.get("aliases") or []) if str(a).strip()
                ],
                enabled=bool(cam_raw.get("enabled", True)),
            )
        )

    config = AppConfig(
        bot=bot_cfg,
        security=sec_cfg,
        cooldown=cd_cfg,
        collage=col_cfg,
        quota=q_cfg,
        schedule=sch_cfg,
        health_monitor=hm_cfg,
        vision=vis_cfg,
        server=srv_cfg,
        cameras=cameras,
    )
    config.validate()
    return config
