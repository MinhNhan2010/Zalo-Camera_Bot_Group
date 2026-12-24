"""Standalone async API client for Zalo Bot Platform."""

from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

import aiohttp

API_BASE_URL = "https://bot-api.zaloplatforms.com"
DEFAULT_TIMEOUT = 15
MAX_TEXT_LENGTH = 2000
MAX_PHOTO_URL_BYTES = 2 * 1024 * 1024
MAX_PHOTO_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_FILE_URL_BYTES = 20 * 1024 * 1024
MAX_FILE_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_FILE_NAME_LENGTH = 255
SECRET_TOKEN_MIN_LEN = 8
SECRET_TOKEN_MAX_LEN = 256
WEBHOOK_SECRET_HEADER = "X-Bot-Api-Secret-Token"

ALLOWED_FILE_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".odt",
        ".ods",
        ".odp",
        ".rtf",
        ".txt",
        ".csv",
        ".zip",
        ".rar",
        ".7z",
        ".gz",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".mp3",
        ".m4a",
        ".aac",
        ".wav",
        ".mp4",
        ".mov",
    }
)

ALERT_COLOR_MAP: dict[str, str] = {
    "critical": "c_db342e",
    "warning": "c_f27806",
    "notice": "c_f7b503",
    "info": "c_15a85f",
    "ok": "c_15a85f",
}

_LEADING_MENTION_CMD_RE = re.compile(
    r"^@\S+(?:\s+(?!/)[^\s/]+){0,4}\s+(/\S+.*)$", re.DOTALL
)
_EXTENSION_MIME_FALLBACK = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}
_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


class ZaloBotError(Exception):
    """Base exception for Zalo Bot errors."""


class ZaloBotConnectionError(ZaloBotError):
    """Raised when connecting to Zalo Bot API fails."""


class ZaloBotAuthError(ZaloBotError):
    """Raised when the bot token is invalid or unauthorized."""


class ZaloBotApiError(ZaloBotError):
    """Raised when Zalo Bot API returns ok=false or an HTTP error."""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


def normalize_bot_token(bot_token: str) -> str:
    """Strip whitespace and accidental leading 'bot' prefix from a Bot Token."""
    token = bot_token.strip()
    if (
        token.startswith("bot")
        and ":" in token
        and token[3:].split(":", 1)[0].isdigit()
    ):
        token = token[3:]
    return token


def extract_bot_id(bot_token: str) -> str:
    """Extract numeric bot ID prefix from a Bot Token."""
    normalized = normalize_bot_token(bot_token)
    if ":" in normalized:
        return normalized.split(":", 1)[0]
    return normalized


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units as required by Zalo text_styles."""
    return len(text.encode("utf-16-le")) // 2


def build_alert_message(
    title: str | None,
    message: str,
    alert_level: str | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    """Build text and UTF-16 text_styles for a colored alert message."""
    level = (alert_level or "").strip().lower()
    color_code = ALERT_COLOR_MAP.get(level)

    if title and message:
        full_text = f"{title}\n{message}"
        header = title
    elif title:
        full_text = title
        header = title
    else:
        full_text = message
        header = message.split("\n", 1)[0]

    if not color_code or not header:
        return full_text, None

    styles = [
        {
            "start": 0,
            "len": utf16_len(header),
            "st": ["b", "f_18", color_code],
        }
    ]
    return full_text, styles


def is_public_https_url(url: str) -> bool:
    """Return True only for public HTTPS URLs on the default port (443)."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False

    if parsed.scheme.lower() != "https":
        return False
    if parsed.port not in (None, 443):
        return False

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False
    if hostname == "localhost" or hostname.endswith((".local", ".localhost", ".lan")):
        return False

    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return "." in hostname

    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def detect_image_mime(data: bytes, filename: str = "snapshot.jpg") -> tuple[str, str]:
    """Detect image MIME type and canonical extension from magic bytes or filename."""
    if data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        ext = Path(filename).suffix.lower()
        guessed = _EXTENSION_MIME_FALLBACK.get(ext) or mimetypes.guess_type(filename)[0]
        mime = guessed if guessed in _MIME_TO_EXT else "image/jpeg"

    target_ext = _MIME_TO_EXT[mime]
    stem = Path(filename).stem or "snapshot"
    current_ext = Path(filename).suffix.lower()
    if current_ext == target_ext or (mime == "image/jpeg" and current_ext == ".jpeg"):
        final_name = f"{stem}{current_ext}"
    else:
        final_name = f"{stem}{target_ext}"
    return mime, final_name


def validate_file_extension(filename: str) -> str:
    """Validate filename extension against Zalo sendFile allowlist."""
    cleaned = filename.strip()
    if not cleaned:
        raise ZaloBotApiError("File name must not be empty", error_code=432)
    ext = Path(cleaned).suffix.lower()
    if ext not in ALLOWED_FILE_EXTENSIONS:
        raise ZaloBotApiError(
            f"Unsupported file extension '{ext or '(none)'}' for Zalo sendFile",
            error_code=432,
        )
    if len(cleaned) > MAX_FILE_NAME_LENGTH:
        stem = Path(cleaned).stem[: MAX_FILE_NAME_LENGTH - len(ext)]
        cleaned = f"{stem}{ext}"
    return cleaned


def split_message(text: str, limit: int = MAX_TEXT_LENGTH) -> list[str]:
    """Split a message into chunks of at most `limit` characters."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, limit + 1)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return [c for c in chunks if c]


def normalize_updates(result: Any) -> list[dict[str, Any]]:
    """Normalize a `getUpdates` result payload into a list of update dicts."""
    if not result:
        return []
    if isinstance(result, dict) and isinstance(result.get("updates"), list):
        items = result["updates"]
    elif isinstance(result, list):
        items = result
    else:
        items = [result]
    return [item for item in items if isinstance(item, dict)]


def extract_chat_id_from_update(result: Any) -> str | None:
    """Extract `chat.id` from a `getUpdates` result payload."""
    for item in reversed(normalize_updates(result)):
        for container in (item.get("message"), item):
            if not isinstance(container, dict):
                continue
            chat = container.get("chat")
            if isinstance(chat, dict) and chat.get("id"):
                return str(chat["id"])
            if container.get("chat_id"):
                return str(container["chat_id"])
    return None


def parse_incoming_message(
    item: dict[str, Any], bot_name: str | None = None
) -> dict[str, Any] | None:
    """Parse a raw Zalo Bot update into a normalized message payload."""
    if not isinstance(item, dict):
        return None

    msg = item.get("message")
    container = msg if isinstance(msg, dict) else item
    raw_text = container.get("text")
    if not isinstance(raw_text, str):
        return None

    text = raw_text.strip()
    if not text:
        return None

    chat = container.get("chat") if isinstance(container.get("chat"), dict) else {}
    sender = container.get("from") if isinstance(container.get("from"), dict) else {}

    chat_id = chat.get("id") or container.get("chat_id")
    if not chat_id:
        return None

    chat_type = str(chat.get("chat_type") or "").upper()
    clean_text = text

    if bot_name:
        cleaned_bot = bot_name.strip().lstrip("@")
        if cleaned_bot:
            mention_re = re.compile(re.escape(f"@{cleaned_bot}"), re.IGNORECASE)
            clean_text = mention_re.sub(" ", clean_text)
            clean_text = re.sub(r"\s+", " ", clean_text).strip()

    if clean_text.startswith("@"):
        match = _LEADING_MENTION_CMD_RE.match(clean_text)
        if match:
            clean_text = match.group(1).strip()

    command = ""
    args = ""
    if clean_text.startswith("/"):
        parts = clean_text.split(None, 1)
        command = parts[0].split("@", 1)[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
        if bot_name:
            cleaned_bot = bot_name.strip().lstrip("@")
            if cleaned_bot:
                trailing_re = re.compile(
                    rf"(?:\s+@{re.escape(cleaned_bot)})+$", re.IGNORECASE
                )
                args = trailing_re.sub("", args).strip()

    return {
        "event_name": str(item.get("event_name") or ""),
        "chat_id": str(chat_id),
        "chat_type": chat_type,
        "is_group": chat_type == "GROUP",
        "from_id": str(sender.get("id") or ""),
        "from_name": str(
            sender.get("display_name")
            or sender.get("name")
            or sender.get("username")
            or ""
        ),
        "message_id": str(container.get("message_id") or ""),
        "date": container.get("date"),
        "text": text,
        "clean_text": clean_text,
        "command": command,
        "args": args,
        "raw": item,
    }


def _describe_file_error(error_code: int | None, description: str) -> str:
    if error_code == 424:
        return f"Invalid photo (HTTP/API 424): {description}"
    if error_code == 431:
        return f"Invalid file_url (API 431): {description}"
    if error_code == 432:
        return f"Unsupported file format (API 432): {description}"
    if error_code == 433:
        return f"File exceeds size limit (API 433): {description}"
    return description


class ZaloBotApiClient:
    """Async client for Zalo Bot Platform HTTP API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        bot_token: str,
        base_url: str = API_BASE_URL,
    ) -> None:
        self._session = session
        self._bot_token = normalize_bot_token(bot_token)
        self._base_url = base_url.rstrip("/")

    @property
    def bot_id(self) -> str:
        """Return numeric bot ID extracted from the bot token."""
        return extract_bot_id(self._bot_token)

    def _endpoint(self, method: str) -> str:
        return f"{self._base_url}/bot{self._bot_token}/{method}"

    async def _parse_json_response(
        self, method: str, resp: aiohttp.ClientResponse
    ) -> Any:
        if resp.status in (401, 403):
            raise ZaloBotAuthError("Invalid or unauthorized Zalo Bot token")
        try:
            data = await resp.json(content_type=None)
        except (aiohttp.ContentTypeError, ValueError) as err:
            if resp.status >= 400:
                raise ZaloBotApiError(
                    f"HTTP {resp.status} from Zalo Bot API ({method})",
                    error_code=resp.status,
                ) from err
            raise ZaloBotApiError(
                f"Invalid JSON response from Zalo Bot API ({method}): {err}"
            ) from err

        if not isinstance(data, dict):
            raise ZaloBotApiError(f"Unexpected response format from Zalo Bot ({method})")

        if not data.get("ok", False):
            error_code = data.get("error_code")
            raw_desc = data.get("description") or f"API error on {method}"
            if method == "getUpdates" and error_code == 408:
                return None
            if error_code in (401, 403):
                raise ZaloBotAuthError(raw_desc)
            raise ZaloBotApiError(
                _describe_file_error(error_code, raw_desc),
                error_code=error_code,
            )

        return data.get("result")

    async def _post_json(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> Any:
        url = self._endpoint(method)
        try:
            async with asyncio.timeout(timeout):
                async with self._session.post(url, json=payload or {}) as resp:
                    return await self._parse_json_response(method, resp)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise ZaloBotConnectionError(
                f"Failed to connect to Zalo Bot API ({method}): {err}"
            ) from err

    async def _post_form(
        self,
        method: str,
        form: aiohttp.FormData,
        timeout: int = DEFAULT_TIMEOUT * 2,
    ) -> Any:
        url = self._endpoint(method)
        try:
            async with asyncio.timeout(timeout):
                async with self._session.post(url, data=form) as resp:
                    return await self._parse_json_response(method, resp)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise ZaloBotConnectionError(
                f"Failed to upload media to Zalo Bot API ({method}): {err}"
            ) from err

    async def _download_bytes(
        self,
        url: str,
        max_bytes: int,
        *,
        ssl_verify: bool = True,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> bytes:
        try:
            async with asyncio.timeout(timeout):
                async with self._session.get(url, ssl=ssl_verify) as resp:
                    if resp.status >= 400:
                        raise ZaloBotApiError(
                            f"Failed to download media from {url}: HTTP {resp.status}",
                            error_code=resp.status,
                        )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ZaloBotApiError(
                                f"Downloaded media exceeds {max_bytes // (1024 * 1024)}MB limit",
                                error_code=433,
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise ZaloBotConnectionError(
                f"Failed to download media from {url}: {err}"
            ) from err

    async def get_me(self) -> dict[str, Any]:
        """Validate bot token and return bot profile."""
        try:
            result = await self._post_json("getMe")
        except ZaloBotApiError as err:
            if err.error_code in (400, 404):
                raise ZaloBotAuthError(str(err)) from err
            raise
        return result if isinstance(result, dict) else {}

    async def get_updates(
        self, timeout: int = 25, offset: int | None = None
    ) -> Any:
        """Fetch recent updates using long polling."""
        payload: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        return await self._post_json(
            "getUpdates", payload=payload, timeout=timeout + 10
        )

    async def send_message(
        self,
        chat_id: str,
        text: str,
        parse_mode: str | None = None,
        text_styles: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Send a text message, splitting at 2000 chars and honoring style exclusivity."""
        chunks = split_message(text, MAX_TEXT_LENGTH)
        if not chunks:
            raise ValueError("Message text must not be empty")

        results: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": str(chat_id),
                "text": chunk,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            elif text_styles and idx == 0:
                payload["text_styles"] = text_styles
            result = await self._post_json("sendMessage", payload=payload)
            if isinstance(result, dict):
                results.append(result)
        return results

    async def send_photo(
        self,
        chat_id: str,
        photo: str | None = None,
        *,
        photo_bytes: bytes | None = None,
        filename: str = "snapshot.jpg",
        caption: str | None = None,
        force_upload: bool = False,
        ssl_verify: bool = True,
    ) -> dict[str, Any]:
        """Send a photo via public HTTPS URL or multipart/form-data upload."""
        if (photo is None) == (photo_bytes is None):
            raise ZaloBotApiError("Provide exactly one of 'photo' or 'photo_bytes'")

        trimmed_caption = caption[:MAX_TEXT_LENGTH] if caption else None

        if photo_bytes is None and photo is not None:
            if photo.startswith(("http://", "https://")):
                if not force_upload and is_public_https_url(photo):
                    payload: dict[str, Any] = {
                        "chat_id": str(chat_id),
                        "photo": photo,
                    }
                    if trimmed_caption:
                        payload["caption"] = trimmed_caption
                    result = await self._post_json("sendPhoto", payload=payload)
                    return result if isinstance(result, dict) else {}

                photo_bytes = await self._download_bytes(
                    photo, MAX_PHOTO_UPLOAD_BYTES, ssl_verify=ssl_verify
                )
                url_name = Path(urlparse(photo).path).name
                filename = url_name or filename
            else:
                file_path = Path(photo)
                if not file_path.is_file():
                    raise ZaloBotApiError(f"Photo file not found: {photo}")
                photo_bytes = await asyncio.to_thread(file_path.read_bytes)
                filename = file_path.name

        assert photo_bytes is not None
        if len(photo_bytes) > MAX_PHOTO_UPLOAD_BYTES:
            raise ZaloBotApiError(
                "Photo exceeds 10MB multipart upload limit", error_code=433
            )

        mime_type, final_name = detect_image_mime(photo_bytes, filename)
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if trimmed_caption:
            form.add_field("caption", trimmed_caption)
        form.add_field(
            "photo",
            photo_bytes,
            filename=final_name,
            content_type=mime_type,
        )
        result = await self._post_form("sendPhoto", form)
        return result if isinstance(result, dict) else {}

    async def send_file(
        self,
        chat_id: str,
        file_source: str | None = None,
        *,
        file_bytes: bytes | None = None,
        file_name: str | None = None,
        caption: str | None = None,
        force_upload: bool = False,
        ssl_verify: bool = True,
    ) -> dict[str, Any]:
        """Send a document or video file via public HTTPS URL or multipart upload."""
        if (file_source is None) == (file_bytes is None):
            raise ZaloBotApiError(
                "Provide exactly one of 'file_source' or 'file_bytes'"
            )

        trimmed_caption = caption[:MAX_TEXT_LENGTH] if caption else None

        if file_bytes is None and file_source is not None:
            if file_source.startswith(("http://", "https://")):
                url_name = Path(urlparse(file_source).path).name
                resolved_name = validate_file_extension(
                    file_name or url_name or "file.bin"
                )
                if not force_upload and is_public_https_url(file_source):
                    payload: dict[str, Any] = {
                        "chat_id": str(chat_id),
                        "file_url": file_source,
                        "file_name": resolved_name,
                    }
                    if trimmed_caption:
                        payload["caption"] = trimmed_caption
                    result = await self._post_json("sendFile", payload=payload)
                    return result if isinstance(result, dict) else {}

                file_bytes = await self._download_bytes(
                    file_source, MAX_FILE_UPLOAD_BYTES, ssl_verify=ssl_verify
                )
                file_name = resolved_name
            else:
                file_path = Path(file_source)
                if not file_path.is_file():
                    raise ZaloBotApiError(f"File not found: {file_source}")
                file_bytes = await asyncio.to_thread(file_path.read_bytes)
                file_name = validate_file_extension(file_name or file_path.name)
        else:
            file_name = validate_file_extension(file_name or "attachment.mp4")

        assert file_bytes is not None
        if len(file_bytes) > MAX_FILE_UPLOAD_BYTES:
            raise ZaloBotApiError(
                "File exceeds 50MB multipart upload limit", error_code=433
            )

        ext = Path(file_name).suffix.lower()
        mime_type = (
            _EXTENSION_MIME_FALLBACK.get(ext)
            or mimetypes.guess_type(file_name)[0]
            or "application/octet-stream"
        )
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("file_name", file_name)
        if trimmed_caption:
            form.add_field("caption", trimmed_caption)
        form.add_field(
            "file",
            file_bytes,
            filename=file_name,
            content_type=mime_type,
        )
        result = await self._post_form("sendFile", form, timeout=DEFAULT_TIMEOUT * 4)
        return result if isinstance(result, dict) else {}

    async def send_chat_action(
        self, chat_id: str, action: str = "typing"
    ) -> dict[str, Any]:
        """Send chat action indicator (e.g. typing, upload_photo)."""
        result = await self._post_json(
            "sendChatAction",
            payload={"chat_id": str(chat_id), "action": action},
        )
        return result if isinstance(result, dict) else {}

    async def try_send_chat_action(
        self, chat_id: str, action: str = "typing"
    ) -> None:
        """Best-effort chat action helper that never aborts the caller flow."""
        try:
            await self.send_chat_action(chat_id, action)
        except ZaloBotError:
            pass

    async def set_webhook(self, url: str, secret_token: str) -> dict[str, Any]:
        """Register an HTTPS webhook URL with a secret token (8-256 chars)."""
        cleaned_url = url.strip()
        if not cleaned_url.startswith("https://"):
            raise ZaloBotApiError("Webhook URL must use HTTPS")
        if not (SECRET_TOKEN_MIN_LEN <= len(secret_token) <= SECRET_TOKEN_MAX_LEN):
            raise ZaloBotApiError(
                f"Webhook secret_token must be {SECRET_TOKEN_MIN_LEN}-{SECRET_TOKEN_MAX_LEN} characters"
            )
        result = await self._post_json(
            "setWebhook",
            payload={"url": cleaned_url, "secret_token": secret_token},
        )
        return result if isinstance(result, dict) else {}

    async def delete_webhook(self) -> Any:
        """Remove configured webhook so long polling can be used."""
        return await self._post_json("deleteWebhook", payload={})

    async def get_webhook_info(self) -> dict[str, Any]:
        """Return current webhook configuration."""
        result = await self._post_json("getWebhookInfo", payload={})
        return result if isinstance(result, dict) else {}

    async def test_webhook(self) -> dict[str, Any]:
        """Ask Zalo Bot Platform to probe the currently configured webhook."""
        result = await self._post_json("testWebhook", payload={})
        return result if isinstance(result, dict) else {}
