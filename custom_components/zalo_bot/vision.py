"""Self-contained AI Vision helper for Home Assistant (Gemini / OpenAI / Ollama)."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import aiohttp

from .const import DEFAULT_VISION_BASE_URL, DEFAULT_VISION_MODEL


class VisionError(Exception):
    """Raised when AI Vision analysis fails."""


class VisionAnalyzer:
    """Multimodal image analyzer using OpenAI-compatible chat/completions endpoints."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        api_key: str,
        base_url: str = DEFAULT_VISION_BASE_URL,
        model: str = DEFAULT_VISION_MODEL,
        timeout: int = 20,
    ) -> None:
        self._session = session
        self.api_key = api_key.strip()
        self.base_url = (base_url or DEFAULT_VISION_BASE_URL).strip().rstrip("/")
        self.model = (model or DEFAULT_VISION_MODEL).strip()
        self.timeout = timeout

    async def ask_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        question: str,
        camera_name: str = "",
    ) -> str:
        """Answer a Vietnamese question about a Home Assistant camera snapshot."""
        if not self.base_url:
            raise VisionError("AI Vision base_url is not configured.")

        cam_ctx = f" từ camera '{camera_name}'" if camera_name else ""
        prompt = (
            f"Bạn là trợ lý camera an ninh gia đình. Quan sát ảnh{cam_ctx} và trả lời "
            f"ngắn gọn, rõ ràng, chính xác bằng tiếng Việt (tối đa 3 câu).\n"
            f"Câu hỏi: {question.strip()}"
        )
        b64_img = base64.b64encode(image_bytes).decode("ascii")
        # Omit deprecated sampling parameters (temperature, top_p, top_k) for Gemini 3.6 Flash.
        payload: dict[str, Any] = {
            "model": self.model,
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
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        endpoint = f"{self.base_url}/chat/completions"
        try:
            async with asyncio.timeout(self.timeout):
                async with self._session.post(
                    endpoint, json=payload, headers=headers
                ) as resp:
                    if resp.status >= 400:
                        body = await resp.text()
                        raise VisionError(f"Vision API HTTP {resp.status}: {body[:240]}")
                    data = await resp.json(content_type=None)
        except VisionError:
            raise
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise VisionError(f"Vision API request failed: {err}") from err

        try:
            content = data["choices"][0]["message"]["content"]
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
