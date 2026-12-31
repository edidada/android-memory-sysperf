import pytest

from sysperf.lmkd import (
    CRITICAL,
    LOW,
    MEDIUM,
    NONE,
    LEVEL_NAMES,
    decide_kill_level,
    select_victim,
    simulate_reclaim,
)


def test_level_names_mapping():
    assert LEVEL_NAMES[NONE] == "none"
    assert LEVEL_NAMES[LOW] == "low"
    assert LEVEL_NAMES[MEDIUM] == "medium"
    assert LEVEL_NAMES[CRITICAL] == "critical"


def test_decide_by_memory_ratio():
    total = 8000  # kB
    assert decide_kill_level(4000, total, 0.0) == NONE
    assert decide_kill_level(800, total, 0.0) == LOW       # 10%
    assert decide_kill_level(400, total, 0.0) == MEDIUM    # 5%
    assert decide_kill_level(100, total, 0.0) == CRITICAL  # 1.25%


def test_decide_by_psi_takes_higher_level():
    total = 8000
    assert decide_kill_level(4000, total, 15.0) == LOW
    assert decide_kill_level(4000, total, 50.0) == MEDIUM
    assert decide_kill_level(4000, total, 80.0) == CRITICAL
    # 内存比例已 CRITICAL 时不会因为 psi 低而降级
    assert decide_kill_level(100, total, 0.0) == CRITICAL


def test_decide_invalid_total():
    with pytest.raises(ValueError):
        decide_kill_level(100, 0, 0.0)


PROCS = [
    {"name": "system_server", "pid": 100, "oom_score_adj": -900, "rss_kb": 100000},
    {"name": "com.a", "pid": 200, "oom_score_adj": 900, "rss_kb": 50000},
    {"name": "com.b", "pid": 300, "oom_score_adj": 900, "rss_kb": 80000},
    {"name": "com.c", "pid": 400, "oom_score_adj": 950, "rss_kb": 30000},
]


def test_select_victim_kill_heaviest():
    victim = select_victim(PROCS, kill_heaviest=True)
    assert victim["name"] == "com.c"  # 分数最高


def test_select_victim_tie_break_heaviest():
    procs = [
        {"name": "com.a", "pid": 200, "oom_score_adj": 900, "rss_kb": 50000},
        {"name": "com.b", "pid": 300, "oom_score_adj": 900, "rss_kb": 80000},
    ]
    assert select_victim(procs, kill_heaviest=True)["name"] == "com.b"
    # 关闭 kill_heaviest 时同分选 pid 最小的（确定性）
    assert select_victim(procs, kill_heaviest=False)["name"] == "com.a"


def test_select_victim_skips_negative_adj():
    assert select_victim([{"name": "kernel", "pid": 1, "oom_score_adj": -1000}]) is None
    assert select_victim([]) is None


def test_simulate_reclaim():
    killed, free = simulate_reclaim(PROCS, free_kb=1000, target_free_kb=100000)
    names = [k["name"] for k in killed]
    # 先杀分数最高的 com.c（30MB），还差再杀同分里最重的 com.b（80MB），此时 1+30+80=111MB 达标
    assert names == ["com.c", "com.b"]
    assert free == 1000 + 30000 + 80000
    # 不可杀的系统进程不应出现在结果里
    assert "system_server" not in names


def test_simulate_reclaim_no_candidate():
    killed, free = simulate_reclaim(
        [{"name": "kernel", "pid": 1, "oom_score_adj": -1000, "rss_kb": 10}],
        free_kb=0,
        target_free_kb=100,
    )
    assert killed == []
    assert free == 0
