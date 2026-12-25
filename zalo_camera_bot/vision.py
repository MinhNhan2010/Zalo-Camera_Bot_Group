"""AI Vision analyzer using OpenAI-compatible multimodal endpoints (Gemini, OpenAI, Ollama)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)


class VisionError(Exception):
    """Raised when AI Vision analysis fails."""


@dataclass(slots=True)
class VisionConfig:
    """Configuration for optional AI Vision event description and /hoi Q&A."""

    enabled: bool = False
    api_key: str = ""
    base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    model: str = "gemini-3.6-flash"
    describe_alerts: bool = False
    filter_false_alarms: bool = False
    timeout: int = 20


class VisionAnalyzer:
    """Multimodal image analyzer compatible with Gemini 3.6 Flash, OpenAI, and Ollama."""

    def __init__(self, session: aiohttp.ClientSession, config: VisionConfig) -> None:
        self._session = session
        self.config = config

    @property
    def is_ready(self) -> bool:
        return bool(self.config.enabled and self.config.base_url)

    async def _call_chat_completions(
        self, image_bytes: bytes, mime_type: str, prompt: str
    ) -> str:
        if not self.config.base_url:
            raise VisionError("AI Vision base_url is not configured.")

        endpoint = self.config.base_url.rstrip("/") + "/chat/completions"
        b64_img = base64.b64encode(image_bytes).decode("ascii")
        # Omit deprecated sampling parameters (temperature, top_p, top_k) for Gemini 3.6 Flash compatibility.
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime_type};base64,{b64_img}"},
                        },
                    ],
                }
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        try:
            async with asyncio.timeout(self.config.timeout):
                async with self._session.post(
                    endpoint, json=payload, headers=headers
                ) as resp:
                    if resp.status >= 400:
                        body = await resp.text()
                        raise VisionError(
                            f"Vision API HTTP {resp.status}: {body[:240]}"
                        )
                    data = await resp.json(content_type=None)
        except VisionError:
            raise
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise VisionError(f"Vision API request failed: {err}") from err

        try:
            choices = data["choices"]
            content = choices[0]["message"]["content"]
            if isinstance(content, list):
                text = "".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict)
                )
            else:
                text = str(content)
            cleaned = text.strip()
            if not cleaned:
                raise VisionError("Vision API returned an empty response.")
            return cleaned
        except (KeyError, IndexError, TypeError) as err:
            raise VisionError(f"Unexpected Vision API response format: {err}") from err

    async def ask_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        question: str,
        camera_name: str = "",
    ) -> str:
        """Answer a user's Vietnamese question about a camera snapshot."""
        cam_ctx = f" từ camera '{camera_name}'" if camera_name else ""
        prompt = (
            f"Bạn là trợ lý camera an ninh gia đình. Quan sát ảnh{cam_ctx} và trả lời "
            f"ngắn gọn, rõ ràng, chính xác bằng tiếng Việt (tối đa 3 câu).\n"
            f"Câu hỏi: {question.strip()}"
        )
        return await self._call_chat_completions(image_bytes, mime_type, prompt)

    async def analyze_alert(
        self,
        image_bytes: bytes,
        mime_type: str,
        camera_name: str = "",
        *,
        filter_false_alarms: bool | None = None,
    ) -> tuple[bool, str]:
        """Analyze a motion alert image; returns (should_send, description_vi)."""
        do_filter = (
            self.config.filter_false_alarms
            if filter_false_alarms is None
            else filter_false_alarms
        )
        cam_ctx = f" tại camera '{camera_name}'" if camera_name else ""
        if do_filter:
            prompt = (
                f"Phân tích ảnh cảnh báo chuyển động{cam_ctx}. "
                "Nếu KHÔNG có người, xe cộ, hành vi đáng ngờ hoặc rủi ro an ninh "
                "(ví dụ chỉ là cảnh trống, cây rung gió, mưa, côn trùng, bóng đèn xe lướt qua), "
                "hãy bắt đầu đúng bằng `IGNORE:` kèm lý do ngắn bằng tiếng Việt. "
                "Nếu CÓ đối tượng hoặc dấu hiệu đáng chú ý, hãy bắt đầu đúng bằng `ALERT:` "
                "kèm mô tả 1-2 câu tiếng Việt tự nhiên (ai/cái gì, mặc gì, đang làm gì)."
            )
        else:
            prompt = (
                f"Mô tả ngắn gọn (1-2 câu) bằng tiếng Việt những đối tượng đáng chú ý "
                f"(người, phương tiện, bưu phẩm, hành động) trong ảnh cảnh báo{cam_ctx}."
            )

        raw = await self._call_chat_completions(image_bytes, mime_type, prompt)
        upper = raw.upper()
        if do_filter and upper.startswith("IGNORE:"):
            return False, raw.split(":", 1)[1].strip()
        if upper.startswith("ALERT:"):
            return True, raw.split(":", 1)[1].strip()
        return True, raw
