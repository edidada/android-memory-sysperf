#!/usr/bin/env python3
"""`memcg_global_whatif` / `memcg_global_cost_benefit` 的 LMKD 阻断原因分布微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.20 节（7.35，走查 DR ~ DW）：
- memcg_global_blocked_reasons_whatif：走查 CP / CU / DR 的 2×2 网格 `link.lmkd.min_adj [800, 850] ×
  link.lmkd.kill_timeout_ms [0, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000（步 1 charge top anon 200）；点序 (800,0)/(800,1000)/(850,0)/(850,1000)）；
  每轮断言全网格 `values("lmkd_blocked_steps") == [0, 2, 3, 3]`、`blocked_reasons() == {kill_timeout: (steps 4,
  points 2, max 2, share 0.5), no_victim: (steps 4, points 2, max 3, share 0.5)}`、`blocked_reason_attribution()` 4 行
  （reason [kill_timeout, no_victim, kill_timeout, no_victim]、blocked_steps [2, 3, 2, 1]）；
  `subset({"link.lmkd.kill_timeout_ms": 1000})`：2 点、`values("lmkd_blocked_steps") == [2, 3]`、`blocked_reasons()`
  `{kill_timeout: (4, 2, 2, 0.8), no_victim: (1, 1, 1, 0.2)}`、`blocked_reason_attribution()` 3 行（(800,1000)
  kill_timeout 2 / (850,1000) kill_timeout 2 + no_victim 1）；每轮 2 次聚合（4 个原因条目）/ 7 条归属行 / 13 步被挡
- memcg_global_blocked_reasons_cost_benefit：走查 DI / DU 的 3 行报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，行序 timeout 0 / 1000 / 2000）；每轮断言
  `[r.lmkd_blocked_steps for r in report.rows] == [0, 2, 3]`、`report.blocked_reasons() == {kill_timeout: (steps 5,
  points 2, max 3, share 1.0)}`（== `report.grid.blocked_reasons()` 但不是同一对象）、`blocked_reason_attribution()`
  2 行（timeout [1000, 2000]、blocked_steps [2, 3]）；`subset(lmkd_kill_timeout_ms=2000)`：`{kill_timeout: (3, 1, 3,
  1.0)}` + 1 行；`subset(lmkd_kill_timeout_ms=0)`：`{}` + `[]`；每轮 2 次 subset / 2 个原因条目（全报告 1 + 子报告 1）/ 3 条归属行 / 8 步被挡（全报告 5 + 子报告 3）
- memcg_global_blocked_reasons_scale：放大网格 `link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms
  [0, 1000]`（CI 底座，6 点：点序 (800,0)/(800,1000)/(850,0)/(850,1000)/(950,0)/(950,1000)）；每轮断言
  `values("lmkd_blocked_steps") == [0, 2, 3, 3, 3, 3]`、`blocked_reasons()` `{kill_timeout: (4, 2, 2, 0.285714),
  no_victim: (10, 4, 3, 0.714286)}`、`blocked_reason_attribution()` 6 行（reasons [kill_timeout, no_victim,
  kill_timeout, no_victim, no_victim, no_victim]、blocked_steps [2, 3, 2, 1, 3, 3]）；`subset({"link.lmkd.min_adj":
  850})`：2 点、原因外层键序 [no_victim, kill_timeout]（点 (850,0) 先见 no_victim）、`{no_victim: (4, 2, 3,
  0.666667), kill_timeout: (2, 1, 2, 0.333333)}`、`blocked_reason_attribution()` 3 行（(850,0) no_victim 3 /
  (850,1000) kill_timeout 2 + no_victim 1）；每轮 2 次聚合（4 个原因条目）/ 9 条归属行 / 20 步被挡

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_blocked_reasons.py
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
from sysperf.memcg_global_whatif import (  # noqa: E402
    BLOCKED_BY_REASON_KEYS,
    run_memcg_global_grid,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 120 轮 × 2×2 网格 + 2 次阻断聚合 + 归属明细
COST_BENEFIT_BUDGET_MS = 3000.0  # 100 轮 × 3 行报告 + 2 次 subset + 阻断视图
SCALE_BUDGET_MS = 3000.0  # 80 轮 × 6 点放大网格 + 2 次阻断聚合 + 归属明细

WHATIF_ROUNDS = 120
COST_BENEFIT_ROUNDS = 100
SCALE_ROUNDS = 80

WHATIF_TITLE = "min_adj [800, 850] × kill_timeout_ms [0, 1000] (CP 2×2 grid)"
COST_BENEFIT_TITLE = "low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000] (DI report)"
SCALE_TITLE = "min_adj [800, 850, 950] × kill_timeout_ms [0, 1000] (6-point grid)"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.30 走查 CP / 7.31 走查 CT ~ CU / 7.34 走查 DL ~ DQ / 7.35 走查 DR ~ DW）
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


def _cp_scan():
    """走查 CP / DR：link.lmkd.min_adj [800, 850] × link.lmkd.kill_timeout_ms [0, 1000] 2×2 网格。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850], "link.lmkd.kill_timeout_ms": [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cost_benefit_scan():
    """走查 DI / DU：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


def _scale_scan():
    """放大网格：link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms [0, 1000] 6 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850, 950], "link.lmkd.kill_timeout_ms": [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _reason_entry(reason, steps, points, max_per_point, share):
    """与 `aggregate_blocked_reasons` 条目同键序（`BLOCKED_BY_REASON_KEYS`）的期望字典。"""
    return {
        "reason": reason,
        "steps": steps,
        "points": points,
        "max_per_point": max_per_point,
        "share": share,
    }


# ---------------------------------------------------------------------------
# 第 1 项：what-if 2×2 网格的阻断原因聚合 / 归属 / 子网格
# ---------------------------------------------------------------------------


def bench_blocked_reasons_whatif() -> None:
    """CP 2×2 网格 120 轮：全网格 2 个原因条目 4 行归属；subset(timeout=1000) 2 个条目 3 行归属。"""
    start = time.perf_counter()
    reason_entries_total = attr_rows_total = blocked_steps_total = 0

    expect_full = {
        "kill_timeout": _reason_entry("kill_timeout", 4, 2, 2, 0.5),
        "no_victim": _reason_entry("no_victim", 4, 2, 3, 0.5),
    }
    expect_sub = {
        "kill_timeout": _reason_entry("kill_timeout", 4, 2, 2, 0.8),
        "no_victim": _reason_entry("no_victim", 1, 1, 1, 0.2),
    }

    for _ in range(WHATIF_ROUNDS):
        res = _cp_scan()
        assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
        assert len(res) == 4
        assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]

        agg = res.blocked_reasons()
        assert list(agg.keys()) == ["kill_timeout", "no_victim"]
        assert agg == expect_full
        for entry in agg.values():
            assert list(entry.keys()) == list(BLOCKED_BY_REASON_KEYS)

        attr = res.blocked_reason_attribution()
        assert len(attr) == 4
        assert [row["reason"] for row in attr] == [
            "kill_timeout",
            "no_victim",
            "kill_timeout",
            "no_victim",
        ]
        assert [row["blocked_steps"] for row in attr] == [2, 3, 2, 1]
        assert [row["link.lmkd.min_adj"] for row in attr] == [800, 850, 850, 850]
        assert [row["link.lmkd.kill_timeout_ms"] for row in attr] == [1000, 0, 1000, 1000]
        for row in attr:
            assert list(row.keys())[-2:] == ["reason", "blocked_steps"]

        sub = res.subset({"link.lmkd.kill_timeout_ms": 1000})
        assert len(sub) == 2
        assert sub.values("lmkd_blocked_steps") == [2, 3]
        sub_agg = sub.blocked_reasons()
        assert list(sub_agg.keys()) == ["kill_timeout", "no_victim"]
        assert sub_agg == expect_sub
        sub_attr = sub.blocked_reason_attribution()
        assert len(sub_attr) == 3
        assert [row["reason"] for row in sub_attr] == [
            "kill_timeout",
            "kill_timeout",
            "no_victim",
        ]
        assert [row["blocked_steps"] for row in sub_attr] == [2, 2, 1]
        assert [row["link.lmkd.min_adj"] for row in sub_attr] == [800, 850, 850]
        assert all(row["link.lmkd.kill_timeout_ms"] == 1000 for row in sub_attr)

        # 原网格不被子网格改动
        assert len(res) == 4
        assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]

        reason_entries_total += len(agg) + len(sub_agg)
        attr_rows_total += len(attr) + len(sub_attr)
        blocked_steps_total += sum(e["steps"] for e in agg.values()) + sum(
            e["steps"] for e in sub_agg.values()
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert reason_entries_total == 4 * WHATIF_ROUNDS
    assert attr_rows_total == 7 * WHATIF_ROUNDS
    assert blocked_steps_total == 13 * WHATIF_ROUNDS
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"reason_entries per round=4 attr_rows per round=7 blocked_steps per round=13"
    )
    check_budget(
        "memcg_global_blocked_reasons_whatif",
        elapsed,
        WHATIF_BUDGET_MS,
        detail,
    )


# ---------------------------------------------------------------------------
# 第 2 项：代价-收益 3 行报告的阻断视图 / 子报告 / grid 对照
# ---------------------------------------------------------------------------


def bench_blocked_reasons_cost_benefit() -> None:
    """DI 3 行报告 100 轮：全报告 1 个原因条目 + 2 行归属；(timeout=2000) 1 个条目 + 1 行归属；(timeout=0) 空。"""
    start = time.perf_counter()
    reason_entries_total = attr_rows_total = blocked_steps_total = subset_calls_total = 0

    expect_full = {"kill_timeout": _reason_entry("kill_timeout", 5, 2, 3, 1.0)}
    expect_sub2000 = {"kill_timeout": _reason_entry("kill_timeout", 3, 1, 3, 1.0)}

    for _ in range(COST_BENEFIT_ROUNDS):
        report = _cost_benefit_scan()
        assert len(report.rows) == 3
        assert [r.lmkd_blocked_steps for r in report.rows] == [0, 2, 3]

        agg = report.blocked_reasons()
        assert list(agg.keys()) == ["kill_timeout"]
        assert agg == expect_full
        assert list(agg["kill_timeout"].keys()) == list(BLOCKED_BY_REASON_KEYS)
        grid_agg = report.grid.blocked_reasons()
        assert grid_agg == agg
        assert grid_agg is not agg

        attr = report.blocked_reason_attribution()
        assert len(attr) == 2
        assert [row["lmkd_kill_timeout_ms"] for row in attr] == [1000, 2000]
        assert [row["blocked_steps"] for row in attr] == [2, 3]
        assert all(row["reason"] == "kill_timeout" for row in attr)
        assert all(row["lmkd_min_adj"] == 800 and row["lmkd_kill_heaviest"] is True for row in attr)
        for row in attr:
            assert list(row.keys())[-2:] == ["reason", "blocked_steps"]

        sub2000 = report.subset(lmkd_kill_timeout_ms=2000)
        assert len(sub2000) == 1
        sub_agg = sub2000.blocked_reasons()
        assert sub_agg == expect_sub2000
        sub_attr = sub2000.blocked_reason_attribution()
        assert len(sub_attr) == 1
        assert sub_attr[0]["lmkd_kill_timeout_ms"] == 2000
        assert sub_attr[0]["blocked_steps"] == 3

        sub0 = report.subset(lmkd_kill_timeout_ms=0)
        assert len(sub0) == 1
        assert sub0.blocked_reasons() == {}
        assert sub0.blocked_reason_attribution() == []

        # 原报告不变
        assert [r.lmkd_blocked_steps for r in report.rows] == [0, 2, 3]

        subset_calls_total += 2
        reason_entries_total += len(agg) + len(sub_agg)
        attr_rows_total += len(attr) + len(sub_attr)
        blocked_steps_total += sum(e["steps"] for e in agg.values()) + sum(
            e["steps"] for e in sub_agg.values()
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert subset_calls_total == 2 * COST_BENEFIT_ROUNDS
    assert reason_entries_total == 2 * COST_BENEFIT_ROUNDS
    assert attr_rows_total == 3 * COST_BENEFIT_ROUNDS
    assert blocked_steps_total == 8 * COST_BENEFIT_ROUNDS
    detail = (
        f"{COST_BENEFIT_ROUNDS} iterations × {COST_BENEFIT_TITLE}, "
        f"avg {elapsed / COST_BENEFIT_ROUNDS:.4f} ms/round; "
        f"subset_calls per round=2 reason_entries per round=2 attr_rows per round=3 "
        f"blocked_steps per round=8"
    )
    check_budget(
        "memcg_global_blocked_reasons_cost_benefit",
        elapsed,
        COST_BENEFIT_BUDGET_MS,
        detail,
    )


# ---------------------------------------------------------------------------
# 第 3 项：6 点放大网格的阻断原因聚合 / 归属 / 按单轴 subset
# ---------------------------------------------------------------------------


def bench_blocked_reasons_scale() -> None:
    """放大网格 6 点 80 轮：全网格 2 个条目 6 行归属；subset(min_adj=850) 2 个条目 3 行归属（键序 no_victim 在前）。"""
    start = time.perf_counter()
    reason_entries_total = attr_rows_total = blocked_steps_total = 0

    expect_full = {
        "kill_timeout": _reason_entry("kill_timeout", 4, 2, 2, 0.285714),
        "no_victim": _reason_entry("no_victim", 10, 4, 3, 0.714286),
    }
    expect_sub850 = {
        "no_victim": _reason_entry("no_victim", 4, 2, 3, 0.666667),
        "kill_timeout": _reason_entry("kill_timeout", 2, 1, 2, 0.333333),
    }

    for _ in range(SCALE_ROUNDS):
        res = _scale_scan()
        assert len(res) == 6
        assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3, 3, 3]
        assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [0, 2, 0, 2, 0, 0]
        assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 3, 1, 3, 3]

        agg = res.blocked_reasons()
        assert list(agg.keys()) == ["kill_timeout", "no_victim"]
        assert agg == expect_full
        attr = res.blocked_reason_attribution()
        assert len(attr) == 6
        assert [row["reason"] for row in attr] == [
            "kill_timeout",
            "no_victim",
            "kill_timeout",
            "no_victim",
            "no_victim",
            "no_victim",
        ]
        assert [row["blocked_steps"] for row in attr] == [2, 3, 2, 1, 3, 3]
        assert [row["link.lmkd.min_adj"] for row in attr] == [800, 850, 850, 850, 950, 950]
        assert [row["link.lmkd.kill_timeout_ms"] for row in attr] == [1000, 0, 1000, 1000, 0, 1000]
        assert sum(row["blocked_steps"] for row in attr) == 14

        sub = res.subset({"link.lmkd.min_adj": 850})
        assert len(sub) == 2
        assert sub.values("lmkd_blocked_steps") == [3, 3]
        sub_agg = sub.blocked_reasons()
        # 外层键序 = 子网格里首次出现的先后：点 (850, 0) 先见 no_victim → no_victim 在 kill_timeout 之前
        assert list(sub_agg.keys()) == ["no_victim", "kill_timeout"]
        assert sub_agg == expect_sub850
        sub_attr = sub.blocked_reason_attribution()
        assert len(sub_attr) == 3
        assert [row["reason"] for row in sub_attr] == ["no_victim", "kill_timeout", "no_victim"]
        assert [row["blocked_steps"] for row in sub_attr] == [3, 2, 1]
        assert [row["link.lmkd.kill_timeout_ms"] for row in sub_attr] == [0, 1000, 1000]

        # 原网格不变
        assert len(res) == 6
        assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3, 3, 3]

        reason_entries_total += len(agg) + len(sub_agg)
        attr_rows_total += len(attr) + len(sub_attr)
        blocked_steps_total += sum(e["steps"] for e in agg.values()) + sum(
            e["steps"] for e in sub_agg.values()
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert reason_entries_total == 4 * SCALE_ROUNDS
    assert attr_rows_total == 9 * SCALE_ROUNDS
    assert blocked_steps_total == 20 * SCALE_ROUNDS
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"reason_entries per round=4 attr_rows per round=9 blocked_steps per round=20"
    )
    check_budget(
        "memcg_global_blocked_reasons_scale",
        elapsed,
        SCALE_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_blocked_reasons_whatif()
    bench_blocked_reasons_cost_benefit()
    bench_blocked_reasons_scale()
    if failures:
        print(
            "BENCH MEMCG_GLOBAL_BLOCKED_REASONS FAILED: " + "; ".join(failures)
        )
        return 1
    print("BENCH MEMCG_GLOBAL_BLOCKED_REASONS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
