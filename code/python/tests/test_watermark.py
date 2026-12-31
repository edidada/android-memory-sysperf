import pytest

from sysperf.watermark import (
    DIRECT_RECLAIM,
    KSWAPD,
    OK,
    compute_watermarks,
    evaluate_zone,
    parse_zoneinfo,
    reclaim_action,
)

ZONEINFO = """Node 0, zone      DMA
  pages free     3968
        min      50
        low      62
        high     75
        spanned  4095
        present  3997
        managed  3968
        protection: (0, 1953, 1953, 1953)

Node 0, zone   Normal
  pages free     2400
        min      2000
        low      2500
        high     3000
        spanned  262144
        present  262144
        managed  250000

Node 0, zone  Movable
  pages free     90000
        min      1000
        low      1250
        high     1500
        spanned  524288
        present  524288
        managed  500000
"""


def test_compute_watermarks_classic_ratio():
    wm = compute_watermarks(managed_kb=1_000_000, min_free_kb=10_000)
    assert wm == {"min": 10_000, "low": 12_500, "high": 15_000}


def test_compute_watermarks_scale_factor_raises_min():
    # managed * 20 / 10000 = 20000 > min_free_kb=10000
    wm = compute_watermarks(managed_kb=10_000_000, min_free_kb=10_000, scale_factor=20)
    assert wm == {"min": 20_000, "low": 25_000, "high": 30_000}


def test_compute_watermarks_scale_factor_below_min_free():
    # managed * 20 / 10000 = 2000 < min_free_kb=10000，min 仍取 min_free_kb
    wm = compute_watermarks(managed_kb=1_000_000, min_free_kb=10_000, scale_factor=20)
    assert wm == {"min": 10_000, "low": 12_500, "high": 15_000}


def test_compute_watermarks_invalid():
    with pytest.raises(ValueError):
        compute_watermarks(0, 10_000)
    with pytest.raises(ValueError):
        compute_watermarks(-1, 10_000)
    with pytest.raises(ValueError):
        compute_watermarks(1_000_000, -1)
    with pytest.raises(ValueError):
        compute_watermarks(1_000_000, 10_000, scale_factor=-1)


def test_reclaim_action_boundaries():
    wm = {"min": 10_000, "low": 12_500, "high": 15_000}
    assert reclaim_action(20_000, wm) == OK
    assert reclaim_action(15_000, wm) == OK
    assert reclaim_action(12_500, wm) == OK
    assert reclaim_action(12_499, wm) == KSWAPD
    assert reclaim_action(10_000, wm) == KSWAPD
    assert reclaim_action(9_999, wm) == DIRECT_RECLAIM
    assert reclaim_action(0, wm) == DIRECT_RECLAIM


def test_parse_zoneinfo():
    zones = parse_zoneinfo(ZONEINFO)
    assert len(zones) == 3

    dma = zones[0]
    assert dma["node"] == 0
    assert dma["zone"] == "DMA"
    assert dma["free_pages"] == 3968
    assert dma["min"] == 50
    assert dma["low"] == 62
    assert dma["high"] == 75
    assert dma["spanned"] == 4095
    assert dma["present"] == 3997
    assert dma["managed"] == 3968
    assert "protection" not in dma

    normal = zones[1]
    assert normal["zone"] == "Normal"
    assert normal["free_pages"] == 2400
    assert normal["min"] == 2000


def test_parse_zoneinfo_empty():
    assert parse_zoneinfo("") == []
    assert parse_zoneinfo("no header here\n  pages free 1\n") == []


def test_evaluate_zone():
    zones = parse_zoneinfo(ZONEINFO)
    assert evaluate_zone(zones[0]) == OK          # 3968 >= low 62
    assert evaluate_zone(zones[1]) == KSWAPD      # 2000 <= 2400 < 2500
    assert evaluate_zone(zones[2]) == OK          # 90000 >= low 1250
    assert evaluate_zone({"free_pages": 900, "min": 1000, "low": 1250}) == DIRECT_RECLAIM


def test_evaluate_zone_missing_fields():
    with pytest.raises(ValueError):
        evaluate_zone({"free_pages": 100})
    with pytest.raises(ValueError):
        evaluate_zone({"free_pages": 100, "min": 50})
