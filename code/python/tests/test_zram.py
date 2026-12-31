import pytest

from sysperf.zram import (
    MM_STAT_FIELDS,
    PAGE_UNIT_FIELDS,
    compression_ratio,
    parse_mm_stat,
    saved_bytes,
)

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


def test_page_unit_fields_are_tail_three():
    # 前 6 项为 bytes，后 3 项为 pages；PAGE_UNIT_FIELDS 必须与尾部 3 项一致
    assert MM_STAT_FIELDS[6:] == ("same_pages", "pages_compacted", "huge_pages")
    assert set(MM_STAT_FIELDS[6:]) == PAGE_UNIT_FIELDS
    assert PAGE_UNIT_FIELDS.isdisjoint(MM_STAT_FIELDS[:6])


def test_parse_mm_stat_ignores_extra_trailing_fields():
    # 新内核可能追加字段（如 bdev 相关），多出来的 token 按下标忽略
    stats = parse_mm_stat("100 50 0 60 0 60 1 2 3 999 888")
    assert list(stats.keys()) == list(MM_STAT_FIELDS)
    assert stats["same_pages"] == 1
    assert stats["huge_pages"] == 3
