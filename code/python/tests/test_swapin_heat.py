"""按访问热度的换入率（事件驱动换入）模型测试（`SimConfig.swap_in_heat` / `swapin_heat.py`，knowledge/12 7.17 节）。

覆盖：`SwapInHeatConfig` 默认值 / 校验（decay、fault_rate、NaN）、`access_density`、`SwapInHeatModel`
（`next_heat` 漏桶热度、`rate`、`fault_kb` 三上限取最小）、`SimConfig.swap_in_heat` 的组合校验
（需要 `swap_in`、非法字段）；走查 M（单进程 4 步：半量访问 → 满热访问 → 无访问衰减 → 小访问被事件需求封顶）；
多进程按访问事件分账（热 / 冷进程各自换入量，与 adj 固定预算的差异）；热度模式忽略 `fault_kb_per_step`
与 `accesses` 报错（负值 / 未开热度模式，都在状态变更前抛错）；走查 N（PSI 下换入 → free 475 → kswapd
再换出 → some 23.125 → 31.75）；事件边界（同 pid 多条累加、未知 pid / active 进程 / 无 zram 进程、
生成器输入）；换入解压 some 代价把 some 封顶到 100 → CRITICAL → `psi_critical` 杀进程（热度随之清除）；
向后兼容（`accesses=()` 与旧行为逐字段一致）与确定性。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.psi_dynamics import PsiDynamicsConfig
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.swapin import SwapInConfig
from sysperf.swapin_heat import (
    SwapInHeatConfig,
    SwapInHeatModel,
    access_density,
    validate_swap_in_heat_config,
)
from sysperf.watermark import DIRECT_RECLAIM, KSWAPD, OK


# ---------------------------------------------------------------------------
# 配置 / 折算器
# ---------------------------------------------------------------------------


def test_swap_in_heat_config_defaults_and_validation():
    default = SwapInHeatConfig()
    assert default.decay == 0.5 and default.fault_rate == 0.5
    validate_swap_in_heat_config(default)
    SwapInHeatModel()  # 默认配置合法

    with pytest.raises(ValueError, match="decay"):
        SwapInHeatModel(SwapInHeatConfig(decay=0.0))
    with pytest.raises(ValueError, match="decay"):
        SwapInHeatModel(SwapInHeatConfig(decay=-0.25))
    with pytest.raises(ValueError, match="decay"):
        SwapInHeatModel(SwapInHeatConfig(decay=1.5))
    with pytest.raises(ValueError, match="decay"):
        SwapInHeatModel(SwapInHeatConfig(decay=float("nan")))
    with pytest.raises(ValueError, match="fault_rate"):
        SwapInHeatModel(SwapInHeatConfig(fault_rate=0.0))
    with pytest.raises(ValueError, match="fault_rate"):
        SwapInHeatModel(SwapInHeatConfig(fault_rate=-0.5))
    with pytest.raises(ValueError, match="fault_rate"):
        SwapInHeatModel(SwapInHeatConfig(fault_rate=1.01))
    with pytest.raises(ValueError, match="fault_rate"):
        SwapInHeatModel(SwapInHeatConfig(fault_rate=float("nan")))

    # 边界：decay=1.0（不衰减）、fault_rate=1.0（满热可全部换回）合法
    greedy = SwapInHeatModel(SwapInHeatConfig(decay=1.0, fault_rate=1.0))
    assert greedy.next_heat(0.5, 0, 400) == 0.5
    assert greedy.next_heat(0.5, 400, 400) == 1.0
    assert greedy.fault_kb(1.0, 400, 400) == 400
    assert greedy.rate(1.0) == 1.0

    # access_density：min(1.0, accessed / swapped)；无访问 / 无已换出页 → 0.0
    assert access_density(400, 400) == 1.0
    assert access_density(300, 400) == 0.75
    assert access_density(500, 400) == 1.0  # 访问量超过已换出页按 1.0 封顶
    assert access_density(0, 400) == 0.0 and access_density(-100, 400) == 0.0
    assert access_density(100, 0) == 0.0 and access_density(100, -1) == 0.0

    model = SwapInHeatModel()  # decay 0.5, fault_rate 0.5
    # next_heat：heat = min(1.0, round(0.5 × prev + density, 6))
    assert model.next_heat(0.0, 0, 400) == 0.0
    assert model.next_heat(0.0, 400, 400) == 1.0  # 首次全量访问一步满热
    assert model.next_heat(0.0, 200, 400) == 0.5
    assert model.next_heat(0.5, 0, 400) == 0.25  # 无访问衰减
    assert model.next_heat(1.0, 0, 400) == 0.5
    assert model.next_heat(1.0, 400, 400) == 1.0  # 衰减 0.5 + 密度 1.0 = 1.5 → 封顶 1.0
    assert model.next_heat(-5.0, 100, 400) == 0.25  # 负热度按 0 处理
    assert model.next_heat(0.5, 300, 0) == 0.25  # 无已换出页 → 密度 0
    assert model.next_heat(0.0, 1, 3) == 0.333333  # round(1/3, 6)

    # rate：fault_rate × heat（heat 钳制到 [0, 1]）
    assert model.rate(1.0) == 0.5
    assert model.rate(0.5) == 0.25
    assert model.rate(2.0) == 0.5 and model.rate(-1.0) == 0.0

    # fault_kb：min(orig_backed, accessed, floor(orig_backed × fault_rate × heat))
    assert model.fault_kb(1.0, 400, 400) == 200
    assert model.fault_kb(0.5, 400, 400) == 100
    assert model.fault_kb(1.0, 50, 400) == 50  # 事件需求上限
    assert model.fault_kb(1.0, 400, 300) == 150  # zram 在页供给上限 300
    assert model.fault_kb(0.0, 400, 400) == 0
    assert model.fault_kb(1.0, 0, 400) == 0
    assert model.fault_kb(1.0, 400, 0) == 0
    assert model.fault_kb(2.0, 400, 400) == 200  # 热度钳制到 1.0
    assert model.fault_kb(0.75, 400, 400) == 150
    assert model.fault_kb(0.75, 100, 400) == 100
    assert model.fault_kb(0.75, 400, 200) == 75


def _cfg(*, psi=None, swap_in=None, swap_in_heat=None) -> SimConfig:
    """走查 J 同款底配置：总内存 20000 kB、low=500、min=300、zram 上限 2000 kB（压缩后）、压缩比 2.0。"""
    return SimConfig(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=psi,
        swap_total_kb=0,
        swap_in=swap_in,
        swap_in_heat=swap_in_heat,
    )


def _psi_cfg() -> PsiDynamicsConfig:
    """走查 E/F/J/N 共用的 PSI 系数：kswapd +8.0 / direct +15.0 / full_gain 0 / 衰减 0.5 / 折扣 0.4。"""
    return PsiDynamicsConfig(
        some_gain_kswapd=8.0,
        some_gain_direct=15.0,
        full_gain_direct=0.0,
        full_after_consecutive_direct=2,
        decay_factor=0.5,
        relief_factor=0.4,
    )


def test_swap_in_heat_sim_config_validation():
    proc = SimProcess("com.example.cached", 100, 900, anon_kb=1_200, state=CACHED)
    # swap_in_heat 需要同时设置 swap_in（页大小 / 解压耗时 / 代价系数来自 SwapInConfig）
    with pytest.raises(ValueError, match="swap_in_heat"):
        MemorySimulator(_cfg(swap_in_heat=SwapInHeatConfig()), [proc], free_kb=600)
    # heat 字段非法在构造 MemorySimulator 时报错
    with pytest.raises(ValueError, match="decay"):
        MemorySimulator(
            _cfg(swap_in=SwapInConfig(), swap_in_heat=SwapInHeatConfig(decay=0.0)),
            [proc],
            free_kb=600,
        )
    with pytest.raises(ValueError, match="fault_rate"):
        MemorySimulator(
            _cfg(swap_in=SwapInConfig(), swap_in_heat=SwapInHeatConfig(fault_rate=2.0)),
            [proc],
            free_kb=600,
        )
    # 合法组合：swap_in（cost_some=0，不需要 psi）+ swap_in_heat
    sim = MemorySimulator(
        _cfg(swap_in=SwapInConfig(), swap_in_heat=SwapInHeatConfig()), [proc], free_kb=600
    )
    assert sim.summary()["swap_in_heat_mode"] is True
    assert sim.summary()["swap_in_heat_peak"] == 0.0


# ---------------------------------------------------------------------------
# 走查 M：单进程 4 步（半量访问 → 满热 → 衰减 → 小访问被需求封顶）
# ---------------------------------------------------------------------------


def _m_process() -> SimProcess:
    return SimProcess(
        "com.example.cached",
        100,
        900,
        anon_kb=700,
        file_kb=0,
        state=CACHED,
        swapped_kb=600,
        zram_kb=300,
    )


def _run_walkthrough_m():
    cfg = _cfg(
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )
    sim = MemorySimulator(cfg, [_m_process()], free_kb=1_000)
    r1 = sim.step(0, 0, accesses=[(100, 300)])
    r2 = sim.step(0, 1_000, accesses=[(100, 450)])
    r3 = sim.step(0, 2_000)
    r4 = sim.step(0, 3_000, accesses=[(100, 50)])
    return sim, r1, r2, r3, r4


def test_walkthrough_m_heat_driven_swap_in_single_process():
    """走查 M：热度 0.5 → 1.0 → 0.5 → 0.472222，换入 150 → 225 → 0 → 50（被访问量 50 封顶）。"""
    sim, r1, r2, r3, r4 = _run_walkthrough_m()
    # 初始 zram 占用 300 即峰值（换入只释放压缩块、不新增）；4 步后 zram_used_kb 降到 88（见 r4）
    assert sim.zram_peak_kb == 300 and sim.zram_used_kb == 88

    # 第 1 步：访问 300 / 已换出 600 → 密度 0.5 → heat 0.5；换入 150（c = int(150/2) = 75）
    assert r1.action == OK
    assert r1.swap_in_kb == 150 and r1.swap_in_pages == 38 and r1.swap_in_ms == 0.75
    assert r1.swap_in_cost_some == 0.0
    assert r1.free_kb == 925 and r1.zram_used_kb == 225 and r1.swapped_kb == 0
    assert sim.heat_by_pid[100] == 0.5

    # 第 2 步：访问 450 / 已换出 450 → 密度 1.0 → heat = 0.5×0.5 + 1.0 = 1.25 → 1.0；
    #   cap = floor(450 × 0.5 × 1.0) = 225，c = int(225/2) = 112
    assert r2.action == OK
    assert r2.swap_in_kb == 225 and r2.swap_in_pages == 95 and r2.swap_in_ms == 1.125
    assert r2.free_kb == 812 and r2.zram_used_kb == 113 and r2.swapped_kb == 0
    assert sim.heat_by_pid[100] == 1.0

    # 第 3 步：无访问 → heat 衰减到 0.5，不换入
    assert r3.action == OK
    assert r3.swap_in_kb == 0 and r3.swap_in_pages == 95 and r3.swap_in_ms == 0.0
    assert r3.free_kb == 812 and r3.zram_used_kb == 113
    assert sim.heat_by_pid[100] == 0.5

    # 第 4 步：访问 50 / 已换出 225 → 密度 0.222222 → heat = 0.25 + 0.222222 = 0.472222；
    #   cap = floor(225 × 0.5 × 0.472222) = 53 > 访问 50 → x = 50（事件需求封顶），c = int(50/2) = 25
    assert r4.action == OK
    assert r4.swap_in_kb == 50 and r4.swap_in_pages == 108 and r4.swap_in_ms == 0.25
    assert r4.free_kb == 787 and r4.zram_used_kb == 88 and r4.swapped_kb == 0
    assert sim.heat_by_pid[100] == 0.472222

    p = sim.alive_processes()[0]
    assert p.anon_kb == 1_125 and p.swapped_kb == 175 and p.zram_kb == 88
    assert p.anon_kb + p.swapped_kb == 1_300  # 账本守恒：原始匿名 700 + 600

    summary = sim.summary()
    assert summary["steps"] == 4 and summary["ok_steps"] == 4
    assert summary["kswapd_steps"] == 0 and summary["direct_reclaim_steps"] == 0
    assert summary["reclaimed_file_kb"] == 0 and summary["swapped_kb"] == 0
    assert summary["swap_in_kb"] == 425  # 150 + 225 + 0 + 50
    assert summary["swap_in_pages"] == 108
    assert summary["swap_in_ms"] == 2.125  # 0.75 + 1.125 + 0.25
    assert summary["swap_in_cost_some"] == 0.0
    assert summary["swap_in_steps"] == 3
    assert summary["swap_in_heat_mode"] is True
    assert summary["swap_in_heat_peak"] == 1.0
    assert summary["zram_used_kb"] == 88 and summary["zram_peak_kb"] == 300
    assert summary["min_free_kb"] == 787 and summary["kills"] == 0 and summary["alive"] == 1


# ---------------------------------------------------------------------------
# 多进程：按访问事件分账（不再按 adj 固定预算）
# ---------------------------------------------------------------------------


def test_heat_mode_splits_swap_in_by_access_events_not_adj_order():
    hot = SimProcess(
        "com.example.hot", 102, 950, anon_kb=800, file_kb=0, state=CACHED,
        swapped_kb=400, zram_kb=200,
    )
    cold = SimProcess(
        "com.example.cold", 101, 900, anon_kb=900, file_kb=0, state=CACHED,
        swapped_kb=200, zram_kb=100,
    )
    cfg = _cfg(
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )
    sim = MemorySimulator(cfg, [cold, hot], free_kb=2_000)
    assert sim.zram_used_kb == 300 and sim.zram_peak_kb == 300

    # 第 1 步：两个进程都被全量访问 → 各自 heat 1.0 → 各自换回一半：hot 200（c 100）、cold 100（c 50）
    r1 = sim.step(0, 0, accesses=[(101, 200), (102, 400)])
    assert r1.action == OK
    assert r1.swap_in_kb == 300 and r1.swap_in_pages == 75 and r1.swap_in_ms == 1.5
    assert r1.free_kb == 1_850 and r1.zram_used_kb == 150
    assert hot.anon_kb == 1_000 and hot.swapped_kb == 200 and hot.zram_kb == 100
    assert cold.anon_kb == 1_000 and cold.swapped_kb == 100 and cold.zram_kb == 50
    assert sim.heat_by_pid[102] == 1.0 and sim.heat_by_pid[101] == 1.0

    # 第 2 步：只有冷进程被访问（200 ≥ 已换出 100 → 密度 1.0）→ 换回 50（c 25）；
    #   热进程无访问 → heat 衰减到 0.5、不换入
    r2 = sim.step(0, 1_000, accesses=[(101, 200)])
    assert r2.action == OK
    assert r2.swap_in_kb == 50 and r2.swap_in_pages == 88 and r2.swap_in_ms == 0.25
    assert r2.free_kb == 1_825 and r2.zram_used_kb == 125
    assert cold.anon_kb == 1_050 and cold.swapped_kb == 50 and cold.zram_kb == 25
    assert hot.anon_kb == 1_000 and hot.swapped_kb == 200 and hot.zram_kb == 100
    assert sim.heat_by_pid[101] == 1.0 and sim.heat_by_pid[102] == 0.5

    # 第 3 步：无访问 → 两者只衰减（1.0 → 0.5、0.5 → 0.25），不换入
    r3 = sim.step(0, 2_000)
    assert r3.action == OK and r3.swap_in_kb == 0 and r3.free_kb == 1_825
    assert sim.heat_by_pid[101] == 0.5 and sim.heat_by_pid[102] == 0.25

    # 第 4 步：热进程访问 100 / 已换出 200 → 密度 0.5 → heat = 0.5×0.25 + 0.5 = 0.625；
    #   cap = floor(200 × 0.5 × 0.625) = 62 < 访问 100 → x = 62，c = int(62/2) = 31
    r4 = sim.step(0, 3_000, accesses=[(102, 100)])
    assert r4.action == OK
    assert r4.swap_in_kb == 62 and r4.swap_in_pages == 104 and r4.swap_in_ms == 0.31
    assert r4.free_kb == 1_794 and r4.zram_used_kb == 94
    assert hot.anon_kb == 1_062 and hot.swapped_kb == 138 and hot.zram_kb == 69
    assert cold.anon_kb == 1_050 and cold.swapped_kb == 50 and cold.zram_kb == 25
    assert sim.heat_by_pid[102] == 0.625

    summary = sim.summary()
    assert summary["swap_in_kb"] == 412  # 300 + 50 + 62
    assert summary["swap_in_pages"] == 104
    assert summary["swap_in_ms"] == 2.06  # 1.5 + 0.25 + 0.31
    assert summary["swap_in_steps"] == 3
    assert summary["swap_in_heat_peak"] == 1.0
    assert summary["zram_used_kb"] == 94 and summary["zram_peak_kb"] == 300
    assert summary["kills"] == 0 and summary["ok_steps"] == 4
    assert summary["min_free_kb"] == 1_794


# ---------------------------------------------------------------------------
# 热度模式忽略固定预算；accesses 校验在状态变更前
# ---------------------------------------------------------------------------


def test_heat_mode_ignores_fixed_budget_and_access_validation():
    # 固定预算模式（无 heat）：fault_kb_per_step=200 一步换入 200（c 100），free 1000 → 900
    fixed = MemorySimulator(
        _cfg(swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12)),
        [_m_process()],
        free_kb=1_000,
    )
    rf = fixed.step(0, 0)
    assert rf.action == OK and rf.swap_in_kb == 200 and rf.swap_in_pages == 50
    assert rf.free_kb == 900 and rf.zram_used_kb == 200
    assert fixed.summary()["swap_in_heat_mode"] is False
    assert fixed.summary()["swap_in_heat_peak"] == 0.0

    # 同样的 fault_kb_per_step=200，但开了 heat：没有访问事件 → 一步也不换入（固定预算被忽略）
    quiet = MemorySimulator(
        _cfg(
            swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12),
            swap_in_heat=SwapInHeatConfig(),
        ),
        [_m_process()],
        free_kb=1_000,
    )
    rq = quiet.step(0, 0)
    assert rq.action == OK and rq.swap_in_kb == 0 and rq.swap_in_pages == 0
    assert rq.free_kb == 1_000 and rq.zram_used_kb == 300
    assert quiet.alive_processes()[0].swapped_kb == 600
    assert quiet.heat_by_pid[100] == 0.0

    # 同一配置 + 全量访问事件：换入 300（floor(600 × 0.5 × 1.0)），不被 200 的固定预算截断
    hot = MemorySimulator(
        _cfg(
            swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12),
            swap_in_heat=SwapInHeatConfig(),
        ),
        [_m_process()],
        free_kb=1_000,
    )
    rh = hot.step(0, 0, accesses=[(100, 600)])
    assert rh.action == OK and rh.swap_in_kb == 300 and rh.swap_in_pages == 75
    assert rh.swap_in_ms == 1.5 and rh.free_kb == 850 and rh.zram_used_kb == 150
    p = hot.alive_processes()[0]
    assert p.anon_kb == 1_000 and p.swapped_kb == 300 and p.zram_kb == 150

    # 负访问量：在 alloc / 热度推进之前抛错，状态不变
    with pytest.raises(ValueError, match="不能为负"):
        hot.step(10, 0, accesses=[(100, -1)])
    assert hot.free_kb == 850 and len(hot.history) == 1
    assert hot.heat_by_pid[100] == 1.0

    # 未开热度模式却传非空 accesses：同样在状态变更前抛错
    still_fixed = MemorySimulator(
        _cfg(swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12)),
        [_m_process()],
        free_kb=1_000,
    )
    with pytest.raises(ValueError, match="accesses"):
        still_fixed.step(10, 0, accesses=[(100, 100)])
    assert still_fixed.free_kb == 1_000 and still_fixed.history == []
    assert still_fixed.swap_in_pages == 0 and still_fixed.heat_by_pid == {}
    # 空 accesses 与非空但被归一为空（kb=0）都不报错
    assert still_fixed.step(0, 0, accesses=[]).swap_in_kb == 200
    assert still_fixed.step(0, 1_000, accesses=[(100, 0)]).swap_in_kb == 200


# ---------------------------------------------------------------------------
# 走查 N：PSI 下换入 → free 475 → kswapd 再换出 → some 23.125 → 31.75
# ---------------------------------------------------------------------------


def test_walkthrough_n_heat_swap_in_with_psi_thrash_and_some():
    p = SimProcess("com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED)
    cfg = _cfg(
        psi=_psi_cfg(),
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=2.56
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )
    sim = MemorySimulator(cfg, [p], free_kb=600)

    # 第 1 步 ts=0 alloc 350：free 250 < min → direct；换出 500（cost 250）→ free 500、zram 250；无访问事件
    r1 = sim.step(350, 0)
    assert r1.action == DIRECT_RECLAIM
    assert r1.reclaimed_file_kb == 0 and r1.swapped_kb == 500
    assert r1.zram_used_kb == 250 and r1.free_kb == 500
    assert r1.swap_in_kb == 0 and r1.swap_in_pages == 0
    assert r1.psi_some_avg10 == 15.0 and r1.psi_level == "medium" and r1.kills == ()
    assert sim.heat_by_pid[100] == 0.0

    # 第 2 步 ts=1000 alloc 0，访问 100 / 已换出 500 → 密度 0.2 → heat 0.2；cap floor(500×0.5×0.2)=50
    #   换入 50（c = int(50/2) = 25）→ free 475 < low → kswapd 再换出 50（cost 25）→ free 500
    #   some = observe 23.0 + 50×2.56/1024 = 0.125 → 23.125；解压 50×5.12/1024 = 0.25 ms
    r2 = sim.step(0, 1_000, accesses=[(100, 100)])
    assert r2.action == KSWAPD
    assert r2.reclaimed_file_kb == 0 and r2.swapped_kb == 50
    assert r2.zram_used_kb == 250 and r2.free_kb == 500
    assert r2.swap_in_kb == 50 and r2.swap_in_pages == 13  # ceil(50 / 4) = 13
    assert r2.swap_in_ms == 0.25 and r2.swap_in_cost_some == 0.125
    assert r2.psi_some_avg10 == 23.125 and r2.psi_full_avg10 == 0.0
    assert r2.psi_level == "medium" and r2.kills == ()
    assert sim.heat_by_pid[100] == 0.2

    # 第 3 步 ts=2000 alloc 0，访问 450 / 已换出 500 → 密度 0.9 → heat = 0.5×0.2 + 0.9 = 1.0
    #   cap floor(500×0.5×1.0)=250 < 访问 450 → 换入 250（c 125）→ free 375 → kswapd 再换出 250（cost 125）
    #   some = observe 31.125 + 250×2.56/1024 = 0.625 → 31.75；解压 250×5.12/1024 = 1.25 ms
    r3 = sim.step(0, 2_000, accesses=[(100, 450)])
    assert r3.action == KSWAPD
    assert r3.reclaimed_file_kb == 0 and r3.swapped_kb == 250
    assert r3.zram_used_kb == 250 and r3.free_kb == 500
    assert r3.swap_in_kb == 250 and r3.swap_in_pages == 76  # 13 + ceil(250 / 4) = 13 + 63
    assert r3.swap_in_ms == 1.25 and r3.swap_in_cost_some == 0.625
    assert r3.psi_some_avg10 == 31.75 and r3.psi_full_avg10 == 0.0
    assert r3.psi_level == "medium" and r3.kills == ()
    assert sim.heat_by_pid[100] == 1.0

    summary = sim.summary()
    assert summary["steps"] == 3 and summary["ok_steps"] == 0
    assert summary["kswapd_steps"] == 2 and summary["direct_reclaim_steps"] == 1
    assert summary["reclaimed_file_kb"] == 0
    assert summary["swapped_kb"] == 800  # 500 + 50 + 250（同批页被换出两次）
    assert summary["zram_used_kb"] == 250 and summary["zram_peak_kb"] == 250
    assert summary["kills"] == 0 and summary["min_free_kb"] == 500
    assert summary["swap_in_kb"] == 300 and summary["swap_in_pages"] == 76
    assert summary["swap_in_ms"] == 1.5 and summary["swap_in_cost_some"] == 0.75
    assert summary["swap_in_steps"] == 2
    assert summary["psi_peak_some_avg10"] == 31.75 and summary["psi_some_avg10"] == 31.75
    assert summary["psi_full_avg10"] == 0.0 and summary["psi_kills"] == 0
    assert summary["swap_in_heat_mode"] is True and summary["swap_in_heat_peak"] == 1.0

    # 进程账本守恒：常驻 700 + 仍在 zram 的 500 = 原始匿名 1 200
    assert p.anon_kb == 700 and p.swapped_kb == 500 and p.zram_kb == 250


# ---------------------------------------------------------------------------
# 事件边界：同 pid 累加 / 生成器 / 未知 pid / active 进程 / 无 zram 进程
# ---------------------------------------------------------------------------


def test_heat_mode_access_event_edge_cases():
    swap_in = SwapInConfig(
        page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0
    )
    heat = SwapInHeatConfig(decay=0.5, fault_rate=0.5)

    # 同一 pid 多条事件累加：150 + 150 = 300 → 密度 0.5 → heat 0.5 → 换入 150（c 75）
    sim = MemorySimulator(_cfg(swap_in=swap_in, swap_in_heat=heat), [_m_process()], free_kb=1_000)
    r = sim.step(0, 0, accesses=[(100, 150), (100, 150), (100, 0)])
    assert r.swap_in_kb == 150 and r.free_kb == 925 and r.zram_used_kb == 225
    assert sim.heat_by_pid[100] == 0.5

    # 生成器形式的 accesses 同样可用
    gen = (e for e in [(100, 300)])
    sim_gen = MemorySimulator(
        _cfg(swap_in=swap_in, swap_in_heat=heat), [_m_process()], free_kb=1_000
    )
    rg = sim_gen.step(0, 0, accesses=gen)
    assert rg.swap_in_kb == 150 and sim_gen.heat_by_pid[100] == 0.5
    assert sim_gen.summary()["swap_in_pages"] == 38

    # 未知 pid：忽略（不建热度、不换入），已有进程热度照常衰减
    sim_unknown = MemorySimulator(
        _cfg(swap_in=swap_in, swap_in_heat=heat), [_m_process()], free_kb=1_000
    )
    ru = sim_unknown.step(0, 0, accesses=[(999, 100)])
    assert ru.action == OK and ru.swap_in_kb == 0 and ru.free_kb == 1_000
    assert 999 not in sim_unknown.heat_by_pid
    assert sim_unknown.heat_by_pid[100] == 0.0
    assert sim_unknown.summary()["swap_in_pages"] == 0
    assert sim_unknown.alive_processes()[0].swapped_kb == 600

    # active 进程：不是可换入候选，访问事件不让热度上升（密度 0）
    active = SimProcess(
        "com.example.active", 101, 800, anon_kb=900, file_kb=0, state=ACTIVE,
        swapped_kb=400, zram_kb=200,
    )
    sim_active = MemorySimulator(_cfg(swap_in=swap_in, swap_in_heat=heat), [active], free_kb=1_000)
    ra = sim_active.step(0, 0, accesses=[(101, 400)])
    assert ra.action == OK and ra.swap_in_kb == 0 and ra.free_kb == 1_000
    assert sim_active.heat_by_pid[101] == 0.0
    assert active.anon_kb == 900 and active.swapped_kb == 400 and active.zram_kb == 200

    # cached 进程 swapped_kb>0 但 zram_kb=0（没有压缩块可换回）：热度照常记录，但不换入
    ghost = SimProcess(
        "com.example.ghost", 102, 900, anon_kb=700, file_kb=0, state=CACHED,
        swapped_kb=400, zram_kb=0,
    )
    sim_ghost = MemorySimulator(_cfg(swap_in=swap_in, swap_in_heat=heat), [ghost], free_kb=1_000)
    rghost = sim_ghost.step(0, 0, accesses=[(102, 400)])
    assert rghost.action == OK and rghost.swap_in_kb == 0 and rghost.free_kb == 1_000
    assert sim_ghost.heat_by_pid[102] == 1.0
    assert sim_ghost.summary()["swap_in_heat_peak"] == 1.0
    assert sim_ghost.summary()["swap_in_steps"] == 0


# ---------------------------------------------------------------------------
# 换入解压 some 代价把 some 封顶到 100 → CRITICAL → psi_critical 杀进程
# ---------------------------------------------------------------------------


def test_heat_swap_in_cost_some_triggers_psi_critical_kill():
    """走查 M 同款进程 + cost_some_per_mb=1024：换入 300 → some 0 + 300 封顶 100 → CRITICAL → 杀进程。"""
    psi = PsiDynamicsConfig(
        some_gain_kswapd=0.0,
        some_gain_direct=0.0,
        full_gain_direct=0.0,
        full_after_consecutive_direct=2,
        decay_factor=0.5,
        relief_factor=0.4,
    )
    proc = _m_process()
    cfg = _cfg(
        psi=psi,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=1024.0
        ),
        swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5),
    )
    sim = MemorySimulator(cfg, [proc], free_kb=1_000)

    # alloc 0 → free 1000；全量访问 600 → heat 1.0 → 换入 300（c 150）→ free 850 ≥ low → OK
    #   observe(OK) 把 some 0 衰减为 0.0；add_some(300×1024/1024 = 300.0) 封顶 100.0 → CRITICAL
    r = sim.step(0, 0, accesses=[(100, 600)])
    assert r.action == OK
    assert r.swap_in_kb == 300 and r.swap_in_pages == 75
    assert r.swap_in_ms == 1.5 and r.swap_in_cost_some == 300.0
    assert r.psi_level == "critical" and r.psi_triggered is True
    assert len(r.kills) == 1 and r.kills[0].reason == "psi_critical"
    assert r.kills[0].oom_score_adj == 900 and r.kills[0].freed_kb == 1_150  # anon 1000 + zram 150
    assert r.free_kb == 2_000 and r.zram_used_kb == 0
    # kill 后 relieve：100 × 0.4 = 40.0；峰值保留 100.0；被杀进程热度被清除
    assert r.psi_some_avg10 == 40.0 and r.psi_full_avg10 == 0.0
    assert sim.psi is not None and sim.psi.peak_some_avg10 == 100.0
    assert 100 not in sim.heat_by_pid

    summary = sim.summary()
    assert summary["swap_in_kb"] == 300 and summary["swap_in_steps"] == 1
    assert summary["swap_in_ms"] == 1.5 and summary["swap_in_cost_some"] == 300.0
    assert summary["kills"] == 1 and summary["psi_kills"] == 1
    assert summary["psi_peak_some_avg10"] == 100.0 and summary["psi_some_avg10"] == 40.0
    assert summary["alive"] == 0 and summary["zram_used_kb"] == 0
    assert summary["swap_in_heat_mode"] is True and summary["swap_in_heat_peak"] == 1.0


# ---------------------------------------------------------------------------
# 向后兼容与确定性
# ---------------------------------------------------------------------------


def test_heat_mode_disabled_matches_legacy_and_is_deterministic():
    steps = [(0, 350), (1_000, 0), (2_000, 0), (3_000, 0)]
    # 未开热度模式：显式传 accesses=() 与旧调用 step(alloc, ts) 逐字段一致（含新增 summary 键）
    explicit = MemorySimulator(_cfg(psi=_psi_cfg()), [_m_process_legacy()], free_kb=600)
    plain = MemorySimulator(_cfg(psi=_psi_cfg()), [_m_process_legacy()], free_kb=600)
    for ts, alloc in steps:
        assert explicit.step(alloc, ts, accesses=()) == plain.step(alloc, ts)
    assert explicit.summary() == plain.summary()
    assert plain.summary()["swap_in_heat_mode"] is False
    assert plain.summary()["swap_in_heat_peak"] == 0.0
    assert plain.heat_by_pid == {}

    # 固定预算换入（无 heat）仍是走查 J 口径：4 步里后 3 步各换入 200 又换出 200
    fixed = MemorySimulator(
        _cfg(
            psi=_psi_cfg(),
            swap_in=SwapInConfig(
                page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=2.56
            ),
        ),
        [_m_process_legacy()],
        free_kb=600,
    )
    fixed_results = [fixed.step(alloc, ts) for ts, alloc in steps]
    assert [r.action for r in fixed_results] == [DIRECT_RECLAIM, KSWAPD, KSWAPD, KSWAPD]
    assert [r.swap_in_kb for r in fixed_results] == [0, 200, 200, 200]
    assert fixed_results[-1].psi_some_avg10 == 40.5  # 32.0 + 8.0 + 0.5
    assert fixed.summary()["swap_in_kb"] == 600 and fixed.summary()["swap_in_steps"] == 3
    assert fixed.summary()["kills"] == 0
    assert fixed.summary()["swap_in_heat_mode"] is False
    assert fixed.summary()["swap_in_heat_peak"] == 0.0

    # 走查 M 跑两遍完全一致（确定性）
    sim_a, *ra = _run_walkthrough_m()
    sim_b, *rb = _run_walkthrough_m()
    assert ra == rb
    assert sim_a.summary() == sim_b.summary()
    assert sim_a.heat_by_pid == sim_b.heat_by_pid


def _m_process_legacy() -> SimProcess:
    """走查 J/N 的旧进程（无预置 zram，靠第 1 步 direct 换出）。"""
    return SimProcess("com.example.cached", 100, 900, anon_kb=1_200, file_kb=0, state=CACHED)
