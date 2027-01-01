#!/usr/bin/env python3
"""per-group memcg（`memory.high` 节流 / `memory.max` 组内 OOM / 按组 PSI）微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/memcg.py`（knowledge/04 第 4.2 节）：
- memcg_high_cycle：200 轮 × 走查 M（`bg` 组 `memory.high=1 000` + `fg` 无限额，5 步 × 2 组），
  断言每轮 `bg` 的 `high_events=4 / throttled_steps=1 / reclaimed_file_kb=200 / swapped_kb=900`、
  `psi_peak_some_avg10=60.0 / psi_peak_full_avg10=36.0`，`fg` 全 0，宿主 `free_kb=3 350`、
  `zram_used_kb=zram_peak_kb=450`，并断言台账守恒 `free + 常驻 + zram == 6 400`
- memcg_oom_cycle：200 轮 × 走查 N（`app` 组 `memory.high=1 000 / memory.max=1 300`，5 步），
  断言每轮 `high_events=4 / max_events=2 / oom_events=2 / oom_kills=1 / killed_pids=[302]`、
  `reclaimed_file_kb=400 / swapped_kb=500`、`psi_peak_some_avg10=45.0 / psi_peak_full_avg10=24.0`、
  `free_kb=3 450 / zram_used_kb=50 / zram_peak_kb=250`，台账守恒 `== 5 000`
- memcg_many_groups：100 轮 × 4 组 × 25 成员（100 进程）× 15 步（每步 4 次 charge，cached 成员
  anon 200 + file 100、active 成员只 anon 200；每组 `high=4 000 / max=6 000`，共享 zram 上限 20 000、
  压缩比 2.0、free 50 000），断言步数、组名、台账守恒 `== 72 800`、`zram_used <= zram_limit`、`free >= 0`
- memcg_oom_group_cycle：200 轮 × 走查 S（`app` 组只有 `memory.max=1 000` 且 `oom_group=True`，3 步），
  断言每轮 `max_events=1 / oom_events=1 / oom_kills=2 / oom_group_kills=1 / killed_pids=[401, 402]`、
  步 1 `oom_group_kill=True` 且 `oom_killed.freed_kb=1 200 / group_killed_pids=(402,)`、
  `psi_peak_some_avg10=15.0 / psi_some_avg10=1.5`、`free_kb=4 000`，台账守恒 `== 4 800`
- memcg_swap_in_cycle：200 轮 × 走查 V（组内换入：预算 400/步、3 个 cached 成员在 zram + 1 个 active，4 步），
  断言每轮步级 `swap_in_kb=[400, 400, 300, 0]`（合计 1 100）、`swap_in_ms=5.5 / swap_in_cost_some=2.75`、
  `psi_some_avg10=0.75 / psi_peak_some_avg10=1.5`、`free_kb=3 450 / zram_peak_kb=550`，台账守恒 `== 5 350`
- memcg_swap_in_thrash_cycle：200 轮 × 走查 U（组内换入 100 → 又超 high → 又被换出，3 步），
  断言每轮 `high_events=3 / swapped_kb=300 / swap_in_kb=200`、`psi_some_avg10=45.0 / psi_full_avg10=24.0`、
  `free_kb=2 750 / zram_used_kb=50`，台账守恒 `== 3 800`

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import (  # noqa: E402
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgSimulator,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
MEMCG_HIGH_CYCLE_BUDGET_MS = 1500.0  # 200 轮 × 走查 M（5 步 × 2 组）
MEMCG_OOM_CYCLE_BUDGET_MS = 1500.0  # 200 轮 × 走查 N（5 步）
MEMCG_MANY_GROUPS_BUDGET_MS = 2500.0  # 100 轮 × 4 组 × 25 成员 × 15 步
MEMCG_OOM_GROUP_BUDGET_MS = 1500.0  # 200 轮 × 走查 S（3 步，oom_group=True）
MEMCG_SWAP_IN_BUDGET_MS = 1500.0  # 200 轮 × 走查 V（4 步，4 成员，组内换入 + 代价）
MEMCG_SWAP_IN_THRASH_BUDGET_MS = 1500.0  # 200 轮 × 走查 U（3 步，换入 → 再超 high → 又换出）

# 走查 M 场景（与 tests/test_memcg.py 同口径）
M_GROUPS = (("bg", 1_000, 0), ("fg", 0, 0))
M_MEMBERS = (
    ("bg_ui", 101, "bg", 500, 300, 0, ACTIVE),
    ("bg_worker", 102, "bg", 900, 400, 200, CACHED),
    ("fg_app", 201, "fg", 0, 500, 0, ACTIVE),
)
M_STEPS = (
    (0, ((101, 300, 0), (201, 200, 0))),
    (1_000, ((102, 500, 0), (201, 300, 0))),
    (2_000, ((101, 300, 0), (201, 200, 0))),
    (3_000, ((101, 400, 0), (201, 100, 0))),
    (4_000, ()),
)

# 走查 N 场景
N_GROUPS = (("app", 1_000, 1_300),)
N_MEMBERS = (
    ("app_ui", 301, "app", 300, 400, 0, ACTIVE),
    ("app_cache", 302, "app", 900, 400, 0, CACHED),
    ("app_service", 303, "app", 600, 100, 100, CACHED),
)
N_STEPS = (
    (0, ((303, 0, 300),)),
    (1_000, ((301, 500, 0),)),
    (2_000, ((301, 500, 0),)),
    (3_000, ((301, 100, 0),)),
    (4_000, ()),
)

# 走查 S 场景（memory.oom.group：只有 max=1 000，两次触顶）
S_MEMBERS = (
    ("app_cache_hi", 401, "app", 900, 600, 0, CACHED),
    ("app_cache_lo", 402, "app", 600, 600, 0, CACHED),
    ("app_ui", 403, "app", 300, 600, 0, ACTIVE),
)
S_STEPS = (
    (0, ((403, 100, 0),)),
    (1_000, ((403, 100, 0),)),
    (2_000, ()),
)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _groups(specs):
    return [MemcgGroupConfig(name, high_kb=h, max_kb=m) for name, h, m in specs]


def _members(specs):
    return [
        MemcgMember(name, pid, group, adj, anon_kb=anon, file_kb=file, state=state)
        for name, pid, group, adj, anon, file, state in specs
    ]


def _steps(specs):
    return [
        (ts_ms, [MemcgCharge(pid, anon_kb=anon, file_kb=file) for pid, anon, file in charges])
        for ts_ms, charges in specs
    ]


def _pool(sim: MemcgSimulator) -> int:
    resident = sum(m.anon_kb + m.file_kb for m in sim.members if not m.killed)
    return sim.free_kb + resident + sim.zram_used_kb


def bench_memcg_high_cycle() -> None:
    """200 轮 × 走查 M：验证 memory.high 节流只把本组钉在限额、fg 组 PSI 恒 0、台账守恒。"""
    iterations = 200
    steps = _steps(M_STEPS)
    total_bg_swapped = 0
    total_bg_reclaimed = 0
    total_fg_usage = 0
    total_free = 0
    start = time.perf_counter()
    for _ in range(iterations):
        sim = MemcgSimulator(
            _groups(M_GROUPS),
            _members(M_MEMBERS),
            config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0),
            free_kb=5_000,
        )
        results = sim.run(steps)
        summary = sim.summary()
        bg = summary["groups"]["bg"]
        fg = summary["groups"]["fg"]
        assert len(results) == 5
        assert bg["usage_kb"] == 1_300 and bg["peak_usage_kb"] == 1_500
        assert bg["high_events"] == 4 and bg["throttled_steps"] == 1
        assert bg["max_events"] == 0 and bg["oom_events"] == 0 and bg["oom_kills"] == 0
        assert bg["reclaimed_file_kb"] == 200 and bg["swapped_kb"] == 900
        assert bg["psi_peak_some_avg10"] == 60.0 and bg["psi_peak_full_avg10"] == 36.0
        assert bg["psi_some_avg10"] == 30.0 and bg["psi_full_avg10"] == 18.0
        assert fg["usage_kb"] == 1_300 and fg["psi_peak_some_avg10"] == 0.0
        assert summary["free_kb"] == 3_350
        assert summary["zram_used_kb"] == 450 and summary["zram_peak_kb"] == 450
        assert _pool(sim) == 6_400
        total_bg_swapped += bg["swapped_kb"]
        total_bg_reclaimed += bg["reclaimed_file_kb"]
        total_fg_usage += fg["usage_kb"]
        total_free += summary["free_kb"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_bg_swapped == 900 * iterations
    assert total_bg_reclaimed == 200 * iterations
    assert total_fg_usage == 1_300 * iterations
    assert total_free == 3_350 * iterations
    detail = (
        f"{iterations} iterations × walkthrough M ({len(steps)} steps × 2 groups), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"bg usage=1300 peak=1500 high=4 throttled=1 swapped=900 reclaimed=200 "
        f"psi_peak=60.0/36.0 fg_usage=1300 free=3350 zram_used=450"
    )
    check_budget("memcg_high_cycle", elapsed, MEMCG_HIGH_CYCLE_BUDGET_MS, detail)


def bench_memcg_oom_cycle() -> None:
    """200 轮 × 走查 N：验证 memory.max 触顶 → 组内 OOM 杀 victim → 无可杀候选只记 oom 的确定性。"""
    iterations = 200
    steps = _steps(N_STEPS)
    total_kills = 0
    total_oom_events = 0
    total_swapped = 0
    start = time.perf_counter()
    for _ in range(iterations):
        sim = MemcgSimulator(
            _groups(N_GROUPS),
            _members(N_MEMBERS),
            config=MemcgConfig(zram_limit_kb=400, compress_ratio=2.0),
            free_kb=4_000,
        )
        results = sim.run(steps)
        summary = sim.summary()
        app = summary["groups"]["app"]
        assert len(results) == 5
        assert app["usage_kb"] == 1_500 and app["peak_usage_kb"] == 1_500
        assert app["high_events"] == 4 and app["max_events"] == 2
        assert app["oom_events"] == 2 and app["oom_kills"] == 1
        assert app["throttled_steps"] == 2
        assert app["reclaimed_file_kb"] == 400 and app["swapped_kb"] == 500
        assert app["psi_peak_some_avg10"] == 45.0 and app["psi_peak_full_avg10"] == 24.0
        assert app["psi_some_avg10"] == 16.5 and app["psi_full_avg10"] == 4.8
        assert app["killed_pids"] == [302]
        assert results[2].groups[0].oom_killed is not None
        assert results[2].groups[0].oom_killed.freed_kb == 200
        assert summary["free_kb"] == 3_450
        assert summary["zram_used_kb"] == 50 and summary["zram_peak_kb"] == 250
        assert _pool(sim) == 5_000
        total_kills += app["oom_kills"]
        total_oom_events += app["oom_events"]
        total_swapped += app["swapped_kb"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_kills == iterations
    assert total_oom_events == 2 * iterations
    assert total_swapped == 500 * iterations
    detail = (
        f"{iterations} iterations × walkthrough N ({len(steps)} steps, 3 members), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"high=4 max=2 oom=2 oom_kills=1 killed=[302] swapped=500 reclaimed=400 "
        f"psi_peak=45.0/24.0 free=3450 zram_used=50 zram_peak=250"
    )
    check_budget("memcg_oom_cycle", elapsed, MEMCG_OOM_CYCLE_BUDGET_MS, detail)


def bench_memcg_many_groups() -> None:
    """100 轮 × 4 组 × 25 成员 × 15 步：验证多组多成员下限额检查的吞吐与台账守恒。"""
    iterations = 100
    group_names = [f"app{g}" for g in range(4)]
    groups = [
        MemcgGroupConfig(name, high_kb=4_000, max_kb=6_000) for name in group_names
    ]
    config = MemcgConfig(zram_limit_kb=20_000, compress_ratio=2.0)
    members_spec = []
    for g in range(4):
        for idx in range(25):
            pid = 1_000 + g * 100 + idx
            if idx % 2 == 0:
                members_spec.append((f"c_{pid}", pid, group_names[g], 900, 200, 100, CACHED))
            else:
                members_spec.append((f"a_{pid}", pid, group_names[g], 300, 150, 0, ACTIVE))
    steps_spec = []
    for s in range(15):
        charges = []
        for g in range(4):
            idx = (s * 7 + g * 3) % 25
            pid = 1_000 + g * 100 + idx
            if idx % 2 == 0:
                charges.append((pid, 200, 100))
            else:
                charges.append((pid, 200, 0))
        steps_spec.append((s * 1_000, tuple(charges)))
    steps = _steps(steps_spec)
    # 初始台账：free 50 000 + 每组 13×300 + 12×150 = 5 700 × 4 = 22 800 → 72 800
    expected_pool = 50_000 + 4 * (13 * 300 + 12 * 150)
    total_pool = 0
    total_steps = 0
    total_members = 0
    start = time.perf_counter()
    for _ in range(iterations):
        sim = MemcgSimulator(
            groups, _members(members_spec), config=config, free_kb=50_000
        )
        results = sim.run(steps)
        summary = sim.summary()
        assert len(results) == 15
        assert list(summary["groups"].keys()) == group_names
        assert summary["steps"] == 15
        assert summary["zram_used_kb"] <= config.zram_limit_kb
        assert summary["zram_peak_kb"] <= config.zram_limit_kb
        assert summary["free_kb"] >= 0
        pool = _pool(sim)
        assert pool == expected_pool
        total_pool += pool
        total_steps += summary["steps"]
        total_members += len(sim.members)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_pool == expected_pool * iterations
    assert total_steps == 15 * iterations
    assert total_members == 100 * iterations
    detail = (
        f"{iterations} iterations × 4 groups × 25 members × 15 steps (4 charges/step, "
        f"high=4000 max=6000 zram_limit=20000), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"pool={expected_pool} steps=15 members=100"
    )
    check_budget("memcg_many_groups", elapsed, MEMCG_MANY_GROUPS_BUDGET_MS, detail)


def bench_memcg_oom_group_cycle() -> None:
    """200 轮 × 走查 S（oom_group=True）：验证 memory.oom.group 整组击杀账本、事件与 PSI 的确定性。"""
    iterations = 200
    steps = _steps(S_STEPS)
    groups = [MemcgGroupConfig("app", high_kb=0, max_kb=1_000, oom_group=True)]
    config = MemcgConfig(zram_limit_kb=0, compress_ratio=2.0, kill_adj=500)
    total_group_kills = 0
    total_killed = 0
    total_freed = 0
    start = time.perf_counter()
    for _ in range(iterations):
        sim = MemcgSimulator(
            groups, _members(S_MEMBERS), config=config, free_kb=3_000
        )
        results = sim.run(steps)
        summary = sim.summary()
        app = summary["groups"]["app"]
        assert len(results) == 3
        assert app["usage_kb"] == 800 and app["peak_usage_kb"] == 1_900
        assert app["high_events"] == 0 and app["max_events"] == 1 and app["oom_events"] == 1
        assert app["oom_kills"] == 2 and app["oom_group_kills"] == 1
        assert app["killed_pids"] == [401, 402]
        assert (app["psi_some_avg10"], app["psi_full_avg10"]) == (1.5, 0.0)
        assert (app["psi_peak_some_avg10"], app["psi_peak_full_avg10"]) == (15.0, 0.0)
        step1 = results[0].groups[0]
        assert step1.oom_group_kill is True
        assert step1.oom_killed is not None
        assert (step1.oom_killed.pid, step1.oom_killed.freed_kb) == (401, 1_200)
        assert step1.oom_killed.group_killed_pids == (402,)
        assert results[1].groups[0].max_hit is False
        assert results[1].groups[0].oom_killed is None
        assert results[1].groups[0].oom_group_kill is False
        assert summary["free_kb"] == 4_000
        assert summary["zram_used_kb"] == 0 and summary["zram_peak_kb"] == 0
        assert _pool(sim) == 4_800
        total_group_kills += app["oom_group_kills"]
        total_killed += app["oom_kills"]
        total_freed += step1.oom_killed.freed_kb
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_group_kills == iterations
    assert total_killed == 2 * iterations
    assert total_freed == 1_200 * iterations
    detail = (
        f"{iterations} iterations × walkthrough S ({len(steps)} steps, oom_group=True), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"oom_group_kills=1 oom_kills=2 freed=1200 killed=[401,402] "
        f"psi_peak=15.0 final_some=1.5 free=4000"
    )
    check_budget("memcg_oom_group_cycle", elapsed, MEMCG_OOM_GROUP_BUDGET_MS, detail)


def bench_memcg_swap_in_cycle() -> None:
    """200 轮 × 走查 V：验证组内换入（预算截断 + (-adj, pid) 顺序 + 解压耗时 / some 代价）的确定性。"""
    iterations = 200
    steps = [(0, []), (1_000, []), (2_000, []), (3_000, [])]
    groups = [MemcgGroupConfig("app", high_kb=0, max_kb=0)]
    config = MemcgConfig(
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        swap_in_kb_per_group_per_step=400,
        swap_in_decompress_ms_per_mb=5.12,
        swap_in_cost_some_per_mb=2.56,
    )
    total_swap_in = 0
    total_ms = 0.0
    total_some = 0.0
    start = time.perf_counter()
    for _ in range(iterations):
        members = [
            MemcgMember(
                "app_a", 701, "app", 900, anon_kb=200, state=CACHED, swapped_kb=600, zram_kb=300
            ),
            MemcgMember(
                "app_b", 702, "app", 900, anon_kb=100, state=CACHED, swapped_kb=300, zram_kb=150
            ),
            MemcgMember(
                "app_c", 703, "app", 500, anon_kb=0, state=CACHED, swapped_kb=200, zram_kb=100
            ),
            MemcgMember("app_ui", 704, "app", 300, anon_kb=500, state=ACTIVE),
        ]
        sim = MemcgSimulator(groups, members, config=config, free_kb=4_000)
        results = sim.run(steps)
        summary = sim.summary()
        app = summary["groups"]["app"]
        assert len(results) == 4
        assert [r.groups[0].swap_in_kb for r in results] == [400, 400, 300, 0]
        assert [r.groups[0].swap_in_ms for r in results] == [2.0, 2.0, 1.5, 0.0]
        assert app["usage_kb"] == 1_900 and app["peak_usage_kb"] == 1_900
        assert app["high_events"] == 0 and app["max_events"] == 0 and app["oom_kills"] == 0
        assert app["swapped_kb"] == 0
        assert app["swap_in_kb"] == 1_100
        assert app["swap_in_ms"] == 5.5 and app["swap_in_cost_some"] == 2.75
        assert app["psi_some_avg10"] == 0.75 and app["psi_peak_some_avg10"] == 1.5
        assert app["psi_full_avg10"] == 0.0 and app["psi_peak_full_avg10"] == 0.0
        assert summary["free_kb"] == 3_450
        assert summary["zram_used_kb"] == 0 and summary["zram_peak_kb"] == 550
        assert _pool(sim) == 5_350
        total_swap_in += app["swap_in_kb"]
        total_ms += app["swap_in_ms"]
        total_some += app["swap_in_cost_some"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_swap_in == 1_100 * iterations
    assert total_ms == 5.5 * iterations
    assert abs(total_some - 2.75 * iterations) < 1e-9
    detail = (
        f"{iterations} iterations × walkthrough V ({len(steps)} steps, 4 members), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"swap_in_kb=1100 swap_in_ms=5.5 swap_in_cost_some=2.75 "
        f"psi=0.75 peak=1.5 free=3450 zram_peak=550"
    )
    check_budget("memcg_swap_in_cycle", elapsed, MEMCG_SWAP_IN_BUDGET_MS, detail)


def bench_memcg_swap_in_thrash_cycle() -> None:
    """200 轮 × 走查 U：验证「换入 → 再超 high → 又被换出」组内抖动循环的账本 / PSI 确定性。"""
    iterations = 200
    steps = [(0, [MemcgCharge(601, anon_kb=300)]), (1_000, []), (2_000, [])]
    groups = [MemcgGroupConfig("app", high_kb=1_000, max_kb=0)]
    config = MemcgConfig(
        zram_limit_kb=600, compress_ratio=2.0, swap_in_kb_per_group_per_step=300
    )
    total_swapped = 0
    total_swap_in = 0
    start = time.perf_counter()
    for _ in range(iterations):
        members = [MemcgMember("app_cache", 601, "app", 900, anon_kb=800, state=CACHED)]
        sim = MemcgSimulator(groups, members, config=config, free_kb=3_000)
        results = sim.run(steps)
        summary = sim.summary()
        app = summary["groups"]["app"]
        assert len(results) == 3
        assert [r.groups[0].swap_in_kb for r in results] == [0, 100, 100]
        assert [r.groups[0].swapped_kb for r in results] == [100, 100, 100]
        assert app["high_events"] == 3 and app["throttled_steps"] == 0
        assert app["swapped_kb"] == 300 and app["swap_in_kb"] == 200
        assert (app["psi_some_avg10"], app["psi_full_avg10"]) == (45.0, 24.0)
        assert (app["psi_peak_some_avg10"], app["psi_peak_full_avg10"]) == (45.0, 24.0)
        assert summary["free_kb"] == 2_750
        assert summary["zram_used_kb"] == 50 and summary["zram_peak_kb"] == 50
        assert _pool(sim) == 3_800
        total_swapped += app["swapped_kb"]
        total_swap_in += app["swap_in_kb"]
    elapsed = (time.perf_counter() - start) * 1000.0

    assert total_swapped == 300 * iterations
    assert total_swap_in == 200 * iterations
    detail = (
        f"{iterations} iterations × walkthrough U ({len(steps)} steps, thrash loop), "
        f"avg {elapsed / iterations * 1000.0:.1f} us/round; "
        f"high=3 swapped=300 swap_in_kb=200 psi=45.0/24.0 free=2750 zram=50"
    )
    check_budget(
        "memcg_swap_in_thrash_cycle", elapsed, MEMCG_SWAP_IN_THRASH_BUDGET_MS, detail
    )


def main() -> int:
    bench_memcg_high_cycle()
    bench_memcg_oom_cycle()
    bench_memcg_oom_group_cycle()
    bench_memcg_swap_in_cycle()
    bench_memcg_swap_in_thrash_cycle()
    bench_memcg_many_groups()
    if failures:
        print("BENCH MEMCG FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
