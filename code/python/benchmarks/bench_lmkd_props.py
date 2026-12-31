#!/usr/bin/env python3
"""`ro.lmk.*` 属性解析 / 校验 / A-B diff 微基准：由 GitHub Actions 运行并输出性能数据。

覆盖 `sysperf/lmkd_props.py`（lmkd README 的 18 个 `ro.lmk.*` 属性全部建模映射）：
- props_parse_large：3006 行 getprop（3000 个无关属性 + 6 个 ro.lmk.*）全量解析与过滤，100 轮（线性复杂度检查）
- props_parse_many_lmk：18 个合法 ro.lmk.* 属性 → 解析 + 整体校验 + LmkdConfig 构造，5000 轮
- props_diff_ab：两套 318 属性快照的 A/B diff（含 config_changes），1000 轮
- props_render_roundtrip：LmkdConfig → getprop 文本（18 行）→ 再解析往返一致，5000 轮

用法（在 code/python 目录下）:
    python benchmarks/bench_lmkd_props.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.lmkd_policy import LmkdConfig  # noqa: E402
from sysperf.lmkd_props import (  # noqa: E402
    diff_lmkd_props,
    parse_lmkd_props,
    render_getprop,
)

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
PARSE_LARGE_BUDGET_MS = 2000.0   # 100 轮 × 3006 行
PARSE_MANY_LMK_BUDGET_MS = 1500.0  # 5000 轮 × 18 个 ro.lmk.*
DIFF_AB_BUDGET_MS = 2000.0       # 1000 轮 A/B diff（每轮解析 2 × 318 属性）
ROUNDTRIP_BUDGET_MS = 1500.0     # 5000 轮 render + parse

# 18 个合法 ro.lmk.* 属性（低内存调参风格；含原 6 个未建模、现已建模的属性）
LMK_TEXT = "\n".join(
    [
        "[ro.lmk.psi_partial_stall_ms]: [200]",
        "[ro.lmk.psi_complete_stall_ms]: [700]",
        "[ro.lmk.critical_upgrade]: [true]",
        "[ro.lmk.upgrade_pressure]: [80]",
        "[ro.lmk.downgrade_pressure]: [60]",
        "[ro.lmk.swap_free_low_percentage]: [15]",
        "[ro.lmk.thrashing_limit]: [40]",
        "[ro.lmk.thrashing_limit_decay]: [20]",
        "[ro.lmk.kill_timeout_ms]: [250]",
        "[ro.lmk.medium]: [700]",
        "[ro.lmk.critical]: [0]",
        "[ro.lmk.kill_heaviest_task]: [true]",
        "[ro.lmk.low]: [1001]",
        "[ro.lmk.use_minfree_levels]: [false]",
        "[ro.lmk.direct_reclaim_threshold_ms]: [40]",
        "[ro.lmk.pressure_after_kill_min_score]: [600]",
        "[ro.lmk.swap_compression_ratio]: [2]",
        "[ro.lmk.lowmem_min_oom_score]: [701]",
    ]
)

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


def build_large_getprop(n_unrelated: int = 3000) -> str:
    lines = [f"[ro.sysperf.fake{i}]: [value_{i}]" for i in range(n_unrelated)]
    lines += [
        "[ro.lmk.medium]: [800]",
        "[ro.lmk.critical]: [0]",
        "[ro.lmk.kill_timeout_ms]: [100]",
        "[ro.lmk.thrashing_limit]: [30]",
        "[ro.lmk.psi_partial_stall_ms]: [200]",
        "[ro.lmk.psi_complete_stall_ms]: [700]",
    ]
    return "\n".join(lines)


def bench_parse_large() -> None:
    text = build_large_getprop(3000)
    iterations = 100
    last = None
    start = time.perf_counter()
    for _ in range(iterations):
        last = parse_lmkd_props(text)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last is not None
    assert len(last.props) == 6, len(last.props)
    assert last.ok and not last.diagnostics, last.diagnostics
    assert last.config is not None and last.config.thrashing_limit == 30.0
    check_budget(
        "props_parse_large",
        elapsed,
        PARSE_LARGE_BUDGET_MS,
        f"{iterations} parses × 3006 lines, avg {elapsed / iterations:.3f} ms/parse, "
        f"lmk_props={len(last.props)}, overrides={len(last.overrides)}",
    )


def bench_parse_many_lmk() -> None:
    iterations = 5000
    last = None
    start = time.perf_counter()
    for _ in range(iterations):
        last = parse_lmkd_props(LMK_TEXT)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last is not None and last.ok, last
    assert len(last.overrides) == 18, len(last.overrides)
    assert last.config is not None
    assert last.config.kill_timeout_ms == 250 and last.config.medium_adj == 700
    assert last.config.critical_upgrade is True and last.config.upgrade_pressure == 80.0
    assert last.config.low_adj == 1001 and last.config.swap_compression_ratio == 2.0
    check_budget(
        "props_parse_many_lmk",
        elapsed,
        PARSE_MANY_LMK_BUDGET_MS,
        f"{iterations} parses × 18 ro.lmk.* props, avg {elapsed / iterations * 1000.0:.3f} us/parse, "
        f"ok={last.ok} overrides={len(last.overrides)}",
    )


def bench_diff_ab() -> None:
    base_lines = "\n".join(f"[ro.sysperf.k{i}]: [v{i}]" for i in range(300))
    a_text = base_lines + "\n" + LMK_TEXT
    b_text = a_text.replace(
        "[ro.lmk.kill_timeout_ms]: [250]", "[ro.lmk.kill_timeout_ms]: [400]"
    ).replace("[ro.lmk.medium]: [700]", "[ro.lmk.medium]: [650]")
    iterations = 1000
    last = None
    start = time.perf_counter()
    for _ in range(iterations):
        last = diff_lmkd_props(a_text, b_text)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last is not None
    assert last.changed == {
        "ro.lmk.kill_timeout_ms": ("250", "400"),
        "ro.lmk.medium": ("700", "650"),
    }, last.changed
    assert last.config_changes == {
        "kill_timeout_ms": (250, 400),
        "medium_adj": (700, 650),
    }, last.config_changes
    assert last.a.ok and last.b.ok
    check_budget(
        "props_diff_ab",
        elapsed,
        DIFF_AB_BUDGET_MS,
        f"{iterations} diffs × 2×318 props, avg {elapsed / iterations * 1000.0:.3f} us/diff, "
        f"changed={len(last.changed)} config_changes={len(last.config_changes)}",
    )


def bench_render_roundtrip() -> None:
    cfg = LmkdConfig.for_low_ram()
    iterations = 5000
    last = None
    start = time.perf_counter()
    for _ in range(iterations):
        text = render_getprop(cfg)
        last = parse_lmkd_props(text)
    elapsed = (time.perf_counter() - start) * 1000.0

    assert last is not None and last.ok, last
    assert last.config == cfg
    assert len(last.overrides) == 18, len(last.overrides)
    check_budget(
        "props_render_roundtrip",
        elapsed,
        ROUNDTRIP_BUDGET_MS,
        f"{iterations} roundtrips (render 18 lines + parse), "
        f"avg {elapsed / iterations * 1000.0:.3f} us/roundtrip, config_equal=True",
    )


def main() -> int:
    bench_parse_large()
    bench_parse_many_lmk()
    bench_diff_ab()
    bench_render_roundtrip()
    if failures:
        print("BENCH LMKD PROPS FAILED: " + "; ".join(failures))
        return 1
    print("BENCH LMKD PROPS ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
