#!/usr/bin/env python3
"""`memcg_global_whatif` / `memcg_global_cost_benefit` 的 LMKD 击杀明细（点级 / 行级）微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.17 节（7.32，走查 CY ~ DE）：
- memcg_global_lmkd_detail_whatif：走查 CY / DB 网格 `link.lmkd.min_adj [800, 850]`（CI 底座：单组 app、
  v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd
  min_adj 800 / timeout 1000 / heaviest True、free 200、3 步 ts 0 / 500 / 1000（步 1 charge top anon 200））；
  每轮断言点级明细：pid 元组 `[(101, 102), (101,)]`、原因原字典 `[{"kill_timeout": 2},
  {"kill_timeout": 2, "no_victim": 1}]`、记录数 `[2, 1]`、`ts` 序列 `[[0, 1000], [0]]`、释放合计 300、
  `detail_rows()` 2 行各 5 键且 pid 为 list 副本、访问器 `killed_pids / blocked_reason_counts / kill_records`
  与 `rows(["lmkd_kills", "lmkd_blocked_steps"])` 的标量口径 `[2, 1]` / `[2, 3]`
- memcg_global_lmkd_detail_cost_benefit：走查 DC 网格 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座）；每轮断言 3 行明细：pid 元组 `[(101, 102), (101, 102),
  (101,)]`、原因原字典 `[{}, {"kill_timeout": 2}, {"kill_timeout": 3}]`、记录数 `[2, 2, 1]`、每行首条
  `ts_ms == 0` 且第 1 / 2 行第二条 `ts_ms == [0, 1000]`、`report.detail_rows()` 3 行各 16 键、默认
  `pareto() == [rows[0]]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})` 分值 `[1.0, 1.0, 1.666667]`
- memcg_global_lmkd_detail_scale：走查 DE 风格放大网格 `link.lmkd.min_adj [800, 850, 950] ×
  link.lmkd.kill_timeout_ms [0, 1000]`（CI 底座，6 点，点序 (800,0)/(800,1000)/(850,0)/(850,1000)/(950,0)/(950,1000)）；
  每轮断言 kills `[2, 2, 1, 1, 0, 0]`、blocked `[0, 2, 3, 3, 3, 3]`、kill_timeout `[0, 2, 0, 2, 0, 0]`、
  no_victim `[0, 0, 3, 1, 3, 3]`、原因原字典 `[{}, {"kill_timeout": 2}, {"no_victim": 3},
  {"kill_timeout": 2, "no_victim": 1}, {"no_victim": 3}, {"no_victim": 3}]`、pid 元组
  `[(101, 102), (101, 102), (101,), (101,), (), ()]`、记录数 `[2, 2, 1, 1, 0, 0]`、释放合计 600

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_lmkd_detail.py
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
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 120 轮 × 2 点 what-if + 点级明细 + detail_rows
COST_BENEFIT_BUDGET_MS = 3000.0  # 100 轮 × 3 行代价-收益 + 行级明细 + report.detail_rows
SCALE_BUDGET_MS = 3000.0  # 80 轮 × 6 点放大网格（2 轴）+ 全量明细断言

WHATIF_ROUNDS = 120
COST_BENEFIT_ROUNDS = 100
SCALE_ROUNDS = 80

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.31 走查 CT / CU / 7.32 走查 CY ~ DE）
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


def _whatif_scan():
    """走查 CY / DB：link.lmkd.min_adj [800, 850] 2 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cost_benefit_scan():
    """走查 DC：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


DETAIL_ROW_KEYS = [
    "low_kb",
    "protect_low",
    "compress_ms_per_mb",
    "swap_cost_some_per_mb",
    "zram_compress_ms_per_mb",
    "zram_compress_incompressible_ms_per_mb",
    "zram_compress_some_per_compress_ms",
    "group_compressibility",
    "lmkd_min_adj",
    "lmkd_kill_timeout_ms",
    "lmkd_kill_heaviest",
    "lmkd_kills",
    "lmkd_blocked_steps",
    "lmkd_killed_pids",
    "lmkd_blocked_reason_counts",
    "lmkd_kill_records",
]

WHATIF_TITLE = "CY grid (link.lmkd.min_adj [800, 850])"
COST_BENEFIT_TITLE = "DC grid (lmkd_kill_timeout_ms [0, 1000, 2000])"
SCALE_TITLE = "DE-style grid (min_adj [800, 850, 950] × kill_timeout_ms [0, 1000])"


def bench_detail_whatif() -> None:
    """走查 CY / DB：what-if 2 点网格 120 轮——点级明细字段 + accessors + detail_rows + 标量 rows。"""
    start = time.perf_counter()
    kills_total = blocked_total = pids_total = records_total = 0
    reason_entries_total = freed_total = detail_rows_total = 0
    for _ in range(WHATIF_ROUNDS):
        res = _whatif_scan()
        assert res.axis_names == ("link.lmkd.min_adj",)
        assert len(res) == 2
        points = res.points
        assert [p.lmkd_killed_pids for p in points] == [(101, 102), (101,)]
        assert [p.lmkd_blocked_reason_counts for p in points] == [
            {"kill_timeout": 2},
            {"kill_timeout": 2, "no_victim": 1},
        ]
        assert [len(p.lmkd_kill_records) for p in points] == [2, 1]
        assert [[k.ts_ms for k in p.lmkd_kill_records] for p in points] == [
            [0, 1000],
            [0],
        ]
        assert [[k.pid for k in p.lmkd_kill_records] for p in points] == [
            [101, 102],
            [101],
        ]
        assert [k.freed_kb for k in points[0].lmkd_kill_records] == [100, 100]
        assert all(
            k.reason == "lmkd_under_min"
            for p in points
            for k in p.lmkd_kill_records
        )
        assert res.killed_pids({"link.lmkd.min_adj": 850}) == (101,)
        assert res.blocked_reason_counts({"link.lmkd.min_adj": 850}) == {
            "kill_timeout": 2,
            "no_victim": 1,
        }
        assert res.kill_records({"link.lmkd.min_adj": 800}) is points[0].lmkd_kill_records
        assert res.rows(["lmkd_kills", "lmkd_blocked_steps"]) == [
            {"link.lmkd.min_adj": 800, "lmkd_kills": 2, "lmkd_blocked_steps": 2},
            {"link.lmkd.min_adj": 850, "lmkd_kills": 1, "lmkd_blocked_steps": 3},
        ]
        rows = res.detail_rows()
        assert len(rows) == 2
        for row in rows:
            assert list(row.keys()) == [
                "link.lmkd.min_adj",
                "lmkd_kills",
                "lmkd_killed_pids",
                "lmkd_blocked_reason_counts",
                "lmkd_kill_records",
            ]
        assert rows[0]["lmkd_killed_pids"] == [101, 102]
        assert rows[1]["lmkd_blocked_reason_counts"] == {
            "kill_timeout": 2,
            "no_victim": 1,
        }
        assert rows[0]["lmkd_kill_records"][1] == {
            "ts_ms": 1000,
            "group": "app",
            "pid": 102,
            "name": "v2",
            "oom_score_adj": 800,
            "freed_kb": 100,
            "reason": "lmkd_under_min",
        }

        kills_total += sum(p.summary["lmkd_kills"] for p in points)
        blocked_total += sum(p.summary["lmkd_blocked_steps"] for p in points)
        pids_total += sum(len(p.lmkd_killed_pids) for p in points)
        records_total += sum(len(p.lmkd_kill_records) for p in points)
        reason_entries_total += sum(len(p.lmkd_blocked_reason_counts) for p in points)
        freed_total += sum(
            k.freed_kb for p in points for k in p.lmkd_kill_records
        )
        detail_rows_total += len(rows)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 3 * WHATIF_ROUNDS
    assert blocked_total == 5 * WHATIF_ROUNDS
    assert pids_total == 3 * WHATIF_ROUNDS
    assert records_total == 3 * WHATIF_ROUNDS
    assert reason_entries_total == 3 * WHATIF_ROUNDS
    assert freed_total == 300 * WHATIF_ROUNDS
    assert detail_rows_total == 2 * WHATIF_ROUNDS
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"kills per round=3 blocked per round=5 pids per round=3 records per round=3 "
        f"reason_entries per round=3 freed per round=300 detail_rows per round=2"
    )
    check_budget(
        "memcg_global_lmkd_detail_whatif",
        elapsed,
        WHATIF_BUDGET_MS,
        detail,
    )


def bench_detail_cost_benefit() -> None:
    """走查 DC：代价-收益 3 行 100 轮——行级明细字段 + report.detail_rows()（16 键）+ pareto / score 不变。"""
    start = time.perf_counter()
    kills_total = blocked_total = pids_total = records_total = 0
    reason_entries_total = freed_total = detail_rows_total = 0
    for _ in range(COST_BENEFIT_ROUNDS):
        report = _cost_benefit_scan()
        rows = report.rows
        assert len(rows) == 3
        assert [r.lmkd_killed_pids for r in rows] == [
            (101, 102),
            (101, 102),
            (101,),
        ]
        assert [r.lmkd_blocked_reason_counts for r in rows] == [
            {},
            {"kill_timeout": 2},
            {"kill_timeout": 3},
        ]
        assert [len(r.lmkd_kill_records) for r in rows] == [2, 2, 1]
        assert [[k.ts_ms for k in r.lmkd_kill_records] for r in rows] == [
            [0, 0],
            [0, 1000],
            [0],
        ]
        assert [k.pid for k in rows[1].lmkd_kill_records] == [101, 102]
        assert report.pareto() == [rows[0]]
        ranked = report.score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})
        assert [s for _, s in ranked] == [1.0, 1.0, 1.666667]
        detail = report.detail_rows()
        assert len(detail) == 3
        for row in detail:
            assert list(row.keys()) == DETAIL_ROW_KEYS
        assert [row["lmkd_kill_timeout_ms"] for row in detail] == [0, 1000, 2000]
        assert [row["lmkd_killed_pids"] for row in detail] == [
            [101, 102],
            [101, 102],
            [101],
        ]
        assert [row["lmkd_blocked_reason_counts"] for row in detail] == [
            {},
            {"kill_timeout": 2},
            {"kill_timeout": 3},
        ]
        assert all(row["lmkd_kill_records"][0]["ts_ms"] == 0 for row in detail)

        kills_total += sum(r.lmkd_kills for r in rows)
        blocked_total += sum(r.lmkd_blocked_steps for r in rows)
        pids_total += sum(len(r.lmkd_killed_pids) for r in rows)
        records_total += sum(len(r.lmkd_kill_records) for r in rows)
        reason_entries_total += sum(
            len(r.lmkd_blocked_reason_counts) for r in rows
        )
        freed_total += sum(
            k.freed_kb for r in rows for k in r.lmkd_kill_records
        )
        detail_rows_total += len(detail)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 5 * COST_BENEFIT_ROUNDS
    assert blocked_total == 5 * COST_BENEFIT_ROUNDS
    assert pids_total == 5 * COST_BENEFIT_ROUNDS
    assert records_total == 5 * COST_BENEFIT_ROUNDS
    assert reason_entries_total == 2 * COST_BENEFIT_ROUNDS
    assert freed_total == 500 * COST_BENEFIT_ROUNDS
    assert detail_rows_total == 3 * COST_BENEFIT_ROUNDS
    detail = (
        f"{COST_BENEFIT_ROUNDS} iterations × {COST_BENEFIT_TITLE}, "
        f"avg {elapsed / COST_BENEFIT_ROUNDS:.4f} ms/round; "
        f"kills per round=5 blocked per round=5 pids per round=5 records per round=5 "
        f"reason_entries per round=2 freed per round=500 detail_rows per round=3 "
        f"detail keys per row=16"
    )
    check_budget(
        "memcg_global_lmkd_detail_cost_benefit",
        elapsed,
        COST_BENEFIT_BUDGET_MS,
        detail,
    )


def bench_detail_scale() -> None:
    """放大网格：min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]（6 点）80 轮——明细总量线性、零杀点也出空明细。"""
    start = time.perf_counter()
    kills_total = blocked_total = kt_total = nv_total = 0
    pids_total = records_total = reason_entries_total = freed_total = 0
    for _ in range(SCALE_ROUNDS):
        res = _scale_scan()
        assert res.axis_names == ("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms")
        assert len(res) == 6
        points = res.points
        assert [(p.params["link.lmkd.min_adj"], p.params["link.lmkd.kill_timeout_ms"]) for p in points] == [
            (800, 0),
            (800, 1000),
            (850, 0),
            (850, 1000),
            (950, 0),
            (950, 1000),
        ]
        assert [p.summary["lmkd_kills"] for p in points] == [2, 2, 1, 1, 0, 0]
        assert [p.summary["lmkd_blocked_steps"] for p in points] == [0, 2, 3, 3, 3, 3]
        assert [p.summary["lmkd_blocked_reason_counts.kill_timeout"] for p in points] == [
            0,
            2,
            0,
            2,
            0,
            0,
        ]
        assert [p.summary["lmkd_blocked_reason_counts.no_victim"] for p in points] == [
            0,
            0,
            3,
            1,
            3,
            3,
        ]
        assert [p.lmkd_blocked_reason_counts for p in points] == [
            {},
            {"kill_timeout": 2},
            {"no_victim": 3},
            {"kill_timeout": 2, "no_victim": 1},
            {"no_victim": 3},
            {"no_victim": 3},
        ]
        assert [p.lmkd_killed_pids for p in points] == [
            (101, 102),
            (101, 102),
            (101,),
            (101,),
            (),
            (),
        ]
        assert [len(p.lmkd_kill_records) for p in points] == [2, 2, 1, 1, 0, 0]
        rows = res.detail_rows()
        assert [row["lmkd_killed_pids"] for row in rows] == [
            [101, 102],
            [101, 102],
            [101],
            [101],
            [],
            [],
        ]
        assert [row["lmkd_blocked_reason_counts"] for row in rows] == [
            {},
            {"kill_timeout": 2},
            {"no_victim": 3},
            {"kill_timeout": 2, "no_victim": 1},
            {"no_victim": 3},
            {"no_victim": 3},
        ]

        kills_total += sum(p.summary["lmkd_kills"] for p in points)
        blocked_total += sum(p.summary["lmkd_blocked_steps"] for p in points)
        kt_total += sum(
            p.summary["lmkd_blocked_reason_counts.kill_timeout"] for p in points
        )
        nv_total += sum(
            p.summary["lmkd_blocked_reason_counts.no_victim"] for p in points
        )
        pids_total += sum(len(p.lmkd_killed_pids) for p in points)
        records_total += sum(len(p.lmkd_kill_records) for p in points)
        reason_entries_total += sum(len(p.lmkd_blocked_reason_counts) for p in points)
        freed_total += sum(k.freed_kb for p in points for k in p.lmkd_kill_records)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 6 * SCALE_ROUNDS
    assert blocked_total == 14 * SCALE_ROUNDS
    assert kt_total == 4 * SCALE_ROUNDS
    assert nv_total == 10 * SCALE_ROUNDS
    assert pids_total == 6 * SCALE_ROUNDS
    assert records_total == 6 * SCALE_ROUNDS
    assert reason_entries_total == 6 * SCALE_ROUNDS
    assert freed_total == 600 * SCALE_ROUNDS
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"kills per round=6 blocked per round=14 kill_timeout per round=4 "
        f"no_victim per round=10 pids per round=6 records per round=6 "
        f"reason_entries per round=6 freed per round=600"
    )
    check_budget(
        "memcg_global_lmkd_detail_scale",
        elapsed,
        SCALE_BUDGET_MS,
        detail,
    )


def main() -> int:
    bench_detail_whatif()
    bench_detail_cost_benefit()
    bench_detail_scale()
    if failures:
        print("BENCH MEMCG_GLOBAL_LMKD_DETAIL FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_LMKD_DETAIL ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
