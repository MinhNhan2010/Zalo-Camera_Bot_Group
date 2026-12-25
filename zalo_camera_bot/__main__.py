"""CLI entrypoint for running Zalo Camera Bot Group standalone."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

import aiohttp

from .bot_app import ZaloCameraBotApp
from .cameras import CameraRegistry
from .config import load_config
from .server import create_web_app
from .vision import VisionAnalyzer
from .zalo_api import (
    ZaloBotApiClient,
    ZaloBotError,
    extract_chat_id_from_update,
)

_LOGGER = logging.getLogger("zalo_camera_bot")


async def _detect_chat_id(token: str, timeout: int) -> int:
    async with aiohttp.ClientSession() as session:
        client = ZaloBotApiClient(session, token)
        try:
            me = await client.get_me()
            print(
                f"Bot connected: {me.get('account_name')} (id={me.get('id')}, can_join_groups={me.get('can_join_groups')})"
            )
            print(
                f"Hãy @tag tên bot hoặc Reply tin nhắn của bot trong nhóm Zalo trong vòng {timeout}s..."
            )
            updates = await client.get_updates(timeout=timeout)
            chat_id = extract_chat_id_from_update(updates)
            if not chat_id:
                print("Không tìm thấy chat_id. Vui lòng thử lại hoặc kiểm tra webhook.")
                return 1
            print(f"Detected chat_id: {chat_id}")
            return 0
        except ZaloBotError as err:
            print(f"Lỗi: {err}", file=sys.stderr)
            return 1


async def _run_service(config_path: str | None) -> int:
    config = load_config(config_path)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async with aiohttp.ClientSession() as session:
        client = ZaloBotApiClient(
            session, config.bot.token, base_url=config.bot.api_base_url
        )
        registry = CameraRegistry.from_configs(session, config.cameras)
        vision = VisionAnalyzer(session, config.vision) if config.vision.enabled else None
        bot_app = ZaloCameraBotApp(config, client, registry, vision=vision)
        web_app = create_web_app(bot_app)

        runner = aiohttp.web.AppRunner(web_app)
        await runner.setup()
        site = aiohttp.web.TCPSite(
            runner, host=config.server.host, port=config.server.port
        )
        await site.start()
        _LOGGER.info(
            "HTTP server listening on http://%s:%s (health: /health, alert: /api/alert, frigate: /api/frigate, webhook: %s)",
            config.server.host,
            config.server.port,
            config.bot.webhook_path,
        )

        await bot_app.start()
        try:
            await stop_event.wait()
        finally:
            _LOGGER.info("Shutting down Zalo Camera Bot...")
            await bot_app.stop()
            await runner.cleanup()

    return 0


def main(argv: list[str] | None = None) -> None:
    """Parse CLI arguments and launch the bot or chat ID detector."""
    parser = argparse.ArgumentParser(description="Zalo Camera Bot Group service")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to YAML config file (optional; falls back to env vars)",
    )
    parser.add_argument(
        "--detect-chat-id",
        action="store_true",
        help="Wait for a group message via getUpdates and print its chat_id",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Zalo Bot Token (used with --detect-chat-id; overrides ZALO_BOT_TOKEN)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=25,
        help="Polling timeout in seconds for --detect-chat-id",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.detect_chat_id:
        token = args.token or os.environ.get("ZALO_BOT_TOKEN", "")
        if not token:
            parser.error("--token or ZALO_BOT_TOKEN is required for --detect-chat-id")
        raise SystemExit(asyncio.run(_detect_chat_id(token, args.timeout)))

    config_path = args.config
    if config_path is None and os.path.isfile("config.yaml"):
        config_path = "config.yaml"

    raise SystemExit(asyncio.run(_run_service(config_path)))


if __name__ == "__main__":
    main()
