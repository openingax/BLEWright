#!/usr/bin/env python3
"""Generate a Windows Vista+ PNG-in-ICO icon from mac/desktop/Resources/AppIcon.png using stdlib only."""
from __future__ import annotations

import argparse
from pathlib import Path
import struct
import zlib

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
DEFAULT_SIZES = (256, 64, 48, 32, 16)


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack('>I', len(payload)) + chunk_type + payload + struct.pack('>I', crc)


def _read_png_chunks(data: bytes) -> tuple[tuple[int, int, int, int, int, int, int], bytes]:
    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise ValueError('输入文件不是有效的 PNG 图片')
    pos = 8
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    idat = bytearray()
    while pos + 12 <= len(data):
        length, chunk_type = struct.unpack('>I4s', data[pos : pos + 8])
        end = pos + 8 + length
        if end + 4 > len(data):
            raise ValueError('PNG 数据块已截断')
        payload = data[pos + 8 : end]
        if chunk_type == b'IHDR':
            if len(payload) != 13:
                raise ValueError('PNG IHDR 长度无效')
            ihdr = struct.unpack('>IIBBBBB', payload)
        elif chunk_type == b'IDAT':
            idat.extend(payload)
        elif chunk_type == b'IEND':
            break
        pos = end + 4
    if ihdr is None or not idat:
        raise ValueError('PNG 缺少 IHDR 或 IDAT 数据块')
    width, height = ihdr[0], ihdr[1]
    if width <= 0 or height <= 0:
        raise ValueError('PNG 宽高无效')
    return ihdr, bytes(idat)


def _unfilter_rgba(width: int, height: int, idat_bytes: bytes) -> bytearray:
    raw = zlib.decompress(idat_bytes)
    bpp = 4
    row_bytes = width * bpp
    stride = row_bytes + 1
    if len(raw) < stride * height:
        raise ValueError('PNG IDAT 解压后长度不足')
    pixels = bytearray(width * height * bpp)
    for y in range(height):
        src = y * stride
        filter_type = raw[src]
        row = raw[src + 1 : src + 1 + row_bytes]
        dst = y * row_bytes
        prev_dst = (y - 1) * row_bytes
        if filter_type == 0:
            pixels[dst : dst + row_bytes] = row
        elif filter_type == 1:
            for i in range(row_bytes):
                a = pixels[dst + i - bpp] if i >= bpp else 0
                pixels[dst + i] = (row[i] + a) & 0xFF
        elif filter_type == 2:
            if y == 0:
                pixels[dst : dst + row_bytes] = row
            else:
                for i in range(row_bytes):
                    pixels[dst + i] = (row[i] + pixels[prev_dst + i]) & 0xFF
        elif filter_type == 3:
            for i in range(row_bytes):
                a = pixels[dst + i - bpp] if i >= bpp else 0
                b = pixels[prev_dst + i] if y > 0 else 0
                pixels[dst + i] = (row[i] + ((a + b) >> 1)) & 0xFF
        elif filter_type == 4:
            for i in range(row_bytes):
                a = pixels[dst + i - bpp] if i >= bpp else 0
                b = pixels[prev_dst + i] if y > 0 else 0
                c = pixels[prev_dst + i - bpp] if (y > 0 and i >= bpp) else 0
                p = a + b - c
                pa = abs(p - a)
                pb = abs(p - b)
                pc = abs(p - c)
                predictor = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                pixels[dst + i] = (row[i] + predictor) & 0xFF
        else:
            raise ValueError(f'不支持的 PNG 行滤镜类型: {filter_type}')
    return pixels


def _downsample_rgba(pixels: bytearray, src_w: int, src_h: int, dst_size: int) -> bytes:
    """Area-average downsample RGBA with alpha weighting to avoid dark edge halos."""
    row_bytes = src_w * 4
    out = bytearray(dst_size * (dst_size * 4 + 1))
    dst_stride = dst_size * 4 + 1
    x_ranges = [((dx * src_w) // dst_size, max(((dx * src_w) // dst_size) + 1, ((dx + 1) * src_w) // dst_size)) for dx in range(dst_size)]
    y_ranges = [((dy * src_h) // dst_size, max(((dy * src_h) // dst_size) + 1, ((dy + 1) * src_h) // dst_size)) for dy in range(dst_size)]

    for dy, (y0, y1) in enumerate(y_ranges):
        dst_row = dy * dst_stride
        out[dst_row] = 0  # Filter None
        for dx, (x0, x1) in enumerate(x_ranges):
            sum_r = 0
            sum_g = 0
            sum_b = 0
            sum_a = 0
            count = (y1 - y0) * (x1 - x0)
            for sy in range(y0, y1):
                base = sy * row_bytes
                for sx in range(x0, x1):
                    idx = base + sx * 4
                    a = pixels[idx + 3]
                    if a:
                        sum_r += pixels[idx] * a
                        sum_g += pixels[idx + 1] * a
                        sum_b += pixels[idx + 2] * a
                        sum_a += a
            out_idx = dst_row + 1 + dx * 4
            if sum_a:
                out[out_idx] = min(255, (sum_r + (sum_a >> 1)) // sum_a)
                out[out_idx + 1] = min(255, (sum_g + (sum_a >> 1)) // sum_a)
                out[out_idx + 2] = min(255, (sum_b + (sum_a >> 1)) // sum_a)
                out[out_idx + 3] = min(255, (sum_a + (count >> 1)) // count)

    ihdr = struct.pack('>IIBBBBB', dst_size, dst_size, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(out), level=9)
    return PNG_SIGNATURE + _png_chunk(b'IHDR', ihdr) + _png_chunk(b'IDAT', compressed) + _png_chunk(b'IEND', b'')


def build_ico(png_bytes: bytes) -> bytes:
    ihdr, idat = _read_png_chunks(png_bytes)
    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    frames: list[tuple[int, int, bytes]] = []

    if bit_depth == 8 and color_type == 6 and compression == 0 and filter_method == 0 and interlace == 0 and width == height and width >= 256:
        pixels = _unfilter_rgba(width, height, idat)
        for size in DEFAULT_SIZES:
            frames.append((size, size, _downsample_rgba(pixels, width, height, size)))
    else:
        frames.append((width, height, png_bytes))

    header = struct.pack('<HHH', 0, 1, len(frames))
    directory = bytearray()
    payload = bytearray()
    offset = 6 + 16 * len(frames)

    for fw, fh, frame_png in frames:
        b_width = fw if 0 < fw < 256 else 0
        b_height = fh if 0 < fh < 256 else 0
        directory.extend(struct.pack('<BBBBHHII', b_width, b_height, 0, 0, 1, 32, len(frame_png), offset))
        payload.extend(frame_png)
        offset += len(frame_png)

    return header + bytes(directory) + bytes(payload)


def parse_args() -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parents[2]
    default_input = repo_root / 'mac/desktop/Resources/AppIcon.png'
    default_output = repo_root / 'windows/desktop/BLEWright.Desktop/AppIcon.ico'

    parser = argparse.ArgumentParser(description='Generate Windows PNG-in-ICO icon from AppIcon.png.')
    parser.add_argument('paths', nargs='*', help='Optional [output.ico] or [input.png output.ico]')
    parser.add_argument('-i', '--input', type=Path, help='Input PNG path')
    parser.add_argument('-o', '--output', type=Path, help='Output ICO path')
    args = parser.parse_args()

    input_path = args.input
    output_path = args.output
    if len(args.paths) == 1:
        candidate = Path(args.paths[0])
        if candidate.suffix.lower() == '.png' and input_path is None:
            input_path = candidate
        elif output_path is None:
            output_path = candidate
    elif len(args.paths) == 2:
        if input_path is None:
            input_path = Path(args.paths[0])
        if output_path is None:
            output_path = Path(args.paths[1])
    elif len(args.paths) > 2:
        parser.error('最多只支持两个位置参数：[input.png] [output.ico]')

    args.input = input_path or default_input
    args.output = output_path or default_output
    return args


def main() -> int:
    args = parse_args()
    png_bytes = args.input.read_bytes()
    ico_bytes = build_ico(png_bytes)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(ico_bytes)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
