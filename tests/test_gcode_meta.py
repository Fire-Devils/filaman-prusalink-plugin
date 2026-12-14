"""Pure parsing tests: metadata values, plain G-code, bgcode (all compressions)."""

import pytest

from prusalink import gcode_meta as gm

from .conftest import hs_encode, hs_literals, make_bgcode


@pytest.mark.parametrize(
    "raw, expected",
    [
        (12.5, [12.5]),
        (3, [3.0]),
        ([1.2, 3.4], [1.2, 3.4]),
        (["1.2", "0", 3], [1.2, 0.0, 3.0]),
        ("1.2, 3.4", [1.2, 3.4]),
        ("1.2,0.0,3.4", [1.2, 0.0, 3.4]),
        ("7.5", [7.5]),
        ("1.2; 3.4", [1.2, 3.4]),
        ("0, 0", None),
        ("", None),
        (None, None),
        ("abc", None),
        (True, None),
        ({"a": 1}, None),
        (-4.0, None),
    ],
)
def test_parse_grams_value(raw, expected):
    assert gm.parse_grams_value(raw) == expected


def test_grams_from_meta_prefers_per_tool_and_accepts_both_keys():
    assert gm.grams_from_meta({"filament used [g]": "5.0"}) == [5.0]
    assert gm.grams_from_meta({"filament used [g] per tool": [1, 2]}) == [1.0, 2.0]
    both = {"filament used [g]": 9.0, "filament used [g] per tool": ["1.0", "2.0"]}
    assert gm.grams_from_meta(both) == [1.0, 2.0]
    assert gm.grams_from_meta({"temperature": 215}) is None
    assert gm.grams_from_meta(None) is None


def test_assign_tools():
    assert gm.assign_tools([4.0], 1) == {0: 4.0}
    assert gm.assign_tools([4.0], 5) == {0: 4.0}
    assert gm.assign_tools([1.0, 0.0, 3.0], 5) == {0: 1.0, 2: 3.0}
    assert gm.assign_tools([1.0, 2.0, 3.0], 2) == {0: 1.0, 1: 2.0}


def test_plain_gcode():
    text = (
        b"G1 X1\n; filament used [mm] = 10.0, 20.0\n"
        b"; filament used [g] = 1.25, 0.00, 2.5\n; total filament cost = 1\n"
    )
    assert gm.parse_gcode(text) == [1.25, 0.0, 2.5]
    assert gm.parse_gcode(b"; filament used [g] = 3.0\r\n") == [3.0]
    assert gm.parse_gcode(b"G1 X1\n") is None
    # also found in the middle of a big file
    assert gm.parse_gcode(b"G1\n" * 100000 + b"; filament used [g] = 8.5\n" + b"G1\n" * 1000) == [8.5]


@pytest.mark.parametrize("compression", [0, 1, 2, 3])
@pytest.mark.parametrize("checksum", [True, False])
def test_bgcode_print_metadata(compression, checksum):
    data = make_bgcode(compression=compression, checksum=checksum)
    assert gm.parse_bgcode(data) == [1.5, 0.0, 3.25]
    assert gm.parse_print_file(data) == [1.5, 0.0, 3.25]


def test_bgcode_slicer_metadata_block_and_missing_value():
    assert gm.parse_bgcode(make_bgcode("2.0, 4.0", in_block=2)) == [2.0, 4.0]
    assert gm.parse_bgcode(make_bgcode("2.0", key="other key")) is None


def test_bgcode_incomplete_and_invalid():
    data = make_bgcode()
    with pytest.raises(gm.BgcodeIncomplete):
        gm.parse_bgcode(data[:30])
    with pytest.raises(gm.BgcodeIncomplete):
        gm.parse_bgcode(data[:3])
    with pytest.raises(gm.BgcodeUnsupported):
        gm.parse_bgcode(b"NOPE" + b"\x00" * 20)


def test_bgcode_unknown_compression_is_unsupported():
    data = bytearray(make_bgcode(compression=1))
    # patch the compression field of the print metadata block to 9
    marker = b"\x04\x00\x01\x00"
    index = bytes(data).index(marker)
    data[index + 2] = 9
    with pytest.raises(gm.BgcodeUnsupported):
        gm.parse_bgcode(bytes(data))


def test_heatshrink_with_backreference():
    # "abcabcabc": literals a b c, then copy 6 bytes from 3 back
    stream = hs_encode([ord("a"), ord("b"), ord("c"), (3, 6)], window_bits=11)
    assert gm.heatshrink_decompress(stream, 11, 4, 9) == b"abcabcabc"
    stream12 = hs_encode([ord("a"), (1, 4)], window_bits=12)
    assert gm.heatshrink_decompress(stream12, 12, 4, 5) == b"aaaaa"


def test_heatshrink_bad_reference():
    with pytest.raises(gm.BgcodeUnsupported):
        gm.heatshrink_decompress(hs_encode([(5, 2)]), 11, 4, 2)


def test_heatshrink_literal_roundtrip():
    data = b"filament used [g]=1.0\n"
    assert gm.heatshrink_decompress(hs_literals(data), 11, 4, len(data)) == data


# --------------------------------------------------- hostile files


def _bgcode_with_block(block_type, data, *, compression, uncompressed):
    from .conftest import _block

    head = b"GCDE" + (1).to_bytes(4, "little") + (0).to_bytes(2, "little")
    return head + _block(
        block_type, data, compression=compression, uncompressed=uncompressed, crc=False
    ) + _block(1, b"G1 X1\n", crc=False)


def test_deflate_bomb_is_rejected():
    import zlib

    bomb = zlib.compress(b"A" * (80 * 1024 * 1024))
    assert len(bomb) < 200 * 1024
    # declared size small and plausible, real output huge
    data = _bgcode_with_block(4, bomb, compression=1, uncompressed=100)
    with pytest.raises(gm.BgcodeUnsupported):
        gm.parse_bgcode(data)


def test_deflate_output_must_match_declared_size():
    import zlib

    body = zlib.compress(b"filament used [g]=1.0\n")
    data = _bgcode_with_block(4, body, compression=1, uncompressed=5)
    with pytest.raises(gm.BgcodeUnsupported):
        gm.parse_bgcode(data)


@pytest.mark.parametrize("compression", [0, 1, 2])
def test_oversized_declared_block_is_rejected_before_decoding(compression):
    declared = gm.MAX_META_BLOCK_BYTES + 1
    data = _bgcode_with_block(4, b"x=1\n", compression=compression, uncompressed=declared)
    with pytest.raises(gm.BgcodeUnsupported):
        gm.parse_bgcode(data)
    with pytest.raises(gm.BgcodeUnsupported):
        gm.bgcode_needed_length(data)


def test_heatshrink_block_exceeding_its_declared_size_is_rejected():
    stream = hs_encode([ord("a"), (1, 4)], window_bits=11)  # yields 5 bytes
    data = _bgcode_with_block(4, stream, compression=2, uncompressed=3)
    with pytest.raises(gm.BgcodeUnsupported):
        gm.parse_bgcode(data)
    with pytest.raises(gm.BgcodeUnsupported):
        gm.heatshrink_decompress(stream, 11, 4, 3)


def test_heatshrink_short_output_is_rejected():
    stream = hs_literals(b"abc")
    with pytest.raises(gm.BgcodeUnsupported):
        gm.heatshrink_decompress(stream + b"", 11, 4, 40)


def test_needed_length_tracks_block_headers():
    data = make_bgcode()
    assert gm.bgcode_needed_length(data[:5]) > 5
    assert gm.bgcode_needed_length(data[:40]) > 40
    assert gm.bgcode_needed_length(data) == 0


def _file(*blocks, checksum=0):
    return b"GCDE" + (1).to_bytes(4, "little") + checksum.to_bytes(2, "little") + b"".join(blocks)


def test_total_decode_budget_across_metadata_blocks():
    import zlib

    from .conftest import _block

    text = b"a=1\n" * 150_000  # 600 kB each, under the per-block cap
    blocks = [
        _block(t, zlib.compress(text), compression=1, uncompressed=len(text), crc=False)
        for t in (0, 2, 3)
    ]
    data = _file(*blocks, _block(4, b"filament used [g]=1.0\n", crc=False), _block(1, b"G1\n", crc=False))
    with pytest.raises(gm.BgcodeUnsupported, match="too much"):
        gm.parse_bgcode(data)


def test_only_the_first_block_of_each_type_is_decoded():
    from .conftest import _block

    junk = [_block(2, b"layer_height=0.2\n", crc=False) for _ in range(20)]
    data = _file(*junk, _block(4, b"filament used [g]=2.0\n", crc=False), _block(1, b"G1\n", crc=False))
    assert gm.parse_bgcode(data) == [2.0]


def test_too_many_blocks_before_the_metadata():
    from .conftest import _block

    blocks = [_block(0, b"a=1\n", crc=False) for _ in range(gm.MAX_BLOCKS_BEFORE_METADATA + 5)]
    data = _file(*blocks, _block(4, b"filament used [g]=2.0\n", crc=False), _block(1, b"G1\n", crc=False))
    with pytest.raises(gm.BgcodeTooManyBlocks):
        gm.parse_bgcode(data)
    with pytest.raises(gm.BgcodeTooManyBlocks):
        gm.bgcode_needed_length(data)


def test_walker_resumes_instead_of_restarting():
    data = make_bgcode()
    walk = gm.BgcodeWalk()
    positions = []
    for size in range(1, len(data) + 1, 7):
        if gm.bgcode_needed_length(data[:size], walk) == 0:
            break
        positions.append(walk.pos)
    assert positions == sorted(positions) and positions[-1] > 10
    assert walk.blocks >= 2

    # resuming at the print metadata block never looks at the bytes before it
    broken = bytearray(data)
    broken[10:walk.pos] = b"\xff" * (walk.pos - 10)
    again = gm.BgcodeWalk(pos=walk.pos, blocks=walk.blocks)
    assert gm.bgcode_needed_length(bytes(broken), again) == 0
    # while a fresh walk over the same bytes fails on them
    with pytest.raises(gm.BgcodeUnsupported):
        gm.bgcode_needed_length(bytes(broken))
