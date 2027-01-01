#!/usr/bin/env python3
"""`memcg_global.py` 组可压缩性 × 非线性 zram 压缩 × 压缩 CPU → 整机 some 反馈微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 knowledge/04 4.11 节（7.26）：
- memcg_global_zram_compress_bn：走查 BN 主场景（bg 受 memory.low 600 保护、fg `compressibility=0.5`，
  `ratio=3.0`、zram 1 000、link min 200 / low 500 + `ZramCompressConfig(5.12 / 10.24 / 5.12 / 0.512 / some 4.0)`，
  free 800、charge(302, anon 500)）；每轮断言 `(free 400, zram 200, swapped 300, some 11.0, zram_compress_ms 2.25,
  zram_compress_cost_some 9.0)`
- memcg_global_zram_compress_bo：走查 BO 两组不同 c（alpha c=1.0 → r_eff 3.0；beta c=0.5 → r_eff 1.5；
  charge 到不可换出的 alpha_app），每轮断言 `(free 568, zram 332, swapped 600, donors ("alpha","beta"),
  some 18.0, zram_compress_ms 4.0, zram_compress_cost_some 16.0)`
- memcg_global_zram_compress_cost_scan：走查 BS 底座上的 `link.low_kb [400, 500] × link.protect_low [True, False]`
  代价-收益扫描 4 点，每轮断言 swapped `[298, 298, 300, 449]`、free_floor `[400, 400, 400, 500]`、
  zram_peak `[198, 198, 200, 249]`、`zram_compress_ms [2.235, 2.235, 2.25, 2.995]`、
  `zram_compress_cost_some [8.94, 8.94, 9.0, 11.98]`、some（峰）`[10.94, 10.94, 11.0, 13.98]`、
  protected `[1, 0, 1, 0]`、donor_steps `[1, 1, 1, 2]`（第 4 行 low 500 + 保护关：fg 只能换出 300、缺口递补给
  bg（c=1.0）再按 r_eff 3.0 换 149 → 一步内混合两种压缩比：`2.25 + 0.745 = 2.995 ms` → `11.98` 点 → some 13.98）

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_zram_compress.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, MemcgGlobalLink  # noqa: E402
from sysperf.memcg_global_cost_benefit import (  # noqa: E402
    run_memcg_global_cost_benefit_scan,
)
from sysperf.watermark import KSWAPD  # noqa: E402
from sysperf.zram_compress import ZramCompressConfig  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
BN_BUDGET_MS = 3000.0  # 500 轮 × 走查 BN 单步整机联动（r_eff 1.5 + 非线性压缩耗时 + some 反馈）
BO_BUDGET_MS = 3000.0  # 500 轮 × 走查 BO 单步两组不同 c（逐组取 c 折算 + 两次 _swap_out）
SCAN_BUDGET_MS = 3000.0  # 100 轮 × 4 点代价-收益扫描（含行指标两新键与 pareto）

BN_ROUNDS = 500
BO_ROUNDS = 500
SCAN_ROUNDS = 100

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _zc() -> ZramCompressConfig:
    """走查统一的非线性 zram 配置：b=5.12、h=10.24、d=5.12、k=0.512、some=4.0/ms。"""
    return ZramCompressConfig(
        compress_ms_per_mb=5.12,
        incompressible_ms_per_mb=10.24,
        decompress_ms_per_mb=5.12,
        copy_ms_per_mb=0.512,
        some_per_compress_ms=4.0,
    )


# ---------------------------------------------------------------------------
# 基准 1：走查 BN（单组 c=0.5 → r_eff 1.5）
# ---------------------------------------------------------------------------


def _bn_groups():
    return [
        MemcgGroupConfig("bg", low_kb=600),
        MemcgGroupConfig("fg", compressibility=0.5),
    ]


def _bn_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def bench_memcg_global_zram_compress_bn() -> None:
    link_config = GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())
    start = time.perf_counter()
    swapped_sum = 0
    free_sum = 0
    zram_sum = 0
    ms_sum = 0.0
    cost_some_sum = 0.0
    some_sum = 0.0
    for _ in range(BN_ROUNDS):
        link = MemcgGlobalLink(
            _bn_groups(),
            _bn_members(),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0),
            link=link_config,
            free_kb=800,
        )
        step = link.step([MemcgCharge(302, anon_kb=500)], 0)
        assert step.action == KSWAPD
        assert (step.free_kb, step.zram_used_kb) == (400, 200)
        assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 300)
        assert step.donor_groups == ("fg",)
        assert step.protected_groups == ("bg",)
        assert step.under_min_kb == 0
        assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (11.0, 0.0)
        assert (step.compress_ms, step.swap_cost_some) == (0.0, 0.0)
        assert (step.zram_compress_ms, step.zram_compress_cost_some) == (2.25, 9.0)
        summary = link.summary()
        assert summary["global_swapped_kb"] == 300
        assert summary["global_zram_compress_ms"] == 2.25
        assert summary["global_zram_compress_cost_some"] == 9.0
        assert summary["sys_psi_some_avg10"] == 11.0
        assert summary["groups"]["fg"]["swapped_kb"] == 0

        swapped_sum += step.swapped_kb
        free_sum += step.free_kb
        zram_sum += step.zram_used_kb
        ms_sum = round(ms_sum + summary["global_zram_compress_ms"], 3)
        cost_some_sum = round(
            cost_some_sum + summary["global_zram_compress_cost_some"], 3
        )
        some_sum = round(some_sum + summary["sys_psi_some_avg10"], 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_sum == 300 * BN_ROUNDS
    assert free_sum == 400 * BN_ROUNDS
    assert zram_sum == 200 * BN_ROUNDS
    assert ms_sum == round(2.25 * BN_ROUNDS, 3)
    assert cost_some_sum == round(9.0 * BN_ROUNDS, 3)
    assert some_sum == round(11.0 * BN_ROUNDS, 3)
    detail = (
        f"{BN_ROUNDS} iterations × walkthrough BN single-step global reclaim "
        f"(fg compressibility 0.5 → r_eff 1.5, compress 5.12 / incompressible 10.24 / "
        f"some 4.0 per ms), avg {elapsed / BN_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_sum // BN_ROUNDS} "
        f"free_kb per round={free_sum // BN_ROUNDS} "
        f"zram_used_kb per round={zram_sum // BN_ROUNDS} "
        f"zram_compress_ms per round={ms_sum / BN_ROUNDS:.3f} "
        f"zram_compress_cost_some per round={cost_some_sum / BN_ROUNDS:.3f} "
        f"psi some end per round={some_sum / BN_ROUNDS:.3f} "
        f"(c=1.0 control: swapped 299 / zram 99 / 1.495 ms / some 7.98)"
    )
    check_budget("memcg_global_zram_compress_bn", elapsed, BN_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 基准 2：走查 BO（两组不同 c：alpha 1.0 / beta 0.5）
# ---------------------------------------------------------------------------


def _bo_groups():
    return [MemcgGroupConfig("alpha"), MemcgGroupConfig("beta", compressibility=0.5)]


def _bo_members():
    return [
        MemcgMember("alpha_cached", 501, "alpha", 300, anon_kb=200, state=CACHED),
        MemcgMember("alpha_app", 502, "alpha", 0, anon_kb=0, state=ACTIVE),
        MemcgMember("beta_cached", 503, "beta", 800, anon_kb=400, state=CACHED),
    ]


def bench_memcg_global_zram_compress_bo() -> None:
    link_config = GlobalLinkConfig(min_kb=200, low_kb=600, zram_compress=_zc())
    start = time.perf_counter()
    swapped_sum = 0
    free_sum = 0
    zram_sum = 0
    ms_sum = 0.0
    cost_some_sum = 0.0
    some_sum = 0.0
    for _ in range(BO_ROUNDS):
        link = MemcgGlobalLink(
            _bo_groups(),
            _bo_members(),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0),
            link=link_config,
            free_kb=700,
        )
        step = link.step([MemcgCharge(502, anon_kb=400)], 0)
        assert step.action == KSWAPD
        assert (step.free_kb, step.zram_used_kb) == (568, 332)
        assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 600)
        assert step.donor_groups == ("alpha", "beta")
        assert step.protected_groups == ()
        assert step.under_min_kb == 0
        assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (18.0, 0.0)
        assert (step.zram_compress_ms, step.zram_compress_cost_some) == (4.0, 16.0)
        summary = link.summary()
        assert summary["global_swapped_kb"] == 600
        assert summary["zram_peak_kb"] == 332
        assert summary["global_zram_compress_ms"] == 4.0
        assert summary["global_zram_compress_cost_some"] == 16.0
        assert summary["sys_psi_some_avg10"] == 18.0
        assert summary["global_donor_steps"] == {"alpha": 1, "beta": 1}

        swapped_sum += step.swapped_kb
        free_sum += step.free_kb
        zram_sum += step.zram_used_kb
        ms_sum = round(ms_sum + summary["global_zram_compress_ms"], 3)
        cost_some_sum = round(
            cost_some_sum + summary["global_zram_compress_cost_some"], 3
        )
        some_sum = round(some_sum + summary["sys_psi_some_avg10"], 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_sum == 600 * BO_ROUNDS
    assert free_sum == 568 * BO_ROUNDS
    assert zram_sum == 332 * BO_ROUNDS
    assert ms_sum == round(4.0 * BO_ROUNDS, 3)
    assert cost_some_sum == round(16.0 * BO_ROUNDS, 3)
    assert some_sum == round(18.0 * BO_ROUNDS, 3)
    detail = (
        f"{BO_ROUNDS} iterations × walkthrough BO two groups with different compressibility "
        f"(alpha 1.0 → r_eff 3.0 swaps 200 / beta 0.5 → r_eff 1.5 swaps 400), "
        f"avg {elapsed / BO_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_sum // BO_ROUNDS} "
        f"free_kb per round={free_sum // BO_ROUNDS} "
        f"zram_used_kb per round={zram_sum // BO_ROUNDS} "
        f"zram_compress_ms per round={ms_sum / BO_ROUNDS:.3f} "
        f"zram_compress_cost_some per round={cost_some_sum / BO_ROUNDS:.3f} "
        f"psi some end per round={some_sum / BO_ROUNDS:.3f} "
        f"(no-zram control: swapped 448 / zram 148 / some 2.0)"
    )
    check_budget("memcg_global_zram_compress_bo", elapsed, BO_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 基准 3：走查 BS 底座上的代价-收益扫描（low_kb × protect_low 4 点）
# ---------------------------------------------------------------------------


def bench_memcg_global_zram_compress_cost_scan() -> None:
    steps = [(0, [MemcgCharge(302, anon_kb=500)])]
    link = GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())
    start = time.perf_counter()
    swapped_total = 0
    free_total = 0
    zram_total = 0
    ms_total = 0.0
    cost_some_total = 0.0
    some_total = 0.0
    for _ in range(SCAN_ROUNDS):
        report = run_memcg_global_cost_benefit_scan(
            _bn_groups(),
            _bn_members,
            steps,
            low_kb=(400, 500),
            protect_low=(True, False),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0),
            link=link,
            free_kb=800,
        )
        assert len(report) == 4
        assert report.axis_names == ("link.low_kb", "link.protect_low")
        swapped = [r.swapped_kb for r in report.rows]
        assert swapped == [298, 298, 300, 449]
        assert [r.free_floor_kb for r in report.rows] == [400, 400, 400, 500]
        assert [r.zram_peak_kb for r in report.rows] == [198, 198, 200, 249]
        assert [r.zram_compress_ms for r in report.rows] == [
            2.235,
            2.235,
            2.25,
            2.995,
        ]
        assert [r.zram_compress_cost_some for r in report.rows] == [
            8.94,
            8.94,
            9.0,
            11.98,
        ]
        assert [r.sys_psi_some_avg10 for r in report.rows] == [
            10.94,
            10.94,
            11.0,
            13.98,
        ]
        assert [r.sys_psi_peak_some_avg10 for r in report.rows] == [
            10.94,
            10.94,
            11.0,
            13.98,
        ]
        assert [r.protected_steps_total for r in report.rows] == [1, 0, 1, 0]
        assert [r.donor_steps_total for r in report.rows] == [1, 1, 1, 2]
        # 第 4 行（low 500 + 保护关）一步内混合两种压缩比：fg 300（2.25 ms）+ bg 149（0.745 ms）
        row4 = report.find(500, False)
        assert row4.swapped_kb == 449
        assert row4.free_floor_kb == 500
        assert row4.zram_peak_kb == 249
        assert row4.zram_compress_ms == 2.995
        assert row4.zram_compress_cost_some == 11.98
        assert row4.sys_psi_some_avg10 == 13.98
        assert all(r.compress_ms == 0.0 and r.swap_cost_some == 0.0 for r in report.rows)
        assert all(r.under_min_steps == 0 and r.under_min_peak_kb == 0 for r in report.rows)
        assert all(r.sys_psi_full_avg10 == 0.0 for r in report.rows)
        front = report.pareto(("zram_compress_ms", "under_min_peak_kb"))
        assert [(r.low_kb, r.protect_low) for r in front] == [(400, True)]

        swapped_total += sum(swapped)
        free_total += sum(r.free_floor_kb for r in report.rows)
        zram_total += sum(r.zram_peak_kb for r in report.rows)
        ms_total = round(
            ms_total + round(sum(r.zram_compress_ms for r in report.rows), 3), 3
        )
        cost_some_total = round(
            cost_some_total
            + round(sum(r.zram_compress_cost_some for r in report.rows), 3),
            3,
        )
        some_total = round(
            some_total + round(sum(r.sys_psi_some_avg10 for r in report.rows), 3), 3
        )
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 1345 * SCAN_ROUNDS
    assert free_total == 1700 * SCAN_ROUNDS
    assert zram_total == 845 * SCAN_ROUNDS
    assert ms_total == round(9.715 * SCAN_ROUNDS, 3)
    assert cost_some_total == round(38.86 * SCAN_ROUNDS, 3)
    assert some_total == round(46.86 * SCAN_ROUNDS, 3)
    detail = (
        f"{SCAN_ROUNDS} iterations × 4-point cost-benefit scan on walkthrough BS base "
        f"(low_kb [400,500] × protect_low [True,False], fg compressibility 0.5 + non-linear zram; "
        f"row 4 low 500 / protect off mixes fg 300 @1.5 + bg 149 @3.0), "
        f"avg {elapsed / SCAN_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // SCAN_ROUNDS} "
        f"free_floor_kb per round={free_total // SCAN_ROUNDS} "
        f"zram_peak_kb per round={zram_total // SCAN_ROUNDS} "
        f"zram_compress_ms per round={ms_total / SCAN_ROUNDS:.3f} "
        f"zram_compress_cost_some per round={cost_some_total / SCAN_ROUNDS:.3f} "
        f"psi some end per round={some_total / SCAN_ROUNDS:.3f}; "
        f"pareto((zram_compress_ms, under_min_peak_kb)) keeps low 400 / protect on"
    )
    check_budget("memcg_global_zram_compress_cost_scan", elapsed, SCAN_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_global_zram_compress_bn()
    bench_memcg_global_zram_compress_bo()
    bench_memcg_global_zram_compress_cost_scan()
    if failures:
        print("BENCH MEMCG_GLOBAL_ZRAM_COMPRESS FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_ZRAM_COMPRESS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
