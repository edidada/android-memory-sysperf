#!/usr/bin/env python3
"""`memcg_global_whatif.py` 整机联动 what-if 的 LMKD 兜底新轴微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 knowledge/04 4.15 节（7.30）：`link.lmkd.min_adj / link.lmkd.kill_timeout_ms / link.lmkd.kill_heaviest` 三条轴 +
扁平化 Lmkd 指标（`lmkd_kills / lmkd_blocked_steps / lmkd_blocked_reason_counts.*`）：
- memcg_global_lmkd_whatif_min_adj：走查 CM 网格（CI 底座 v1 101 adj 900 anon 100 / v2 102 adj 800 anon 100 /
  top 103 adj 0 ACTIVE，zram 上限 0、min 200 / low 500、base lmkd min_adj 800 / timeout 1000、free 200、
  steps `(0, charge(103, anon 200)) / (500, []) / (1000, [])`；轴 `link.lmkd.min_adj [750, 800, 850]`）；
  每轮断言 `lmkd_kills [2,2,1] / lmkd_blocked_steps [2,2,3] / under_min_steps [2,2,3] / free_kb [200,200,100] /
  some [14.4,14.4,36.0] / group.app.usage_kb [200,200,300]`
- memcg_global_lmkd_whatif_kill_heaviest：走查 CN 网格（单组 app：l1 301 adj 900 anon 100 / l2 302 adj 900 anon 100 /
  h 303 adj 900 anon 400 / top 304 adj 0 ACTIVE，min 300 / low 500、lmkd min_adj 900 / timeout 0、free 500、
  `(0, charge(304, anon 500))`；轴 `link.lmkd.kill_heaviest [True, False]`）；
  每轮断言 `lmkd_kills [1,3] / free_kb [400,600] / some [6.0,0.96] / peak some [15.0,15.0] / usage [700,500]`
- memcg_global_lmkd_whatif_mixed_queries：走查 CP 的 `min_adj [800, 850] × kill_timeout_ms [0, 1000]` 2×2 网格 +
  查询层（`marginal` / `pivot` / `pareto` / `score` / `find` / `rows`）；每轮断言
  `lmkd_kills 6 / lmkd_blocked_steps 8 / under_min_steps 8 / some 92.8` 与查询层结果

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_lmkd_whatif.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
MIN_ADJ_BUDGET_MS = 3000.0  # 150 轮 × 走查 CM 3 点网格（每点 3 步回放 + 扁平化）
HEAVIEST_BUDGET_MS = 3000.0  # 200 轮 × 走查 CN 2 点网格（每点 1 步回放 + 连杀 relieve）
QUERY_BUDGET_MS = 3000.0  # 100 轮 × 走查 CP 4 点网格 + marginal / pivot / pareto / score / find / rows

MIN_ADJ_ROUNDS = 150
HEAVIEST_ROUNDS = 200
QUERY_ROUNDS = 100

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _ci_groups() -> list[MemcgGroupConfig]:
    return [MemcgGroupConfig("app")]


def _ci_members() -> list[MemcgMember]:
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps() -> list[tuple[int, list[MemcgCharge]]]:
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
        lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000),
    )


# ---------------------------------------------------------------------------
# 基准 1：走查 CM（link.lmkd.min_adj [750, 800, 850]）
# ---------------------------------------------------------------------------


def bench_memcg_global_lmkd_whatif_min_adj() -> None:
    start = time.perf_counter()
    kills_total = 0
    blocked_total = 0
    under_min_total = 0
    free_sum = 0
    some_sum = 0.0
    for _ in range(MIN_ADJ_ROUNDS):
        res = run_memcg_global_grid(
            _ci_groups(),
            _ci_members,
            _ci_steps(),
            {"link.lmkd.min_adj": [750, 800, 850]},
            config=_ci_config(),
            link=_ci_link(),
            free_kb=200,
        )
        assert len(res) == 3
        assert res.values("lmkd_kills") == [2, 2, 1]
        assert res.values("lmkd_blocked_steps") == [2, 2, 3]
        assert res.values("lmkd_blocked_reason_counts.kill_timeout") == [2, 2, 2]
        assert res.values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 1]
        assert res.values("under_min_steps") == [2, 2, 3]
        assert res.values("free_kb") == [200, 200, 100]
        assert res.values("sys_psi_some_avg10") == [14.4, 14.4, 36.0]
        assert res.values("sys_psi_full_avg10") == [4.8, 4.8, 12.0]
        assert res.values("group.app.usage_kb") == [200, 200, 300]
        kills_total += sum(res.values("lmkd_kills"))
        blocked_total += sum(res.values("lmkd_blocked_steps"))
        under_min_total += sum(res.values("under_min_steps"))
        free_sum += sum(res.values("free_kb"))
        some_sum = round(some_sum + sum(res.values("sys_psi_some_avg10")), 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 5 * MIN_ADJ_ROUNDS
    assert blocked_total == 7 * MIN_ADJ_ROUNDS
    assert under_min_total == 7 * MIN_ADJ_ROUNDS
    assert free_sum == 500 * MIN_ADJ_ROUNDS
    assert some_sum == round(64.8 * MIN_ADJ_ROUNDS, 3)
    detail = (
        f"{MIN_ADJ_ROUNDS} iterations × walkthrough CM grid (link.lmkd.min_adj [750, 800, 850] on CI base: "
        f"v1 101 adj 900 anon 100 / v2 102 adj 800 anon 100 / top 103 adj 0 ACTIVE, zram limit 0, "
        f"min 200 / low 500, base lmkd min_adj 800 / timeout 1000, free 200, 3 steps ts 0 / 500 / 1000); "
        f"avg {elapsed / MIN_ADJ_ROUNDS:.4f} ms/round; "
        f"lmkd_kills per round={kills_total // MIN_ADJ_ROUNDS} "
        f"lmkd_blocked_steps per round={blocked_total // MIN_ADJ_ROUNDS} "
        f"under_min_steps per round={under_min_total // MIN_ADJ_ROUNDS} "
        f"free_kb sum per round={free_sum // MIN_ADJ_ROUNDS} "
        f"psi some sum per round={some_sum / MIN_ADJ_ROUNDS:.3f}"
    )
    check_budget("memcg_global_lmkd_whatif_min_adj", elapsed, MIN_ADJ_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 基准 2：走查 CN（link.lmkd.kill_heaviest [True, False]）
# ---------------------------------------------------------------------------


def _cn_members() -> list[MemcgMember]:
    return [
        MemcgMember("l1", 301, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("l2", 302, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("h", 303, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("top", 304, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _cn_steps() -> list[tuple[int, list[MemcgCharge]]]:
    return [(0, [MemcgCharge(304, anon_kb=500)])]


def _cn_link() -> GlobalLinkConfig:
    return GlobalLinkConfig(
        min_kb=300,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=900, kill_timeout_ms=0, kill_heaviest=True),
    )


def bench_memcg_global_lmkd_whatif_kill_heaviest() -> None:
    start = time.perf_counter()
    kills_total = 0
    free_sum = 0
    some_sum = 0.0
    peak_sum = 0.0
    for _ in range(HEAVIEST_ROUNDS):
        res = run_memcg_global_grid(
            _ci_groups(),
            _cn_members,
            _cn_steps(),
            {"link.lmkd.kill_heaviest": [True, False]},
            config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
            link=_cn_link(),
            free_kb=500,
        )
        assert len(res) == 2
        assert res.values("lmkd_kills") == [1, 3]
        assert res.values("lmkd_blocked_steps") == [0, 0]
        assert res.values("free_kb") == [400, 600]
        assert res.values("sys_psi_some_avg10") == [6.0, 0.96]
        assert res.values("sys_psi_peak_some_avg10") == [15.0, 15.0]
        assert res.values("group.app.usage_kb") == [700, 500]
        kills_total += sum(res.values("lmkd_kills"))
        free_sum += sum(res.values("free_kb"))
        some_sum = round(some_sum + sum(res.values("sys_psi_some_avg10")), 3)
        peak_sum = round(peak_sum + sum(res.values("sys_psi_peak_some_avg10")), 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 4 * HEAVIEST_ROUNDS
    assert free_sum == 1000 * HEAVIEST_ROUNDS
    assert some_sum == round(6.96 * HEAVIEST_ROUNDS, 3)
    assert peak_sum == round(30.0 * HEAVIEST_ROUNDS, 3)
    detail = (
        f"{HEAVIEST_ROUNDS} iterations × walkthrough CN grid (link.lmkd.kill_heaviest [True, False]: "
        f"l1 301 adj 900 anon 100 / l2 302 adj 900 anon 100 / h 303 adj 900 anon 400 / top 304 adj 0 ACTIVE, "
        f"zram limit 0, min 300 / low 500, lmkd min_adj 900 / timeout 0, free 500, charge(304, anon 500)); "
        f"avg {elapsed / HEAVIEST_ROUNDS:.4f} ms/round; "
        f"lmkd_kills per round={kills_total // HEAVIEST_ROUNDS} "
        f"free_kb sum per round={free_sum // HEAVIEST_ROUNDS} "
        f"psi some sum per round={some_sum / HEAVIEST_ROUNDS:.3f} "
        f"psi peak some sum per round={peak_sum / HEAVIEST_ROUNDS:.3f}"
    )
    check_budget(
        "memcg_global_lmkd_whatif_kill_heaviest", elapsed, HEAVIEST_BUDGET_MS, detail
    )


# ---------------------------------------------------------------------------
# 基准 3：走查 CP（min_adj × kill_timeout_ms 2×2 + 查询层）
# ---------------------------------------------------------------------------


def bench_memcg_global_lmkd_whatif_mixed_queries() -> None:
    start = time.perf_counter()
    kills_total = 0
    blocked_total = 0
    under_min_total = 0
    some_sum = 0.0
    for _ in range(QUERY_ROUNDS):
        res = run_memcg_global_grid(
            _ci_groups(),
            _ci_members,
            _ci_steps(),
            {
                "link.lmkd.min_adj": [800, 850],
                "link.lmkd.kill_timeout_ms": [0, 1000],
            },
            config=_ci_config(),
            link=_ci_link(),
            free_kb=200,
        )
        assert len(res) == 4
        assert res.values("lmkd_kills") == [2, 2, 1, 1]
        assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
        assert res.values("under_min_steps") == [0, 2, 3, 3]
        assert res.values("sys_psi_some_avg10") == [6.4, 14.4, 36.0, 36.0]
        kills = res.values("lmkd_kills")
        blocked = res.values("lmkd_blocked_steps")
        under_min = res.values("under_min_steps")
        some = res.values("sys_psi_some_avg10")

        assert res.marginal("link.lmkd.min_adj", "lmkd_kills") == {800: 2.0, 850: 1.0}
        assert res.marginal("link.lmkd.kill_timeout_ms", "sys_psi_some_avg10") == {
            0: 21.2,
            1000: 25.2,
        }
        assert res.pivot(
            "link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_blocked_reason_counts.kill_timeout"
        ) == {
            (800, 0): 0.0,
            (800, 1000): 2.0,
            (850, 0): 0.0,
            (850, 1000): 2.0,
        }
        front = res.pareto(
            [
                "lmkd_kills",
                "lmkd_blocked_steps",
                "under_min_steps",
                "sys_psi_some_avg10",
                "sys_psi_peak_some_avg10",
            ]
        )
        assert len(front) == 2
        assert front[0].params == {"link.lmkd.min_adj": 800, "link.lmkd.kill_timeout_ms": 0}
        assert front[1].params == {"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 0}
        ranked = res.score(
            {
                "lmkd_blocked_steps": 1.0,
                "lmkd_blocked_reason_counts.kill_timeout": 1.0,
            }
        )
        assert [s for _, s in ranked] == [0.0, 1.0, 1.666667, 2.0]
        assert res.find({"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000}) is res.points[3]
        assert len(res.rows(["lmkd_kills", "under_min_steps"])) == 4

        kills_total += sum(kills)
        blocked_total += sum(blocked)
        under_min_total += sum(under_min)
        some_sum = round(some_sum + sum(some), 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 6 * QUERY_ROUNDS
    assert blocked_total == 8 * QUERY_ROUNDS
    assert under_min_total == 8 * QUERY_ROUNDS
    assert some_sum == round(92.8 * QUERY_ROUNDS, 3)
    detail = (
        f"{QUERY_ROUNDS} iterations × walkthrough CP 2×2 grid + query layer (link.lmkd.min_adj [800, 850] × "
        f"link.lmkd.kill_timeout_ms [0, 1000] on CI base, min 200 / low 500, base lmkd min_adj 800 / timeout 1000, "
        f"free 200, 3 steps ts 0 / 500 / 1000; marginal / pivot / pareto / score / find / rows each round); "
        f"avg {elapsed / QUERY_ROUNDS:.4f} ms/round; "
        f"lmkd_kills per round={kills_total // QUERY_ROUNDS} "
        f"lmkd_blocked_steps per round={blocked_total // QUERY_ROUNDS} "
        f"under_min_steps per round={under_min_total // QUERY_ROUNDS} "
        f"psi some sum per round={some_sum / QUERY_ROUNDS:.3f}"
    )
    check_budget("memcg_global_lmkd_whatif_mixed_queries", elapsed, QUERY_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_global_lmkd_whatif_min_adj()
    bench_memcg_global_lmkd_whatif_kill_heaviest()
    bench_memcg_global_lmkd_whatif_mixed_queries()
    if failures:
        print("BENCH MEMCG_GLOBAL_LMKD_WHATIF FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_LMKD_WHATIF ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
