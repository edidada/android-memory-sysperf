import pytest

from sysperf.zram import compression_ratio, parse_mm_stat, saved_bytes

SAMPLE = (
    "1048576 262144 0 524288 0 524288 0 0 0\n"
)


def test_parse_mm_stat():
    stats = parse_mm_stat(SAMPLE)
    assert stats["orig_data_size"] == 1048576
    assert stats["compr_data_size"] == 262144
    assert stats["mem_used_total"] == 524288
    assert stats["huge_pages"] == 0


def test_compression_ratio_and_saved_bytes():
    stats = parse_mm_stat(SAMPLE)
    assert compression_ratio(stats) == pytest.approx(4.0)
    assert saved_bytes(stats) == 1048576 - 524288


def test_parse_mm_stat_short_output():
    stats = parse_mm_stat("100 50\n")
    assert stats == {"orig_data_size": 100, "compr_data_size": 50}


def test_parse_mm_stat_invalid():
    with pytest.raises(ValueError):
        parse_mm_stat("100 abc 300")


def test_compression_ratio_zero():
    with pytest.raises(ValueError):
        compression_ratio({"orig_data_size": 100, "compr_data_size": 0})
