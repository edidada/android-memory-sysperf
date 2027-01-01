#!/usr/bin/env python3
"""`memcg_global.py` 整机联动层微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `MemcgGlobalLink`（knowledge/04 4.8 节）：
- memcg_global_low_protection：走查 AH（bg 受 `memory.low` 600 保护、fg 可回收 300、ACTIVE 成员 1 个，
  free 800、整机 min 200 / low 500、charge fg_app 500）每轮跑两次：protect_low=True（swapped 300 / free 450 /
  donors (fg,) / protected (bg,)）与 protect_low=False（swapped 399 / free 500 / donors (fg, bg)）
- memcg_global_psi_steps：走查 AJ 的 5 步（charge 400 / 400 / 400 / 100 / 空；kswapd → direct → direct →
  kswapd → kswapd），断言每步 action、free、swapped、zram 与整机 PSI some/full，合计换出 2 300 kB / zram 1 148 kB

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, MemcgGlobalLink  # noqa: E402
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
LOW_PROTECTION_BUDGET_MS = 3000.0  # 200 轮 × 走查 AH 两次（protect_low 开 / 关，各 2 组 3 成员 1 步）
PSI_STEPS_BUDGET_MS = 3000.0  # 200 轮 × 走查 AJ 5 步（1 组 1 成员，kswapd / direct 混合）

LOW_PROTECTION_ROUNDS = 200
PSI_STEPS_ROUNDS = 200

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _ah_groups():
    return [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]


def _ah_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def bench_memcg_global_low_protection() -> None:
    start = time.perf_counter()
    swapped_total = 0
    for _ in range(LOW_PROTECTION_ROUNDS):
        protected_link = MemcgGlobalLink(
            _ah_groups(),
            _ah_members(),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
        on = protected_link.step([MemcgCharge(302, anon_kb=500)], 0)
        assert on.action == KSWAPD
        assert on.swapped_kb == 300
        assert on.donor_groups == ("fg",)
        assert on.protected_groups == ("bg",)
        assert (on.free_kb, on.zram_used_kb) == (450, 150)
        assert (on.sys_psi_some_avg10, on.sys_psi_full_avg10) == (2.0, 0.0)

        open_link = MemcgGlobalLink(
            _ah_groups(),
            _ah_members(),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
            link=GlobalLinkConfig(min_kb=200, low_kb=500, protect_low=False),
            free_kb=800,
        )
        off = open_link.step([MemcgCharge(302, anon_kb=500)], 0)
        assert off.swapped_kb == 399
        assert off.donor_groups == ("fg", "bg")
        assert (off.free_kb, off.zram_used_kb) == (500, 199)
        assert off.protected_groups == ()

        swapped_total += on.swapped_kb + off.swapped_kb
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 699 * LOW_PROTECTION_ROUNDS
    detail = (
        f"{LOW_PROTECTION_ROUNDS} iterations × walkthrough AH (protect_low on + off, "
        f"2 groups 3 members 1 step each), avg {elapsed / LOW_PROTECTION_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // LOW_PROTECTION_ROUNDS} "
        f"(on=300 off=399) free on=450 off=500 donors on=(fg,) off=(fg, bg) "
        f"protected on=(bg,) sys_psi_some=2.0"
    )
    check_budget(
        "memcg_global_low_protection", elapsed, LOW_PROTECTION_BUDGET_MS, detail
    )


def _aj_link():
    return MemcgGlobalLink(
        [MemcgGroupConfig("app")],
        [MemcgMember("app_cache", 101, "app", 500, anon_kb=1_000, state=CACHED)],
        config=MemcgConfig(zram_limit_kb=5_000, compress_ratio=2.0),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=600,
    )


def bench_memcg_global_psi_steps() -> None:
    expected_actions = [KSWAPD, DIRECT_RECLAIM, DIRECT_RECLAIM, KSWAPD, KSWAPD]
    expected_swapped = [599, 799, 799, 103, 0]
    expected_free = [500, 500, 500, 452, 452]
    expected_psi = [(2.0, 0.0), (17.0, 0.0), (32.0, 12.0), (34.0, 6.0), (36.0, 3.0)]
    charges = [[MemcgCharge(101, anon_kb=400)] for _ in range(3)]
    charges.append([MemcgCharge(101, anon_kb=100)])
    charges.append([])

    start = time.perf_counter()
    swapped_total = 0
    for _ in range(PSI_STEPS_ROUNDS):
        link = _aj_link()
        for i in range(5):
            step = link.step(charges[i], i * 1_000)
            assert step.action == expected_actions[i]
            assert step.swapped_kb == expected_swapped[i]
            assert step.free_kb == expected_free[i]
            assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == expected_psi[i]
            swapped_total += step.swapped_kb
        summary = link.summary()
        assert summary["global_swapped_kb"] == 2_300
        assert summary["zram_peak_kb"] == 1_148
        assert (summary["global_kswapd_steps"], summary["global_direct_steps"]) == (3, 2)
        assert summary["global_donor_steps"] == {"app": 4}
        assert summary["under_min_steps"] == 0
    elapsed = (time.perf_counter() - start) * 1000.0

    assert swapped_total == 2_300 * PSI_STEPS_ROUNDS
    detail = (
        f"{PSI_STEPS_ROUNDS} iterations × walkthrough AJ 5 steps "
        f"(kswapd / direct / direct / kswapd / kswapd), "
        f"avg {elapsed / PSI_STEPS_ROUNDS:.4f} ms/round; "
        f"swapped_kb per round={swapped_total // PSI_STEPS_ROUNDS} zram_peak=1148 "
        f"sys_psi end some=36.0 full=3.0 peak full=12.0"
    )
    check_budget("memcg_global_psi_steps", elapsed, PSI_STEPS_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_global_low_protection()
    bench_memcg_global_psi_steps()
    if failures:
        print("BENCH MEMCG_GLOBAL FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
