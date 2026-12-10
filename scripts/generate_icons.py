"""Генерация честных PNG-иконок 16x16, 48x48 и 128x128 для Chrome-расширения без внешних зависимостей."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + chunk_type + data + struct.pack("!I", crc)


def render_radar_icon_png(size: int) -> bytes:
    """Рисует минималистичную синюю иконку радара с концентрическими кольцами в формате RGBA PNG."""
    center = (size - 1) / 2.0
    radius = size * 0.46
    corner_r = size * 0.22

    rows = bytearray()
    for y in range(size):
        rows.append(0)  # Тип фильтра строки PNG = None
        for x in range(size):
            # Скруглённый квадрат фона (#0969DA)
            dx = max(0.0, abs(x - center) - (size / 2.0 - corner_r - 0.5))
            dy = max(0.0, abs(y - center) - (size / 2.0 - corner_r - 0.5))
            if (dx * dx + dy * dy) > (corner_r * corner_r):
                rows.extend((0, 0, 0, 0))
                continue

            dist = ((x - center) ** 2 + (y - center) ** 2) ** 0.5
            ring_1 = abs(dist - radius * 0.72) <= max(0.85, size * 0.045)
            ring_2 = abs(dist - radius * 0.38) <= max(0.85, size * 0.045)
            dot = dist <= max(1.1, size * 0.09)

            if ring_1 or ring_2 or dot:
                rows.extend((255, 255, 255, 255))
            else:
                rows.extend((9, 105, 218, 255))

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def generate_all_icons(icons_dir: Path) -> None:
    icons_dir.mkdir(parents=True, exist_ok=True)
    for sz in (16, 48, 128):
        (icons_dir / f"icon-{sz}.png").write_bytes(render_radar_icon_png(sz))


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    generate_all_icons(root / "extension" / "icons")
