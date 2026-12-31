from pathlib import Path

from sysperf.ftrace_startup import (
    DEFAULT_STAGES,
    StageResult,
    build_slices,
    compute_runnable_delay,
    parse_ftrace_line,
    parse_ftrace_text,
    parse_sched_switch,
    parse_tracing_mark,
    summarize_startup,
)

FIXTURE = Path(__file__).parent / "fixtures" / "startup_trace.txt"


def load_fixture_text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


# ---------- 行解析 ----------


def test_parse_line_basic_fields_and_microsecond_exactness():
    ev = parse_ftrace_line(
        "   app_process-1234    [001] d..2 1000.000001: tracing_mark_write: B|1234|bindApplication"
    )
    assert ev is not None
    assert ev.ts_us == 1000_000001
    assert ev.cpu == 1
    assert ev.pid == 1234
    assert ev.task == "app_process"
    assert ev.name == "tracing_mark_write"
    assert ev.body == "B|1234|bindApplication"


def test_parse_line_task_with_hyphen_and_colon():
    ev = parse_ftrace_line(
        "  Binder:123_2-4567    [003] .... 12.500000: sched_wakeup: comm=Binder:123_2 pid=4567 prio=120 target_cpu=003"
    )
    assert ev is not None
    assert ev.task == "Binder:123_2"
    assert ev.pid == 4567
    assert ev.cpu == 3
    assert ev.ts_us == 12_500000


def test_parse_line_short_fraction_is_right_padded():
    ev = parse_ftrace_line("   app_process-1    [000] .... 7.5: sched_switch: prev_comm=a prev_pid=1 prev_prio=1 prev_state=R ==> next_comm=b next_pid=2 next_prio=1")
    assert ev is not None
    assert ev.ts_us == 7_500000


def test_parse_line_skips_comments_blanks_and_garbage():
    assert parse_ftrace_line("# tracer: nop") is None
    assert parse_ftrace_line("") is None
    assert parse_ftrace_line("   \n") is None
    assert parse_ftrace_line("tracing_mark_write: B|1|foo (truncated ring buffer)") is None
    assert parse_ftrace_line("  app_process-abc [001] .... 1.0: sched_switch: x") is None


def test_parse_text_counts_events_and_ignores_header():
    events = parse_ftrace_text(load_fixture_text())
    assert len(events) == 19
    first = events[0]
    assert (first.ts_us, first.cpu, first.pid, first.task, first.name) == (
        1000_000000,
        0,
        0,
        "<idle>",
        "sched_switch",
    )


# ---------- atrace 标记 ----------


def _mark(line: str):
    ev = parse_ftrace_line(line)
    assert ev is not None
    return parse_tracing_mark(ev)


def test_tracing_mark_variants():
    b = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: B|10|activityStart")
    assert (b.kind, b.pid, b.name, b.value) == ("B", 10, "activityStart", None)

    b_val = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: B|10|foo|4096")
    assert b_val.value == 4096

    e = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: E|10")
    assert (e.kind, e.pid, e.name, e.value) == ("E", 10, "", None)

    e_named = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: E|10|activityStart")
    assert (e_named.kind, e_named.name, e_named.value) == ("E", "activityStart", None)

    e_num = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: E|10|7")
    assert (e_num.name, e_num.value) == ("", 7)

    s = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: S|10|asyncOp")
    assert (s.kind, s.name) == ("S", "asyncOp")
    f = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: F|10")
    assert f.kind == "F"

    c = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: C|10|large_malloc|2048")
    assert (c.kind, c.name, c.value) == ("C", "large_malloc", 2048)


def test_tracing_mark_rejects_non_mark_and_malformed():
    other = parse_ftrace_line("  app-10 [000] .... 1.000000: sched_switch: prev_comm=a prev_pid=1 prev_prio=1 prev_state=R ==> next_comm=b next_pid=2 next_prio=1")
    assert parse_tracing_mark(other) is None
    assert _mark("  app-10 [000] .... 1.000000: tracing_mark_write: B|notapid|foo") is None
    assert _mark("  app-10 [000] .... 1.000000: tracing_mark_write: E") is None
    assert _mark("  app-10 [000] .... 1.000000: tracing_mark_write: Z|10|foo") is None
    assert _mark("  app-10 [000] .... 1.000000: tracing_mark_write: ") is None
    # 非数字 value 不崩溃，记为 None
    b = _mark("  app-10 [000] .... 1.000000: tracing_mark_write: B|10|foo|abc")
    assert b.name == "foo" and b.value is None


# ---------- 切片配对 ----------


def test_build_slices_from_fixture_nesting_and_durations():
    slices = build_slices(parse_ftrace_text(load_fixture_text()))
    assert [s.name for s in slices] == [
        "startProcess",
        "bindApplication",
        "activityStart",
        "loadClass",
        "activityResume",
        "Choreographer#doFrame 12",
    ]
    by_name = {s.name: s for s in slices}
    assert by_name["startProcess"].duration_us == 11_000
    assert by_name["bindApplication"].duration_us == 40_000
    assert by_name["activityStart"].duration_us == 15_000
    # 嵌套在 activityStart 内部的 loadClass 先结束
    assert by_name["loadClass"].duration_us == 5_000
    assert by_name["loadClass"].start_us > by_name["activityStart"].start_us
    assert by_name["loadClass"].end_us < by_name["activityStart"].end_us
    assert by_name["activityResume"].duration_us == 8_000
    assert by_name["Choreographer#doFrame 12"].duration_us == 16_000
    # 未闭合的 someUnclosedSlice 被丢弃
    assert "someUnclosedSlice" not in by_name
    assert by_name["startProcess"].pid == 900
    assert by_name["bindApplication"].pid == 1234


def test_build_slices_ignores_unmatched_end_and_handles_async():
    text = "\n".join(
        [
            "  app-10 [000] .... 1.000000: tracing_mark_write: E|10",
            "  app-10 [000] .... 1.100000: tracing_mark_write: S|10|asyncOp",
            "  app-10 [000] .... 1.300000: tracing_mark_write: F|10",
            "  app-10 [000] .... 1.400000: tracing_mark_write: B|10|group",
            "  app-20 [001] .... 1.500000: tracing_mark_write: B|20|otherThread",
            "  app-20 [001] .... 1.700000: tracing_mark_write: E|20",
            "  app-10 [000] .... 1.800000: tracing_mark_write: E|10",
            "  app-10 [000] .... 1.900000: tracing_mark_write: B|10|stillOpen",
        ]
    )
    events = parse_ftrace_text(text)
    slices = build_slices(events)
    assert [(s.name, s.pid, s.duration_us) for s in slices] == [
        ("asyncOp", 10, 200_000),
        ("group", 10, 400_000),
        ("otherThread", 20, 200_000),
    ]


# ---------- sched_switch / runnable delay ----------


def test_parse_sched_switch_ok_and_bad():
    ev = parse_ftrace_line(
        "   app_process-1234    [001] d..2 1000.040000: sched_switch: prev_comm=app_process prev_pid=1234 prev_prio=100 prev_state=R+ ==> next_comm=surfaceflinger next_pid=500 next_prio=97"
    )
    sw = parse_sched_switch(ev)
    assert sw is not None
    assert (sw.prev_comm, sw.prev_pid, sw.prev_state) == ("app_process", 1234, "R+")
    assert (sw.next_comm, sw.next_pid, sw.cpu) == ("surfaceflinger", 500, 1)
    assert sw.ts_us == 1000_040000

    # 非 sched_switch
    assert parse_sched_switch(parse_ftrace_line("  app-1 [000] .... 1.000000: tracing_mark_write: B|1|x")) is None
    # 缺少 ==> 或字段不全
    assert parse_sched_switch(parse_ftrace_line("  app-1 [000] .... 1.000000: sched_switch: prev_comm=a prev_pid=1")) is None
    assert parse_sched_switch(parse_ftrace_line("  app-1 [000] .... 1.000000: sched_switch: prev_comm=a ==> next_comm=b")) is None


def test_runnable_delay_from_fixture():
    events = parse_ftrace_text(load_fixture_text())
    stats = compute_runnable_delay(events, 1234)
    # 1) sched_wakeup 1000.020 -> sched_switch 进入 1000.028：8000us
    # 2) 1000.040 prev_state=R 被抢占 -> 1000.045 再上 CPU：5000us
    assert stats.count == 2
    assert stats.total_us == 13_000
    assert stats.max_us == 8_000
    assert stats.avg_us == 6_500.0
    # 其他线程没有被误解成等 CPU 8ms
    assert compute_runnable_delay(events, 900).count == 0


def test_runnable_delay_old_numeric_state_and_blocked_state_and_unclosed():
    text = "\n".join(
        [
            # 老内核位掩码 0 = runnable：让出后 200us 重新上 CPU
            "   app-50 [000] .... 10.000000: sched_switch: prev_comm=app prev_pid=50 prev_prio=100 prev_state=0 ==> next_comm=idle next_pid=0 next_prio=120",
            "  <idle>-0  [000] .... 10.000200: sched_switch: prev_comm=swapper/0 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=app next_pid=50 next_prio=100",
            # 状态 S（主动睡眠）不算 runnable：不计延迟
            "   app-50 [000] .... 10.100000: sched_switch: prev_comm=app prev_pid=50 prev_prio=100 prev_state=S ==> next_comm=idle next_pid=0 next_prio=120",
            # sched_wakeup_new 也计：10.200 -> 10.250 复活进程
            "  system-1 [000] .... 10.200000: sched_wakeup_new: comm=app pid=50 prio=100 success=1 target_cpu=000",
            "  <idle>-0 [000] .... 10.250000: sched_switch: prev_comm=swapper/0 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=app next_pid=50 next_prio=100",
            # 再次唤醒但没等到上 CPU，trace 结束：不计
            "  system-1 [000] .... 10.300000: sched_wakeup: comm=app pid=50 prio=100 success=1 target_cpu=000",
        ]
    )
    stats = compute_runnable_delay(parse_ftrace_text(text), 50)
    assert stats.count == 2
    assert stats.total_us == 200 + 50_000
    assert stats.max_us == 50_000


def test_runnable_delay_empty():
    stats = compute_runnable_delay([], 1)
    assert (stats.count, stats.total_us, stats.max_us, stats.avg_us) == (0, 0, 0, 0.0)


# ---------- 启动阶段拆解 ----------


def test_summarize_startup_from_fixture():
    slices = build_slices(parse_ftrace_text(load_fixture_text()))
    bd = summarize_startup(slices)
    assert [s.name for s in bd.stages] == [name for name, _ in DEFAULT_STAGES]
    assert [s.found for s in bd.stages] == [True, True, True, True, True]
    # 最早 startProcess 1000.001 -> 最晚首帧结束 1000.121 = 120ms
    assert bd.total_us == 120_000
    sp = bd.stage("start_process")
    assert sp == StageResult("start_process", "startProcess", 1000_001000, 1000_012000, 1)
    assert sp.duration_us == 11_000
    assert bd.stage("bind_application").duration_us == 40_000
    assert bd.stage("activity_start").duration_us == 15_000
    assert bd.stage("activity_resume").duration_us == 8_000
    ff = bd.stage("first_frame")
    assert ff.slice_name == "Choreographer#doFrame 12"  # 带帧号后缀也能匹配
    assert ff.duration_us == 16_000
    # activityStart 内含嵌套 loadClass，但不影响阶段统计（count 只数顶层匹配名）
    assert ff.count == 1


def test_summarize_startup_pid_filter_and_missing_stages():
    slices = build_slices(parse_ftrace_text(load_fixture_text()))
    bd = summarize_startup(slices, pid=1234)
    assert not bd.stage("start_process").found  # startProcess 是 system_server(900) 打的
    assert bd.stage("start_process").duration_us == 0
    assert bd.stage("bind_application").found
    # 只算 1234 的切片：1000.030 -> 1000.121 = 91ms
    assert bd.total_us == 91_000

    empty = summarize_startup([])
    assert empty.total_us is None
    assert all(not s.found for s in empty.stages)
    text = empty.to_text()
    assert "total=n/a" in text
    assert "(未找到)" in text


def test_summarize_startup_counts_repeated_slices_and_takes_earliest():
    text = "\n".join(
        [
            "  app-10 [000] .... 1.000000: tracing_mark_write: B|10|Choreographer#doFrame 1",
            "  app-10 [000] .... 1.010000: tracing_mark_write: E|10",
            "  app-10 [000] .... 1.100000: tracing_mark_write: B|10|bindApplication",
            "  app-10 [000] .... 1.150000: tracing_mark_write: E|10",
            "  app-10 [000] .... 1.200000: tracing_mark_write: B|10|Choreographer#doFrame 2",
            "  app-10 [000] .... 1.230000: tracing_mark_write: E|10",
        ]
    )
    bd = summarize_startup(build_slices(parse_ftrace_text(text)))
    ff = bd.stage("first_frame")
    assert ff.count == 2
    assert ff.slice_name == "Choreographer#doFrame 1"
    assert ff.start_us == 1_000000 and ff.duration_us == 10_000
    assert not bd.stage("activity_start").found
    assert bd.stage("bind_application").duration_us == 50_000
    # 各阶段取最早匹配切片作代表：1.000（首帧#1）-> 1.150（bindApplication 结束）= 150ms
    assert bd.total_us == 150_000
    rendered = bd.to_text()
    assert "startup breakdown: total=150.000ms" in rendered
    assert "first_frame" in rendered and "count=2" in rendered
    assert "activity_start" in rendered and "(未找到)" in rendered


def test_summarize_startup_custom_stages():
    text = "\n".join(
        [
            "  app-10 [000] .... 1.000000: tracing_mark_write: B|10|myCustomPhase",
            "  app-10 [000] .... 1.025000: tracing_mark_write: E|10",
        ]
    )
    bd = summarize_startup(
        build_slices(parse_ftrace_text(text)), stages=(("custom", ("myCustomPhase",)),)
    )
    assert bd.stage("custom").duration_us == 25_000
    assert bd.total_us == 25_000
