"""Camera snapshot collage composition, overlays, bounding boxes, and compression."""

from __future__ import annotations

import io
import math
from pathlib import Path
import unicodedata
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

_BG_COLOR = (17, 24, 39)  # #111827
_BANNER_COLOR = (0, 0, 0, 175)
_TEXT_COLOR = (255, 255, 255, 255)
_OFFLINE_BG = (69, 10, 10)
_OFFLINE_BORDER = (220, 38, 38)
_BOX_COLOR = (239, 68, 68)
_BOX_TEXT_BG = (220, 38, 38, 220)


def _strip_accents(text: str) -> str:
    """Strip Vietnamese diacritics so fallback bitmap fonts never crash."""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFKD", replaced)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch)).encode(
        "ascii", "replace"
    ).decode("ascii")


def _load_font(size: int) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool]:
    """Load a Unicode TrueType font; return (font, supports_unicode)."""
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size), True
            except OSError:
                continue
    return ImageFont.load_default(), False


def _safe_text(text: str, supports_unicode: bool) -> str:
    return text if supports_unicode else _strip_accents(text)


def _auto_grid_cols(count: int) -> int:
    if count <= 1:
        return 1
    if count <= 4:
        return 2
    if count <= 9:
        return 3
    return 4


def _render_offline_tile(
    label: str,
    tile_width: int,
    tile_height: int,
    timestamp_text: str | None = None,
) -> Image.Image:
    tile = Image.new("RGBA", (tile_width, tile_height), (*_OFFLINE_BG, 255))
    draw = ImageDraw.Draw(tile, "RGBA")
    draw.rectangle(
        [4, 4, tile_width - 5, tile_height - 5],
        outline=(*_OFFLINE_BORDER, 255),
        width=4,
    )
    font_lg, uni = _load_font(max(18, tile_height // 12))
    font_sm, _ = _load_font(max(14, tile_height // 18))

    msg = _safe_text("OFFLINE / LỖI KẾT NỐI", uni)
    bbox = draw.textbbox((0, 0), msg, font=font_lg)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((tile_width - tw) // 2, (tile_height - th) // 2 - 12),
        msg,
        font=font_lg,
        fill=(254, 202, 202, 255),
    )

    _draw_banner(draw, tile_width, tile_height, label, timestamp_text, font_sm, uni)
    return tile.convert("RGB")


def _draw_banner(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    label: str | None,
    timestamp_text: str | None,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    supports_unicode: bool,
) -> None:
    if not label and not timestamp_text:
        return

    parts: list[str] = []
    if label:
        parts.append(_safe_text(label, supports_unicode))
    if timestamp_text:
        parts.append(_safe_text(timestamp_text, supports_unicode))
    banner_text = "  •  ".join(parts)

    bbox = draw.textbbox((0, 0), banner_text, font=font)
    text_h = bbox[3] - bbox[1]
    pad_y = max(6, height // 60)
    bar_h = text_h + pad_y * 2
    y0 = max(0, height - bar_h)
    draw.rectangle([0, y0, width, height], fill=_BANNER_COLOR)
    draw.text((10, y0 + pad_y - bbox[1]), banner_text, font=font, fill=_TEXT_COLOR)


def compose_collage(
    tiles: list[tuple[str, bytes | None]],
    *,
    cols: int | None = None,
    tile_width: int = 640,
    tile_height: int = 360,
    timestamp_text: str | None = None,
    jpeg_quality: int = 85,
) -> bytes:
    """Compose multiple camera snapshots into a single dark-canvas JPEG grid."""
    if not tiles:
        raise ValueError("tiles must not be empty")

    count = len(tiles)
    grid_cols = max(1, cols or _auto_grid_cols(count))
    grid_rows = math.ceil(count / grid_cols)
    gap = 6

    canvas_w = grid_cols * tile_width + (grid_cols + 1) * gap
    canvas_h = grid_rows * tile_height + (grid_rows + 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), _BG_COLOR)

    font, supports_unicode = _load_font(max(14, tile_height // 20))

    for idx, (label, raw_bytes) in enumerate(tiles):
        row = idx // grid_cols
        col = idx % grid_cols
        x = gap + col * (tile_width + gap)
        y = gap + row * (tile_height + gap)

        if not raw_bytes:
            tile_img = _render_offline_tile(
                label, tile_width, tile_height, timestamp_text
            )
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
                _draw_banner(
                    draw,
                    tile_width,
                    tile_height,
                    label,
                    timestamp_text,
                    font,
                    supports_unicode,
                )
                tile_img = tile_rgba.convert("RGB")
            except Exception:  # noqa: BLE001
                tile_img = _render_offline_tile(
                    label, tile_width, tile_height, timestamp_text
                )

        canvas.paste(tile_img, (x, y))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()


def _resolve_box_pixels(
    box: list[float] | tuple[float, ...], width: int, height: int
) -> tuple[int, int, int, int] | None:
    if len(box) != 4:
        return None
    a, b, c, d = (float(v) for v in box)
    if max(a, b, c, d) <= 1.0:
        # Normalized [ymin, xmin, ymax, xmax]
        y1 = int(max(0.0, min(1.0, a)) * height)
        x1 = int(max(0.0, min(1.0, b)) * width)
        y2 = int(max(0.0, min(1.0, c)) * height)
        x2 = int(max(0.0, min(1.0, d)) * width)
    else:
        # Pixel [x1, y1, x2, y2]
        x1, y1, x2, y2 = int(a), int(b), int(c), int(d)

    x1 = max(0, min(width - 1, x1))
    x2 = max(0, min(width - 1, x2))
    y1 = max(0, min(height - 1, y1))
    y2 = max(0, min(height - 1, y2))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def annotate_snapshot(
    image_bytes: bytes,
    *,
    label: str | None = None,
    timestamp_text: str | None = None,
    boxes: list[dict[str, Any]] | None = None,
    max_dimension: int = 1920,
    jpeg_quality: int = 85,
) -> bytes:
    """Resize oversized camera frames and optionally draw boxes, label, and timestamp."""
    with Image.open(io.BytesIO(image_bytes)) as src:
        rgb = src.convert("RGB")

    if max_dimension > 0 and max(rgb.width, rgb.height) > max_dimension:
        rgb.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

    rgba = rgb.convert("RGBA")
    draw = ImageDraw.Draw(rgba, "RGBA")
    font, supports_unicode = _load_font(max(14, rgba.height // 32))
    line_w = max(2, min(6, rgba.width // 320))

    for item in boxes or []:
        if not isinstance(item, dict):
            continue
        raw_box = item.get("box")
        if not isinstance(raw_box, (list, tuple)):
            continue
        coords = _resolve_box_pixels(raw_box, rgba.width, rgba.height)
        if coords is None:
            continue
        x1, y1, x2, y2 = coords
        draw.rectangle([x1, y1, x2, y2], outline=(*_BOX_COLOR, 255), width=line_w)
        box_label = str(item.get("label") or "").strip()
        if box_label:
            safe_lbl = _safe_text(box_label, supports_unicode)
            tb = draw.textbbox((0, 0), safe_lbl, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            ty0 = max(0, y1 - th - 8)
            draw.rectangle([x1, ty0, min(rgba.width, x1 + tw + 10), ty0 + th + 6], fill=_BOX_TEXT_BG)
            draw.text((x1 + 5, ty0 + 3 - tb[1]), safe_lbl, font=font, fill=_TEXT_COLOR)

    _draw_banner(
        draw, rgba.width, rgba.height, label, timestamp_text, font, supports_unicode
    )

    out_rgb = rgba.convert("RGB")
    buf = io.BytesIO()
    out_rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()
