"""Reading the planned filament weight of a print file.

PrusaSlicer writes ``filament used [g]`` (one value per tool) into every
G-code file. PrusaLink often hands the same value out as ``file.meta`` of the
current job; when it does not, the file itself is read:

* plain ``.gcode``: the comment line ``; filament used [g] = 1.2, 3.4``
* binary ``.bgcode`` (libbgcode): the key/value block "print metadata" (and
  "slicer metadata") near the start of the file, ``filament used [g]=1.2, 3.4``

Only metadata blocks are decoded, never the G-code blocks, so a bgcode file
can be read from its first few hundred KB. Block compression "none", deflate
and heatshrink (11/4 and 12/4) are supported.

Everything here is pure (no I/O) so it is easy to test.
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from typing import Any

META_KEY = "filament used [g]"
META_KEY_PER_TOOL = "filament used [g] per tool"

BGCODE_MAGIC = b"GCDE"
_FILE_HEADER_SIZE = 10

_BLOCK_FILE_METADATA = 0
_BLOCK_GCODE = 1
_BLOCK_SLICER_METADATA = 2
_BLOCK_PRINTER_METADATA = 3
_BLOCK_PRINT_METADATA = 4
_BLOCK_THUMBNAIL = 5
_METADATA_BLOCKS = (
    _BLOCK_FILE_METADATA,
    _BLOCK_SLICER_METADATA,
    _BLOCK_PRINTER_METADATA,
    _BLOCK_PRINT_METADATA,
)

_COMPRESSION_NONE = 0
_COMPRESSION_DEFLATE = 1
_COMPRESSION_HEATSHRINK_11_4 = 2
_COMPRESSION_HEATSHRINK_12_4 = 3

# A metadata block (key/value text) is a few hundred bytes in practice. Anything
# bigger, declared or actually decoded, is rejected before it can use memory.
MAX_META_BLOCK_BYTES = 1024 * 1024

# Blocks walked before the print metadata; a real file has about five.
MAX_BLOCKS_BEFORE_METADATA = 64

_GCODE_LINE = re.compile(rb"filament used \[g\]\s*=\s*([^\r\n]*)")


class BgcodeIncomplete(Exception):
    """The buffer ends inside the metadata; more bytes may complete it."""


class BgcodeUnsupported(Exception):
    """The file cannot be read (bad structure or an unknown compression)."""


class BgcodeTooManyBlocks(BgcodeUnsupported):
    """More blocks before the metadata than any real file has: give up."""


# ---------------------------------------------------------------- values


def _to_float(item: Any) -> float:
    if isinstance(item, bool):
        return 0.0
    if isinstance(item, (int, float)):
        value = float(item)
    elif isinstance(item, str):
        try:
            value = float(item.strip())
        except ValueError:
            return 0.0
    else:
        return 0.0
    # nan/inf are not weights
    return value if value == value and abs(value) != float("inf") else 0.0


def parse_grams_value(raw: Any) -> list[float] | None:
    """Turn a metadata value into grams per tool (index = tool).

    Accepts a number, a list of numbers/strings, or a string such as
    ``"1.2, 3.4"`` (comma or semicolon separated). Returns None when nothing
    usable is in there.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        values = [_to_float(raw)]
    elif isinstance(raw, (list, tuple)):
        values = [_to_float(item) for item in raw]
    elif isinstance(raw, (bytes, bytearray)):
        return parse_grams_value(bytes(raw).decode("utf-8", "replace"))
    elif isinstance(raw, str):
        parts = [part for part in re.split(r"[,;]", raw) if part.strip()]
        values = [_to_float(part) for part in parts]
    else:
        return None
    values = [max(0.0, value) for value in values]
    if not values or not any(values):
        return None
    return values


def grams_from_meta(meta: Any) -> list[float] | None:
    """Per-tool grams from PrusaLink's ``file.meta`` (None when absent)."""
    if not isinstance(meta, dict):
        return None
    for key in (META_KEY_PER_TOOL, META_KEY):
        if key in meta:
            values = parse_grams_value(meta[key])
            if values is not None:
                return values
    return None


def assign_tools(values: list[float], tool_count: int) -> dict[int, float]:
    """Map the per-tool list onto tool indexes; a lone value is tool 0."""
    out: dict[int, float] = {}
    for tool, grams in enumerate(values):
        if grams > 0 and (tool < tool_count or tool_count <= 0):
            out[tool] = grams
    return out


# --------------------------------------------------------------- G-code


def parse_gcode(data: bytes) -> list[float] | None:
    """``; filament used [g] = a, b`` from a plain G-code file (last match wins)."""
    matches = _GCODE_LINE.findall(data)
    for raw in reversed(matches):
        values = parse_grams_value(raw.decode("utf-8", "replace"))
        if values is not None:
            return values
    return None


# --------------------------------------------------------------- bgcode


def heatshrink_decompress(
    data: bytes, window_bits: int, lookahead_bits: int, expected_size: int
) -> bytes:
    """Heatshrink decoder (bit stream, MSB first).

    Tag bit 1 = literal byte; tag bit 0 = back-reference of ``window_bits``
    offset bits and ``lookahead_bits`` count bits (both stored minus one).
    """
    if expected_size > MAX_META_BLOCK_BYTES:
        raise BgcodeUnsupported("heatshrink block too large")
    out = bytearray()
    total_bits = len(data) * 8
    pos = 0

    def read(count: int) -> int | None:
        nonlocal pos
        if pos + count > total_bits:
            return None
        value = 0
        for _ in range(count):
            value = (value << 1) | ((data[pos >> 3] >> (7 - (pos & 7))) & 1)
            pos += 1
        return value

    while len(out) < expected_size:
        tag = read(1)
        if tag is None:
            break
        if tag:
            byte = read(8)
            if byte is None:
                break
            out.append(byte)
            continue
        offset = read(window_bits)
        count = read(lookahead_bits)
        if offset is None or count is None:
            break
        offset += 1
        count += 1
        if offset > len(out):
            raise BgcodeUnsupported("invalid heatshrink back-reference")
        for _ in range(count):
            out.append(out[-offset])
    if len(out) != expected_size:
        raise BgcodeUnsupported("heatshrink output does not match the declared size")
    return bytes(out)


def _decode_block_data(
    raw: bytes, compression: int, uncompressed_size: int
) -> bytes:
    if compression == _COMPRESSION_NONE:
        return raw
    if compression == _COMPRESSION_DEFLATE:
        out = None
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            decoder = zlib.decompressobj(wbits)
            try:
                out = decoder.decompress(bytes(raw), MAX_META_BLOCK_BYTES)
            except zlib.error:
                continue
            if decoder.unconsumed_tail or len(out) > MAX_META_BLOCK_BYTES:
                raise BgcodeUnsupported("deflate block expands beyond the limit")
            break
        if out is None:
            raise BgcodeUnsupported("deflate error")
        if len(out) != uncompressed_size:
            raise BgcodeUnsupported("deflate output does not match the declared size")
        return out
    if compression == _COMPRESSION_HEATSHRINK_11_4:
        return heatshrink_decompress(raw, 11, 4, uncompressed_size)
    if compression == _COMPRESSION_HEATSHRINK_12_4:
        return heatshrink_decompress(raw, 12, 4, uncompressed_size)
    raise BgcodeUnsupported(f"unknown compression {compression}")


def _parse_ini(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(";") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def parse_bgcode(data: bytes) -> list[float] | None:
    """Grams per tool from the metadata blocks of a ``.bgcode`` file.

    Returns None when the file has no such value, raises BgcodeIncomplete when
    the buffer ends before the metadata does (caller may read more) and
    BgcodeUnsupported for a file that cannot be decoded.
    """
    if len(data) < _FILE_HEADER_SIZE:
        raise BgcodeIncomplete()
    if data[:4] != BGCODE_MAGIC:
        raise BgcodeUnsupported("not a bgcode file")
    _version, checksum_type = struct.unpack_from("<IH", data, 4)
    checksum_size = 4 if checksum_type == 1 else 0
    pos = _FILE_HEADER_SIZE
    found: dict[int, list[float]] = {}
    decoded_types: set[int] = set()
    decoded_total = 0
    blocks = 0

    while True:
        blocks += 1
        if blocks > MAX_BLOCKS_BEFORE_METADATA:
            raise BgcodeTooManyBlocks("too many blocks before the metadata")
        if len(data) < pos + 8:
            raise BgcodeIncomplete()
        block_type, compression, uncompressed = struct.unpack_from("<HHI", data, pos)
        header_size = 8
        compressed = uncompressed
        if compression != _COMPRESSION_NONE:
            if len(data) < pos + 12:
                raise BgcodeIncomplete()
            (compressed,) = struct.unpack_from("<I", data, pos + 8)
            header_size = 12
        if block_type == _BLOCK_GCODE:
            break  # metadata always comes first; nothing found before this
        if block_type > _BLOCK_THUMBNAIL:
            raise BgcodeUnsupported(f"unknown block type {block_type}")
        params_size = 6 if block_type == _BLOCK_THUMBNAIL else 2
        data_start = pos + header_size + params_size
        end = data_start + compressed + checksum_size
        if block_type in _METADATA_BLOCKS:
            if compressed > MAX_META_BLOCK_BYTES or uncompressed > MAX_META_BLOCK_BYTES:
                raise BgcodeUnsupported("metadata block declares an oversized size")
            if len(data) < end:
                raise BgcodeIncomplete()
            if block_type in decoded_types:
                pos = end  # only the first block of each type is decoded
                continue
            decoded_types.add(block_type)
            (encoding,) = struct.unpack_from("<H", data, pos + header_size)
            if encoding != 0:
                raise BgcodeUnsupported(f"unknown metadata encoding {encoding}")
            body = _decode_block_data(
                data[data_start : data_start + compressed], compression, uncompressed
            )
            decoded_total += len(body)
            if decoded_total > MAX_META_BLOCK_BYTES:
                raise BgcodeUnsupported("metadata blocks decode to too much data")
            values = grams_from_meta(_parse_ini(body.decode("utf-8", "replace")))
            if values is not None:
                found[block_type] = values
                if block_type == _BLOCK_PRINT_METADATA:
                    break
        pos = end

    for block_type in (_BLOCK_PRINT_METADATA, _BLOCK_SLICER_METADATA, _BLOCK_FILE_METADATA):
        if block_type in found:
            return found[block_type]
    return None


@dataclass
class BgcodeWalk:
    """Resume point of :func:`bgcode_needed_length` (offset of the next block)."""

    pos: int = _FILE_HEADER_SIZE
    blocks: int = 0


def bgcode_needed_length(data: bytes | bytearray, walk: BgcodeWalk | None = None) -> int:
    """Bytes of a bgcode file needed before its metadata can be parsed.

    Only walks the block headers (no decoding, no copying). ``walk`` keeps the
    offset of the first block not yet seen complete, so calling it again after
    more data arrived resumes there instead of starting at the file header.
    Returns 0 once the metadata is complete in ``data``, otherwise the length
    the buffer has to reach before asking again. Raises BgcodeUnsupported for a
    malformed or oversized file and BgcodeTooManyBlocks past the block limit.
    """
    walk = walk if walk is not None else BgcodeWalk()
    if len(data) < _FILE_HEADER_SIZE:
        return _FILE_HEADER_SIZE
    if bytes(data[:4]) != BGCODE_MAGIC:
        raise BgcodeUnsupported("not a bgcode file")
    (checksum_type,) = struct.unpack_from("<H", data, 8)
    checksum_size = 4 if checksum_type == 1 else 0
    while True:
        pos = walk.pos
        if len(data) < pos + 12:
            return pos + 12
        block_type, compression, uncompressed = struct.unpack_from("<HHI", data, pos)
        header_size = 8
        compressed = uncompressed
        if compression != _COMPRESSION_NONE:
            (compressed,) = struct.unpack_from("<I", data, pos + 8)
            header_size = 12
        if block_type == _BLOCK_GCODE:
            return 0
        if block_type > _BLOCK_THUMBNAIL:
            raise BgcodeUnsupported(f"unknown block type {block_type}")
        if block_type in _METADATA_BLOCKS and (
            compressed > MAX_META_BLOCK_BYTES or uncompressed > MAX_META_BLOCK_BYTES
        ):
            raise BgcodeUnsupported("metadata block declares an oversized size")
        params_size = 6 if block_type == _BLOCK_THUMBNAIL else 2
        end = pos + header_size + params_size + compressed + checksum_size
        if block_type == _BLOCK_PRINT_METADATA:
            return 0 if len(data) >= end else end
        if len(data) < end:
            return end
        walk.pos = end
        walk.blocks += 1
        if walk.blocks >= MAX_BLOCKS_BEFORE_METADATA:
            raise BgcodeTooManyBlocks("too many blocks before the metadata")


def looks_like_bgcode(data: bytes) -> bool:
    return data[:4] == BGCODE_MAGIC


def parse_print_file(data: bytes) -> list[float] | None:
    """Parse a downloaded print file (bgcode or plain G-code)."""
    if looks_like_bgcode(data):
        return parse_bgcode(data)
    return parse_gcode(data)
