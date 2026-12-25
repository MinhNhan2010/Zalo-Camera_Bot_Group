"""aiohttp web server exposing /health, Zalo webhook, /api/alert, and /api/frigate."""

from __future__ import annotations

import hmac
import logging
from typing import Any

from aiohttp import web

from .bot_app import ZaloCameraBotApp
from .zalo_api import MAX_PHOTO_UPLOAD_BYTES, WEBHOOK_SECRET_HEADER

_LOGGER = logging.getLogger(__name__)


def _verify_alert_auth(request: web.Request, expected_token: str) -> bool:
    if not expected_token:
        return True
    header_tok = request.headers.get("X-Alert-Token", "").strip()
    if header_tok and hmac.compare_digest(header_tok, expected_token):
        return True
    auth_hdr = request.headers.get("Authorization", "").strip()
    if auth_hdr.lower().startswith("bearer "):
        bearer = auth_hdr[7:].strip()
        if bearer and hmac.compare_digest(bearer, expected_token):
            return True
    return False


def create_web_app(bot_app: ZaloCameraBotApp) -> web.Application:
    """Create the aiohttp web application wired to ZaloCameraBotApp."""
    app = web.Application(client_max_size=MAX_PHOTO_UPLOAD_BYTES + 2 * 1024 * 1024)

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "version": "2.1.0",
                "bot_id": bot_app.bot_id,
                "bot_name": bot_app.bot_name,
                "mode": bot_app.config.bot.mode,
                "cameras": [a.config.id for a in bot_app.cameras.list_cameras()],
                "health": bot_app.monitor.summary() if bot_app.monitor else {},
                "stats": bot_app.gate.snapshot_stats(),
            }
        )

    async def handle_zalo_webhook(request: web.Request) -> web.Response:
        expected = bot_app.config.bot.webhook_secret
        provided = request.headers.get(WEBHOOK_SECRET_HEADER, "")
        if not expected or not hmac.compare_digest(provided, expected):
            _LOGGER.warning("Rejected Zalo webhook: invalid %s", WEBHOOK_SECRET_HEADER)
            return web.json_response(
                {"ok": False, "error": "forbidden"}, status=403
            )
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": "invalid_json"}, status=400
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "invalid_payload"}, status=400
            )
        bot_app.schedule_update(payload)
        return web.json_response({"ok": True})

    async def handle_alert(request: web.Request) -> web.Response:
        if not _verify_alert_auth(request, bot_app.config.security.alert_api_token):
            return web.json_response(
                {"ok": False, "error": "unauthorized"}, status=401
            )

        image_bytes: bytes | None = None
        image_filename = "alert.jpg"
        data: dict[str, Any] = {}

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            async for field in reader:
                if field.name == "photo" or field.name == "image":
                    image_filename = field.filename or "alert.jpg"
                    image_bytes = await field.read(decode=False)
                else:
                    data[field.name or ""] = await field.text()
        else:
            try:
                raw = await request.json()
                if isinstance(raw, dict):
                    data = raw
            except Exception:  # noqa: BLE001
                return web.json_response(
                    {"ok": False, "error": "invalid_json"}, status=400
                )

        camera_id = str(data.get("camera") or data.get("camera_id") or "").strip()
        if not camera_id:
            return web.json_response(
                {"ok": False, "error": "camera_required"}, status=400
            )

        chat_ids: list[str] | None = None
        if data.get("chat_id"):
            chat_ids = [str(data["chat_id"]).strip()]
        elif isinstance(data.get("chat_ids"), list):
            chat_ids = [str(c).strip() for c in data["chat_ids"] if str(c).strip()]

        include_snapshot = _to_bool(data.get("include_snapshot"), default=True)
        include_clip = _to_bool(data.get("include_clip"), default=False)
        clip_seconds = _to_opt_int(data.get("clip_seconds"))
        cooldown_override = _to_opt_int(data.get("cooldown"))
        boxes = data.get("boxes") if isinstance(data.get("boxes"), list) else None

        result = await bot_app.send_motion_alert(
            camera_id=camera_id,
            title=str(data.get("title") or "🚨 Cảnh báo chuyển động"),
            message=str(data.get("message") or ""),
            level=str(data.get("level") or "warning"),
            chat_ids=chat_ids,
            image_bytes=image_bytes,
            image_filename=image_filename,
            event_id=str(data["event_id"]) if data.get("event_id") else None,
            boxes=boxes,
            include_snapshot=include_snapshot,
            include_clip=include_clip,
            clip_seconds=clip_seconds,
            cooldown_override=cooldown_override,
        )
        return web.json_response(result)

    async def handle_frigate(request: web.Request) -> web.Response:
        if not _verify_alert_auth(request, bot_app.config.security.alert_api_token):
            return web.json_response(
                {"ok": False, "error": "unauthorized"}, status=401
            )
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": "invalid_json"}, status=400
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "invalid_payload"}, status=400
            )

        event_type = str(payload.get("type") or "").lower()
        after = payload.get("after")
        if event_type not in ("new", "end") or not isinstance(after, dict):
            return web.json_response(
                {"ok": True, "ignored": True, "reason": "unsupported_event_type"}
            )

        camera = str(after.get("camera") or "").strip()
        event_id = str(after.get("id") or "").strip() or None
        label = str(after.get("label") or "object").strip()
        top_score = after.get("top_score")
        score_text = (
            f" ({int(float(top_score) * 100)}%)"
            if isinstance(top_score, (int, float))
            else ""
        )
        if not camera:
            return web.json_response(
                {"ok": False, "error": "missing_camera"}, status=400
            )

        if event_type == "end":
            # Only deliver clip summary on 'end' events; skip redundant photo spam.
            result = await bot_app.send_motion_alert(
                camera_id=camera,
                title=f"🎬 Kết thúc sự kiện: {camera}",
                message=f"Đối tượng: {label}{score_text} (event {event_id or 'N/A'})",
                level="info",
                event_id=event_id,
                include_snapshot=False,
                include_clip=True,
                cooldown_override=0,
            )
            return web.json_response(result)

        result = await bot_app.send_motion_alert(
            camera_id=camera,
            title=f"🚨 Frigate phát hiện: {label}{score_text}",
            message=f"Camera: {camera}\nEvent ID: {event_id or 'N/A'}",
            level="critical" if label.lower() == "person" else "warning",
            event_id=event_id,
            include_snapshot=True,
            include_clip=False,
        )
        return web.json_response(result)

    app.router.add_get("/health", handle_health)
    app.router.add_post(bot_app.config.bot.webhook_path, handle_zalo_webhook)
    app.router.add_post("/api/alert", handle_alert)
    app.router.add_post("/api/frigate", handle_frigate)
    return app


def _to_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")


def _to_opt_int(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
