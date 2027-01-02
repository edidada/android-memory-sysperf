#!/usr/bin/env python3
"""字符串语法糖节点指标位接纳表达式节点微基准（7.70）：由 GitHub Actions 运行。

覆盖 knowledge/04 4.55 节（7.70，走查 LC ~ LG）——`_check_sugar_metric` 放宽为「非空 `str` 或 `_is_metric_expr`」、
`_fold_constants_expr` 四个字符串语法糖分支走 `_fold_metric_slot` 自动折叠、`_collect_aggregates` 收集指标位聚合、
`_describe_node` 走 `_describe_arith`、求值 `_predicate_actual` → `_arith_value` → `sugar_matches` 报「不是字符串」文案。
每项只在计时循环外构建夹具 / 节点 / 期望值，循环内只调入口并断言结构不变量（折叠结果、保留点数、取数次数、报错文案）：
- sugar_metric_expr_fold：合成 9 子条件的 `MetricAll` 表达式树（4 个可折成 `str` 指标名 / 折叠节点的字符串语法糖 + 4 个保持节点
  的字符串语法糖 + 1 条 `MetricWhere`），2000 轮 `normalize_filter` 折叠，断言与预折结果相等且幂等；
- sugar_metric_expr_filter：合成 400 点字符串指标表（`name` 四档循环、`tag` 四档循环、`kills = (i × 7) % 101`），300 轮 × 4 次
  `filter_by_metrics`：contains「example」→ 300 点 / startswith「com.android」→ 100 点 / endswith「launcher」→ 100 点 /
  regex `\\.cache$` → 100 点；计数 getter 断言每轮取数 4 × 400 = 1 600 次（每点每条谓词恰好 1 次，O(N)）；
- sugar_metric_expr_lmkd：走查 D 2×2 LMKD `WhatIfResult.filter_grid`（4 点，`kills [1, 0, 0, 0]`），300 轮 ×（4 次表达式指标位
  报错过滤 + 1 次旧写法 `kills >= 1` 保留 1 点），断言 4 条报错文案逐字正确；
- sugar_metric_expr_memcg：走查 O memcg 3×2 `MemcgWhatIfResult.filter_grid`（6 点，`free_kb [2700, 2700, 2900, 3350, 2900, 3200]`），
  250 轮 ×（4 次表达式指标位报错过滤 + 1 次旧写法 `free_kb >= 2900` 保留 4 点），含指标位里的分组聚合 avg_by(group.bg.high_kb, free_kb)。

用法（在 code/python 目录下）:
    python benchmarks/bench_filter_sugar_metric_expr.py
"""
from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.lmkd_policy import LmkdConfig  # noqa: E402
from sysperf.lmkd_whatif import run_grid  # noqa: E402
from sysperf.memcg import (  # noqa: E402
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_global_filter import (  # noqa: E402
    MetricAggregate,
    MetricAll,
    MetricBinary,
    MetricCall,
    MetricContains,
    MetricEndswith,
    MetricGroupAggregate,
    MetricNeg,
    MetricRegex,
    MetricStartswith,
    MetricWhere,
    filter_by_metrics,
    normalize_filter,
)
from sysperf.memcg_whatif import run_memcg_grid  # noqa: E402
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig  # noqa: E402
from sysperf.reclaim_sim import SimConfig, SimProcess  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
FOLD_BUDGET_MS = 3000.0  # 2000 轮 normalize_filter（9 子条件树）
FILTER_BUDGET_MS = 3000.0  # 300 轮 × 4 次 filter_by_metrics（400 点字符串指标表，每轮 1600 次取数）
LMKD_BUDGET_MS = 3000.0  # 300 轮 × 5 次 WhatIfResult.filter_grid（走查 D 4 点网格）
MEMCG_BUDGET_MS = 3000.0  # 250 轮 × 5 次 MemcgWhatIfResult.filter_grid（走查 O 6 点网格）

FOLD_ROUNDS = 2000
FILTER_ROUNDS = 300
LMKD_ROUNDS = 300
MEMCG_ROUNDS = 250

POINTS = 400
SOME = "backpressure.some_threshold"
BG_HIGH = "group.bg.high_kb"

FOLD_TITLE = (
    "synthetic 9-child MetricAll: 4 foldable string sugars (name + 0 / -(-name) / name * 1 / abs(-kills) -> abs(kills))"
    " + 4 kept-node string sugars + 1 MetricWhere"
)
FILTER_TITLE = (
    "synthetic 400-point string-metric table: name 4-cycle, tag 4-cycle, kills=(i*7)%101;"
    " contains=300 / startswith=100 / endswith=100 / regex=100"
)
LMKD_TITLE = (
    "walkthrough D 2x2 grid: some_threshold [40.0, 6.0] x thrashing_limit [50.0, 300.0] (4 points, kills 1 / 0 / 0 / 0)"
)
MEMCG_TITLE = "walkthrough O memcg 3x2 grid: bg.high_kb [0, 1000, 1600] x zram_limit_kb [0, 1000] (6 points)"

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def _ids(items) -> tuple:
    return tuple(id(p) for p in items)


def _close_seq(actual, expected, tol: float = 1e-9) -> bool:
    if len(actual) != len(expected):
        return False
    for a, b in zip(actual, expected):
        if abs(float(a) - float(b)) > tol:
            return False
    return True


def _val_err(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


# ---------------------------------------------------------------------------
# 夹具：表达式树 / 400 点字符串指标表 / 走查 D / 走查 O（与 tests/test_filter_sugar_metric_expr.py 同口径）
# ---------------------------------------------------------------------------


def _fold_tree():
    name_plus0 = MetricBinary("+", "name", 0)
    kill_plus1 = MetricBinary("+", "kills", 1)
    kill_minus1 = MetricBinary("-", "kills", 1)
    return MetricAll((
        (name_plus0, "contains", "com"),
        MetricStartswith(MetricNeg(MetricNeg("name")), "com."),
        MetricEndswith(MetricBinary("*", "name", 1), "cache"),
        MetricRegex(MetricCall("abs", MetricNeg("kills")), "^k"),
        MetricContains(kill_minus1, "x"),
        MetricStartswith(kill_plus1, "x"),
        MetricEndswith(MetricNeg("kills"), "x"),
        MetricRegex(MetricBinary("-", "kills", 1), "^k"),
        ("kills", ">=", 1),
    ))


def _string_points(n: int = POINTS):
    pkgs = ("com.example.lmkd", "com.example.cache", "com.android.phone", "com.example.launcher")
    tags = ("cached", "fg", "bg", "service")
    points = []
    for i in range(n):
        points.append(
            SimpleNamespace(
                idx=i,
                params={"g": f"G{i % 8}"},
                summary={
                    "name": pkgs[i % 4],
                    "tag": tags[(i // 4) % 4],
                    "kills": (i * 7) % 101,
                },
            )
        )
    return tuple(points)


def _getter(point, metric):
    if metric not in point.summary:
        raise ValueError(f"未知指标 {metric!r}")
    return point.summary[metric]


def _counter_getter():
    calls = [0]

    def getter(point, metric):
        calls[0] += 1
        return _getter(point, metric)

    return calls, getter


def _lmkd_base() -> SimConfig:
    return SimConfig(
        mem_total_kb=40_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=0,
        compress_ratio=2.0,
        kill_timeout_ms=1_000,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        lmkd=LmkdConfig(kill_timeout_ms=0, medium_adj=800, critical_adj=0),
        swap_total_kb=0,
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=40.0, full_threshold=10.0, target_margin_kb=200
        ),
    )


def _lmkd_factory():
    return [
        SimProcess(
            "com.example.cached", 100, 900, anon_kb=0, file_kb=1000, state=CACHED
        )
    ]


LMKD_STEPS = [(0, 350), (1_000, 350)]
LMKD_AXES = {
    SOME: (40.0, 6.0),
    "ro.lmk.thrashing_limit": (50.0, 300.0),
}


def _walk_d_grid():
    return run_grid(_lmkd_base(), _lmkd_factory, LMKD_STEPS, LMKD_AXES, free_kb=600)


def _m_groups():
    return [MemcgGroupConfig("bg", high_kb=1_000, max_kb=0), MemcgGroupConfig("fg")]


def _m_members():
    return [
        MemcgMember("bg_ui", 101, "bg", 500, anon_kb=300, state=ACTIVE),
        MemcgMember("bg_worker", 102, "bg", 900, anon_kb=400, file_kb=200, state=CACHED),
        MemcgMember("fg_app", 201, "fg", 0, anon_kb=500, state=ACTIVE),
    ]


M_STEPS = [
    (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
    (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
    (4_000, []),
]


def _m_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _walk_o_grid():
    return run_memcg_grid(
        _m_groups(),
        _m_members,
        M_STEPS,
        {BG_HIGH: [0, 1_000, 1_600], "memcg.zram_limit_kb": [0, 1_000]},
        config=_m_config(),
        free_kb=5_000,
    )


# ---------------------------------------------------------------------------
# 7.70 微基准
# ---------------------------------------------------------------------------


def bench_sugar_metric_expr_fold():
    """2000 轮 `normalize_filter` 折叠 9 子条件树：断言预折结果（4 个折成 str / 折叠节点 + 4 个保持节点 + 1 条 MetricWhere）与幂等。"""
    tree = _fold_tree()
    expected = normalize_filter(tree)
    assert isinstance(expected, MetricAll)
    assert len(expected.children) == 9
    assert expected.children[0] == MetricContains("name", "com")
    assert expected.children[1] == MetricStartswith("name", "com.")
    assert expected.children[2] == MetricEndswith("name", "cache")
    assert expected.children[3] == MetricRegex(MetricCall("abs", "kills"), "^k")
    assert expected.children[4] == MetricContains(MetricBinary("-", "kills", 1), "x")
    assert expected.children[5] == MetricStartswith(MetricBinary("+", "kills", 1), "x")
    assert expected.children[6] == MetricEndswith(MetricNeg("kills"), "x")
    assert expected.children[7] == MetricRegex(MetricBinary("-", "kills", 1), "^k")
    assert expected.children[8] == MetricWhere("kills", ">=", 1)
    assert normalize_filter(expected) == expected

    rounds = 0
    start = time.perf_counter()
    for _ in range(FOLD_ROUNDS):
        got = normalize_filter(tree)
        if got != expected:
            raise AssertionError("normalize_filter fold mismatch")
        rounds += 1
    elapsed = (time.perf_counter() - start) * 1000.0
    assert rounds == FOLD_ROUNDS
    detail = (
        f"{FOLD_ROUNDS} rounds normalize_filter ({elapsed / FOLD_ROUNDS:.4f} ms/round) / {FOLD_TITLE};"
        " folded 4 metric slots to str / folded node, kept 4 node metrics + 1 MetricWhere"
    )
    check_budget("sugar_metric_expr_fold", elapsed, FOLD_BUDGET_MS, detail)


def bench_sugar_metric_expr_filter():
    """300 轮 × 4 次 `filter_by_metrics`（400 点字符串指标表）：断言保留点数 [300, 100, 100, 100]、计数 getter 每轮 1600 次（O(N)）。"""
    pts = _string_points()
    ref_ids = _ids(pts)
    calls, getter = _counter_getter()

    conds = (
        (MetricContains(MetricBinary("+", "name", 0), "example"), 300),
        (MetricStartswith(MetricBinary("+", "name", 0), "com.android"), 100),
        (MetricEndswith(MetricNeg(MetricNeg("name")), "launcher"), 100),
        (MetricRegex(MetricBinary("*", "name", 1), r"\.cache$"), 100),
    )
    # 循环外基线：一次 4 条谓词 = 4 × 400 = 1600 次取数
    for cond, expected_kept in conds:
        kept = filter_by_metrics(pts, cond, metric_getter=getter)
        assert len(kept) == expected_kept
    base_calls = calls[0]
    assert base_calls == 4 * POINTS
    # 与旧 str 写法结果逐点一致
    direct = filter_by_metrics(pts, ("name", "contains", "example"), metric_getter=_getter)
    assert len(direct) == 300 and _ids(direct) == _ids(filter_by_metrics(pts, conds[0][0], metric_getter=_getter))

    rounds = 0
    start = time.perf_counter()
    for _ in range(FILTER_ROUNDS):
        for cond, expected_kept in conds:
            kept = filter_by_metrics(pts, cond, metric_getter=getter)
            if len(kept) != expected_kept:
                raise AssertionError(f"kept {len(kept)} != {expected_kept}")
        rounds += 1
    elapsed = (time.perf_counter() - start) * 1000.0
    assert rounds == FILTER_ROUNDS
    assert calls[0] == base_calls + FILTER_ROUNDS * 4 * POINTS
    assert _ids(pts) == ref_ids
    detail = (
        f"{FILTER_ROUNDS} rounds x 4 filter_by_metrics ({elapsed / FILTER_ROUNDS:.4f} ms/round) / {FILTER_TITLE};"
        f" getter calls={calls[0]} (baseline {base_calls} + {FILTER_ROUNDS} x 1600 = 1 call/point/condition, O(N))"
    )
    check_budget("sugar_metric_expr_filter", elapsed, FILTER_BUDGET_MS, detail)


def bench_sugar_metric_expr_lmkd():
    """300 轮 ×（4 次表达式指标位报错过滤 + 1 次旧写法 `kills >= 1`）：走查 D 2×2 网格，断言 4 条报错文案与保留点数。"""
    res = _walk_d_grid()
    ref_ids = _ids(res.points)
    expected = [
        "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains",
        "指标 (kills - 1) 的取值 0.0 不是字符串，不能用 startswith",
        "指标 -kills 的取值 -1.0 不是字符串，不能用 endswith",
        "指标 (kills + 1) 的取值 2.0 不是字符串，不能用 regex",
    ]
    calls = (
        lambda: res.filter_grid((MetricBinary("+", "kills", 1), "contains", "x")),
        lambda: res.filter_grid({"metric": MetricBinary("-", "kills", 1), "op": "startswith", "value": "x"}),
        lambda: res.filter_grid(MetricEndswith(MetricNeg("kills"), "x")),
        lambda: res.filter_grid((MetricBinary("+", "kills", 1), "regex", "^k")),
    )
    # 循环外基线：4 条报错文案 + 旧写法保留 1 点
    got = [_val_err(fn) for fn in calls]
    assert got == expected
    ok = res.filter_grid(("kills", ">=", 1))
    assert len(ok.points) == 1 and _close_seq(ok.values("kills"), [1])

    rounds = 0
    start = time.perf_counter()
    for _ in range(LMKD_ROUNDS):
        for fn, msg in zip(calls, expected):
            try:
                fn()
            except ValueError as exc:
                if str(exc) != msg:
                    raise AssertionError(f"unexpected message: {exc}")
            else:
                raise AssertionError("expected ValueError")
        kept = res.filter_grid(("kills", ">=", 1))
        if len(kept.points) != 1:
            raise AssertionError("kills >= 1 should keep 1 point")
        rounds += 1
    elapsed = (time.perf_counter() - start) * 1000.0
    assert rounds == LMKD_ROUNDS
    assert _ids(res.points) == ref_ids
    detail = (
        f"{LMKD_ROUNDS} rounds x (4 error filters + 1 old-style filter) ({elapsed / LMKD_ROUNDS:.4f} ms/round) / {LMKD_TITLE};"
        " 4 error messages pinned, kills>=1 keeps 1 point, original points reused"
    )
    check_budget("sugar_metric_expr_lmkd", elapsed, LMKD_BUDGET_MS, detail)


def bench_sugar_metric_expr_memcg():
    """250 轮 ×（4 次表达式指标位报错过滤 + 1 次旧写法 `free_kb >= 2900`）：走查 O memcg 3×2 网格，断言 4 条报错文案与保留点数。"""
    res = _walk_o_grid()
    ref_ids = _ids(res.points)
    g_axis = MetricGroupAggregate("avg_by", BG_HIGH, "free_kb")
    expected = [
        "指标 (free_kb - 1) 的取值 2699.0 不是字符串，不能用 startswith",
        "指标 (free_kb + 1) 的取值 2701.0 不是字符串，不能用 endswith",
        "指标 -free_kb 的取值 -2700.0 不是字符串，不能用 regex",
        "指标 (free_kb - avg_by(group.bg.high_kb, free_kb)) 的取值 0.0 不是字符串，不能用 contains",
    ]
    calls = (
        lambda: res.filter_grid((MetricBinary("-", "free_kb", 1), "startswith", "x")),
        lambda: res.filter_grid({"metric": MetricBinary("+", "free_kb", 1), "op": "endswith", "value": "x"}),
        lambda: res.filter_grid(MetricRegex(MetricNeg("free_kb"), "^2")),
        lambda: res.filter_grid(MetricContains(MetricBinary("-", "free_kb", g_axis), "x")),
    )
    # 循环外基线：4 条报错文案 + 旧写法保留 4 点
    got = [_val_err(fn) for fn in calls]
    assert got == expected
    ok = res.filter_grid(("free_kb", ">=", 2900))
    assert len(ok.points) == 4 and _close_seq(ok.values("free_kb"), [2_900, 3_350, 2_900, 3_200])

    rounds = 0
    start = time.perf_counter()
    for _ in range(MEMCG_ROUNDS):
        for fn, msg in zip(calls, expected):
            try:
                fn()
            except ValueError as exc:
                if str(exc) != msg:
                    raise AssertionError(f"unexpected message: {exc}")
            else:
                raise AssertionError("expected ValueError")
        kept = res.filter_grid(("free_kb", ">=", 2900))
        if len(kept.points) != 4:
            raise AssertionError("free_kb >= 2900 should keep 4 points")
        rounds += 1
    elapsed = (time.perf_counter() - start) * 1000.0
    assert rounds == MEMCG_ROUNDS
    assert _ids(res.points) == ref_ids
    detail = (
        f"{MEMCG_ROUNDS} rounds x (4 error filters + 1 old-style filter) ({elapsed / MEMCG_ROUNDS:.4f} ms/round) / {MEMCG_TITLE};"
        " group aggregate in sugar metric slot collected once per call, free_kb>=2900 keeps 4 points, original points reused"
    )
    check_budget("sugar_metric_expr_memcg", elapsed, MEMCG_BUDGET_MS, detail)


def main() -> int:
    bench_sugar_metric_expr_fold()
    bench_sugar_metric_expr_filter()
    bench_sugar_metric_expr_lmkd()
    bench_sugar_metric_expr_memcg()
    if failures:
        print("BENCH SUGAR_METRIC_EXPR FAILED: " + "; ".join(failures))
        return 1
    print("BENCH SUGAR_METRIC_EXPR ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
