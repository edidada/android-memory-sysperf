import pytest

from sysperf.meminfo import available_ratio, parse_meminfo

SAMPLE = """MemTotal:        8000000 kB
MemFree:          500000 kB
MemAvailable:    2000000 kB
Buffers:           50000 kB
Cached:          1500000 kB
SwapCached:            0 kB
Active(anon):     400000 kB
Inactive(anon):    10000 kB
HugePages_Total:       0
HugePages_Free:        0
Some malformed line without colon
"""


def test_parse_meminfo_values():
    mem = parse_meminfo(SAMPLE)
    assert mem["MemTotal"] == 8000000 * 1024
    assert mem["MemAvailable"] == 2000000 * 1024
    assert mem["SwapCached"] == 0
    assert mem["Active(anon)"] == 400000 * 1024
    # 无单位字段保持原始整数
    assert mem["HugePages_Total"] == 0


def test_parse_meminfo_ignores_bad_lines():
    mem = parse_meminfo(SAMPLE)
    assert "Some malformed line without colon" not in mem
    assert len(mem) == 10


def test_available_ratio():
    mem = parse_meminfo(SAMPLE)
    assert available_ratio(mem) == pytest.approx(0.25)


def test_available_ratio_requires_memtotal():
    with pytest.raises(ValueError):
        available_ratio({"MemAvailable": 100})
    with pytest.raises(ValueError):
        available_ratio({"MemTotal": 0, "MemAvailable": 0})
