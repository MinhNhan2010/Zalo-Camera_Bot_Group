"""Core Zalo Camera Bot application: commands, collage, AI vision, monitor, and alerts."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import logging
from typing import Any

from .cameras import CameraAdapter, CameraError, CameraRegistry, CapturedMedia
from .collage import annotate_snapshot, compose_collage
from .config import AppConfig
from .cooldown import AlertGate
from .monitor import CameraHealthMonitor
from .state_store import StateStore
from .vision import VisionAnalyzer, VisionError
from .zalo_api import (
    ZaloBotApiClient,
    ZaloBotApiError,
    ZaloBotAuthError,
    ZaloBotError,
    build_alert_message,
    detect_image_mime,
    normalize_updates,
    parse_incoming_message,
)

_LOGGER = logging.getLogger(__name__)


class ZaloCameraBotApp:
    """Orchestrates Zalo Bot transport, interactive group commands, and motion alerts."""

    def __init__(
        self,
        config: AppConfig,
        client: ZaloBotApiClient,
        cameras: CameraRegistry,
        gate: AlertGate | None = None,
        vision: VisionAnalyzer | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.cameras = cameras
        state_store = StateStore(
            config.quota.state_file or None, timezone=config.schedule.timezone
        )
        self.gate = gate or AlertGate(
            default_cooldown_seconds=config.cooldown.default_seconds,
            per_camera_cooldowns=config.cooldown.per_camera,
            state_store=state_store,
            schedule=config.schedule,
            quota=config.quota,
        )
        self.vision = vision
        self.monitor: CameraHealthMonitor | None = None
        if config.health_monitor.enabled:
            self.monitor = CameraHealthMonitor(
                cameras,
                self._on_camera_health_change,
                interval_seconds=config.health_monitor.interval_seconds,
                failure_threshold=config.health_monitor.failure_threshold,
            )

        self.bot_name: str = ""
        self.bot_id: str = client.bot_id
        self.poll_task: asyncio.Task[None] | None = None
        self._seen_ids: deque[str] = deque(maxlen=500)
        self._bg_tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Initialize bot profile, start health monitor, and start inbound mode."""
        try:
            info = await self.client.get_me()
            self.bot_id = str(info.get("id") or self.bot_id)
            self.bot_name = str(
                info.get("account_name")
                or info.get("display_name")
                or info.get("name")
                or ""
            )
            _LOGGER.info(
                "Connected to Zalo Bot '%s' (id=%s, can_join_groups=%s)",
                self.bot_name,
                self.bot_id,
                info.get("can_join_groups"),
            )
        except ZaloBotError as err:
            _LOGGER.warning("getMe failed during startup (continuing): %s", err)

        if self.monitor is not None:
            self.monitor.start()

        if self.config.bot.mode == "webhook":
            webhook_url = self.config.bot.webhook_public_url.rstrip("/")
            if not webhook_url.endswith(self.config.bot.webhook_path):
                webhook_url = f"{webhook_url}{self.config.bot.webhook_path}"
            try:
                res = await self.client.set_webhook(
                    webhook_url, self.config.bot.webhook_secret
                )
                verification = (res or {}).get("verification") or {}
                if verification and not verification.get("ok", True):
                    _LOGGER.warning(
                        "Webhook registered but verification returned non-ok: %s",
                        verification,
                    )
                else:
                    _LOGGER.info("Registered Zalo webhook at %s", webhook_url)
            except ZaloBotError as err:
                _LOGGER.warning("Failed to call setWebhook on startup: %s", err)
            return

        if self.config.bot.clear_webhook_on_polling:
            try:
                await self.client.delete_webhook()
            except ZaloBotError as err:
                _LOGGER.debug("deleteWebhook skipped/failed: %s", err)

        self.poll_task = asyncio.create_task(
            self._poll_loop(), name="zalo_camera_bot_poller"
        )

    async def stop(self) -> None:
        """Stop polling loop, health monitor, and pending background tasks."""
        if self.monitor is not None:
            await self.monitor.stop()

        if self.poll_task is not None:
            self.poll_task.cancel()
            try:
                await self.poll_task
            except asyncio.CancelledError:
                pass
            self.poll_task = None

        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

    def schedule_update(self, item: dict[str, Any]) -> None:
        """Schedule update processing asynchronously (used by webhook handler)."""
        task = asyncio.create_task(self.handle_raw_update(item))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _poll_loop(self) -> None:
        offset: int | None = None
        while True:
            try:
                result = await self.client.get_updates(
                    timeout=self.config.bot.poll_timeout, offset=offset
                )
                for item in normalize_updates(result):
                    update_id = item.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1
                    await self.handle_raw_update(item)
            except asyncio.CancelledError:
                raise
            except ZaloBotAuthError as err:
                _LOGGER.error("Stopping polling due to auth error: %s", err)
                break
            except ZaloBotApiError as err:
                if err.error_code == 409 or "webhook" in str(err).lower():
                    _LOGGER.error(
                        "Stopping polling because a webhook is active: %s", err
                    )
                    break
                _LOGGER.warning("Polling API error: %s", err)
                await asyncio.sleep(5)
            except ZaloBotError as err:
                _LOGGER.warning("Polling connection error: %s", err)
                await asyncio.sleep(5)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error in polling loop")
                await asyncio.sleep(5)

    def _is_chat_allowed(self, chat_id: str) -> bool:
        allowed = self.config.security.allowed_chat_ids
        if not allowed:
            return True
        return str(chat_id) in allowed

    def _is_admin(self, user_id: str) -> bool:
        admins = self.config.security.admin_user_ids
        if not admins:
            return True
        return str(user_id) in admins

    async def _send_text(
        self,
        chat_id: str,
        text: str,
        *,
        text_styles: list[dict[str, Any]] | None = None,
    ) -> None:
        await self.client.send_message(
            chat_id=chat_id, text=text, text_styles=text_styles
        )
        self.gate.record_sent("message")
        await self._maybe_warn_quota(chat_id)

    async def _send_photo_counted(
        self,
        chat_id: str,
        photo_bytes: bytes,
        filename: str,
        caption: str | None = None,
    ) -> None:
        await self.client.send_photo(
            chat_id=chat_id,
            photo_bytes=photo_bytes,
            filename=filename,
            caption=caption,
        )
        self.gate.record_sent("photo")
        await self._maybe_warn_quota(chat_id)

    async def _maybe_warn_quota(self, chat_id: str) -> None:
        if not self.gate.should_emit_quota_warning():
            return
        stats = self.gate.snapshot_stats()
        warn_text, warn_styles = build_alert_message(
            "⚠️ Cảnh báo Quota Zalo Bot",
            f"Đã sử dụng {stats['monthly_total']}/{stats['monthly_limit']} "
            f"({stats['quota_usage_pct']}%) hạn mức tháng {stats['month']}.\n"
            f"Khi đạt {self.config.quota.economy_threshold_pct}%, bot sẽ tự động "
            "chuyển sang chế độ tiết kiệm (chỉ gửi cảnh báo critical & tăng gấp đôi cooldown).",
            alert_level="warning",
        )
        await self.client.send_message(
            chat_id=chat_id, text=warn_text, text_styles=warn_styles
        )

    async def _on_camera_health_change(
        self,
        adapter: CameraAdapter,
        is_online: bool,
        error_msg: str,
        media: CapturedMedia | None,
    ) -> None:
        targets = list(self.config.security.allowed_chat_ids)
        if not targets:
            return
        ts = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
        if is_online:
            title = f"✅ Camera đã hoạt động lại: {adapter.config.name}"
            body = f"ID: {adapter.config.id}\nThời gian: {ts}"
            text, styles = build_alert_message(title, body, alert_level="ok")
            for target in targets:
                if media is not None:
                    await self._send_photo_counted(
                        target,
                        media.data,
                        media.filename,
                        caption=f"{title}\n{body}",
                    )
                else:
                    await self._send_text(target, text, text_styles=styles)
        else:
            title = f"🚨 Camera MẤT KẾT NỐI: {adapter.config.name}"
            body = f"ID: {adapter.config.id}\nLỗi: {error_msg}\nThời gian: {ts}"
            text, styles = build_alert_message(title, body, alert_level="critical")
            for target in targets:
                await self._send_text(target, text, text_styles=styles)

    async def handle_raw_update(self, item: dict[str, Any]) -> None:
        """Deduplicate, authorize, parse, and dispatch an incoming Zalo update."""
        parsed = parse_incoming_message(item, bot_name=self.bot_name or None)
        if not parsed:
            return

        dedup_key = parsed["message_id"] or (
            f"{parsed['chat_id']}:{parsed.get('date') or ''}:{parsed['text']}"
        )
        if dedup_key in self._seen_ids:
            return
        self._seen_ids.append(dedup_key)

        chat_id = parsed["chat_id"]
        command = parsed["command"]
        args = parsed["args"]
        from_id = parsed["from_id"]

        if command == "/id" and (
            self.config.security.discovery_mode or self._is_chat_allowed(chat_id)
        ):
            await self._send_text(
                chat_id,
                f"Chat ID: {chat_id}\n"
                f"Loại chat: {parsed['chat_type'] or 'UNKNOWN'}\n"
                f"User ID của bạn: {from_id or 'N/A'}",
            )
            return

        if not self._is_chat_allowed(chat_id):
            _LOGGER.warning(
                "Ignored message from unauthorized chat_id=%s (from=%s)",
                chat_id,
                from_id,
            )
            return

        if not command:
            return

        if command in ("/help", "/start"):
            await self._cmd_help(chat_id)
        elif command in ("/cams", "/list"):
            await self._cmd_cams(chat_id)
        elif command in ("/cam", "/snap"):
            await self._cmd_cam(chat_id, args)
        elif command == "/all":
            await self._cmd_all(chat_id, args)
        elif command in ("/hoi", "/ask"):
            await self._cmd_ask(chat_id, args)
        elif command == "/clip":
            await self._cmd_clip(chat_id, args)
        elif command == "/status":
            await self._cmd_status(chat_id)
        elif command == "/arm":
            await self._cmd_arm(chat_id, from_id, args)
        elif command == "/disarm":
            await self._cmd_disarm(chat_id, from_id)
        elif command == "/mute":
            await self._cmd_mute(chat_id, from_id, args)
        elif command == "/unmute":
            await self._cmd_unmute(chat_id, from_id)
        else:
            adapter = self.cameras.resolve(command)
            if adapter is not None:
                await self._send_camera_snapshot(chat_id, adapter)
            else:
                await self._send_text(
                    chat_id,
                    f"Không nhận diện được lệnh '{command}'. Gõ /help để xem hướng dẫn.",
                )

    async def _cmd_help(self, chat_id: str) -> None:
        cams = self.cameras.list_cameras()
        alias_hint = f" (vd: /{cams[0].config.id})" if cams else ""
        text = (
            "Hướng dẫn lệnh Camera Bot Group (v2.1):\n"
            "/cams - Liệt kê toàn bộ camera đang bật\n"
            f"/cam <tên> - Chụp nhanh 1 camera{alias_hint}\n"
            "/all - Chụp ảnh lưới tất cả camera (tiết kiệm quota); /all full để gửi ảnh lẻ\n"
            "/hoi <tên> <câu hỏi> - Hỏi AI Vision về ảnh camera\n"
            "/clip <tên> [giây] - Quay đoạn video ngắn MP4 (RTSP)\n"
            "/arm [auto] - Bật cảnh báo an ninh (hoặc theo lịch trình)\n"
            "/disarm - Tạm tắt cảnh báo an ninh thủ công\n"
            "/mute [phút] - Tạm tắt cảnh báo nhóm (mặc định 30 phút)\n"
            "/unmute - Bật lại cảnh báo nhóm\n"
            "/status - Xem trạng thái bot, sức khỏe camera & quota tháng\n"
            "/id - Xem Chat ID nhóm & User ID\n"
            "Mẹo: Trong nhóm hãy @tên_bot /all hoặc Reply tin nhắn của bot."
        )
        await self._send_text(chat_id, text)

    async def _cmd_cams(self, chat_id: str) -> None:
        cams = self.cameras.list_cameras()
        if not cams:
            await self._send_text(chat_id, "Chưa có camera nào được cấu hình.")
            return
        lines = ["Danh sách Camera đang hoạt động:"]
        health = self.monitor.summary() if self.monitor else {}
        for adapter in cams:
            cfg = adapter.config
            alias_str = f" [{', '.join(cfg.aliases)}]" if cfg.aliases else ""
            status_tag = ""
            if cfg.id in health:
                status_tag = " 🟢" if health[cfg.id]["online"] else " 🔴 OFFLINE"
            lines.append(f"- /{cfg.id}: {cfg.name} ({cfg.type}){alias_str}{status_tag}")
        await self._send_text(chat_id, "\n".join(lines))

    async def _cmd_cam(self, chat_id: str, args: str) -> None:
        target = args.strip()
        if not target:
            cams = self.cameras.list_cameras()
            if not cams:
                await self._send_text(chat_id, "Chưa có camera nào được cấu hình.")
                return
            await self._send_camera_snapshot(chat_id, cams[0])
            return

        adapter = self.cameras.resolve(target)
        if adapter is None:
            await self._send_text(
                chat_id,
                f"Không tìm thấy camera '{target}'. Dùng /cams để xem danh sách.",
            )
            return
        await self._send_camera_snapshot(chat_id, adapter)

    async def _send_camera_snapshot(
        self, chat_id: str, adapter: CameraAdapter
    ) -> None:
        await self.client.try_send_chat_action(chat_id, "typing")
        try:
            media = await adapter.capture_snapshot()
        except CameraError as err:
            await self._send_text(
                chat_id, f"Lỗi chụp camera {adapter.config.name}: {err}"
            )
            return

        ts = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
        data = media.data
        filename = media.filename
        if self.config.collage.stamp_overlay:
            try:
                data = await asyncio.to_thread(
                    annotate_snapshot,
                    data,
                    label=media.camera_name,
                    timestamp_text=ts,
                    max_dimension=self.config.collage.max_dimension,
                    jpeg_quality=self.config.collage.jpeg_quality,
                )
                filename = f"{media.camera_id}.jpg"
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Snapshot annotation skipped: %s", err)

        caption = f"📷 {media.camera_name} ({media.camera_id})\nThời gian: {ts}"
        await self._send_photo_counted(chat_id, data, filename, caption=caption)

    async def _cmd_all(self, chat_id: str, args: str = "") -> None:
        cams = self.cameras.list_cameras()
        if not cams:
            await self._send_text(chat_id, "Chưa có camera nào được cấu hình.")
            return

        await self.client.try_send_chat_action(chat_id, "typing")
        results = await self.cameras.capture_all(max_concurrency=4)
        ts = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
        send_full = args.strip().lower() in ("full", "raw", "le")

        if self.config.collage.enabled and not send_full and len(results) >= 1:
            tiles: list[tuple[str, bytes | None]] = []
            offline_names: list[str] = []
            for adapter, outcome in results:
                if isinstance(outcome, Exception):
                    tiles.append((adapter.config.name, None))
                    offline_names.append(adapter.config.name)
                else:
                    tiles.append((adapter.config.name, outcome.data))

            collage_bytes = await asyncio.to_thread(
                compose_collage,
                tiles,
                tile_width=self.config.collage.tile_width,
                tile_height=self.config.collage.tile_height,
                timestamp_text=ts if self.config.collage.stamp_overlay else None,
                jpeg_quality=self.config.collage.jpeg_quality,
            )
            caption = (
                f"📸 Tổng quan {len(tiles)} camera ({len(tiles) - len(offline_names)} online)\n"
                f"Thời gian: {ts}"
            )
            if offline_names:
                caption += f"\nOffline: {', '.join(offline_names)}"
            await self._send_photo_counted(
                chat_id, collage_bytes, "all_cameras.jpg", caption=caption
            )
            return

        errors: list[str] = []
        for adapter, outcome in results:
            if isinstance(outcome, Exception):
                errors.append(f"- {adapter.config.name}: {outcome}")
                continue
            caption = f"📷 {outcome.camera_name} ({outcome.camera_id})\nThời gian: {ts}"
            await self._send_photo_counted(
                chat_id, outcome.data, outcome.filename, caption=caption
            )

        if errors:
            await self._send_text(
                chat_id, "Một số camera không thể chụp:\n" + "\n".join(errors)
            )

    async def _cmd_ask(self, chat_id: str, args: str) -> None:
        if self.vision is None or not self.vision.is_ready:
            await self._send_text(
                chat_id,
                "AI Vision chưa được bật. Hãy cấu hình mục `vision` (ví dụ GEMINI_API_KEY) trong config.yaml.",
            )
            return

        cleaned = args.strip()
        if not cleaned:
            await self._send_text(
                chat_id, "Cú pháp: /hoi <tên_camera> <câu hỏi>\nVí dụ: /hoi cong Có ai đứng trước cổng không?"
            )
            return

        cams = self.cameras.list_cameras()
        if not cams:
            await self._send_text(chat_id, "Chưa có camera nào được cấu hình.")
            return

        parts = cleaned.split(None, 1)
        maybe_cam = self.cameras.resolve(parts[0])
        if maybe_cam is not None:
            adapter = maybe_cam
            question = parts[1].strip() if len(parts) > 1 else "Mô tả những gì đang thấy trong ảnh."
        else:
            adapter = cams[0]
            question = cleaned

        await self.client.try_send_chat_action(chat_id, "typing")
        try:
            media = await adapter.capture_snapshot()
        except CameraError as err:
            await self._send_text(
                chat_id, f"Lỗi chụp camera {adapter.config.name}: {err}"
            )
            return

        mime, filename = detect_image_mime(media.data, media.filename)
        try:
            answer = await self.vision.ask_image(
                media.data, mime, question, camera_name=adapter.config.name
            )
        except VisionError as err:
            await self._send_text(chat_id, f"Lỗi phân tích AI Vision: {err}")
            return

        caption = f"🤖 [{adapter.config.name}] {question}\n{answer}"
        await self._send_photo_counted(chat_id, media.data, filename, caption=caption)

    async def _cmd_clip(self, chat_id: str, args: str) -> None:
        parts = args.split()
        if not parts:
            await self._send_text(chat_id, "Cú pháp: /clip <tên_camera> [số_giây]")
            return

        cam_query = parts[0]
        duration: int | None = None
        if len(parts) > 1:
            try:
                duration = max(1, min(60, int(parts[1])))
            except ValueError:
                await self._send_text(
                    chat_id, "Số giây quay clip phải là số nguyên (1-60)."
                )
                return

        adapter = self.cameras.resolve(cam_query)
        if adapter is None:
            await self._send_text(
                chat_id,
                f"Không tìm thấy camera '{cam_query}'. Dùng /cams để xem danh sách.",
            )
            return

        await self.client.try_send_chat_action(chat_id, "typing")
        try:
            clip = await adapter.capture_clip(duration=duration)
        except CameraError as err:
            await self._send_text(
                chat_id, f"Lỗi quay clip {adapter.config.name}: {err}"
            )
            return

        dur_label = duration or adapter.config.clip_duration
        await self.client.send_file(
            chat_id=chat_id,
            file_bytes=clip.data,
            file_name=clip.filename,
            caption=f"🎬 Clip {clip.camera_name} ({dur_label}s)",
        )
        self.gate.record_sent("file")
        await self._maybe_warn_quota(chat_id)

    async def _cmd_arm(self, chat_id: str, from_id: str, args: str) -> None:
        if not self._is_admin(from_id):
            await self._send_text(chat_id, "Chỉ quản trị viên mới có thể dùng /arm.")
            return
        mode = "auto" if args.strip().lower() == "auto" else "armed"
        self.gate.set_arm_mode(mode)
        _, desc = self.gate.is_armed()
        await self._send_text(chat_id, f"Đã chuyển chế độ cảnh báo: {desc}.")

    async def _cmd_disarm(self, chat_id: str, from_id: str) -> None:
        if not self._is_admin(from_id):
            await self._send_text(chat_id, "Chỉ quản trị viên mới có thể dùng /disarm.")
            return
        self.gate.set_arm_mode("disarmed")
        await self._send_text(
            chat_id, "Đã tạm tắt cảnh báo an ninh (dùng /arm hoặc /arm auto để bật lại)."
        )

    async def _cmd_status(self, chat_id: str) -> None:
        stats = self.gate.snapshot_stats()
        mute_rem = self.gate.muted_remaining(chat_id)
        mute_text = (
            f"Đang tạm tắt ({int(mute_rem)}s còn lại)" if mute_rem > 0 else "Đang bật"
        )
        quota_line = (
            f"{stats['monthly_total']}/{stats['monthly_limit']} ({stats['quota_usage_pct']}%)"
            if stats["monthly_limit"]
            else f"{stats['monthly_total']} (không giới hạn)"
        )
        health_line = ""
        if self.monitor:
            hsum = self.monitor.summary()
            online_cnt = sum(1 for v in hsum.values() if v["online"])
            health_line = f"\n- Sức khỏe camera: {online_cnt}/{len(hsum)} online"

        text = (
            f"Trạng thái Zalo Camera Bot v2.1 ({self.bot_name or self.bot_id})\n"
            f"- Chế độ nhận tin: {self.config.bot.mode}\n"
            f"- An ninh / Lịch trình: {stats['arm_desc']}\n"
            f"- Camera đang bật: {len(self.cameras.list_cameras())}{health_line}\n"
            f"- Cảnh báo nhóm này: {mute_text}\n"
            f"- AI Vision: {'Bật (' + self.config.vision.model + ')' if self.vision and self.vision.is_ready else 'Tắt'}\n"
            f"- Uptime: {stats['uptime_seconds']}s\n"
            f"- Quota tháng {stats['month']}: {quota_line}\n"
            f"- Chi tiết gửi: {stats['messages_sent']} text / {stats['photos_sent']} ảnh / {stats['files_sent']} file\n"
            f"- Đã chặn spam (cooldown/mute/quota/schedule): {stats['alerts_suppressed']}"
        )
        await self._send_text(chat_id, text)

    async def _cmd_mute(self, chat_id: str, from_id: str, args: str) -> None:
        if not self._is_admin(from_id):
            await self._send_text(chat_id, "Chỉ quản trị viên mới có thể dùng /mute.")
            return
        minutes = 30.0
        if args.strip():
            try:
                minutes = max(1.0, min(1440.0, float(args.strip())))
            except ValueError:
                await self._send_text(chat_id, "Số phút không hợp lệ. Ví dụ: /mute 30")
                return
        self.gate.mute(chat_id, minutes)
        await self._send_text(
            chat_id, f"Đã tạm tắt cảnh báo chuyển động trong {int(minutes)} phút."
        )

    async def _cmd_unmute(self, chat_id: str, from_id: str) -> None:
        if not self._is_admin(from_id):
            await self._send_text(
                chat_id, "Chỉ quản trị viên mới có thể dùng /unmute."
            )
            return
        was_muted = self.gate.unmute(chat_id)
        if was_muted:
            await self._send_text(chat_id, "Đã bật lại cảnh báo chuyển động cho nhóm.")
        else:
            await self._send_text(chat_id, "Nhóm hiện không ở chế độ tạm tắt.")

    async def send_motion_alert(
        self,
        *,
        camera_id: str,
        title: str = "🚨 Cảnh báo chuyển động",
        message: str = "",
        level: str = "warning",
        chat_ids: list[str] | None = None,
        image_bytes: bytes | None = None,
        image_filename: str = "alert.jpg",
        event_id: str | None = None,
        boxes: list[dict[str, Any]] | None = None,
        include_snapshot: bool = True,
        include_clip: bool = False,
        clip_seconds: int | None = None,
        cooldown_override: int | None = None,
    ) -> dict[str, Any]:
        """Dispatch a motion/event alert with schedule, quota, overlay, and AI Vision."""
        targets = chat_ids or list(self.config.security.allowed_chat_ids)
        if not targets:
            return {"ok": False, "error": "no_target_chat_ids", "results": []}

        adapter = self.cameras.resolve(camera_id)
        cam_label = adapter.config.name if adapter else camera_id

        allowed_targets: list[str] = []
        results: list[dict[str, Any]] = []
        for target in targets:
            allowed, reason, rem = self.gate.check_alert(
                target,
                camera_id,
                level=level,
                cooldown_override=cooldown_override,
            )
            if not allowed:
                results.append(
                    {
                        "chat_id": target,
                        "sent": False,
                        "reason": reason,
                        "remaining_seconds": round(rem, 1),
                    }
                )
            else:
                allowed_targets.append(target)

        if not allowed_targets:
            return {"ok": True, "sent_count": 0, "results": results}

        photo_data = image_bytes
        photo_name = image_filename
        if photo_data is None and include_snapshot and adapter is not None:
            try:
                media = await adapter.capture_snapshot(event_id=event_id)
                photo_data = media.data
                photo_name = media.filename
            except CameraError as err:
                _LOGGER.warning("Alert snapshot failed for '%s': %s", camera_id, err)

        ai_description = ""
        if (
            photo_data is not None
            and self.vision is not None
            and self.vision.is_ready
            and (
                self.config.vision.describe_alerts
                or self.config.vision.filter_false_alarms
            )
        ):
            mime, _ = detect_image_mime(photo_data, photo_name)
            try:
                should_send, desc = await self.vision.analyze_alert(
                    photo_data,
                    mime,
                    camera_name=cam_label,
                    filter_false_alarms=self.config.vision.filter_false_alarms,
                )
                if not should_send:
                    self.gate.alerts_suppressed = self.gate.alerts_suppressed + 1
                    return {
                        "ok": True,
                        "sent_count": 0,
                        "filtered_by_ai": True,
                        "reason": desc,
                        "results": [
                            {"chat_id": t, "sent": False, "reason": "ai_false_alarm"}
                            for t in allowed_targets
                        ],
                    }
                ai_description = desc
            except VisionError as err:
                _LOGGER.warning("AI alert analysis failed (continuing): %s", err)

        ts = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
        if photo_data is not None and (boxes or self.config.collage.stamp_overlay):
            try:
                photo_data = await asyncio.to_thread(
                    annotate_snapshot,
                    photo_data,
                    label=cam_label,
                    timestamp_text=ts,
                    boxes=boxes,
                    max_dimension=self.config.collage.max_dimension,
                    jpeg_quality=self.config.collage.jpeg_quality,
                )
                photo_name = f"{camera_id}.jpg"
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Alert annotation skipped: %s", err)

        body = message.strip() or f"Phát hiện chuyển động tại camera {cam_label}."
        if ai_description:
            body = f"{body}\nAI: {ai_description}"
        full_caption = f"{title}\n{body}\nThời gian: {ts}"
        styled_text, text_styles = build_alert_message(
            title, f"{body}\nThời gian: {ts}", alert_level=level
        )

        clip_media = None
        if include_clip and adapter is not None:
            try:
                clip_media = await adapter.capture_clip(
                    duration=clip_seconds, event_id=event_id
                )
            except CameraError as err:
                _LOGGER.warning("Alert clip failed for '%s': %s", camera_id, err)

        sent_count = 0
        for target in allowed_targets:
            if photo_data is not None:
                await self._send_photo_counted(
                    target, photo_data, photo_name, caption=full_caption
                )
            else:
                await self._send_text(target, styled_text, text_styles=text_styles)

            if clip_media is not None:
                await self.client.send_file(
                    chat_id=target,
                    file_bytes=clip_media.data,
                    file_name=clip_media.filename,
                    caption=f"🎬 Clip sự kiện: {cam_label}",
                )
                self.gate.record_sent("file")
                await self._maybe_warn_quota(target)

            sent_count += 1
            results.append({"chat_id": target, "sent": True})

        return {"ok": True, "sent_count": sent_count, "results": results}
