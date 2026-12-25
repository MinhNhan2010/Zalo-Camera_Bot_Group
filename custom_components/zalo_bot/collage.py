"""Self-contained camera collage helper for Home Assistant (lazy Pillow import)."""

from __future__ import annotations

import io
import math
from pathlib import Path
import unicodedata

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

_BG_COLOR = (17, 24, 39)
_BANNER_COLOR = (0, 0, 0, 175)
_TEXT_COLOR = (255, 255, 255, 255)
_OFFLINE_BG = (69, 10, 10)
_OFFLINE_BORDER = (220, 38, 38)


def is_pillow_available() -> bool:
    """Return True if Pillow is installed in the Home Assistant environment."""
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


def _strip_accents(text: str) -> str:
    replaced = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFKD", replaced)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch)).encode(
        "ascii", "replace"
    ).decode("ascii")


def _auto_grid_cols(count: int) -> int:
    if count <= 1:
        return 1
    if count <= 4:
        return 2
    if count <= 9:
        return 3
    return 4


def compose_collage(
    tiles: list[tuple[str, bytes | None]],
    *,
    cols: int | None = None,
    tile_width: int = 640,
    tile_height: int = 360,
    timestamp_text: str | None = None,
    jpeg_quality: int = 85,
) -> bytes:
    """Compose multiple camera snapshots into one JPEG grid using lazy Pillow import."""
    if not tiles:
        raise ValueError("tiles must not be empty")

    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError as err:
        raise RuntimeError(
            "Pillow (PIL) is required to compose camera collages in Home Assistant."
        ) from err

    def _load_font(size: int):
        for candidate in _FONT_CANDIDATES:
            if Path(candidate).is_file():
                try:
                    return ImageFont.truetype(candidate, size=size), True
                except OSError:
                    continue
        return ImageFont.load_default(), False

    def _safe(text: str, uni: bool) -> str:
        return text if uni else _strip_accents(text)

    def _banner(draw, label: str | None, font, uni: bool) -> None:
        parts: list[str] = []
        if label:
            parts.append(_safe(label, uni))
        if timestamp_text:
            parts.append(_safe(timestamp_text, uni))
        if not parts:
            return
        text = "  •  ".join(parts)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_h = bbox[3] - bbox[1]
        pad_y = max(6, tile_height // 60)
        bar_h = text_h + pad_y * 2
        y0 = max(0, tile_height - bar_h)
        draw.rectangle([0, y0, tile_width, tile_height], fill=_BANNER_COLOR)
        draw.text((10, y0 + pad_y - bbox[1]), text, font=font, fill=_TEXT_COLOR)

    def _offline_tile(label: str, font_sm, font_lg, uni: bool):
        tile = Image.new("RGBA", (tile_width, tile_height), (*_OFFLINE_BG, 255))
        draw = ImageDraw.Draw(tile, "RGBA")
        draw.rectangle(
            [4, 4, tile_width - 5, tile_height - 5],
            outline=(*_OFFLINE_BORDER, 255),
            width=4,
        )
        msg = _safe("OFFLINE / LỖI KẾT NỐI", uni)
        bbox = draw.textbbox((0, 0), msg, font=font_lg)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(
            ((tile_width - tw) // 2, (tile_height - th) // 2 - 12),
            msg,
            font=font_lg,
            fill=(254, 202, 202, 255),
        )
        _banner(draw, label, font_sm, uni)
        return tile.convert("RGB")

    count = len(tiles)
    grid_cols = max(1, cols or _auto_grid_cols(count))
    grid_rows = math.ceil(count / grid_cols)
    gap = 6
    canvas_w = grid_cols * tile_width + (grid_cols + 1) * gap
    canvas_h = grid_rows * tile_height + (grid_rows + 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), _BG_COLOR)

    font_sm, uni = _load_font(max(14, tile_height // 20))
    font_lg, _ = _load_font(max(18, tile_height // 12))

    for idx, (label, raw_bytes) in enumerate(tiles):
        row = idx // grid_cols
        col = idx % grid_cols
        x = gap + col * (tile_width + gap)
        y = gap + row * (tile_height + gap)

        if not raw_bytes:
            tile_img = _offline_tile(label, font_sm, font_lg, uni)
        else:
            try:
                with Image.open(io.BytesIO(raw_bytes)) as src:
                    rgb = src.convert("RGB")
                fitted = ImageOps.contain(rgb, (tile_width, tile_height))
                tile_rgba = Image.new("RGBA", (tile_width, tile_height), (*_BG_COLOR, 255))
                ox = (tile_width - fitted.width) // 2
                oy = (tile_height - fitted.height) // 2
                tile_rgba.paste(fitted, (ox, oy))
                draw = ImageDraw.Draw(tile_rgba, "RGBA")
                _banner(draw, label, font_sm, uni)
                tile_img = tile_rgba.convert("RGB")
            except Exception:  # noqa: BLE001
                tile_img = _offline_tile(label, font_sm, font_lg, uni)

        canvas.paste(tile_img, (x, y))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()
