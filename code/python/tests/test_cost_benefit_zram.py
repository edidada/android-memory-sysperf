"""代价-收益预设网格扩展到 zram / 反压余量轴（`sysperf/cost_benefit.py` 5 轴 + `score`）测试（knowledge/12 7.12 节）。

覆盖：新参数校验（空取值序列、非法取值被 `run_grid` 包成 `参数组合 {...} 非法`）、
走查 I（走查 E/F 的进程与 2 步分配，`mem_total_kb=10_000`、`compress_ms_per_mb=5.0`、
`swap_cost_some_per_mb=2.5`、`scope="all"`，轴 `some_threshold=(6.0,)` × `swap_cost_some_per_mb=(2.5,)` ×
`sim.zram_limit_kb=(300, 2000)` × `sim.compress_ratio=(2.0, 4.0)`）四行全字段手算断言；
`find` 多轴定位（歧义 / 缺参）、`rows_by_zram_limit`、帕累托前沿（默认指标与加入 `zram_peak_kb`）；
`CostBenefitReport.score` 排名 / `maximize` / 单指标 / 校验；反压余量轴 `target_margin_kb=(0, 200)` 行为；
5 轴 16 点网格结构；两次扫描结果一致。
"""
import pytest

from sysperf.cost_benefit import run_cost_benefit_scan
from sysperf.freezer_model import CACHED
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig


def _zram_cfg() -> SimConfig:
    """走查 I 底配置：走查 E/F 场景 + 系数 2.5 / 5.0（二进制可精确表示，便于手算校验）+ mem_total 10 000。"""
    return SimConfig(
        mem_total_kb=10_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=6.0, full_threshold=100.0, target_margin_kb=200
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=2.5,
            compress_ms_per_mb=5.0,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def _proc() -> SimProcess:
    return SimProcess(
        "com.example.cached", 100, 900, anon_kb=1_200, file_kb=200, state=CACHED
    )


STEPS = [(0, 350), (1_000, 350)]


def _run_walkthrough_i():
    return run_cost_benefit_scan(
        _zram_cfg(),
        lambda: [_proc()],
        STEPS,
        some_thresholds=(6.0,),
        swap_cost_some_per_mb=(2.5,),
        zram_limit_kb=(300, 2_000),
        compress_ratio=(2.0, 4.0),
        free_kb=600,
    )


def test_cost_benefit_zram_validation():
    base = _zram_cfg()
    common = dict(
        some_thresholds=(6.0,), swap_cost_some_per_mb=(2.5,), free_kb=600
    )
    # 新轴的取值序列不能为空
    with pytest.raises(ValueError, match="target_margin_kb 不能为空"):
        run_cost_benefit_scan(base, lambda: [_proc()], STEPS, target_margin_kb=(), **common)
    with pytest.raises(ValueError, match="zram_limit_kb 不能为空"):
        run_cost_benefit_scan(base, lambda: [_proc()], STEPS, zram_limit_kb=(), **common)
    with pytest.raises(ValueError, match="compress_ratio 不能为空"):
        run_cost_benefit_scan(base, lambda: [_proc()], STEPS, compress_ratio=(), **common)
    # 非法取值由 MemorySimulator 校验后被 run_grid 包成「参数组合 {...} 非法」
    with pytest.raises(ValueError, match="非法: compress_ratio 必须 > 1"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, compress_ratio=(1.0,), **common
        )
    with pytest.raises(ValueError, match="非法: zram_limit_kb 不能为负"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, zram_limit_kb=(-1,), **common
        )
    with pytest.raises(ValueError, match="非法: target_margin_kb 不能为负"):
        run_cost_benefit_scan(
            base, lambda: [_proc()], STEPS, target_margin_kb=(-5,), **common
        )


def test_cost_benefit_zram_walkthrough_i_four_points():
    """走查 I：zram 上限 × 压缩比 2×2（threshold 6.0 / cost 2.5 固定）四点全字段手算。"""
    report = _run_walkthrough_i()
    assert len(report) == 4
    assert report.some_thresholds == (6.0,)
    assert report.swap_cost_some_per_mb == (2.5,)
    assert report.target_margin_kb == ()
    assert report.zram_limit_kb == (300, 2_000)
    assert report.compress_ratio == (2.0, 4.0)
    # 网格顺序：some_threshold → swap_cost_some_per_mb → zram_limit_kb → compress_ratio（最后者最快）
    assert [
        (r.some_threshold, r.swap_cost_some_per_mb, r.zram_limit_kb, r.compress_ratio)
        for r in report.rows
    ] == [
        (6.0, 2.5, 300, 2.0),
        (6.0, 2.5, 300, 4.0),
        (6.0, 2.5, 2_000, 2.0),
        (6.0, 2.5, 2_000, 4.0),
    ]
    p1, p2, p3, p4 = report.rows

    # p1：zram 上限 300、ratio 2.0 —— 第 1 步反压把 zram 打满（250），第 2 步只能再换出 100（容量 50×2）
    #   换出 600（常规 100+100、反压 400+0）、zram 300 满载、free 400、some 15 → 16.221 → 24.221 → 24.465
    assert p1.peak_some == 24.465
    assert p1.swapped_kb == 600 and p1.backpressure_swapped_kb == 400
    assert p1.reclaimed_file_kb == 200
    assert p1.compress_ms == 2.929 and p1.backpressure_compress_ms == 1.953
    assert p1.kills == 0 and p1.backpressure_steps == 2
    assert p1.target_margin_kb == 200
    assert p1.zram_peak_kb == 300 and p1.zram_used_kb == 300
    assert p1.total_reclaimed_kb == 800

    # p2：zram 上限 300、ratio 4.0 —— 容量没打满（峰值 197 < 300），与上限 2 000 完全等价
    #   换出 798（67+266+199+266）、zram 197、free 701、some 15 → 15.813 → 23.813 → 24.948
    assert p2.peak_some == 24.948
    assert p2.swapped_kb == 798 and p2.backpressure_swapped_kb == 532
    assert p2.reclaimed_file_kb == 200
    assert p2.compress_ms == 3.897 and p2.backpressure_compress_ms == 2.598
    assert p2.kills == 0 and p2.backpressure_steps == 2
    assert p2.zram_peak_kb == 197 and p2.zram_used_kb == 197
    assert p2.total_reclaimed_kb == 998

    # p3：zram 上限 2 000、ratio 2.0 —— 容量不设限，把 1 200 匿名页全换完（zram 600）
    assert p3.peak_some == 25.93
    assert p3.swapped_kb == 1_200 and p3.backpressure_swapped_kb == 800
    assert p3.reclaimed_file_kb == 200
    assert p3.compress_ms == 5.859 and p3.backpressure_compress_ms == 3.906
    assert p3.kills == 0 and p3.backpressure_steps == 2
    assert p3.zram_peak_kb == 600 and p3.zram_used_kb == 600
    assert p3.total_reclaimed_kb == 1_400

    # p4：zram 上限 2 000、ratio 4.0 —— 与 p2 的全部回放指标相同，只差 zram_limit_kb 轴取值
    assert p4.peak_some == 24.948
    assert p4.swapped_kb == 798 and p4.backpressure_swapped_kb == 532
    assert p4.compress_ms == 3.897 and p4.backpressure_compress_ms == 2.598
    assert p4.zram_peak_kb == 197 and p4.zram_used_kb == 197

    # 每点都是「第 1 步 direct、第 2 步 kswapd」且无 kill（最小空闲：p1 400 / 其余 700~701）
    summaries = [p.summary for p in report.grid.points]
    assert [s["kswapd_steps"] for s in summaries] == [1, 1, 1, 1]
    assert [s["direct_reclaim_steps"] for s in summaries] == [1, 1, 1, 1]
    assert [s["min_free_kb"] for s in summaries] == [400, 701, 700, 701]
    assert [s["kills"] for s in summaries] == [0, 0, 0, 0]
    assert [s["psi_full_avg10"] for s in summaries] == [0.0, 0.0, 0.0, 0.0]
    assert [s["swap_cost_some"] for s in summaries] == [1.465, 1.948, 2.93, 1.948]


def test_cost_benefit_zram_find_and_rows_by_zram_limit():
    report = _run_walkthrough_i()
    p1, p2, p3, p4 = report.rows
    assert report.find(6.0, 2.5, zram_limit_kb=300, compress_ratio=2.0) is p1
    assert report.find(6.0, 2.5, zram_limit_kb=300, compress_ratio=4.0) is p2
    assert report.find(6.0, 2.5, zram_limit_kb=2_000, compress_ratio=2.0) is p3
    assert report.find(6.0, 2.5, zram_limit_kb=2_000, compress_ratio=4.0) is p4
    # 只给两轴会匹配到 4 行 → 歧义报错并提示补全
    with pytest.raises(ValueError, match="匹配到 4 个点"):
        report.find(6.0, 2.5)
    # 给了未扫描的轴（target_margin_kb 取 base 值 200 能查到，300 查不到）
    assert (
        report.find(6.0, 2.5, target_margin_kb=200, zram_limit_kb=300, compress_ratio=2.0)
        is p1
    )
    with pytest.raises(KeyError):
        report.find(6.0, 2.5, target_margin_kb=300, zram_limit_kb=300, compress_ratio=2.0)
    with pytest.raises(KeyError):
        report.find(7.0, 2.5)

    # rows_by_zram_limit 保持网格顺序
    assert report.rows_by_zram_limit(300) == [p1, p2]
    assert report.rows_by_zram_limit(2_000) == [p3, p4]
    with pytest.raises(KeyError):
        report.rows_by_zram_limit(999)
    assert report.rows_by_threshold(6.0) == [p1, p2, p3, p4]


def test_cost_benefit_zram_pareto_front_and_metric_variants():
    report = _run_walkthrough_i()
    p1, p2, p3, p4 = report.rows
    # 默认指标 (peak_some, backpressure_compress_ms, kills)：p1 (24.465, 1.953, 0) 支配 p2 / p3；p4 与 p2 向量相同去重
    front = report.pareto()
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front] == [(300, 2.0)]
    # 加入 zram_peak_kb 后出现真实权衡：p1 (300) vs p2 (197) —— 代价低但 zram 占用高
    front_zram = report.pareto(("peak_some", "backpressure_compress_ms", "zram_peak_kb"))
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front_zram] == [
        (300, 2.0),
        (300, 4.0),
    ]
    # 只看 zram_peak_kb：p2 / p4 并列最小（197），向量相同只保留先出现的 p2
    front_peak = report.pareto(("zram_peak_kb",))
    assert front_peak == [p2]
    # 只看 zram_used_kb：同理 [p2]
    assert report.pareto(("zram_used_kb",)) == [p2]
    # 未知指标名 / 空 metrics
    with pytest.raises(ValueError, match="bogus"):
        report.pareto(("bogus",))
    with pytest.raises(ValueError, match="metrics"):
        report.pareto(())


def test_cost_benefit_score_walkthrough():
    report = _run_walkthrough_i()
    # 等权 peak_some + zram_peak_kb：peak_some span 1.465（24.465..25.93）、zram_peak span 403（197..600）
    #   p1 = 0 + 103/403 = 0.255583；p2 = p4 = 0.483/1.465 = 0.329693；p3 = 1 + 1 = 2.0
    ranked = report.score({"peak_some": 1.0, "zram_peak_kb": 1.0})
    assert [
        (r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked
    ] == [
        (300, 2.0, 0.255583),
        (300, 4.0, 0.329693),
        (2_000, 4.0, 0.329693),
        (2_000, 2.0, 2.0),
    ]
    # maximize=("zram_peak_kb",) 反向归一化：p3 的 zram 占用最高 → 该项 0.0；排名 p1 → p3 → p2 / p4
    ranked_max = report.score({"peak_some": 1.0, "zram_peak_kb": 1.0}, maximize=("zram_peak_kb",))
    assert [
        (r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked_max
    ] == [
        (300, 2.0, 0.744417),
        (2_000, 2.0, 1.0),
        (300, 4.0, 1.329693),
        (2_000, 4.0, 1.329693),
    ]
    # 单指标只看 zram_peak_kb：p2 / p4 得 0.0（并列保持网格顺序），p1 0.255583，p3 1.0
    ranked_zram = report.score({"zram_peak_kb": 1.0})
    assert [(r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked_zram] == [
        (300, 4.0, 0.0),
        (2_000, 4.0, 0.0),
        (300, 2.0, 0.255583),
        (2_000, 2.0, 1.0),
    ]
    # 校验：空权重 / 非数值 / 负权重 / maximize 越界 / 未知指标
    with pytest.raises(ValueError, match="weights 不能为空"):
        report.score({})
    with pytest.raises(ValueError, match="不是数值"):
        report.score({"peak_some": "1"})
    with pytest.raises(ValueError, match="不是数值"):
        report.score({"peak_some": True})
    with pytest.raises(ValueError, match="不能为负"):
        report.score({"peak_some": -1.0})
    with pytest.raises(ValueError, match="maximize"):
        report.score({"peak_some": 1.0}, maximize=("zram_peak_kb",))
    with pytest.raises(ValueError, match="未知的 CostBenefitRow 指标"):
        report.score({"bogus": 1.0})


def test_cost_benefit_target_margin_axis_zero_vs_200():
    """反压余量轴：`target_margin_kb=0` 时反压目标 = low（正常回收补到 low 即停，不提前反压），第 2 步压力全走 direct；zram 上限 300 时第 2 步容量受限补不到 low，反压判定为真但换不出。"""
    report = run_cost_benefit_scan(
        _zram_cfg(),
        lambda: [_proc()],
        STEPS,
        some_thresholds=(6.0,),
        swap_cost_some_per_mb=(2.5,),
        target_margin_kb=(0, 200),
        zram_limit_kb=(300, 2_000),
        free_kb=600,
    )
    assert len(report) == 4
    assert report.target_margin_kb == (0, 200)
    assert report.zram_limit_kb == (300, 2_000)
    assert [
        (r.target_margin_kb, r.zram_limit_kb) for r in report.rows
    ] == [(0, 300), (0, 2_000), (200, 300), (200, 2_000)]
    m0_300, m0_2000, m200_300, m200_2000 = report.rows

    # margin 0：target = low + 0 = 500。正常回收把 free 补到 500 后不满足 < 500 → 不触发反压；
    #   但第 2 步若 zram 容量受限没补到 500（free 400 < 500）且 some 已达阈值，反压判定为真却换不出
    #   （zram_free=0）→ backpressure_steps 记 1、backpressure_swapped_kb 仍 0。
    #   zram 300：两步都 direct（第 2 步 alloc 后 free 150 < min 300）→ 换出 100+500、zram 300 满载、free 400
    #   some：15 + 0.244 = 15.244 → +15 = 30.244 → +1.221 = 31.465（full 仍 0）
    assert m0_300.backpressure_steps == 1 and m0_300.backpressure_swapped_kb == 0
    assert m0_300.peak_some == 31.465
    assert m0_300.swapped_kb == 600
    assert m0_300.compress_ms == 2.929 and m0_300.backpressure_compress_ms == 0.0
    assert m0_300.zram_peak_kb == 300 and m0_300.zram_used_kb == 300
    assert m0_300.kills == 0

    #   zram 2000：换出 100+700、zram 400、free 500（正常回收刚好补到 low = target，不触发反压）→ bp_steps 0
    #   some 31.953
    assert m0_2000.backpressure_steps == 0 and m0_2000.backpressure_swapped_kb == 0
    assert m0_2000.peak_some == 31.953
    assert m0_2000.swapped_kb == 800
    assert m0_2000.compress_ms == 3.906 and m0_2000.backpressure_compress_ms == 0.0
    assert m0_2000.zram_peak_kb == 400 and m0_2000.zram_used_kb == 400
    assert m0_2000.kills == 0

    points = report.grid.points
    assert points[0].summary["direct_reclaim_steps"] == 2
    assert points[0].summary["kswapd_steps"] == 0
    assert points[0].summary["min_free_kb"] == 400
    assert points[0].summary["backpressure_steps"] == 1
    assert points[1].summary["direct_reclaim_steps"] == 2
    assert points[1].summary["kswapd_steps"] == 0
    assert points[1].summary["min_free_kb"] == 500
    assert points[1].summary["backpressure_steps"] == 0

    # margin 200：与走查 I 的 p1 / p3 完全一致（反压两步都触发）
    assert m200_300.backpressure_steps == 2
    assert m200_300.peak_some == 24.465 and m200_300.swapped_kb == 600
    assert m200_300.compress_ms == 2.929 and m200_300.backpressure_compress_ms == 1.953
    assert m200_2000.backpressure_steps == 2
    assert m200_2000.peak_some == 25.93 and m200_2000.swapped_kb == 1_200
    assert m200_2000.compress_ms == 5.859 and m200_2000.backpressure_compress_ms == 3.906


def test_cost_benefit_five_axis_grid_structure():
    report = run_cost_benefit_scan(
        _zram_cfg(),
        lambda: [_proc()],
        STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.5),
        target_margin_kb=(0, 200),
        zram_limit_kb=(300,),
        compress_ratio=(2.0, 4.0),
        free_kb=600,
    )
    assert len(report) == 2 * 2 * 2 * 1 * 2
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "backpressure.target_margin_kb",
        "sim.zram_limit_kb",
        "sim.compress_ratio",
    )
    assert report.some_thresholds == (6.0, 20.0)
    assert report.swap_cost_some_per_mb == (0.0, 2.5)
    assert report.target_margin_kb == (0, 200)
    assert report.zram_limit_kb == (300,)
    assert report.compress_ratio == (2.0, 4.0)
    # 轴顺序：threshold（最外层）→ cost → margin → zram_limit → compress_ratio（最快）
    assert [
        (r.target_margin_kb, r.compress_ratio) for r in report.rows[:4]
    ] == [(0, 2.0), (0, 4.0), (200, 2.0), (200, 4.0)]
    first = report.rows[0]
    last = report.rows[-1]
    assert (
        first.some_threshold,
        first.swap_cost_some_per_mb,
        first.target_margin_kb,
        first.zram_limit_kb,
        first.compress_ratio,
    ) == (6.0, 0.0, 0, 300, 2.0)
    assert (
        last.some_threshold,
        last.swap_cost_some_per_mb,
        last.target_margin_kb,
        last.zram_limit_kb,
        last.compress_ratio,
    ) == (20.0, 2.5, 200, 300, 4.0)
    # 五点键能唯一定位；只给两轴则歧义
    assert (
        report.find(
            6.0, 0.0, target_margin_kb=0, zram_limit_kb=300, compress_ratio=2.0
        )
        is first
    )
    assert (
        report.find(
            20.0, 2.5, target_margin_kb=200, zram_limit_kb=300, compress_ratio=4.0
        )
        is last
    )
    with pytest.raises(ValueError, match="匹配到"):
        report.find(6.0, 0.0)
    # 每点 kills 恒 0（some 峰值最高也不到 CRITICAL，free 恒 >= min）
    assert all(r.kills == 0 for r in report.rows)
    assert all(r.reclaimed_file_kb == 200 for r in report.rows)
    # 网格点与行一一对应
    assert len(report.grid.points) == len(report.rows)


def test_cost_benefit_zram_scan_is_deterministic():
    first = _run_walkthrough_i()
    second = _run_walkthrough_i()
    assert first.rows == second.rows
    assert first.grid.points == second.grid.points
