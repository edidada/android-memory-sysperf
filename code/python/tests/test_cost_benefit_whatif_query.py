"""整机侧 `CostBenefitReport.pareto / score` 迁入 `whatif_query` 公共层测试（knowledge/12 7.15 节补记）。

覆盖：
- 合成 24 行权衡表（`peak_some = 20 + i` 递增、`compress_ms = 24 − i` 递减，逐行互不支配）：
  两指标都越小越好时 24 行全在前沿；`maximize=("compress_ms",)` 时第 0 行支配其余（前沿只剩 1 行）；
  单指标 `pareto` 的最小 / 最大方向；`score` 的 `maximize` 反向归一化（`2i/23`，首 0.0 / 末 2.0）、
  两指标都 minimize 时每行恰为 1.0（并列稳定排序保持原顺序）、`max == min` 的指标记 0.0；
- 走查 I（zram 上限 × 压缩比 2×2，4 行）：`pareto(("peak_some", "zram_peak_kb"), maximize=("zram_peak_kb",))`
  前沿 `[p1, p3]`（`zram_peak_kb` 越大越好的真实权衡）、同指标 minimize 前沿 `[p1, p2]`、单指标最大化 `[p3]`；
  `score({"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",))` 排名 `[p3 0.0, p2 0.67, p4 0.67, p1 1.0]`；
- 走查 G（阈值 × 代价系数 2×2，4 行）：`score({"peak_some": 1.0, "backpressure_compress_ms": 1.0},
  maximize=("backpressure_compress_ms",))` 排名 `[A 0.0, B 0.3, C 1.7, D 2.0]`；单指标最大化并列取先出现（A）。
- 校验文案与公共层逐字一致（`metrics 不能为空` / `maximize 含有不在 metrics 中的指标` /
  `未知的 CostBenefitRow 指标` / `weights 不能为空` / `不是数值` / `不能为负` /
  `maximize 含有不在 weights 中的指标`）；空报告 `pareto` / `score` 返回 `[]`；
- 用测试内独立的 O(n²) 暴力参考实现逐行对照走查 I + 合成表的 `pareto` / `score`（含多组 `maximize`）。
"""
from typing import Dict, List, Sequence, Tuple

import pytest

from sysperf.cost_benefit import (
    CostBenefitReport,
    CostBenefitRow,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import CACHED
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig


# ---------------------------------------------------------------------------
# 走查 I 底配置（与 tests/test_cost_benefit_zram.py 同口径）
# ---------------------------------------------------------------------------


def _zram_cfg() -> SimConfig:
    """走查 I 底配置：走查 E/F 场景 + 系数 2.5 / 5.0（二进制可精确表示）+ mem_total 10 000。"""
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


def _run_walkthrough_i() -> CostBenefitReport:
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


# ---------------------------------------------------------------------------
# 走查 G 底配置（与 tests/test_cost_benefit.py 同口径）
# ---------------------------------------------------------------------------


def _e_cfg(*, swap_cost_some_per_mb: float = 0.0) -> SimConfig:
    """走查 G 底配置：走查 E/F 场景 + swap_cost(scope=all, compress_ms_per_mb=5.12)。"""
    return SimConfig(
        mem_total_kb=20_000,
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
            swap_cost_some_per_mb=swap_cost_some_per_mb,
            compress_ms_per_mb=5.12,
            scope=SCOPE_ALL,
        ),
        swap_total_kb=0,
    )


def _run_2x2() -> CostBenefitReport:
    return run_cost_benefit_scan(
        _e_cfg(),
        lambda: [_proc()],
        STEPS,
        some_thresholds=(6.0, 20.0),
        swap_cost_some_per_mb=(0.0, 2.56),
        free_kb=600,
    )


# ---------------------------------------------------------------------------
# 合成 24 行权衡表：peak_some = 20 + i（越大越差）、compress_ms = 24 − i
# ---------------------------------------------------------------------------

SYNTH_N = 24


def _synth_rows(n: int = SYNTH_N) -> Tuple[CostBenefitRow, ...]:
    return tuple(
        CostBenefitRow(
            some_threshold=6.0 + i,
            swap_cost_some_per_mb=0.0,
            peak_some=20.0 + i,
            swapped_kb=1_000,
            backpressure_swapped_kb=0,
            reclaimed_file_kb=0,
            compress_ms=24.0 - i,
            backpressure_compress_ms=0.0,
            kills=0,
            backpressure_steps=0,
        )
        for i in range(n)
    )


def _synth_report(n: int = SYNTH_N) -> CostBenefitReport:
    """直接由行构造报告（查询只读 `rows`，`grid` 传 None 即可）。"""
    return CostBenefitReport(
        grid=None,  # type: ignore[arg-type]
        some_thresholds=tuple(6.0 + i for i in range(n)),
        swap_cost_some_per_mb=(0.0,),
        rows=_synth_rows(n),
    )


# ---------------------------------------------------------------------------
# 测试内独立参考实现（O(n²) 暴力）
# ---------------------------------------------------------------------------


def _ref_metric(row: CostBenefitRow, name: str) -> float:
    value = getattr(row, name)
    assert not isinstance(value, bool) and isinstance(value, (int, float))
    return float(value)


def _ref_pareto(
    rows: Sequence[CostBenefitRow], metrics: Sequence[str], maximize: Sequence[str] = ()
) -> List[CostBenefitRow]:
    max_set = set(maximize)
    vectors = [
        tuple(-_ref_metric(r, m) if m in max_set else _ref_metric(r, m) for m in metrics)
        for r in rows
    ]
    front: List[CostBenefitRow] = []
    for i, row in enumerate(rows):
        vi = vectors[i]
        dominated = False
        for j, vj in enumerate(vectors):
            if i == j:
                continue
            if all(b <= a for a, b in zip(vi, vj)) and (
                any(b < a for a, b in zip(vi, vj)) or j < i
            ):
                dominated = True
                break
        if not dominated:
            front.append(row)
    return front


def _ref_score(
    rows: Sequence[CostBenefitRow],
    weights: Dict[str, float],
    maximize: Sequence[str] = (),
) -> List[Tuple[CostBenefitRow, float]]:
    max_set = set(maximize)
    names = list(weights.keys())
    raw = {n: [_ref_metric(r, n) for r in rows] for n in names}
    lo = {n: min(v) for n, v in raw.items()}
    hi = {n: max(v) for n, v in raw.items()}
    out: List[Tuple[CostBenefitRow, float]] = []
    for i, row in enumerate(rows):
        total = 0.0
        for n in names:
            span = hi[n] - lo[n]
            if span <= 0.0:
                norm = 0.0
            elif n in max_set:
                norm = (hi[n] - raw[n][i]) / span
            else:
                norm = (raw[n][i] - lo[n]) / span
            total += float(weights[n]) * norm
        out.append((row, round(total, 6)))
    out.sort(key=lambda item: item[1])
    return out


# ---------------------------------------------------------------------------
# 合成 24 行表
# ---------------------------------------------------------------------------


def test_synth_report_pareto_minimize_and_maximize():
    report = _synth_report()
    rows = list(report.rows)
    assert len(report) == SYNTH_N
    assert [r.peak_some for r in rows[:3]] == [20.0, 21.0, 22.0]
    assert [r.compress_ms for r in rows[:3]] == [24.0, 23.0, 22.0]
    assert (rows[-1].peak_some, rows[-1].compress_ms) == (43.0, 1.0)

    # 两指标都越小越好：逐行权衡（peak 递增、compress 递减）→ 24 行互不支配，全在前沿且保持原序
    front_min = report.pareto(("peak_some", "compress_ms"))
    assert len(front_min) == SYNTH_N
    assert front_min == rows

    # compress_ms 改为越大越好：第 i 行（peak 20+i、compress 24−i）被第 0 行（peak 20、compress 24）支配
    front_max = report.pareto(("peak_some", "compress_ms"), maximize=("compress_ms",))
    assert front_max == [rows[0]]
    assert (front_max[0].peak_some, front_max[0].compress_ms) == (20.0, 24.0)

    # 单指标：min peak → 第 0 行；max peak → 最后一行；min compress → 最后一行；max compress → 第 0 行
    assert report.pareto(("peak_some",)) == [rows[0]]
    assert report.pareto(("peak_some",), maximize=("peak_some",)) == [rows[-1]]
    assert report.pareto(("compress_ms",)) == [rows[-1]]
    assert report.pareto(("compress_ms",), maximize=("compress_ms",)) == [rows[0]]

    # 其他行字段也照常可作指标（swapped_kb 全表相同 → 同向量只留先出现）
    assert report.pareto(("swapped_kb",)) == [rows[0]]
    assert report.pareto(("swapped_kb", "peak_some")) == [rows[0]]


def test_synth_report_score_maximize_stable_sort_and_zero_span():
    report = _synth_report()
    rows = list(report.rows)

    # maximize compress：peak 归一等 i/23（越小越好）、compress 归一等 i/23（越大越好）→ score = 2i/23
    ranked = report.score(
        {"peak_some": 1.0, "compress_ms": 1.0}, maximize=("compress_ms",)
    )
    assert [s for _, s in ranked] == sorted(s for _, s in ranked)
    assert [r for r, _ in ranked] == rows
    assert [s for _, s in ranked[:3]] == [0.0, 0.086957, 0.173913]
    assert ranked[0][0] is rows[0] and ranked[0][1] == 0.0
    assert ranked[11][1] == 0.956522 and ranked[12][1] == 1.043478
    assert ranked[-1][0] is rows[-1] and ranked[-1][1] == 2.0
    # 与独立参考实现逐项相等
    assert [(id(r), s) for r, s in ranked] == [
        (id(r), s)
        for r, s in _ref_score(rows, {"peak_some": 1.0, "compress_ms": 1.0}, ("compress_ms",))
    ]

    # 两指标都 minimize：peak 归一 i/23、compress 归一 (23−i)/23 → 每行恰好 1.0，并列稳定排序保持原序
    ranked_min = report.score({"peak_some": 1.0, "compress_ms": 1.0})
    assert [s for _, s in ranked_min] == [1.0] * SYNTH_N
    assert [r for r, _ in ranked_min] == rows

    # 权重不等权：peak 2.0 / compress 1.0，maximize compress → row i = (2i + i)/23 = 3i/23
    ranked_w = report.score(
        {"peak_some": 2.0, "compress_ms": 1.0}, maximize=("compress_ms",)
    )
    assert ranked_w[0][1] == 0.0 and ranked_w[-1][1] == 3.0
    assert ranked_w[11][1] == 1.434783  # 33/23 = 1.4347826…

    # max == min 的指标（kills 全 0）→ norm 0.0，排名与单看 peak_some 相同
    ranked_zero = report.score({"peak_some": 1.0, "kills": 5.0})
    assert [r for r, _ in ranked_zero] == rows
    assert [s for _, s in ranked_zero] == [round(i / 23.0, 6) for i in range(SYNTH_N)]


# ---------------------------------------------------------------------------
# 走查 I（真实回放 4 行）
# ---------------------------------------------------------------------------


def test_walkthrough_i_pareto_maximize_fronts():
    report = _run_walkthrough_i()
    p1, p2, p3, p4 = report.rows
    # 走查 I 行值（见 test_cost_benefit_zram.py）：
    #   p1 (300, 2.0) peak 24.465 / zram_peak 300；p2 (300, 4.0) 24.948 / 197；
    #   p3 (2 000, 2.0) 25.93 / 600；p4 (2 000, 4.0) 24.948 / 197（与 p2 同向量，后出现）
    assert [r.peak_some for r in report.rows] == [24.465, 24.948, 25.93, 24.948]
    assert [r.zram_peak_kb for r in report.rows] == [300, 197, 600, 197]

    # 默认指标（peak_some, backpressure_compress_ms, kills）不变：p1 支配其余 → [p1]
    front = report.pareto()
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front] == [(300, 2.0)]

    # (peak_some 越小越好, zram_peak_kb 越大越好)：
    #   p1 (24.465, −300) 支配 p2 / p4 (24.948, −197)；
    #   p3 (25.93, −600) 换出更多 zram 但 some 峰值更高 → 与 p1 互不支配 → 前沿 [p1, p3]
    front_zmax = report.pareto(
        ("peak_some", "zram_peak_kb"), maximize=("zram_peak_kb",)
    )
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front_zmax] == [
        (300, 2.0),
        (2_000, 2.0),
    ]
    assert front_zmax[0] is p1 and front_zmax[1] is p3
    # maximize 传 list 也可（内部按集合判断）
    assert (
        report.pareto(("peak_some", "zram_peak_kb"), maximize=["zram_peak_kb"])
        == front_zmax
    )

    # 同指标都越小越好：p1 (24.465, 300) 与 p2/p4 (24.948, 197) 互不支配 → [p1, p2]（p4 与 p2 同向量去重）
    front_zmin = report.pareto(("peak_some", "zram_peak_kb"))
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front_zmin] == [
        (300, 2.0),
        (300, 4.0),
    ]
    assert front_zmin[1] is p2

    # 单指标 zram_peak_kb：最大化 → 唯一最大 600 的 p3；最小化 → 并列 197 取先出现的 p2
    assert report.pareto(("zram_peak_kb",), maximize=("zram_peak_kb",)) == [p3]
    assert report.pareto(("zram_peak_kb",)) == [p2]

    # 多指标混合：peak_some 越小越好 + swapped_kb 越大越好（600 / 798 / 1 200 / 798）
    #   p3 (25.93, 1 200) 与 p1 (24.465, 600)、p2 (24.948, 798) 互不支配；p4 (24.948, 798) 与 p2 同向量被去重
    front_mix = report.pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))
    assert [(r.zram_limit_kb, r.compress_ratio) for r in front_mix] == [
        (300, 2.0),
        (300, 4.0),
        (2_000, 2.0),
    ]
    assert front_mix == [p1, p2, p3]


def test_walkthrough_i_score_total_reclaimed_maximize():
    report = _run_walkthrough_i()
    p1, p2, p3, p4 = report.rows
    # total_reclaimed_kb = 200 + swapped_kb → p1 800 / p2 998 / p3 1 400 / p4 998（极差 600）
    assert [r.total_reclaimed_kb for r in report.rows] == [800, 998, 1_400, 998]

    # 收益越大越好：norm = (1 400 − x) / 600 → p3 0.0、p2/p4 402/600 = 0.67、p1 1.0
    ranked = report.score(
        {"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",)
    )
    assert [(r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked] == [
        (2_000, 2.0, 0.0),
        (300, 4.0, 0.67),
        (2_000, 4.0, 0.67),
        (300, 2.0, 1.0),
    ]
    assert ranked[0][0] is p3 and ranked[1][0] is p2 and ranked[2][0] is p4
    assert ranked[-1][0] is p1

    # 反过来按越小越好（回收越少得分越低）：p1 0.0、p2/p4 0.33、p3 1.0
    ranked_min = report.score({"total_reclaimed_kb": 1.0})
    assert [(r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked_min] == [
        (300, 2.0, 0.0),
        (300, 4.0, 0.33),
        (2_000, 4.0, 0.33),
        (2_000, 2.0, 1.0),
    ]

    # 收益 + 代价组合（total_reclaimed 越大越好、backpressure_compress_ms 越小越好）：
    #   reclaimed 归一（maximize）：p1 1.0、p2/p4 0.67、p3 0.0；
    #   bp_compress 1.953 / 2.598 / 3.906 / 2.598 → 极差 1.953 → p1 0.0、p2/p4 (2.598−1.953)/1.953 = 0.645/1.953 = 0.330261、p3 1.0
    #   score: p1 1.0、p2/p4 1.000261、p3 1.0 → 排序 p1 (1.0) / p3 (1.0) 并列保持顺序 → p1、p3、p2、p4
    ranked_mix = report.score(
        {"total_reclaimed_kb": 1.0, "backpressure_compress_ms": 1.0},
        maximize=("total_reclaimed_kb",),
    )
    scores = {id(r): s for r, s in ranked_mix}
    assert scores[id(p1)] == 1.0 and scores[id(p3)] == 1.0
    assert scores[id(p2)] == 1.000261 and scores[id(p4)] == 1.000261
    assert [r for r, _ in ranked_mix] == [p1, p3, p2, p4]


# ---------------------------------------------------------------------------
# 走查 G（真实回放 4 行）
# ---------------------------------------------------------------------------


def test_walkthrough_g_score_and_pareto_maximize():
    report = _run_2x2()
    a, b, c, d = report.rows
    assert [r.peak_some for r in report.rows] == [23.0, 26.0, 30.0, 33.0]
    assert [r.backpressure_compress_ms for r in report.rows] == [4.0, 4.0, 2.0, 2.0]

    # peak_some 越小越好（极差 10：0 / 0.3 / 0.7 / 1.0）+ 反压压缩耗时越大越好（极差 2：(4−x)/2 → 0 / 0 / 1 / 1）
    ranked = report.score(
        {"peak_some": 1.0, "backpressure_compress_ms": 1.0},
        maximize=("backpressure_compress_ms",),
    )
    assert [(r.some_threshold, r.swap_cost_some_per_mb, s) for r, s in ranked] == [
        (6.0, 0.0, 0.0),
        (6.0, 2.56, 0.3),
        (20.0, 0.0, 1.7),
        (20.0, 2.56, 2.0),
    ]
    assert ranked[0][0] is a and ranked[-1][0] is d

    # 同一组指标都 minimize：peak 归一 i/10、bp 归一 (4−x)/2 → A 1.0 / B 1.3 / C 0.7 / D 1.0 → 排序 C, A, D, B
    ranked_min = report.score({"peak_some": 1.0, "backpressure_compress_ms": 1.0})
    assert [(r.some_threshold, r.swap_cost_some_per_mb, s) for r, s in ranked_min] == [
        (20.0, 0.0, 0.7),
        (6.0, 0.0, 1.0),
        (20.0, 2.56, 1.0),
        (6.0, 2.56, 1.3),
    ]
    assert [r for r, _ in ranked_min] == [c, a, d, b]

    # 单指标最大化 backpressure_compress_ms：A / B 并列最大 4.0 → 取先出现的 A
    front_bp_max = report.pareto(
        ("backpressure_compress_ms",), maximize=("backpressure_compress_ms",)
    )
    assert [(r.some_threshold, r.swap_cost_some_per_mb) for r in front_bp_max] == [
        (6.0, 0.0)
    ]
    assert front_bp_max[0] is a

    # (peak_some 越小越好, backpressure_compress_ms 越大越好)：A (23, −4) 同时支配 B (26, −4) 与
    #   C / D (30 / 33, −2) → 前沿只剩 A
    front_bp = report.pareto(
        ("peak_some", "backpressure_compress_ms"),
        maximize=("backpressure_compress_ms",),
    )
    assert front_bp == [a]


# ---------------------------------------------------------------------------
# 校验文案 / 空报告 / 与独立参考实现对照
# ---------------------------------------------------------------------------


def test_query_validation_messages_follow_whatif_query():
    report = _run_walkthrough_i()

    with pytest.raises(ValueError, match="metrics 不能为空"):
        report.pareto(())
    with pytest.raises(ValueError, match="maximize 含有不在 metrics 中的指标"):
        report.pareto(("peak_some",), maximize=("zram_peak_kb",))
    with pytest.raises(ValueError, match="未知的 CostBenefitRow 指标"):
        report.pareto(("bogus",))
    with pytest.raises(ValueError, match="未知的 CostBenefitRow 指标"):
        report.pareto(("peak_some", "bogus"), maximize=("peak_some",))

    with pytest.raises(ValueError, match="weights 不能为空"):
        report.score({})
    with pytest.raises(ValueError, match="不是数值"):
        report.score({"peak_some": "1"})
    with pytest.raises(ValueError, match="不是数值"):
        report.score({"peak_some": True})
    with pytest.raises(ValueError, match="不能为负"):
        report.score({"peak_some": -1.0})
    with pytest.raises(ValueError, match="maximize 含有不在 weights 中的指标"):
        report.score({"peak_some": 1.0}, maximize=("zram_peak_kb",))
    with pytest.raises(ValueError, match="未知的 CostBenefitRow 指标"):
        report.score({"bogus": 1.0})


def test_empty_report_queries_follow_whatif_query():
    empty = CostBenefitReport(
        grid=None,  # type: ignore[arg-type]
        some_thresholds=(),
        swap_cost_some_per_mb=(),
        rows=(),
    )
    assert len(empty) == 0
    assert empty.pareto() == []
    assert empty.pareto(("peak_some",), maximize=("peak_some",)) == []
    assert empty.score({"peak_some": 1.0}) == []
    assert empty.score({"peak_some": 1.0}, maximize=("peak_some",)) == []
    # 参数校验先于空表判断（与 whatif_query.score 一致）
    with pytest.raises(ValueError, match="weights 不能为空"):
        empty.score({})
    with pytest.raises(ValueError, match="maximize 含有不在 weights 中的指标"):
        empty.score({"peak_some": 1.0}, maximize=("zram_peak_kb",))
    with pytest.raises(ValueError, match="metrics 不能为空"):
        empty.pareto(())


def test_pareto_and_score_match_independent_bruteforce_reference():
    cases: List[Sequence[CostBenefitRow]] = [_run_walkthrough_i().rows]
    synth_rows = _synth_rows()

    metric_sets = [
        ("peak_some",),
        ("peak_some", "backpressure_compress_ms"),
        ("peak_some", "zram_peak_kb"),
        ("peak_some", "backpressure_compress_ms", "zram_peak_kb"),
        ("swapped_kb", "total_reclaimed_kb"),
        ("compress_ms", "zram_peak_kb"),
    ]
    maximize_sets = [(), ("zram_peak_kb",), ("backpressure_compress_ms",), ("compress_ms",), ("total_reclaimed_kb",)]

    for rows in cases + [synth_rows]:
        report = CostBenefitReport(
            grid=None,  # type: ignore[arg-type]
            some_thresholds=(),
            swap_cost_some_per_mb=(),
            rows=tuple(rows),
        )
        for metrics in metric_sets:
            for maximize in maximize_sets:
                if not set(maximize) <= set(metrics):
                    continue
                assert report.pareto(metrics, maximize=maximize) == _ref_pareto(
                    rows, metrics, maximize
                ), (len(rows), metrics, maximize)

        weight_sets: List[Dict[str, float]] = [
            {"peak_some": 1.0},
            {"peak_some": 1.0, "zram_peak_kb": 1.0},
            {"total_reclaimed_kb": 1.0},
            {"total_reclaimed_kb": 1.0, "backpressure_compress_ms": 1.0},
            {"compress_ms": 2.0, "zram_peak_kb": 1.0, "swapped_kb": 0.5},
            {"total_reclaimed_kb": 1.0, "swapped_kb": 1.0},
            {"backpressure_compress_ms": 1.0, "total_reclaimed_kb": 1.0},
        ]
        max_candidates = [
            (),
            ("zram_peak_kb",),
            ("total_reclaimed_kb",),
            ("backpressure_compress_ms",),
            ("compress_ms",),
            ("swapped_kb",),
        ]
        for weights in weight_sets:
            for maximize in max_candidates:
                if not set(maximize) <= set(weights.keys()):
                    continue
                got = [(id(r), s) for r, s in report.score(weights, maximize=maximize)]
                want = [
                    (id(r), s)
                    for r, s in _ref_score(rows, weights, maximize=maximize)
                ]
                assert got == want, (len(rows), weights, maximize)


def test_deterministic_repeat_scans_keep_identical_queries():
    first = _run_walkthrough_i()
    second = _run_walkthrough_i()
    metrics = ("peak_some", "zram_peak_kb")
    assert first.pareto(metrics, maximize=("zram_peak_kb",)) == second.pareto(
        metrics, maximize=("zram_peak_kb",)
    )

    def _keys(ranked):
        return [(r.zram_limit_kb, r.compress_ratio, s) for r, s in ranked]

    weights = {"total_reclaimed_kb": 1.0, "peak_some": 1.0}
    assert _keys(
        first.score(weights, maximize=("total_reclaimed_kb",))
    ) == _keys(second.score(weights, maximize=("total_reclaimed_kb",)))
    assert _keys(first.score(weights)) == _keys(second.score(weights))
    assert _keys(first.score({"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",))) == [
        (2_000, 2.0, 0.0),
        (300, 4.0, 0.67),
        (2_000, 4.0, 0.67),
        (300, 2.0, 1.0),
    ]
