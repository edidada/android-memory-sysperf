import pytest

from sysperf.perfetto_config import (
    DEFAULT_ATRACE_CATEGORIES,
    DEFAULT_DATA_SOURCES,
    DEFAULT_FTRACE_EVENTS,
    DEFAULT_MEMINFO_COUNTERS,
    DEFAULT_VMSTAT_COUNTERS,
    build_memory_trace_config,
    build_trace_config,
)


def test_default_config_contains_sources_and_duration():
    cfg = build_trace_config()
    for name in DEFAULT_DATA_SOURCES:
        assert f'name: "{name}"' in cfg
    assert "duration_ms: 10000" in cfg
    assert "size_kb: 32768" in cfg


def test_custom_sources():
    cfg = build_trace_config(duration_ms=5000, buffer_size_kb=1024, data_sources=["linux.ftrace"])
    assert 'name: "linux.ftrace"' in cfg
    assert "duration_ms: 5000" in cfg
    assert "size_kb: 1024" in cfg


def test_every_data_source_targets_buffer_zero():
    # 缺少 target_buffer 时 perfetto 不会把数据源写进 buffer，抓出来是空 trace
    cfg = build_trace_config()
    assert cfg.count("data_sources {") == len(DEFAULT_DATA_SOURCES)
    assert cfg.count("target_buffer: 0") == len(DEFAULT_DATA_SOURCES)
    # target_buffer 必须紧跟 name 出现在同一个 config 块内
    for name in DEFAULT_DATA_SOURCES:
        assert f'    name: "{name}"\n    target_buffer: 0\n' in cfg


def test_single_buffer_only():
    cfg = build_trace_config(data_sources=["linux.ftrace", "linux.psitop"])
    assert cfg.count("buffers {") == 1
    assert cfg.count("fill_policy: RING_BUFFER") == 1
    assert cfg.count("target_buffer: 0") == 2


def test_invalid_args():
    with pytest.raises(ValueError):
        build_trace_config(duration_ms=0)
    with pytest.raises(ValueError):
        build_trace_config(buffer_size_kb=0)
    with pytest.raises(ValueError):
        build_trace_config(data_sources=[])


# ---------- build_memory_trace_config：内存/冷启动详细配置 ----------


def test_memory_config_detailed_sources_and_structure():
    cfg = build_memory_trace_config()
    # 4 个数据源：ftrace / sys_stats / proc_stats / packages_list，全部指向 buffer 0
    assert cfg.count("data_sources {") == 4
    assert cfg.count("target_buffer: 0") == 4
    for name in ("linux.ftrace", "linux.sys_stats", "linux.proc_stats", "android.packages_list"):
        assert f'name: "{name}"' in cfg
    # 结构自检：花括号配平、只有一个 buffer 块
    assert cfg.count("{") == cfg.count("}")
    assert cfg.count("buffers {") == 1
    assert "size_kb: 32768" in cfg
    assert "duration_ms: 10000" in cfg
    assert "flush_period_ms: 5000" in cfg
    # ftrace 详细项
    assert "ftrace_config {" in cfg
    for event in DEFAULT_FTRACE_EVENTS:
        assert f'ftrace_events: "{event}"' in cfg
    assert 'ftrace_events: "sched/sched_switch"' in cfg
    assert 'ftrace_events: "mm_event/mm_event_record"' in cfg
    assert 'ftrace_events: "ftrace/print"' in cfg
    for category in DEFAULT_ATRACE_CATEGORIES:
        assert f'atrace_categories: "{category}"' in cfg
    assert "buffer_size_kb: 16384" in cfg
    assert "drain_period_ms: 250" in cfg
    # 未指定 app_packages 时不输出 atrace_apps
    assert "atrace_apps" not in cfg


def test_memory_config_sys_stats_counters_unquoted_enums():
    cfg = build_memory_trace_config()
    assert "sys_stats_config {" in cfg
    assert "meminfo_period_ms: 1000" in cfg
    for counter in DEFAULT_MEMINFO_COUNTERS:
        # 枚举值不加引号（pbtxt 枚举语法）
        assert f"      meminfo_counters: {counter}\n" in cfg
    assert "meminfo_counters: MEMINFO_MEM_AVAILABLE" in cfg
    assert "vmstat_period_ms: 1000" in cfg
    for counter in DEFAULT_VMSTAT_COUNTERS:
        assert f"      vmstat_counters: {counter}\n" in cfg
    assert "vmstat_counters: VMSTAT_PSWPOUT" in cfg
    # proc_stats 采样周期
    assert "proc_stats_config {" in cfg
    assert "stat_period_ms: 1000" in cfg


def test_memory_config_app_packages_and_custom_values():
    cfg = build_memory_trace_config(
        duration_ms=5000,
        buffer_size_kb=65536,
        app_packages=[" com.example.app ", "com.example.app:remote"],
        ftrace_buffer_size_kb=4096,
        drain_period_ms=100,
        meminfo_period_ms=500,
        vmstat_period_ms=200,
        proc_stats_period_ms=300,
        ftrace_events=["sched/sched_switch", "ftrace/print"],
        atrace_categories=["am"],
        meminfo_counters=["MEMINFO_MEM_AVAILABLE"],
        vmstat_counters=["VMSTAT_PGFREE"],
    )
    assert cfg.count("data_sources {") == 4
    assert cfg.count("target_buffer: 0") == 4
    assert cfg.count("{") == cfg.count("}")
    assert "duration_ms: 5000" in cfg
    assert "size_kb: 65536" in cfg
    assert "buffer_size_kb: 4096" in cfg
    assert "drain_period_ms: 100" in cfg
    assert "meminfo_period_ms: 500" in cfg
    assert "vmstat_period_ms: 200" in cfg
    assert "stat_period_ms: 300" in cfg
    assert 'atrace_apps: "com.example.app"' in cfg  # 前后空白被去掉
    assert 'atrace_apps: "com.example.app:remote"' in cfg
    assert cfg.count("atrace_apps:") == 2
    assert cfg.count("ftrace_events:") == 2
    assert cfg.count("atrace_categories:") == 1
    assert cfg.count("meminfo_counters:") == 1
    assert cfg.count("vmstat_counters:") == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"duration_ms": 0},
        {"buffer_size_kb": 0},
        {"ftrace_buffer_size_kb": 0},
        {"drain_period_ms": 0},
        {"meminfo_period_ms": 0},
        {"vmstat_period_ms": -1},
        {"proc_stats_period_ms": 0},
        {"ftrace_events": []},
        {"atrace_categories": []},
        {"meminfo_counters": []},
        {"vmstat_counters": []},
        {"app_packages": [""]},
        {"app_packages": ["   "]},
        {"app_packages": ["com.ok", ""]},
    ],
)
def test_memory_config_invalid_args(kwargs):
    with pytest.raises(ValueError):
        build_memory_trace_config(**kwargs)
