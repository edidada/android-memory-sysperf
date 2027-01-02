#!/usr/bin/env python3
"""`memcg_global_cost_benefit.py` 的 LMKD 兜底扫描轴微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 knowledge/04 4.16 节（7.31，走查 CS ~ CX）：
- memcg_global_cost_benefit_lmkd_timeout：走查 CT 网格 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000（步 1 charge top anon 200））；每轮断言 `lmkd_kills [2, 2, 1]`、
  `lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`、`lmkd_blocked_no_victim [0, 0, 0]`、
  `under_min_peak_kb [0, 100, 100]`、`free_floor_kb [200, 100, 100]`、some `[6.4, 14.4, 36.0]`、
  full `[0.0, 4.8, 12.0]`、`peak some [15.0, 36.0, 36.0]`、快照 timeout `[0, 1000, 2000]` /
  `pareto()` 只留 timeout 0 行 / 三指标前沿 `[timeout 0 行, timeout 2000 行]` / `find(lmkd_kill_timeout_ms=2000)`
- memcg_global_cost_benefit_lmkd_mixed：走查 CU 网格 `lmkd_min_adj [800, 850] × lmkd_kill_timeout_ms [0, 1000]`
  （CI 底座，2×2，点序 (800,0)/(800,1000)/(850,0)/(850,1000)）；每轮断言 kills `[2, 2, 1, 1]`、
  blocked `[0, 2, 3, 3]`、kill_timeout `[0, 2, 0, 2]`、no_victim `[0, 0, 3, 1]`、under_min_steps `[0, 2, 3, 3]`、
  some `[6.4, 14.4, 36.0, 36.0]`、`peak some [15.0, 36.0, 36.0, 36.0]`、`score({"lmkd_kills": 1.0,
  "lmkd_blocked_steps": 1.5})` 分值 `[1.0, 1.5, 1.5, 2.0]`、grid.marginal / pivot / find
- memcg_global_cost_benefit_lmkd_heaviest：CN 底座 `lmkd_min_adj [800, 900, 950] × lmkd_kill_heaviest [True, False]`
  （l1 / l2 / h 各 adj 900、anon 100 / 100 / 400，top ACTIVE，free 500，min 300 / low 500，timeout 0，charge top 500）；
  每轮断言 kills `[1, 3, 1, 3, 0, 0]`、blocked `[0, 0, 0, 0, 1, 1]`、no_victim `[0, 0, 0, 0, 1, 1]`、
  under_min_steps `[0, 0, 0, 0, 1, 1]`、free_floor `[400, 600, 400, 600, 0, 0]`、
  some `[6.0, 0.96, 6.0, 0.96, 15.0, 15.0]`、`pareto()` 只留第 0 行、四指标前沿 `[第 0 / 第 1 / 第 4 行]`

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_cost_benefit_lmkd_axes.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
TIMEOUT_BUDGET_MS = 3000.0  # 100 轮 × 3 点代价-收益扫描（lmkd_kill_timeout_ms 轴）
MIXED_BUDGET_MS = 3000.0  # 80 轮 × 4 点 2×2 扫描（lmkd_min_adj × lmkd_kill_timeout_ms）
HEAVIEST_BUDGET_MS = 3000.0  # 60 轮 × 6 点扫描（lmkd_min_adj × lmkd_kill_heaviest）

TIMEOUT_ROUNDS = 100
MIXED_ROUNDS = 80
HEAVIEST_ROUNDS = 60

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.31 走查 CT / CU）
# ---------------------------------------------------------------------------


def _ci_groups():
    return [MemcgGroupConfig("app")]


def _ci_members():
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps():
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config() -> MemcgConfig:
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link() -> GlobalLinkConfig:
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True),
    )


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN / 7.31 走查 CV / CW）
# ---------------------------------------------------------------------------


def _cn_members():
    return [
        MemcgMember("l1", 301, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("l2", 302, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("h", 303, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("top", 304, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _cn_steps():
    return [(0, [MemcgCharge(304, anon_kb=500)])]


def _cn_link() -> GlobalLinkConfig:
    return GlobalLinkConfig(
        min_kb=300,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=900, kill_timeout_ms=0, kill_heaviest=True),
    )


def _timeout_scan():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_timeout_ms=(0, 1000, 2000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _mixed_scan():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_min_adj=(800, 850),
        lmkd_kill_timeout_ms=(0, 1000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _heaviest_scan():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_min_adj=(800, 900, 950),
        lmkd_kill_heaviest=(True, False),
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )


CT_TITLE = "CT grid (lmkd_kill_timeout_ms [0, 1000, 2000])"
CU_TITLE = "CU grid (lmkd_min_adj [800, 850] × lmkd_kill_timeout_ms [0, 1000])"
CW_TITLE = "CW/CV grid (lmkd_min_adj [800, 900, 950] × lmkd_kill_heaviest [True, False])"


def bench_lmkd_timeout() -> None:
    """走查 CT 网格 100 轮：代价-收益扫描 + lmkd_kill_timeout_ms 轴。"""
    start = time.perf_counter()
    kills_total = blocked_total = gap_steps_total = peak_gap_total = free_total = 0
    some_total = full_total = peak_some_total = peak_full_total = 0.0
    for _ in range(TIMEOUT_ROUNDS):
        report = _timeout_scan()
        rows = report.rows
        assert len(rows) == 3
        assert report.axis_names == (
            "link.low_kb",
            "link.protect_low",
            "link.lmkd.kill_timeout_ms",
        )
        assert [r.lmkd_kill_timeout_ms for r in rows] == [0, 1000, 2000]
        assert [r.lmkd_min_adj for r in rows] == [800, 800, 800]
        assert [r.lmkd_kill_heaviest for r in rows] == [True, True, True]
        assert [r.lmkd_kills for r in rows] == [2, 2, 1]
        assert [r.lmkd_blocked_steps for r in rows] == [0, 2, 3]
        assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 2, 3]
        assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0, 0]
        assert [r.under_min_steps for r in rows] == [0, 2, 3]
        assert [r.under_min_peak_kb for r in rows] == [0, 100, 100]
        assert [r.free_floor_kb for r in rows] == [200, 100, 100]
        assert [r.sys_psi_some_avg10 for r in rows] == [6.4, 14.4, 36.0]
        assert [r.sys_psi_full_avg10 for r in rows] == [0.0, 4.8, 12.0]
        assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0, 36.0, 36.0]
        assert [r.sys_psi_peak_full_avg10 for r in rows] == [0.0, 12.0, 12.0]
        assert report.pareto() == [rows[0]]
        assert report.pareto(("under_min_peak_kb", "lmkd_kills", "lmkd_blocked_steps")) == [
            rows[0],
            rows[2],
        ]
        assert report.find(500, True, lmkd_kill_timeout_ms=2000) is rows[2]

        kills_total += sum(r.lmkd_kills for r in rows)
        blocked_total += sum(r.lmkd_blocked_steps for r in rows)
        gap_steps_total += sum(r.under_min_steps for r in rows)
        peak_gap_total += sum(r.under_min_peak_kb for r in rows)
        free_total += sum(r.free_floor_kb for r in rows)
        some_total += sum(r.sys_psi_some_avg10 for r in rows)
        full_total += sum(r.sys_psi_full_avg10 for r in rows)
        peak_some_total += sum(r.sys_psi_peak_some_avg10 for r in rows)
        peak_full_total += sum(r.sys_psi_peak_full_avg10 for r in rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 5 * TIMEOUT_ROUNDS
    assert blocked_total == 5 * TIMEOUT_ROUNDS
    assert gap_steps_total == 5 * TIMEOUT_ROUNDS
    assert peak_gap_total == 200 * TIMEOUT_ROUNDS
    assert free_total == 400 * TIMEOUT_ROUNDS
    assert round(some_total, 6) == round(56.8 * TIMEOUT_ROUNDS, 6)
    assert round(full_total, 6) == round(16.8 * TIMEOUT_ROUNDS, 6)
    assert round(peak_some_total, 6) == round(87.0 * TIMEOUT_ROUNDS, 6)
    assert round(peak_full_total, 6) == round(24.0 * TIMEOUT_ROUNDS, 6)
    detail = (
        f"{TIMEOUT_ROUNDS} iterations × {CT_TITLE}, "
        f"avg {elapsed / TIMEOUT_ROUNDS:.4f} ms/round; "
        f"kills per round=5 blocked per round=5 under_min_steps per round=5 "
        f"under_min_peak per round=200 free_floor per round=400 "
        f"some per round=56.8 full per round=16.8 "
        f"peak_some per round=87.0 peak_full per round=24.0 "
        f"pareto front per round=1, 3-metric front per round=2"
    )
    check_budget(
        "memcg_global_cost_benefit_lmkd_timeout",
        elapsed,
        TIMEOUT_BUDGET_MS,
        detail,
    )


def bench_lmkd_mixed() -> None:
    """走查 CU 2×2 网格 80 轮：min_adj × kill_timeout_ms + 查询层。"""
    start = time.perf_counter()
    kills_total = blocked_total = kt_total = nv_total = gap_steps_total = 0
    some_total = peak_some_total = free_total = 0.0
    score_total = 0.0
    for _ in range(MIXED_ROUNDS):
        report = _mixed_scan()
        rows = report.rows
        assert len(rows) == 4
        assert report.axis_names == (
            "link.low_kb",
            "link.protect_low",
            "link.lmkd.min_adj",
            "link.lmkd.kill_timeout_ms",
        )
        assert [(r.lmkd_min_adj, r.lmkd_kill_timeout_ms) for r in rows] == [
            (800, 0),
            (800, 1000),
            (850, 0),
            (850, 1000),
        ]
        assert [r.lmkd_kill_heaviest for r in rows] == [True, True, True, True]
        assert [r.lmkd_kills for r in rows] == [2, 2, 1, 1]
        assert [r.lmkd_blocked_steps for r in rows] == [0, 2, 3, 3]
        assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 2, 0, 2]
        assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0, 3, 1]
        assert [r.under_min_steps for r in rows] == [0, 2, 3, 3]
        assert [r.under_min_peak_kb for r in rows] == [0, 100, 100, 100]
        assert [r.free_floor_kb for r in rows] == [200, 100, 100, 100]
        assert [r.sys_psi_some_avg10 for r in rows] == [6.4, 14.4, 36.0, 36.0]
        assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0, 36.0, 36.0, 36.0]
        front = report.pareto(
            (
                "lmkd_kills",
                "lmkd_blocked_steps",
                "under_min_steps",
                "sys_psi_some_avg10",
                "sys_psi_peak_some_avg10",
            )
        )
        assert front == [rows[0], rows[2]]
        ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.5})
        assert [s for _, s in ranked] == [1.0, 1.5, 1.5, 2.0]
        assert report.grid.marginal("link.lmkd.min_adj", "lmkd_kills") == {
            800: 2.0,
            850: 1.0,
        }
        pv = report.grid.pivot(
            "link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_kills"
        )
        assert pv[(800, 0)] == 2.0 and pv[(800, 1000)] == 2.0
        assert pv[(850, 0)] == 1.0 and pv[(850, 1000)] == 1.0
        assert (
            report.find(500, True, lmkd_min_adj=850, lmkd_kill_timeout_ms=1000)
            is rows[3]
        )

        kills_total += sum(r.lmkd_kills for r in rows)
        blocked_total += sum(r.lmkd_blocked_steps for r in rows)
        kt_total += sum(r.lmkd_blocked_kill_timeout for r in rows)
        nv_total += sum(r.lmkd_blocked_no_victim for r in rows)
        gap_steps_total += sum(r.under_min_steps for r in rows)
        some_total += sum(r.sys_psi_some_avg10 for r in rows)
        peak_some_total += sum(r.sys_psi_peak_some_avg10 for r in rows)
        free_total += sum(r.free_floor_kb for r in rows)
        score_total += ranked[-1][1]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 6 * MIXED_ROUNDS
    assert blocked_total == 8 * MIXED_ROUNDS
    assert kt_total == 4 * MIXED_ROUNDS
    assert nv_total == 4 * MIXED_ROUNDS
    assert gap_steps_total == 8 * MIXED_ROUNDS
    assert round(some_total, 6) == round(92.8 * MIXED_ROUNDS, 6)
    assert round(peak_some_total, 6) == round(123.0 * MIXED_ROUNDS, 6)
    assert round(free_total, 6) == round(500.0 * MIXED_ROUNDS, 6)
    assert round(score_total, 6) == round(2.0 * MIXED_ROUNDS, 6)
    detail = (
        f"{MIXED_ROUNDS} iterations × {CU_TITLE}, "
        f"avg {elapsed / MIXED_ROUNDS:.4f} ms/round; "
        f"kills per round=6 blocked per round=8 kill_timeout per round=4 "
        f"no_victim per round=4 under_min_steps per round=8 "
        f"some per round=92.8 peak_some per round=123.0 free_floor per round=500 "
        f"score(-1) per round=2.0 pareto front per round=2"
    )
    check_budget(
        "memcg_global_cost_benefit_lmkd_mixed",
        elapsed,
        MIXED_BUDGET_MS,
        detail,
    )


def bench_lmkd_heaviest() -> None:
    """走查 CW / CV 6 点网格 60 轮：min_adj × kill_heaviest（CN 底座）。"""
    start = time.perf_counter()
    kills_total = blocked_total = nv_total = gap_steps_total = peak_gap_total = 0
    free_total = 0
    some_total = peak_some_total = 0.0
    for _ in range(HEAVIEST_ROUNDS):
        report = _heaviest_scan()
        rows = report.rows
        assert len(rows) == 6
        assert report.axis_names == (
            "link.low_kb",
            "link.protect_low",
            "link.lmkd.min_adj",
            "link.lmkd.kill_heaviest",
        )
        assert [(r.lmkd_min_adj, r.lmkd_kill_heaviest) for r in rows] == [
            (800, True),
            (800, False),
            (900, True),
            (900, False),
            (950, True),
            (950, False),
        ]
        assert [r.lmkd_kill_timeout_ms for r in rows] == [0, 0, 0, 0, 0, 0]
        assert [r.lmkd_kills for r in rows] == [1, 3, 1, 3, 0, 0]
        assert [r.lmkd_blocked_steps for r in rows] == [0, 0, 0, 0, 1, 1]
        assert [r.lmkd_blocked_kill_timeout for r in rows] == [0, 0, 0, 0, 0, 0]
        assert [r.lmkd_blocked_no_victim for r in rows] == [0, 0, 0, 0, 1, 1]
        assert [r.under_min_steps for r in rows] == [0, 0, 0, 0, 1, 1]
        assert [r.under_min_peak_kb for r in rows] == [0, 0, 0, 0, 300, 300]
        assert [r.free_floor_kb for r in rows] == [400, 600, 400, 600, 0, 0]
        assert [r.sys_psi_some_avg10 for r in rows] == [6.0, 0.96, 6.0, 0.96, 15.0, 15.0]
        assert [r.sys_psi_full_avg10 for r in rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        assert [r.sys_psi_peak_some_avg10 for r in rows] == [15.0] * 6
        assert report.pareto() == [rows[0]]
        assert report.pareto(
            ("lmkd_kills", "lmkd_blocked_steps", "under_min_peak_kb", "sys_psi_some_avg10")
        ) == [rows[0], rows[1], rows[4]]
        assert (
            report.find(500, True, lmkd_min_adj=950, lmkd_kill_timeout_ms=0, lmkd_kill_heaviest=False)
            is rows[5]
        )

        kills_total += sum(r.lmkd_kills for r in rows)
        blocked_total += sum(r.lmkd_blocked_steps for r in rows)
        nv_total += sum(r.lmkd_blocked_no_victim for r in rows)
        gap_steps_total += sum(r.under_min_steps for r in rows)
        peak_gap_total += sum(r.under_min_peak_kb for r in rows)
        free_total += sum(r.free_floor_kb for r in rows)
        some_total += sum(r.sys_psi_some_avg10 for r in rows)
        peak_some_total += sum(r.sys_psi_peak_some_avg10 for r in rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 8 * HEAVIEST_ROUNDS
    assert blocked_total == 2 * HEAVIEST_ROUNDS
    assert nv_total == 2 * HEAVIEST_ROUNDS
    assert gap_steps_total == 2 * HEAVIEST_ROUNDS
    assert peak_gap_total == 600 * HEAVIEST_ROUNDS
    assert free_total == 2000 * HEAVIEST_ROUNDS
    assert round(some_total, 6) == round(43.92 * HEAVIEST_ROUNDS, 6)
    assert round(peak_some_total, 6) == round(90.0 * HEAVIEST_ROUNDS, 6)
    detail = (
        f"{HEAVIEST_ROUNDS} iterations × {CW_TITLE}, "
        f"avg {elapsed / HEAVIEST_ROUNDS:.4f} ms/round; "
        f"kills per round=8 blocked per round=2 no_victim per round=2 "
        f"under_min_steps per round=2 under_min_peak per round=600 "
        f"free_floor per round=2000 some per round=43.92 peak_some per round=90.0 "
        f"pareto front per round=1, 4-metric front per round=3"
    )
    check_budget(
        "memcg_global_cost_benefit_lmkd_heaviest",
        elapsed,
        HEAVIEST_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_lmkd_timeout()
    bench_lmkd_mixed()
    bench_lmkd_heaviest()
    if failures:
        print(
            "BENCH MEMCG_GLOBAL_COST_BENEFIT_LMKD_AXES FAILED: " + "; ".join(failures)
        )
        return 1
    print("BENCH MEMCG_GLOBAL_COST_BENEFIT_LMKD_AXES ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
