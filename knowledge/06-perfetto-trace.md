# 06 性能剖析：perfetto / systrace / simpleperf 与内存问题定位

> JD 能力点：熟练使用性能剖析工具定位内存/卡顿/冷启动问题。
> 对应代码验证：`code/python/sysperf/perfetto_config.py`（生成 trace 配置草稿）。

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

## 6. 自查清单

- [ ] 能独立抓一次 perfetto trace 并在 UI 上找到 UI 线程
- [ ] 能说出冷启动耗时拆解的关键 slice
- [ ] 能读懂 `dumpsys meminfo` 的分类（Java/Native/Graphics/Code/Stack）
- [ ] 能定位一次由 direct reclaim 导致的卡顿
- [ ] 会用 `am start -W` 做基线对比
