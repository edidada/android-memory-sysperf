"""生成内存/冷启动场景的 perfetto 抓取配置（pbtxt）。

两个入口：
- `build_trace_config()`：最小配置草稿（只有 buffer、duration 和若干数据源名），用于快速自测；
- `build_memory_trace_config()`：内存 / 冷启动排查用的**详细配置**——展开 `linux.ftrace` 的
  ftrace 事件列表与 atrace 分类、`linux.sys_stats` 的 meminfo/vmstat 周期采样计数器、
  `linux.proc_stats` 进程状态采样，以及 `android.packages_list`（把 uid 映射到包名）。

字段名依据 perfetto 公开 proto/文档：
- `linux.ftrace` 的 `ftrace_config`：`ftrace_events`、`atrace_categories`、`atrace_apps`、
  `buffer_size_kb`、`drain_period_ms`；
- `linux.sys_stats` 的 `sys_stats_config`：`meminfo_period_ms` / `meminfo_counters`（`MeminfoCounters` 枚举）、
  `vmstat_period_ms` / `vmstat_counters`（`VmstatCounters` 枚举）；
- `linux.proc_stats` 的 `proc_stats_config`：`stat_period_ms`。
不同 perfetto 版本可能增改枚举名；本仓库 CI 里没有 perfetto 二进制，只能对生成的文本做结构自检，
真机抓取前建议先短时间试抓（如改 `duration_ms: 1000`）确认 perfetto 接受该配置。

两种配置里每个 `data_sources` 项都写入 `target_buffer: 0`，指向唯一的 buffer（缺省 target_buffer
时 perfetto 不会把该数据源写入 buffer，抓出来是空 trace）。
"""
from __future__ import annotations

from typing import Iterable, List, Optional, Sequence

DEFAULT_DATA_SOURCES = ("linux.ftrace", "linux.sys_stats", "linux.proc_stats")

# ftrace 事件：atrace 标记 + 调度 + 频率/空闲 + 内存事件 + LMKD 杀进程
DEFAULT_FTRACE_EVENTS = (
    "ftrace/print",  # atrace 切片（tracing_mark_write: B|pid|name）
    "sched/sched_switch",
    "sched/sched_wakeup",
    "sched/sched_wakeup_new",
    "sched/sched_process_exec",
    "sched/sched_process_exit",
    "power/cpu_frequency",
    "power/cpu_idle",
    "mm_event/mm_event_record",  # 内核 mm_event：缺页/回收/swap 统计
    "kmem/rss_stat",
    "lowmemorykiller/lowmemory_kill",
)

# atrace 分类（对应 `perfetto -b ... sched am dalvik ...` 里的短名）
DEFAULT_ATRACE_CATEGORIES = (
    "am",            # AMS/ATMS：startProcess、bindApplication、activityStart/Resume
    "dalvik",        # GC、类加载、锁
    "binder_driver",  # Binder 事务
    "sched",         # 调度相关
    "freq",          # CPU 频率
    "idle",          # CPU 空闲
    "gfx",
    "view",
    "wm",
    "hal",
)

# linux.sys_stats 的 meminfo 采样计数器（MeminfoCounters 枚举，单位 kB）
DEFAULT_MEMINFO_COUNTERS = (
    "MEMINFO_MEM_TOTAL",
    "MEMINFO_MEM_FREE",
    "MEMINFO_MEM_AVAILABLE",
    "MEMINFO_BUFFERS",
    "MEMINFO_CACHED",
    "MEMINFO_SWAP_CACHED",
    "MEMINFO_ACTIVE",
    "MEMINFO_INACTIVE",
    "MEMINFO_ACTIVE_ANON",
    "MEMINFO_INACTIVE_ANON",
    "MEMINFO_ACTIVE_FILE",
    "MEMINFO_INACTIVE_FILE",
    "MEMINFO_SWAP_TOTAL",
    "MEMINFO_SWAP_FREE",
    "MEMINFO_ANON_PAGES",
    "MEMINFO_SLAB",
    "MEMINFO_SLAB_RECLAIMABLE",
    "MEMINFO_SLAB_UNRECLAIMABLE",
    "MEMINFO_PAGE_TABLES",
)

# linux.sys_stats 的 vmstat 采样计数器（VmstatCounters 枚举，累计事件计数）
DEFAULT_VMSTAT_COUNTERS = (
    "VMSTAT_PGFAULT",
    "VMSTAT_PGMAJFAULT",
    "VMSTAT_PGFREE",
    "VMSTAT_PGSCAN_KSWAPD",
    "VMSTAT_PGSCAN_DIRECT",
    "VMSTAT_PGSTEAL_KSWAPD",
    "VMSTAT_PGSTEAL_DIRECT",
    "VMSTAT_PSWPIN",
    "VMSTAT_PSWPOUT",
)


def build_trace_config(
    duration_ms: int = 10_000,
    buffer_size_kb: int = 32 * 1024,
    data_sources: Optional[Iterable[str]] = None,
) -> str:
    """生成最小可用的 TraceConfig 文本。

    参数非法（duration/buffer <= 0 或 data_sources 为空）时抛 ValueError。
    每个 data_sources 项都写入 target_buffer: 0，指向唯一的 buffer（缺省 target_buffer
    时 perfetto 不会把该数据源写入 buffer，抓出来是空 trace）。
    需要内存/冷启动场景的完整配置请用 build_memory_trace_config()。
    """
    if duration_ms <= 0:
        raise ValueError("duration_ms 必须 > 0")
    if buffer_size_kb <= 0:
        raise ValueError("buffer_size_kb 必须 > 0")

    sources: List[str] = (
        list(data_sources) if data_sources is not None else list(DEFAULT_DATA_SOURCES)
    )
    if not sources:
        raise ValueError("data_sources 不能为空")

    lines = [
        "buffers {",
        f"  size_kb: {buffer_size_kb}",
        "  fill_policy: RING_BUFFER",
        "}",
        f"duration_ms: {duration_ms}",
    ]
    for name in sources:
        lines.extend(
            [
                "data_sources {",
                "  config {",
                f'    name: "{name}"',
                "    target_buffer: 0",
                "  }",
                "}",
            ]
        )
    return "\n".join(lines) + "\n"


def build_memory_trace_config(
    duration_ms: int = 10_000,
    buffer_size_kb: int = 32 * 1024,
    app_packages: Sequence[str] = (),
    ftrace_buffer_size_kb: int = 16 * 1024,
    drain_period_ms: int = 250,
    meminfo_period_ms: int = 1000,
    vmstat_period_ms: int = 1000,
    proc_stats_period_ms: int = 1000,
    ftrace_events: Sequence[str] = DEFAULT_FTRACE_EVENTS,
    atrace_categories: Sequence[str] = DEFAULT_ATRACE_CATEGORIES,
    meminfo_counters: Sequence[str] = DEFAULT_MEMINFO_COUNTERS,
    vmstat_counters: Sequence[str] = DEFAULT_VMSTAT_COUNTERS,
) -> str:
    """生成内存 / 冷启动场景的详细 TraceConfig（pbtxt）。

    - `app_packages`：要抓 atrace 标记的 App 包名（`atrace_apps`）；为空则不输出该项
      （Android 12+ 默认只采系统进程的 atrace 标记，不加目标包名会看不到 App 的 bindApplication 等切片）；
    - 所有数据源共用 `target_buffer: 0`（第 0 个 buffer，`RING_BUFFER`）；
    - 任一数值参数 <= 0、或事件/分类/计数器列表为空、或 `app_packages` 含空字符串时抛 ValueError。
    """
    if duration_ms <= 0:
        raise ValueError("duration_ms 必须 > 0")
    if buffer_size_kb <= 0:
        raise ValueError("buffer_size_kb 必须 > 0")
    if ftrace_buffer_size_kb <= 0:
        raise ValueError("ftrace_buffer_size_kb 必须 > 0")
    for label, value in (
        ("drain_period_ms", drain_period_ms),
        ("meminfo_period_ms", meminfo_period_ms),
        ("vmstat_period_ms", vmstat_period_ms),
        ("proc_stats_period_ms", proc_stats_period_ms),
    ):
        if value <= 0:
            raise ValueError(f"{label} 必须 > 0")
    for label, seq in (
        ("ftrace_events", ftrace_events),
        ("atrace_categories", atrace_categories),
        ("meminfo_counters", meminfo_counters),
        ("vmstat_counters", vmstat_counters),
    ):
        if not list(seq):
            raise ValueError(f"{label} 不能为空")
    packages: List[str] = []
    for p in app_packages:
        if p is None or not p.strip():
            raise ValueError("app_packages 不能包含空字符串")
        packages.append(p.strip())

    lines = [
        "buffers {",
        f"  size_kb: {buffer_size_kb}",
        "  fill_policy: RING_BUFFER",
        "}",
        f"duration_ms: {duration_ms}",
        "flush_period_ms: 5000",
        "",
        "data_sources {",
        "  config {",
        '    name: "linux.ftrace"',
        "    target_buffer: 0",
        "    ftrace_config {",
    ]
    for event in ftrace_events:
        lines.append(f'      ftrace_events: "{event}"')
    for category in atrace_categories:
        lines.append(f'      atrace_categories: "{category}"')
    for package in packages:
        lines.append(f'      atrace_apps: "{package}"')
    lines.extend(
        [
            f"      buffer_size_kb: {ftrace_buffer_size_kb}",
            f"      drain_period_ms: {drain_period_ms}",
            "    }",
            "  }",
            "}",
            "",
            "data_sources {",
            "  config {",
            '    name: "linux.sys_stats"',
            "    target_buffer: 0",
            "    sys_stats_config {",
            f"      meminfo_period_ms: {meminfo_period_ms}",
        ]
    )
    for counter in meminfo_counters:
        lines.append(f"      meminfo_counters: {counter}")
    lines.append(f"      vmstat_period_ms: {vmstat_period_ms}")
    for counter in vmstat_counters:
        lines.append(f"      vmstat_counters: {counter}")
    lines.extend(
        [
            "    }",
            "  }",
            "}",
            "",
            "data_sources {",
            "  config {",
            '    name: "linux.proc_stats"',
            "    target_buffer: 0",
            "    proc_stats_config {",
            f"      stat_period_ms: {proc_stats_period_ms}",
            "    }",
            "  }",
            "}",
            "",
            "data_sources {",
            "  config {",
            '    name: "android.packages_list"',
            "    target_buffer: 0",
            "  }",
            "}",
        ]
    )
    return "\n".join(lines) + "\n"
