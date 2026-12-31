"""策略模式运行时内存输入测试：`reclaim_sim` 向 `LmkdStrategy` 传入 `mem_available_kb / mem_total_kb / direct_reclaim_ms`。

对应 `knowledge/12-end-to-end-reclaim-simulation.md` 第 7.5 节。覆盖：
- `SimConfig.direct_reclaim_step_ms` 默认值与校验；
- 连续 direct_reclaim 步累加 `direct_reclaim_ms`、任一非 direct 步清零（NONE 等级下不触发 kill）；
- `direct_reclaim_stuck` 在仿真里绕过 MEDIUM 的 `reclaim_effective` 门槛杀进程（阈值 0 = 禁用对照）；
- `use_minfree_levels=True` 的比例定级在仿真里可达：7% → LOW（需要 swap_low 放行 + `low_adj`），1.5% → CRITICAL 杀 adj 0；
- `mem_available_kb = free + cached/frozen 剩余文件页`（active 文件页与可换出匿名页不计）；
- 回收资源耗尽时 `lowmem` 兜底：默认 701 杀、`lowmem_min_oom_score=1001` 失效退回 `reclaim_effective`、
  adj 低于门槛 `no_victim`、无 PSI（等级 NONE）也照杀；
- `StepResult` 新增 4 字段与 `summary()` 新增 3 字段。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.lmkd_policy import LmkdConfig
from sysperf.psi_dynamics import PsiDynamicsConfig
from sysperf.reclaim_sim import KillEvent, MemorySimulator, SimConfig, SimProcess
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


def _cfg(**overrides) -> SimConfig:
    """策略模式测试统一配置：总内存 10000 kB、low=2500、min=2000、zram 上限 0（不换出）。"""
    base = dict(
        mem_total_kb=10_000,
        low_watermark_kb=2_500,
        min_watermark_kb=2_000,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
    )
    base.update(overrides)
    return SimConfig(**base)


# ---------------------------------------------------------------------------
# 配置：direct_reclaim_step_ms
# ---------------------------------------------------------------------------


def test_direct_reclaim_step_ms_default_and_validation():
    assert SimConfig().direct_reclaim_step_ms == 0.0
    with pytest.raises(ValueError, match="direct_reclaim_step_ms"):
        MemorySimulator(_cfg(direct_reclaim_step_ms=-0.5), [], free_kb=0)
    sim = MemorySimulator(_cfg(direct_reclaim_step_ms=25.0), [], free_kb=0)
    assert sim.direct_reclaim_ms == 0.0


# ---------------------------------------------------------------------------
# 走查 A：连续 direct 步累加，非 direct 步清零
# ---------------------------------------------------------------------------


def test_direct_reclaim_ms_accumulates_and_resets_when_action_changes():
    # zram 足够大：每个 direct 步都换出 1200 kB 原始页（成本 600）把空闲补回 low=1400，
    # 于是下一步 alloc=0 就会回到 OK —— 用来验证卡顿时长在非 direct 步清零。
    victim = SimProcess("com.example.victim", 200, 900, anon_kb=20_000, file_kb=0, state=CACHED)
    cfg = _cfg(
        low_watermark_kb=1_400,
        min_watermark_kb=1_000,
        zram_limit_kb=100_000,
        lmkd=LmkdConfig(direct_reclaim_threshold_ms=60, lowmem_min_oom_score=1001),
        direct_reclaim_step_ms=30.0,
    )
    sim = MemorySimulator(cfg, [victim], free_kb=1_400)

    steps = [(0, 600), (1_000, 600), (2_000, 0), (3_000, 600)]
    results = [sim.step(alloc, ts) for ts, alloc in steps]

    assert [r.action for r in results] == [DIRECT_RECLAIM, DIRECT_RECLAIM, OK, DIRECT_RECLAIM]
    assert [r.direct_reclaim_ms for r in results] == [30.0, 60.0, 0.0, 30.0]
    assert [r.direct_reclaim_stuck for r in results] == [False, True, False, False]
    assert [r.mem_available_kb for r in results] == [1_400, 1_400, 1_400, 1_400]
    assert [r.psi_level for r in results] == ["none", "none", "none", "none"]  # 未启用 psi
    assert [r.blocked_reason for r in results] == [None, None, None, None]
    assert all(r.kills == () for r in results)  # NONE 等级：卡死也不单独触发 kill
    assert sim.free_kb == 1_400

    summary = sim.summary()
    assert summary["lmkd_kills"] == 0
    assert summary["lmkd_reason_counts"] == {"no_pressure": 4}
    assert summary["lmkd_direct_reclaim_stuck_steps"] == 1
    assert summary["lmkd_lowmem_steps"] == 0
    assert summary["lmkd_min_available_kb"] == 1_400
    assert summary["lmkd_peak_level"] == "none"


# ---------------------------------------------------------------------------
# 走查 B：direct_reclaim_stuck 在仿真里放行 MEDIUM 杀进程
# ---------------------------------------------------------------------------


def _run_stuck_medium(direct_reclaim_threshold_ms: int):
    victim = SimProcess("com.example.victim", 200, 900, anon_kb=1_000, file_kb=0, state=CACHED)
    psi = PsiDynamicsConfig(some_gain_direct=8.0, full_gain_direct=0.0, some_gain_kswapd=0.0)
    cfg = _cfg(
        low_watermark_kb=1_400,
        min_watermark_kb=1_000,
        zram_limit_kb=0,
        psi=psi,
        lmkd=LmkdConfig(direct_reclaim_threshold_ms=direct_reclaim_threshold_ms),
        direct_reclaim_step_ms=30.0,
    )
    sim = MemorySimulator(cfg, [victim], free_kb=900)
    return sim, [sim.step(0, 0), sim.step(0, 1_000)], victim


def test_direct_reclaim_stuck_unlocks_medium_kill_without_thrashing():
    sim, (r1, r2), victim = _run_stuck_medium(60)

    # 轮 1：some 8 → MEDIUM；卡顿 30ms < 60 → 未卡死；首次 decide 无 vmstat 增量、无 swap
    # → reclaim_effective（free 900 < min 1000 → blocked）
    assert r1.action == DIRECT_RECLAIM
    assert r1.psi_level == "medium" and r1.psi_triggered is False
    assert r1.direct_reclaim_ms == 30.0 and r1.direct_reclaim_stuck is False
    assert r1.mem_available_kb == 900 and r1.lowmem is False
    assert r1.kills == () and r1.blocked_reason == "reclaim_effective"

    # 轮 2：some 16 → MEDIUM；卡顿 60ms ≥ 60 → direct_reclaim_stuck 绕过 reclaim_effective
    # （alloc=0 时 direct 步 scan = steal + 0 = 0，thrashing 仍为 0）→ 杀 adj 900 的 victim
    assert r2.action == DIRECT_RECLAIM
    assert r2.psi_level == "medium"
    assert r2.direct_reclaim_ms == 60.0 and r2.direct_reclaim_stuck is True
    assert r2.kills == (
        KillEvent(
            ts_ms=1_000,
            pid=200,
            name="com.example.victim",
            oom_score_adj=900,
            freed_kb=1_000,
            reason="lmkd_medium",
        ),
    )
    assert r2.blocked_reason is None and sim.free_kb == 1_900
    assert victim.killed is True

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 1, "killed": 1}
    assert summary["lmkd_direct_reclaim_stuck_steps"] == 1
    assert summary["lmkd_lowmem_steps"] == 0
    assert summary["lmkd_min_available_kb"] == 900
    assert summary["lmkd_peak_level"] == "medium"
    assert summary["blocked_steps"] == 1


def test_direct_reclaim_threshold_zero_disables_stuck_gate():
    sim, (r1, r2), victim = _run_stuck_medium(0)
    # 阈值 0 = 禁用判定：卡顿时长仍在累计（30 → 60），但 direct_reclaim_stuck 恒 False
    assert r1.direct_reclaim_ms == 30.0 and r2.direct_reclaim_ms == 60.0
    assert r1.direct_reclaim_stuck is False and r2.direct_reclaim_stuck is False
    assert r1.kills == () and r2.kills == ()
    assert (r1.blocked_reason, r2.blocked_reason) == ("reclaim_effective", "reclaim_effective")
    assert victim.killed is False and sim.free_kb == 900

    summary = sim.summary()
    assert summary["lmkd_kills"] == 0
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 2}
    assert summary["lmkd_direct_reclaim_stuck_steps"] == 0
    assert summary["lmkd_min_available_kb"] == 900


# ---------------------------------------------------------------------------
# 走查 C：use_minfree_levels 在仿真里按可用比例定级（LOW / CRITICAL）
# ---------------------------------------------------------------------------


def test_minfree_mode_low_level_needs_swap_low_gate_and_uses_low_adj():
    def build(low_adj: int):
        swapper = SimProcess(
            "com.example.swapper", 100, 500, anon_kb=5_000, file_kb=0, state=CACHED, swapped_kb=950
        )
        victim = SimProcess("com.example.victim", 200, 900, anon_kb=1_000, file_kb=0, state=CACHED)
        cfg = _cfg(
            low_watermark_kb=800,
            min_watermark_kb=500,
            zram_limit_kb=0,
            swap_total_kb=1_000,
            lmkd=LmkdConfig(use_minfree_levels=True, low_adj=low_adj, lowmem_min_oom_score=1001),
        )
        return MemorySimulator(cfg, [swapper, victim], free_kb=800), victim

    sim, victim = build(900)
    r = sim.step(100, 0)
    # free 700/10000 = 7% → 比例定级 LOW（无 PSI）；swap 余量 1000-950=50 < 100（10%）→ swap_low 放行
    assert r.action == KSWAPD
    assert r.mem_available_kb == 700
    assert r.psi_level == "low" and r.psi_triggered is False
    assert sim.strategy.swap_free_pct == 5.0 and sim.strategy.swap_low is True
    assert r.lowmem is False
    assert r.kills == (
        KillEvent(
            ts_ms=0,
            pid=200,
            name="com.example.victim",
            oom_score_adj=900,
            freed_kb=1_000,
            reason="lmkd_low",
        ),
    )
    assert r.blocked_reason is None and sim.free_kb == 1_700 and victim.killed is True

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"killed": 1}
    assert summary["lmkd_min_available_kb"] == 700
    assert summary["lmkd_peak_level"] == "low"

    # low_adj 默认 1001（禁用）：LOW 等级下没有进程够格 → no_victim，victim 保住（free 700 ≥ min 500 不记 blocked）
    sim2, victim2 = build(1001)
    r2 = sim2.step(100, 0)
    assert r2.psi_level == "low"
    assert r2.kills == () and r2.blocked_reason is None
    assert victim2.killed is False and sim2.free_kb == 700
    assert sim2.summary()["lmkd_reason_counts"] == {"no_victim": 1}


def test_minfree_mode_critical_by_ratio_kills_adj_zero_when_lowmem_disabled():
    active = SimProcess("com.example.fg", 300, 0, anon_kb=1_000, file_kb=0, state=ACTIVE)
    cfg = _cfg(
        low_watermark_kb=800,
        min_watermark_kb=500,
        zram_limit_kb=0,
        lmkd=LmkdConfig(use_minfree_levels=True, lowmem_min_oom_score=1001),
    )
    sim = MemorySimulator(cfg, [active], free_kb=300)
    r = sim.step(150, 0)
    # available 150/10000 = 1.5% ≤ 2% → CRITICAL（PSI 未启用，全看比例）；CRITICAL 跳过门槛 → 杀 adj 0
    assert r.action == DIRECT_RECLAIM
    assert r.mem_available_kb == 150
    assert r.psi_level == "critical" and r.psi_triggered is True
    assert r.lowmem is False
    assert r.kills == (
        KillEvent(
            ts_ms=0,
            pid=300,
            name="com.example.fg",
            oom_score_adj=0,
            freed_kb=1_000,
            reason="lmkd_critical",
        ),
    )
    assert r.blocked_reason is None and sim.free_kb == 1_150
    summary = sim.summary()
    assert summary["lmkd_kills"] == 1 and summary["lmkd_peak_level"] == "critical"
    assert summary["lmkd_min_available_kb"] == 150

    # 对照：同样场景但不开 use_minfree_levels —— 策略模式等级只由 PSI stall 决定 → NONE → no_pressure
    active2 = SimProcess("com.example.fg", 300, 0, anon_kb=1_000, file_kb=0, state=ACTIVE)
    cfg2 = _cfg(
        low_watermark_kb=800,
        min_watermark_kb=500,
        zram_limit_kb=0,
        lmkd=LmkdConfig(lowmem_min_oom_score=1001),
    )
    sim2 = MemorySimulator(cfg2, [active2], free_kb=300)
    r2 = sim2.step(150, 0)
    assert r2.psi_level == "none" and r2.kills == () and r2.blocked_reason == "no_pressure"
    assert active2.killed is False


# ---------------------------------------------------------------------------
# 走查 D：MemAvailable 口径 = free + cached/frozen 剩余文件页（active 不计）
# ---------------------------------------------------------------------------


def test_mem_available_counts_cached_file_pages_only_and_lowmem_kill():
    cfg = _cfg(low_watermark_kb=100, min_watermark_kb=50, zram_limit_kb=0, lmkd=LmkdConfig())

    cached = SimProcess("com.example.cached", 200, 900, anon_kb=0, file_kb=1_000, state=CACHED)
    active = SimProcess("com.example.active", 300, 0, anon_kb=0, file_kb=2_000, state=ACTIVE)
    sim = MemorySimulator(cfg, [cached, active], free_kb=200)
    r = sim.step(0, 0)
    # free 200 + cached 文件页 1000 = 1200 > 2%×10000=200 → 不是内存极低；active 的 2000 文件页不计入
    assert r.action == OK
    assert r.mem_available_kb == 1_200
    assert r.lowmem is False and r.kills == () and r.blocked_reason is None
    assert r.psi_level == "none"

    # 同样 free=200，但可回收的 cached 只剩 anon=500、file=0 → available=200 恰 2% → lowmem 兜底
    cached2 = SimProcess("com.example.cached", 200, 900, anon_kb=500, file_kb=0, state=CACHED)
    active2 = SimProcess("com.example.active", 300, 0, anon_kb=0, file_kb=2_000, state=ACTIVE)
    sim2 = MemorySimulator(cfg, [cached2, active2], free_kb=200)
    r2 = sim2.step(0, 0)
    assert r2.action == OK
    assert r2.mem_available_kb == 200
    assert r2.lowmem is True
    # lowmem 兜底不看等级（未开 psi → level none）：min_adj = max(critical_adj 0, 701) = 701 → 杀 adj 900
    assert r2.kills == (
        KillEvent(
            ts_ms=0,
            pid=200,
            name="com.example.cached",
            oom_score_adj=900,
            freed_kb=500,
            reason="lmkd_none",
        ),
    )
    assert r2.blocked_reason is None and sim2.free_kb == 700

    assert sim.summary()["lmkd_min_available_kb"] == 1_200
    assert sim2.summary()["lmkd_lowmem_steps"] == 1
    assert sim2.summary()["lmkd_kills"] == 1


# ---------------------------------------------------------------------------
# 走查 E：回收资源耗尽后的 lowmem 兜底（默认 701 / 禁用 1001 / 门槛 no_victim / 无 PSI 也杀）
# ---------------------------------------------------------------------------


def _lowmem_case(lmkd: LmkdConfig, psi=None, victim_adj: int = 900):
    victim = SimProcess("com.example.victim", 200, victim_adj, anon_kb=1_000, file_kb=0, state=CACHED)
    cfg = _cfg(lmkd=lmkd, psi=psi)
    sim = MemorySimulator(cfg, [victim], free_kb=1_500)
    return sim, sim.step(1_400, 0), victim


def test_lowmem_fallback_in_sim_when_reclaim_resources_exhausted():
    sim, r, victim = _lowmem_case(LmkdConfig(), psi=PsiDynamicsConfig())
    # free 1500-1400=100 < min 2000 → direct；zram 上限 0 无法换出 → available 仍 100 ≤ 总内存 2%
    assert r.action == DIRECT_RECLAIM
    assert r.mem_available_kb == 100
    assert r.lowmem is True and r.direct_reclaim_stuck is False
    assert r.psi_level == "medium"  # some 15.0 → stall 150ms ≥ 70
    assert r.psi_some_avg10 == 6.0  # kill 后 relieve：15.0 × 0.4
    assert r.psi_triggered is False
    assert r.kills == (
        KillEvent(
            ts_ms=0,
            pid=200,
            name="com.example.victim",
            oom_score_adj=900,
            freed_kb=1_000,
            reason="lmkd_medium",
        ),
    )
    assert r.blocked_reason is None and sim.free_kb == 1_100
    assert victim.killed is True

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"killed": 1}
    assert summary["lmkd_lowmem_steps"] == 1
    assert summary["lmkd_direct_reclaim_stuck_steps"] == 0
    assert summary["lmkd_min_available_kb"] == 100
    assert summary["lmkd_peak_level"] == "medium"
    assert summary["blocked_steps"] == 0


def test_lowmem_disabled_keeps_reclaim_effective_in_sim():
    sim, r, victim = _lowmem_case(LmkdConfig(lowmem_min_oom_score=1001), psi=PsiDynamicsConfig())
    assert r.lowmem is False
    assert r.psi_level == "medium"
    assert r.kills == ()
    assert r.blocked_reason == "reclaim_effective"
    assert victim.killed is False and sim.free_kb == 100

    summary = sim.summary()
    assert summary["lmkd_kills"] == 0 and summary["lmkd_lowmem_steps"] == 0
    assert summary["lmkd_reason_counts"] == {"reclaim_effective": 1}


def test_lowmem_no_victim_when_every_process_is_below_score():
    sim, r, victim = _lowmem_case(LmkdConfig(), psi=PsiDynamicsConfig(), victim_adj=500)
    assert r.lowmem is True and r.psi_level == "medium"
    assert r.kills == () and r.blocked_reason == "no_victim"
    assert victim.killed is False

    summary = sim.summary()
    assert summary["lmkd_reason_counts"] == {"no_victim": 1}
    assert summary["lmkd_lowmem_steps"] == 1
    assert summary["lmkd_kills"] == 0


def test_lowmem_without_psi_kills_even_when_level_is_none():
    sim, r, victim = _lowmem_case(LmkdConfig(), psi=None)
    assert r.psi_level == "none"
    assert r.lowmem is True and r.mem_available_kb == 100
    assert r.kills == (
        KillEvent(
            ts_ms=0,
            pid=200,
            name="com.example.victim",
            oom_score_adj=900,
            freed_kb=1_000,
            reason="lmkd_none",
        ),
    )
    assert r.blocked_reason is None and victim.killed is True

    summary = sim.summary()
    assert summary["lmkd_kills"] == 1
    assert summary["lmkd_reason_counts"] == {"killed": 1}
    assert summary["lmkd_peak_level"] == "none"
    assert summary["lmkd_lowmem_steps"] == 1
