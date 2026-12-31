# 06 性能剖析：perfetto / systrace / simpleperf 与内存问题定位

> JD 能力点：熟练使用性能剖析工具定位内存/卡顿/冷启动问题。
> 对应代码验证：`code/python/sysperf/perfetto_config.py`（生成最小配置草稿 + 内存/冷启动详细配置）、`code/python/sysperf/ftrace_startup.py`（解析 ftrace 文本：切片、冷启动阶段拆解、runnable 等 CPU 时长）。

## 1. 工具家族与定位

| 工具 | 用途 | 什么时候用 |
| --- | --- | --- |
| `perfetto` | 系统级 trace（调度、内存、图形、Binder、App 启动） | 主力工具，官方推荐 |
| `systrace`（`atrace`） | 老一代 trace（perfetto 的前身，仍可用 `atrace` 打点） | 老环境/特殊场景 |
| `simpleperf` | CPU 采样（类似 Linux perf），火焰图 | CPU 热点 |
| `dumpsys meminfo` | 内存快照 | 内存分布与增长 |
| `am dumpheap` / Android Studio Profiler | Java 堆转储 | Java 泄漏 |
| `heapprofd`（perfetto 数据源） | native 堆分配追踪 | native 泄漏/内存抖动 |
| `mm_event`（ftrace） | 内核内存事件（缺页、回收、swap） | 内存压力与卡顿关联 |

## 2. perfetto 使用流程

### 2.1 抓 trace

```bash
# 命令行抓（推荐先掌握）
adb shell perfetto -o /data/misc/perfetto-traces/trace.pftrace -t 10s \
  -b 32mb sched freq idle am wm gfx view binder_driver hal dalvik mm_event

adb pull /data/misc/perfetto-traces/trace.pftrace .

# 抓完上传 https://ui.perfetto.dev 或用 trace_processor 分析
```

> 也可以用 config 文件（pbtxt），更精细地选择数据源与 buffer。`code/python/sysperf/perfetto_config.py` 会生成一个内存场景的配置草稿：包含一个 `buffers { size_kb / fill_policy: RING_BUFFER }`、`duration_ms`，每个 `data_sources` 项都带 `target_buffer: 0`（指向第 0 个 buffer，`target_buffer` 缺省时 perfetto 不会把该数据源的数据写进任何 buffer，抓出来是空 trace）。
>
> 合法数据源名示例：`linux.ftrace`、`linux.sys_stats`、`linux.proc_stats`、`linux.psitop`（PSI）、`android.java_hprof`、`android.packages_list`；写错名字（如 `java_heap`）在 trace_processor 侧会直接报 unknown data source 或静默无数据。

#### 2.1.1 详细配置：`build_memory_trace_config()`

最小草稿只有数据源名，真抓一轮内存/冷启动问题需要把每个数据源的关键参数展开。`perfetto_config.py` 的 `build_memory_trace_config(duration_ms, buffer_size_kb, app_packages, ...)` 生成下面 4 个数据源（都指向 `target_buffer: 0`，共用唯一的 `RING_BUFFER`）：

| 数据源 | 关键配置 | 抓什么 |
| --- | --- | --- |
| `linux.ftrace` | `ftrace_config { ftrace_events ... atrace_categories ... atrace_apps ... buffer_size_kb / drain_period_ms }` | 事件：`ftrace/print`（atrace 切片）、`sched/sched_switch`、`sched/sched_wakeup(_new)`、`sched/sched_process_exec/exit`、`power/cpu_frequency`、`power/cpu_idle`、`mm_event/mm_event_record`、`kmem/rss_stat`、`lowmemorykiller/lowmemory_kill`；atrace 分类：`am dalvik binder_driver sched freq idle gfx view wm hal` |
| `linux.sys_stats` | `sys_stats_config { meminfo_period_ms / meminfo_counters ... vmstat_period_ms / vmstat_counters ... }` | 周期采样 `/proc/meminfo`（`MEMINFO_MEM_AVAILABLE`、`MEMINFO_CACHED`、`MEMINFO_SWAP_FREE`、`MEMINFO_SLAB_*`、`MEMINFO_ANON_PAGES` 等）与 `/proc/vmstat`（`VMSTAT_PGSCAN_DIRECT`、`VMSTAT_PGSTEAL_DIRECT`、`VMSTAT_PGMAJFAULT`、`VMSTAT_PSWPIN`、`VMSTAT_PSWPOUT` 等），看内存曲线与回收/swap 活动 |
| `linux.proc_stats` | `proc_stats_config { stat_period_ms }` | 进程/线程状态周期采样（配合 ftrace 看进程数与状态） |
| `android.packages_list` | 无额外字段 | 包名 ↔ uid 映射，方便把 `am_proc_start` 等事件里的 uid 对上 App |

注意点：

- **`atrace_apps` 不能漏**：Android 12+ 默认只采系统进程的 atrace 标记，不把目标 App 包名写进 `atrace_apps`，trace 里就看不到 App 进程的 `bindApplication`、`activityStart`、`Choreographer#doFrame` 这些切片（只会看到 `system_server` 打的 `startProcess`）。
- `meminfo_counters` / `vmstat_counters` 是 **pbtxt 枚举值，不加引号**；`ftrace_events`、`atrace_categories`、`atrace_apps` 是字符串，要加双引号。
- 上面的枚举名和字段名依据 perfetto 公开 proto（`sys_stats_config.proto` 的 `MeminfoCounters`/`VmstatCounters`、`ftrace_config`）；不同 perfetto 版本可能增改枚举，**真机使用前先短时试抓**（把 `duration_ms` 改成 `1000` 跑一遍），报错就按设备上的 perfetto 版本核对字段名。
- 本仓库 CI 没有 perfetto 二进制，`tests/test_perfetto_config.py` 只做结构自检（数据源个数、`target_buffer: 0` 数量、花括号配平、关键字段存在）。

真机用法示例：

```bash
# 1) 生成配置（本地 Python，把 com.example.app 换成目标包名）
python -c "from sysperf.perfetto_config import build_memory_trace_config as b; open('mem_trace.pbtxt','w').write(b(app_packages=['com.example.app']))"
# 2) 推到设备并抓取（--txt 表示输入是 pbtxt 文本配置）
adb push mem_trace.pbtxt /data/misc/perfetto-configs/mem_trace.pbtxt
adb shell perfetto --txt -c /data/misc/perfetto-configs/mem_trace.pbtxt -o /data/misc/perfetto-traces/mem.pftrace
adb pull /data/misc/perfetto-traces/mem.pftrace .
# 3) 上传 https://ui.perfetto.dev 分析；命令行可用 trace_processor / traceconv 做汇总
```

### 2.2 数据源（datasource）怎么选

| 问题 | 需要的数据源 / ftrace 事件 |
| --- | --- |
| 卡顿 / 掉帧 | `sched`、`freq`、`gfx`、`view`、`SurfaceFlinger`、`am` |
| 冷启动慢 | `am`、`dalvik`、`binder_driver`、`sched`、`mm_event` |
| Binder 耗时 | `binder_driver` |
| 内存压力/回收 | `mm_event`、`kmem`（部分事件）、`ps`（进程状态） |
| Java 堆 / GC | `dalvik`（GC、锁、类加载）、`android.java_hprof`（Java 堆 dump 数据源，配合 heapprofd 配置使用；`java_heap` 不是合法数据源名） |
| native 堆 | `heapprofd`（单独配置） |

### 2.3 分析三板斧

1. **看时间线**：主线程（UI Thread）有没有长耗时任务、掉帧；
2. **看调度**：进程被抢占/等 CPU 的时间（Running vs Runnable）、`sched_blocked_reason`；
3. **看内存**：`mm_event` 里的 `mm_event_begin/end`（direct reclaim、page fault）、swap in/out 事件、GC。

## 3. 冷启动分析标准步骤

```bash
# 1) 清后台/杀进程，确保是真的冷启动
adb shell am force-stop <pkg>

# 2) 用 -W 看总耗时
adb shell am start -W -n <pkg>/<Activity>

# 3) 抓 trace
adb shell perfetto -o /data/misc/perfetto-traces/startup.pftrace -t 5s -b 32mb \
  sched freq idle am dalvik binder_driver mm_event gfx view
```

`am start -W` 输出里的关键字段：`TotalTime`、`WaitTime`、`Status`。注意它是"从 AMS 发起请求到首帧"的粗粒度值，细粒度要看 trace 里 `startup` 相关的 slice。

> Android 12+ 还提供 `ApplicationStartInfo`（`ActivityManager.getMyApplicationStartInfo()`）等 API 获取启动耗时/类型，App 侧可以先了解，系统侧对应 startup 相关 trace 事件。

### 3.1 把 ftrace 文本拆成冷启动阶段（`code/python/sysperf/ftrace_startup.py`）

UI 上看 trace 是"人眼看"，面试/报告里要给出**可复现的量化拆解**，就要能把 trace 文本变成数字。内核 `tracing/trace` 文件（或 `atrace -o` 导出的文本）每行格式：

```
<task>-<pid> [<cpu>] <flags> <sec>.<usec>: <event>: <body>
   app_process-1234    [001] .... 1000.030000: tracing_mark_write: B|1234|bindApplication
   app_process-1234    [001] .... 1000.070000: tracing_mark_write: E|1234
   app_process-1234    [001] d..2 1000.040000: sched_switch: prev_comm=app_process prev_pid=1234 prev_prio=100 prev_state=R ==> next_comm=surfaceflinger next_pid=500 next_prio=97
```

- `#` 开头的注释行、空行、环形 buffer 截断的残行直接跳过；
- 时间戳转成**整数微秒**再算差值，避免浮点误差（trace 里 6 位小数）；
- atrace 切片就是 `tracing_mark_write` 事件的 body：

| body 形式 | 含义 |
| --- | --- |
| `B\|pid\|name[\|value]` | begin：开始一个切片 |
| `E\|pid[\|name]` | end：结束最近一个未闭合切片（同一线程内 LIFO 配对） |
| `S\|pid\|name` / `F\|pid` | async begin / end（跨线程） |
| `C\|pid\|name\|value` | counter（只记数值，不产生切片） |

`ftrace_startup.py` 提供四个层次的能力：

1. `parse_ftrace_line` / `parse_ftrace_text`：文本 → `FtraceEvent(ts_us, cpu, pid, task, name, body)`；任务名含 `-`、`:`（如 `Binder:123_2`）也能正确切出 pid。
2. `parse_tracing_mark` + `build_slices`：B/E（及 S/F）按写标记的线程 id 分栈配对成 `TraceSlice(name, pid, start_us, end_us)`；没配对 `E` 的 `B`、野 `E` 直接丢弃，不产出半截切片。
3. `summarize_startup(slices, pid=...)`：把切片按冷启动阶段归并，给出每阶段起点、时长、出现次数，以及从最早阶段起点到最晚阶段终点的总跨度。默认阶段表（AOSP `Trace.traceBegin` 常用标签，**不同 Android 版本可能有增删或带后缀**，可用 `stages=` 覆盖；匹配规则是「完全相同 / 标签+空格 / 标签+冒号」，所以 `Choreographer#doFrame 12` 能匹配 `Choreographer#doFrame`）：

| 阶段名 | 匹配 slice | 发生在 | 说明 |
| --- | --- | --- | --- |
| `start_process` | `startProcess` | `system_server`（AMS） | 创建进程（fork/zygote、bindApplication 之前） |
| `bind_application` | `bindApplication` | App 进程主线程 | `ActivityThread.handleBindApplication`：初始化、Application.onCreate |
| `activity_start` | `activityStart` / `activityRestart` | App 进程主线程 | `handleLaunchActivity` → `performLaunchActivity`（Activity.onCreate/onStart） |
| `activity_resume` | `activityResume` | App 进程主线程 | `handleResumeActivity`（onResume、首帧测量布局之前） |
| `first_frame` | `Choreographer#doFrame` | App 进程主线程 | 首帧 doFrame（measure/layout/draw + 提交） |

用法与输出（数据来自 `code/python/tests/fixtures/startup_trace.txt` 的合成冷启动 trace）：

```python
from sysperf.ftrace_startup import parse_ftrace_text, build_slices, summarize_startup

events = parse_ftrace_text(open("trace.txt", encoding="utf-8").read())
breakdown = summarize_startup(build_slices(events))      # 加 pid=1234 只看 App 进程
print(breakdown.to_text())
# startup breakdown: total=120.000ms
#   start_process      slice='startProcess' start=+0.000ms dur=11.000ms count=1
#   bind_application   slice='bindApplication' start=+29.000ms dur=40.000ms count=1
#   activity_start     slice='activityStart' start=+74.000ms dur=15.000ms count=1
#   activity_resume    slice='activityResume' start=+91.000ms dur=8.000ms count=1
#   first_frame        slice='Choreographer#doFrame 12' start=+104.000ms dur=16.000ms count=1
```

怎么读：阶段之间的**空隙**（如 `startProcess` 结束 12ms → `bindApplication` 开始 30ms 之间的 18ms）就是进程启动/调度等待的"黑区"，配合下面 3.2 的 runnable 统计和 `sched_switch` 可以判断是等 CPU 还是等 IO/lock。

### 3.2 等 CPU（runnable）时长：冷启动慢不一定是代码慢

`compute_runnable_delay(events, pid)` 统计某个线程**已就绪但没拿到 CPU** 的时间：

- 起点：`sched_wakeup` / `sched_wakeup_new`（`pid=<目标>`）把它唤醒的时刻，或 `sched_switch` 中 `prev_pid == pid` 且 `prev_state` 为可运行态（`R`、`R+`，老内核位掩码 `0`）——表示是被抢占而不是主动睡眠；
- 终点：下一次 `sched_switch` 的 `next_pid == pid`；
- 到 trace 结束还没等到 CPU 的那一段不算（避免把截断算成超长延迟）。

在合成 fixture 里，App 主线程有 2 次等 CPU：一次是 `sched_wakeup` 后等 8ms 才上 CPU，一次是运行中被 `surfaceflinger` 抢占后等 5ms 回来 → `count=2, total=13ms, max=8ms`。

**面试怎么用**：冷启动 `am start -W` 慢，先看 trace 里主线程的 slice（执行时长）和 runnable 延迟（等 CPU 时长）的占比——如果 `bindApplication` 只有 10ms 但唤醒后等了 40ms 才上 CPU，瓶颈在调度/后台负载而不在 App 代码，优化方向是 CPU 亲和、后台冻结、提升启动线程优先级；如果 slice 本身很长，再往 IO、类加载、锁竞争里查。注意区分 `sched_switch` 的 `prev_state` 为 `D`（不可中断睡眠，通常在等 IO）的情况，那属于 blocked 而不是 runnable。

## 4. 内存抖动/泄漏定位

### 4.1 App 层（你在 App 开发里熟悉的）

- Android Studio Memory Profiler、`LeakCanary`；
- `dumpsys meminfo <pkg>` 里 Java Heap / Native Heap / Graphics / Stack / Code 的分类；
- 反复进入退出页面看 `Native Heap`/`Java Heap` 是否单调上升。

### 4.2 系统层

- `perfetto` 开启 `dalvik` 数据源 + 抓 GC/alloc 事件；
- `heapprofd`（本地/production 可用配置）抓 native 分配调用栈；
- 结合 `mm_event` 看缺页、reclaim 与前台卡顿的时间对齐关系。

> 一个实用套路：**"内存增长是果，分配是原因"**。先确定增长的是哪类内存（Java/Native/Graphics/Ashmem），再对应到 profiler 工具。

## 5. 面试重点问题

1. 冷启动慢，你怎么用 perfetto 拆阶段？
2. 卡顿是由内存回收引起的还是 CPU 不够？怎么区分？
3. `sched_blocked_reason` 能看到什么？
4. `mm_event` 里哪些事件能直接说明系统正在 direct reclaim？
5. 你怎么给一个"内存泄漏"做线上监控与复现？
6. 冷启动 trace 里主线程长时间处于 Runnable 说明什么？和 `prev_state=D` 的 blocked 怎么区分？（见 3.2）
7. 抓冷启动 trace 时为什么要把 App 包名加进 `atrace_apps`？（Android 12+ 默认只采系统进程的 atrace 标记）

## 6. 自查清单

- [ ] 能独立抓一次 perfetto trace 并在 UI 上找到 UI 线程
- [ ] 能说出冷启动耗时拆解的关键 slice（`startProcess` / `bindApplication` / `activityStart` / `activityResume` / `Choreographer#doFrame`）
- [ ] 能写出一份带 `ftrace_config` 与 `sys_stats_config` 的详细 pbtxt，并说清 `target_buffer`、`atrace_apps` 的作用
- [ ] 能读懂 `dumpsys meminfo` 的分类（Java/Native/Graphics/Code/Stack）
- [ ] 能定位一次由 direct reclaim 导致的卡顿
- [ ] 会用 `am start -W` 做基线对比
- [ ] 能用 `ftrace_startup.py` 把 ftrace 文本拆成各阶段耗时，并区分 slice 执行时长与 runnable 等 CPU 时长
