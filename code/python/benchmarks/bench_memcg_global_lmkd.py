#!/usr/bin/env python3
"""`memcg_global.py` 整机补不满 min 水位 → LMKD 兜底杀进程微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 knowledge/04 4.14 节（7.29）：
- memcg_global_lmkd_under_min_kill：走查 CH 主场景（单组 app：app_cache adj 500 anon 200 / app_bg adj 700 anon 300，
  zram 上限 0、link min 200 / low 500 + `LinkLmkdConfig(min_adj 600, kill_timeout 1000)`，free 600、
  charge(102, anon 500) → free 100 direct、整机回收 0 → LMKD 杀 app_bg（freed 800）补到 free 900，some 15.0 → 6.0）；
  每轮断言 `(kills 1 pid 102 freed 800, free 900, blocked None, under_min 0, some 6.0, peak 15.0)`
- memcg_global_lmkd_cooldown_chain：走查 CI 三步序列（v1 adj 900 anon 100 / v2 adj 800 anon 100 / top adj 0 ACTIVE，
  free 200、charge(103, anon 200)、min 200 / low 500、`min_adj 800 / kill_timeout_ms 1000`，ts 0 / 500 / 1000）：
  步 1 杀 v1(101) 后冷却挡住（blocked kill_timeout，under_min 100，some 6.0）；步 2 无 kill（some 21.0，full 0.0）；
  步 3 ts 1000 冷却解除杀 v2(102) 补到 free 200（some 36.0 / full 12.0 → relieve 14.4 / 4.8）；
  每轮断言 `lmkd_kills 2 / blocked_steps 2 / killed_pids [101,102] / under_min_steps 2 / free 200 / some 14.4 / full 4.8`
- memcg_global_lmkd_victim_choice：走查 CK 的跨组 victim 选择（bg_a 401 adj 800 anon 100、fg_a 402 adj 900 anon 100、
  fg_b 403 adj 900 anon 300、fg_top 404 adj 0 ACTIVE，free 300、charge(404, anon 300)，min 500 / low 800、
  `min_adj 800 / kill_timeout_ms 0`）：Heavy 变体 `kill_heaviest=True` 击杀顺序 [403, 402, 401]（三次 relieve
  some 15.0 → 6.0 → 2.4 → 0.96）；Light 变体 `kill_heaviest=False` 顺序 [402, 403, 401]；每轮两变体都断言
  `(free 500, kills 3, some 0.96, peak 15.0, blocked None)`

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_lmkd.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import (  # noqa: E402
    GlobalLinkConfig,
    LinkLmkdConfig,
    MemcgGlobalLink,
)
from sysperf.watermark import DIRECT_RECLAIM  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
KILL_BUDGET_MS = 3000.0  # 500 轮 × 走查 CH 单步（整机回收失败 → LMKD 选 victim + _kill + relieve）
COOLDOWN_BUDGET_MS = 3000.0  # 100 轮 × 走查 CI 三步序列（冷却挡 kill / 连续 direct / 到点再杀）
VICTIM_BUDGET_MS = 3000.0  # 200 轮 × 走查 CK 两变体（跨组 victim 排序 × 3 连杀 × 3 次 relieve）

KILL_ROUNDS = 500
COOLDOWN_ROUNDS = 100
VICTIM_ROUNDS = 200

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# 基准 1：走查 CH（单步补不满 min → LMKD 杀到 min）
# ---------------------------------------------------------------------------


def _ch_link() -> MemcgGlobalLink:
    return MemcgGlobalLink(
        [MemcgGroupConfig("app")],
        [
            MemcgMember("app_cache", 101, "app", 500, anon_kb=200, state=CACHED),
            MemcgMember("app_bg", 102, "app", 700, anon_kb=300, state=CACHED),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=600)
        ),
        free_kb=600,
    )


def bench_memcg_global_lmkd_under_min_kill() -> None:
    start = time.perf_counter()
    free_sum = 0
    freed_sum = 0
    kills_total = 0
    some_sum = 0.0
    peak_sum = 0.0
    for _ in range(KILL_ROUNDS):
        link = _ch_link()
        step = link.step([MemcgCharge(102, anon_kb=500)], 0)
        assert step.action == DIRECT_RECLAIM
        assert (step.reclaimed_file_kb, step.swapped_kb) == (0, 0)
        assert step.donor_groups == () and step.protected_groups == ()
        assert len(step.kills) == 1
        killed = step.kills[0]
        assert (killed.ts_ms, killed.group, killed.pid, killed.name) == (0, "app", 102, "app_bg")
        assert (killed.oom_score_adj, killed.freed_kb, killed.reason) == (
            700,
            800,
            "lmkd_under_min",
        )
        assert step.blocked_reason is None and step.under_min_kb == 0
        assert (step.free_kb, step.zram_used_kb) == (900, 0)
        assert (step.sys_psi_some_avg10, step.sys_psi_full_avg10) == (6.0, 0.0)
        assert link.sim.members[1].killed is True and link.sim.members[0].killed is False
        summary = link.summary()
        assert summary["lmkd_kills"] == 1
        assert summary["lmkd_killed_pids"] == [102]
        assert summary["lmkd_blocked_steps"] == 0
        assert summary["lmkd_blocked_reason_counts"] == {}
        assert summary["under_min_steps"] == 0
        assert summary["groups"]["app"]["usage_kb"] == 200
        assert summary["groups"]["app"]["killed_pids"] == []
        assert summary["sys_psi_peak_some_avg10"] == 15.0
        free_sum += step.free_kb
        freed_sum += killed.freed_kb
        kills_total += len(step.kills)
        some_sum = round(some_sum + step.sys_psi_some_avg10, 3)
        peak_sum = round(peak_sum + summary["sys_psi_peak_some_avg10"], 3)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert free_sum == 900 * KILL_ROUNDS
    assert freed_sum == 800 * KILL_ROUNDS
    assert kills_total == KILL_ROUNDS
    assert some_sum == round(6.0 * KILL_ROUNDS, 3)
    assert peak_sum == round(15.0 * KILL_ROUNDS, 3)
    detail = (
        f"{KILL_ROUNDS} iterations × walkthrough CH single step (app_cache adj 500 / app_bg adj 700, "
        f"zram limit 0, link min 200 / low 500, lmkd min_adj 600 / timeout 1000, free 600, charge(102, anon 500)); "
        f"avg {elapsed / KILL_ROUNDS:.4f} ms/round; "
        f"free_kb end per round={free_sum // KILL_ROUNDS} "
        f"freed_kb per round={freed_sum // KILL_ROUNDS} "
        f"lmkd_kills per round={kills_total // KILL_ROUNDS} "
        f"psi some end per round={some_sum / KILL_ROUNDS:.3f} "
        f"psi some peak per round={peak_sum / KILL_ROUNDS:.3f}"
    )
    check_budget("memcg_global_lmkd_under_min_kill", elapsed, KILL_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 基准 2：走查 CI（冷却挡住 → 下一步到点再杀）
# ---------------------------------------------------------------------------


def _ci_link() -> MemcgGlobalLink:
    return MemcgGlobalLink(
        [MemcgGroupConfig("app")],
        [
            MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
            MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
            MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=200,
            low_kb=500,
            lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000),
        ),
        free_kb=200,
    )


def bench_memcg_global_lmkd_cooldown_chain() -> None:
    start = time.perf_counter()
    kills_total = 0
    blocked_total = 0
    under_min_total = 0
    some_sum = 0.0
    full_sum = 0.0
    free_sum = 0
    for _ in range(COOLDOWN_ROUNDS):
        link = _ci_link()
        s1 = link.step([MemcgCharge(103, anon_kb=200)], 0)
        assert s1.action == DIRECT_RECLAIM
        assert s1.free_kb == 100
        assert [k.pid for k in s1.kills] == [101]
        assert s1.kills[0].freed_kb == 100 and s1.kills[0].reason == "lmkd_under_min"
        assert s1.blocked_reason == "kill_timeout"
        assert s1.under_min_kb == 100
        assert (s1.sys_psi_some_avg10, s1.sys_psi_full_avg10) == (6.0, 0.0)

        s2 = link.step([], 500)
        assert s2.action == DIRECT_RECLAIM
        assert s2.free_kb == 100 and s2.kills == ()
        assert s2.blocked_reason == "kill_timeout" and s2.under_min_kb == 100
        assert (s2.sys_psi_some_avg10, s2.sys_psi_full_avg10) == (21.0, 0.0)

        s3 = link.step([], 1000)
        assert s3.action == DIRECT_RECLAIM
        assert s3.free_kb == 200
        assert [k.pid for k in s3.kills] == [102]
        assert s3.kills[0].freed_kb == 100 and s3.kills[0].ts_ms == 1000
        assert s3.blocked_reason is None and s3.under_min_kb == 0
        assert (s3.sys_psi_some_avg10, s3.sys_psi_full_avg10) == (14.4, 4.8)

        summary = link.summary()
        assert summary["lmkd_kills"] == 2
        assert summary["lmkd_blocked_steps"] == 2
        assert summary["lmkd_blocked_reason_counts"] == {"kill_timeout": 2}
        assert summary["lmkd_killed_pids"] == [101, 102]
        assert summary["under_min_steps"] == 2
        assert summary["global_direct_steps"] == 3
        assert summary["free_kb"] == 200
        assert summary["sys_psi_some_avg10"] == 14.4
        assert summary["sys_psi_full_avg10"] == 4.8
        assert summary["sys_psi_peak_some_avg10"] == 36.0
        assert summary["sys_psi_peak_full_avg10"] == 12.0
        assert summary["groups"]["app"]["usage_kb"] == 200
        assert summary["groups"]["app"]["killed_pids"] == []
        kills_total += summary["lmkd_kills"]
        blocked_total += summary["lmkd_blocked_steps"]
        under_min_total += summary["under_min_steps"]
        some_sum = round(some_sum + summary["sys_psi_some_avg10"], 3)
        full_sum = round(full_sum + summary["sys_psi_full_avg10"], 3)
        free_sum += summary["free_kb"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 2 * COOLDOWN_ROUNDS
    assert blocked_total == 2 * COOLDOWN_ROUNDS
    assert under_min_total == 2 * COOLDOWN_ROUNDS
    assert some_sum == round(14.4 * COOLDOWN_ROUNDS, 3)
    assert full_sum == round(4.8 * COOLDOWN_ROUNDS, 3)
    assert free_sum == 200 * COOLDOWN_ROUNDS
    detail = (
        f"{COOLDOWN_ROUNDS} iterations × walkthrough CI three-step sequence (v1 adj 900 / v2 adj 800 / top adj 0 ACTIVE, "
        f"free 200, charge(103, anon 200), min 200 / low 500, lmkd min_adj 800 / timeout 1000, ts 0 / 500 / 1000); "
        f"avg {elapsed / COOLDOWN_ROUNDS:.4f} ms/round; "
        f"lmkd_kills per round={kills_total // COOLDOWN_ROUNDS} "
        f"lmkd_blocked_steps per round={blocked_total // COOLDOWN_ROUNDS} "
        f"under_min_steps per round={under_min_total // COOLDOWN_ROUNDS} "
        f"free_kb end per round={free_sum // COOLDOWN_ROUNDS} "
        f"psi some end per round={some_sum / COOLDOWN_ROUNDS:.3f} "
        f"psi full end per round={full_sum / COOLDOWN_ROUNDS:.3f}"
    )
    check_budget(
        "memcg_global_lmkd_cooldown_chain", elapsed, COOLDOWN_BUDGET_MS, detail
    )


# ---------------------------------------------------------------------------
# 基准 3：走查 CK（跨组 victim 选择 × kill_heaviest 两变体 × 同步连杀）
# ---------------------------------------------------------------------------


def _ck_link(kill_heaviest: bool) -> MemcgGlobalLink:
    return MemcgGlobalLink(
        [MemcgGroupConfig("bg"), MemcgGroupConfig("fg")],
        [
            MemcgMember("bg_a", 401, "bg", 800, anon_kb=100, state=CACHED),
            MemcgMember("fg_a", 402, "fg", 900, anon_kb=100, state=CACHED),
            MemcgMember("fg_b", 403, "fg", 900, anon_kb=300, state=CACHED),
            MemcgMember("fg_top", 404, "fg", 0, anon_kb=0, state=ACTIVE),
        ],
        config=MemcgConfig(zram_limit_kb=0, compress_ratio=2.0),
        link=GlobalLinkConfig(
            min_kb=500,
            low_kb=800,
            lmkd=LinkLmkdConfig(
                min_adj=800, kill_timeout_ms=0, kill_heaviest=kill_heaviest
            ),
        ),
        free_kb=300,
    )


def bench_memcg_global_lmkd_victim_choice() -> None:
    start = time.perf_counter()
    kills_total = 0
    some_sum = 0.0
    free_sum = 0
    for _ in range(VICTIM_ROUNDS):
        heavy = _ck_link(kill_heaviest=True)
        step_h = heavy.step([MemcgCharge(404, anon_kb=300)], 0)
        assert step_h.action == DIRECT_RECLAIM
        assert step_h.free_kb == 500
        assert step_h.blocked_reason is None and step_h.under_min_kb == 0
        assert [(k.pid, k.freed_kb, k.oom_score_adj) for k in step_h.kills] == [
            (403, 300, 900),
            (402, 100, 900),
            (401, 100, 800),
        ]
        assert [k.group for k in step_h.kills] == ["fg", "fg", "bg"]
        assert all(k.reason == "lmkd_under_min" for k in step_h.kills)
        assert (step_h.sys_psi_some_avg10, step_h.sys_psi_full_avg10) == (0.96, 0.0)
        sm_h = heavy.summary()
        assert sm_h["lmkd_kills"] == 3
        assert sm_h["lmkd_killed_pids"] == [403, 402, 401]
        assert sm_h["lmkd_blocked_steps"] == 0
        assert sm_h["groups"]["bg"]["usage_kb"] == 0
        assert sm_h["groups"]["fg"]["usage_kb"] == 300
        assert sm_h["sys_psi_peak_some_avg10"] == 15.0

        light = _ck_link(kill_heaviest=False)
        step_l = light.step([MemcgCharge(404, anon_kb=300)], 0)
        assert step_l.free_kb == 500
        assert step_l.blocked_reason is None and step_l.under_min_kb == 0
        assert [(k.pid, k.freed_kb) for k in step_l.kills] == [
            (402, 100),
            (403, 300),
            (401, 100),
        ]
        assert (step_l.sys_psi_some_avg10, step_l.sys_psi_full_avg10) == (0.96, 0.0)
        sm_l = light.summary()
        assert sm_l["lmkd_kills"] == 3
        assert sm_l["lmkd_killed_pids"] == [402, 403, 401]
        assert sm_l["groups"]["fg"]["usage_kb"] == 300
        assert sm_l["sys_psi_peak_some_avg10"] == 15.0

        kills_total += sm_h["lmkd_kills"] + sm_l["lmkd_kills"]
        some_sum = round(
            some_sum + step_h.sys_psi_some_avg10 + step_l.sys_psi_some_avg10, 3
        )
        free_sum += step_h.free_kb + step_l.free_kb
    elapsed = (time.perf_counter() - start) * 1000.0

    assert kills_total == 6 * VICTIM_ROUNDS
    assert some_sum == round(1.92 * VICTIM_ROUNDS, 3)
    assert free_sum == 1000 * VICTIM_ROUNDS
    detail = (
        f"{VICTIM_ROUNDS} iterations × walkthrough CK both variants (kill_heaviest True / False; "
        f"bg_a 401 adj 800 anon 100, fg_a 402 adj 900 anon 100, fg_b 403 adj 900 anon 300, "
        f"fg_top 404 adj 0 ACTIVE, free 300, charge(404, anon 300), min 500 / low 800, "
        f"lmkd min_adj 800 / timeout 0, 3 synchronous kills per variant); "
        f"avg {elapsed / VICTIM_ROUNDS:.4f} ms/round; "
        f"lmkd_kills per round={kills_total // VICTIM_ROUNDS} "
        f"free_kb end per round={free_sum // VICTIM_ROUNDS} "
        f"psi some end per round={some_sum / VICTIM_ROUNDS:.3f}; "
        f"Heavy order [403, 402, 401] / Light order [402, 403, 401]"
    )
    check_budget("memcg_global_lmkd_victim_choice", elapsed, VICTIM_BUDGET_MS, detail)


def main() -> int:
    bench_memcg_global_lmkd_under_min_kill()
    bench_memcg_global_lmkd_cooldown_chain()
    bench_memcg_global_lmkd_victim_choice()
    if failures:
        print("BENCH MEMCG_GLOBAL_LMKD FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_LMKD ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
