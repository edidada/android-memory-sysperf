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


def main() -> int:
    bench_memcg_high_cycle()
    bench_memcg_oom_cycle()
    bench_memcg_many_groups()
    if failures:
        print("BENCH MEMCG FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
