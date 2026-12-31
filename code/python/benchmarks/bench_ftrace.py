#!/usr/bin/env python3
"""ftrace 启动 trace 解析 + 详细 perfetto 配置生成微基准（性能预算断言）。

由 GitHub Actions 在 code/python 目录下运行：
    python benchmarks/bench_ftrace.py

覆盖本轮新增能力点「ftrace/perfetto 启动 trace 文本解析」涉及的代码路径：
1. ftrace_startup.parse_ftrace_text：2 万行合成 ftrace 文本 × 5 次
2. ftrace_startup.build_slices + summarize_startup：对已解析事件 × 20 次
3. ftrace_startup.compute_runnable_delay：对已解析事件 × 20 次
4. perfetto_config.build_memory_trace_config：详细配置 × 1000 次
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.ftrace_startup import (  # noqa: E402
    build_slices,
    compute_runnable_delay,
    parse_ftrace_text,
    summarize_startup,
)
from sysperf.perfetto_config import build_memory_trace_config  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
PARSE_BUDGET_MS = 3000.0      # 2 万行 × 5 次
PARSE_PASSES = 5
SLICES_BUDGET_MS = 1500.0     # build_slices + summarize_startup × 20 次
SLICES_PASSES = 20
RUNNABLE_BUDGET_MS = 1500.0   # compute_runnable_delay × 20 次
RUNNABLE_PASSES = 20
CONFIG_BUDGET_MS = 500.0      # build_memory_trace_config × 1000 次
CONFIG_ITERS = 1000

TRACE_LINES = 20_000
TARGET_PID = 1234


def _fmt_ts(us: int) -> str:
    return f"{us // 1_000_000}.{us % 1_000_000:06d}"


def make_trace(num_lines: int) -> str:
    """合成 ftrace 文本：每 4 行一组（sched_switch 切入 1234 → B → E → sched_wakeup）。"""
    lines = [
        "# tracer: nop",
        "#",
        "#           TASK-PID     CPU#  |||||  TIMESTAMP  FUNCTION",
    ]
    base_us = 1000 * 1_000_000
    groups = num_lines // 4
    for i in range(groups):
        t = base_us + i * 100
        lines.append(
            f"          <idle>-0       [000] d.h. {_fmt_ts(t)}: sched_switch: "
            f"prev_comm=swapper/0 prev_pid=0 prev_prio=120 prev_state=R ==> "
            f"next_comm=app_process next_pid={TARGET_PID} next_prio=100"
        )
        lines.append(
            f"   app_process-{TARGET_PID}    [000] .... {_fmt_ts(t + 10)}: tracing_mark_write: "
            f"B|{TARGET_PID}|bindApplication"
        )
        lines.append(
            f"   app_process-{TARGET_PID}    [000] .... {_fmt_ts(t + 20)}: tracing_mark_write: "
            f"E|{TARGET_PID}"
        )
        lines.append(
            f"  system_server-900     [001] .... {_fmt_ts(t + 30)}: sched_wakeup: "
            f"comm=app_process pid={TARGET_PID} prio=100 success=1 target_cpu=000"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    failures = 0
    text = make_trace(TRACE_LINES)
    line_count = len(text.splitlines()) - 3  # 去掉 3 行注释（组内注释行以 # 开头）

    # 1) parse_ftrace_text × PARSE_PASSES
    start = time.perf_counter()
    events = []
    for _ in range(PARSE_PASSES):
        events = parse_ftrace_text(text)
    total_ms = (time.perf_counter() - start) * 1000.0
    expected_events = TRACE_LINES  # groups*4 行事件全部可解析
    if len(events) != expected_events:
        print(f"FAIL parse_ftrace_text 解析事件数 {len(events)} != {expected_events} (lines={line_count})")
        failures += 1
    status = "OK" if total_ms <= PARSE_BUDGET_MS else "FAIL"
    print(
        f"BENCH parse_ftrace_text lines={len(events)} passes={PARSE_PASSES} "
        f"total_ms={total_ms:.3f} avg_pass_ms={total_ms / PARSE_PASSES:.3f} "
        f"budget_ms={PARSE_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    # 2) build_slices + summarize_startup × SLICES_PASSES
    start = time.perf_counter()
    bd = None
    for _ in range(SLICES_PASSES):
        slices = build_slices(events)
        bd = summarize_startup(slices, pid=TARGET_PID)
    total_ms = (time.perf_counter() - start) * 1000.0
    assert bd is not None
    expected_count = TRACE_LINES // 4
    ba = bd.stage("bind_application")
    correct = (
        len(slices) == expected_count
        and ba.count == expected_count
        and ba.duration_us == 10
        and bd.total_us == 10
        and not bd.stage("first_frame").found
    )
    if not correct:
        print(
            f"FAIL build_slices/summarize 结果错误: slices={len(slices)} "
            f"count={ba.count} dur={ba.duration_us} total={bd.total_us}"
        )
        failures += 1
    status = "OK" if total_ms <= SLICES_BUDGET_MS else "FAIL"
    print(
        f"BENCH build_slices+summarize_startup events={len(events)} passes={SLICES_PASSES} "
        f"total_ms={total_ms:.3f} avg_pass_ms={total_ms / SLICES_PASSES:.3f} "
        f"slices={len(slices)} stage_count={ba.count} budget_ms={SLICES_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    # 3) compute_runnable_delay × RUNNABLE_PASSES
    start = time.perf_counter()
    stats = None
    for _ in range(RUNNABLE_PASSES):
        stats = compute_runnable_delay(events, TARGET_PID)
    total_ms = (time.perf_counter() - start) * 1000.0
    assert stats is not None
    # 每组第 i 次 wakeup(t+30) 与下一组 sched_switch 切入(t+100) 配对 → 延迟 70us，共 groups-1 次
    expected_delays = expected_count - 1
    if stats.count != expected_delays or stats.max_us != 70 or stats.total_us != expected_delays * 70:
        print(
            f"FAIL compute_runnable_delay count={stats.count} (expect {expected_delays}) "
            f"total_us={stats.total_us} max_us={stats.max_us}"
        )
        failures += 1
    status = "OK" if total_ms <= RUNNABLE_BUDGET_MS else "FAIL"
    print(
        f"BENCH compute_runnable_delay events={len(events)} passes={RUNNABLE_PASSES} "
        f"total_ms={total_ms:.3f} avg_pass_ms={total_ms / RUNNABLE_PASSES:.3f} "
        f"count={stats.count} max_us={stats.max_us} budget_ms={RUNNABLE_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    # 4) build_memory_trace_config × CONFIG_ITERS
    start = time.perf_counter()
    cfg = ""
    for _ in range(CONFIG_ITERS):
        cfg = build_memory_trace_config(app_packages=["com.example.app"])
    total_ms = (time.perf_counter() - start) * 1000.0
    correct = (
        cfg.count("data_sources {") == 4
        and cfg.count("target_buffer: 0") == 4
        and "ftrace_config {" in cfg
        and 'atrace_apps: "com.example.app"' in cfg
        and "meminfo_period_ms: 1000" in cfg
        and "vmstat_period_ms: 1000" in cfg
        and cfg.count("{") == cfg.count("}")
    )
    if not correct:
        print("FAIL build_memory_trace_config 输出结构不符")
        failures += 1
    status = "OK" if total_ms <= CONFIG_BUDGET_MS else "FAIL"
    print(
        f"BENCH build_memory_trace_config iterations={CONFIG_ITERS} total_ms={total_ms:.3f} "
        f"avg_ms={total_ms / CONFIG_ITERS:.4f} lines={cfg.count(chr(10))} "
        f"budget_ms={CONFIG_BUDGET_MS:.1f} status={status}"
    )
    if status == "FAIL":
        failures += 1

    if failures == 0:
        print("BENCH RESULT PASS")
        return 0
    print(f"BENCH RESULT FAIL ({failures})")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
