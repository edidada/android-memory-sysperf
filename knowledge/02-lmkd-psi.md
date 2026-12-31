# 02 LMKD 与 PSI：系统内存压力的"裁判"

> JD 能力点：深度修改与定制 LMKD 策略、理解 oom_adj、内存压力感知（PSI）。
> 对应代码验证：`code/python/sysperf/lmkd.py`（策略模型）+ `code/c/psi_parse.c`（PSI 文本解析）。

## 1. lmkd 是什么

- 位置：`system/memory/lmkd/`，是个 native userspace daemon（C 实现）。
- 历史：Linux 4.12 之后，内核态的 `lowmemorykiller` 驱动被移除，改由用户态 `lmkd` 负责监控内存压力并杀进程。
- 目标：内存压力高时，按"最不重要优先"杀掉进程，保证系统还能流畅运行。
- 与 AMS 的关系：AMS 会把进程列表和 `oom_score_adj` 通过 socket 同步给 lmkd（`lmkd` 客户端在 Framework 侧），lmkd 据此选 victim。

> 官方文档：<https://source.android.com/docs/core/perf/lmkd>
> 源码 README（属性列表）：<https://android.googlesource.com/platform/system/memory/lmkd/+/master/README.md>

## 2. 两种决策模式

### 2.1 老模式：基于内存水位 / vmpressure

`ro.lmk.use_minfree_levels=true` 时，使用"空闲内存 + file cache 阈值"（类似内核 driver 的 minfree）决定杀不杀。适用于没有 PSI 的老内核（< 4.9 等）。

### 2.2 新模式：基于 PSI（Android 10+，主流）

PSI = Pressure Stall Information，内核通过 `/proc/pressure/memory` 输出"因为内存不足而被阻塞的时间占比"。

```
some avg10=1.23 avg60=0.45 avg300=0.10 total=12345678
full avg10=0.00 avg60=0.00 avg300=0.00 total=0
```

- `some`：至少有一个任务因为内存被阻塞的时间占比；
- `full`：所有非 idle 任务都因为内存被阻塞的时间占比；
- `avg10/60/300`：最近 10s / 60s / 300s 的平均值（单位是百分比）；
- `total`：累计微秒数。

lmkd 会通过 PSI monitor（`open("/proc/pressure/memory")` + `POLLPRI` 事件）订阅阈值事件：内核只在达到阈值时唤醒 lmkd，避免轮询开销。

## 3. 关键属性（来自 lmkd README，按你的 Android 版本核对）

| 属性 | 作用 | 默认值 |
| --- | --- | --- |
| `ro.config.low_ram` | 低内存设备还是高性能设备 | false |
| `ro.lmk.use_minfree_levels` | 用 minfree 水位模式 | false |
| `ro.lmk.low` / `medium` / `critical` | 各压力等级下允许被杀的最小 oom_adj_score | 1001（关闭）/ 800 / 0 |
| `ro.lmk.critical_upgrade` | 允许升级到 critical | false |
| `ro.lmk.upgrade_pressure` / `downgrade_pressure` | 基于 swap 压力升级/降级阈值 | 100（禁用） |
| `ro.lmk.kill_heaviest_task` | 杀最重的可杀进程（最优）还是随便一个可杀进程（最快） | false |
| `ro.lmk.kill_timeout_ms` | 两次 kill 之间的冷却时间 | 100 |
| `ro.lmk.swap_free_low_percentage` | swap 余量低于此比例视为 swap 不足 | 10 |
| `ro.lmk.thrashing_limit` | refault 比例阈值（抖动判断） | low-RAM 30 / 高端 100 |
| `ro.lmk.thrashing_limit_decay` | 抖动阈值衰减 | low-RAM 50 / 高端 10 |
| `ro.lmk.psi_partial_stall_ms` | 触发 low 通知的 **partial stall**（对应 `some`）阈值；在 lmkd 内部压力等级里对应 **MEDIUM** | low-RAM 200 / 高端 70 |
| `ro.lmk.psi_complete_stall_ms` | 触发 critical 通知的 **complete stall**（对应 `full`）阈值，对应内部压力等级 **CRITICAL** | 700 |
| `ro.lmk.pressure_after_kill_min_score` | kill 后仍不足时阻止继续杀关键进程的最小 score | 0 |
| `ro.lmk.direct_reclaim_threshold_ms` | 判定卡在 direct reclaim 的时长阈值 | 0（禁用） |
| `ro.lmk.swap_compression_ratio` | 估算可换出数据时的压缩比 | 1 |
| `ro.lmk.lowmem_min_oom_score` | 内存极低时选 victim 的最小 oom_score_adj | 701 |

lmkd 还会写出：`sys.lmk.minfree_levels`、`sys.lmk.reportkills`。

## 4. 一次 kill 的完整链路（理解版）

```
内存压力升高
  → 内核 PSI 水位越过 monitor 阈值（POLLPRI 唤醒 lmkd）
  → lmkd 读 /proc/pressure/memory、/proc/meminfo、/proc/vmstat（thrashing/refault）
  → 判断当前压力等级：LOW / MEDIUM / CRITICAL（并考虑 swap 余量、thrashing）
  → 在已注册进程（带 oom_score_adj）中选 victim
      · 过滤 oom_score_adj < 当前等级的阈值
      · kill_heaviest_task=true 时优先分数高且 RSS 大的
      · 冷却窗口内不重复杀
  → kill(pid, SIGKILL)
  → 通过 event log 上报 am_kill（AMS 侧收到进程死亡，清理 ProcessRecord）
```

**日志格式**（不同版本略有差异，用真实日志校准）：

- lmkd 主日志：`Kill 'com.example' (1234), uid 10123, oom_adj 950 to free 51234kB`
- events 日志（现代 AOSP 为 5 元组）：`am_kill: [0,1234,com.example,950,empty]`（字段：user, pid, process name, oom_score_adj, reason）；旧版为 4 元组 `am_kill: [0,1234,950,empty]`（无进程名）

本仓库 `scripts/parse_lmkd.py`（解析逻辑在 `code/python/sysperf/lmkd_log.py`）同时兼容以上格式，详见 `knowledge/11-dumpsys-meminfo-and-lmkd-log.md`。

### 4.1 教学模型与真实 lmkd 的边界（`code/python/sysperf/lmkd.py`）

`decide_kill_level` / `select_victim` 是把 lmkd.cpp 的决策思路简化成可单测的规则，使用时必须知道简化点：

- **压力等级同时看 some 与 full**：`some` 高说明"有任务在等内存"，`full` 高才是"所有非 idle 任务都被内存阻塞"（complete stall）。真实 lmkd 的 critical 通知（`ro.lmk.psi_complete_stall_ms`，默认 700ms）主要依据 complete stall；模型里新增 `psi_full_avg10` 参数：`full avg10 >= psi_full_critical`（默认 40）直接判 CRITICAL，`full >= psi_medium`（40）至少 MEDIUM，避免"some 很低但系统已经卡死"被判成 NONE；
- **不完整数据不默认可杀**：`select_victim` 遇到缺少 `oom_score_adj` 的条目直接跳过（修复前用 `p.get("oom_score_adj", 0)`，缺字段会被当成 0 分可杀进程，防御性差）；`oom_score_adj < 0` 仍视为系统关键进程不可杀；
- **同分排序约定**：`kill_heaviest=True` 时 key 为 `(adj, rss_kb, pid)`（同分取更重、再同取大 pid）；`kill_heaviest=False` 时 key 为 `(adj, -pid)`（同分取小 pid，结果确定）。

真实 lmkd 还会考虑：PSI monitor 的 `POLLPRI` 事件唤醒、`ro.lmk.swap_free_low_percentage`、thrashing/refault 比例、`ro.lmk.kill_timeout_ms` 冷却、`ro.lmk.upgrade_pressure` 升降级等（见上文属性表）。模型没有覆盖这些，面试时要主动说明边界。

另：PSI 读数随时间怎么涨落（direct reclaim 推高 some、连续 direct 才推高 full、ok 步指数衰减、kill 后折扣释放）由 `code/python/sysperf/psi_dynamics.py` 的教学动态模型表达，并被 `reclaim_sim.py` 的 `SimConfig.psi` 开关接入杀进程判定；规则、走查与 what-if 见 `knowledge/12-end-to-end-reclaim-simulation.md` 第 7 节。

### 4.2 C 解析器（`code/c/psi_parse.c`）的输入健壮性

lmkd 是 C 实现，面试官常追问"你的解析代码遇到脏输入会怎样"。本仓库的 C 解析器按下列约定编写并由 `test_psi_parse.c` 断言：

| 边界情况 | 约定 |
| --- | --- |
| `out == NULL` / `text == NULL` | 返回 0，不解引用空指针 |
| 调用方未 `memset` 的脏缓冲区 | `parse_psi_text` 入口自动 `memset(out, 0, sizeof(*out))` |
| `total=100abc` 这类数字后粘连垃圾 | 用 `sscanf(... "%llu %n")` 记录消费位置，剩余非空白则整行拒绝（`%n` 命中时也计入返回值，故判断 `matched < 5`） |
| 行尾空格 / `\r\n` | 视为合法空白 |
| 行长度 ≥ 256 字节 | 跳过该行，不截断解析 |

`psi_monitor.c` 的命令行阈值解析同样收紧：用 `strtod` + `endptr` 严格校验（拒绝 `abc`、`10x`、负数和溢出，返回码 2），**允许阈值 0.0**（`has_threshold` 标志区分"没传阈值"与"阈值=0"）；返回码约定：0=OK，1=PRESSURE，2=参数/文件/解析错误。

## 5. PSI 读数的正确解读

- `some` 高但 `full` 低：有部分任务在等内存，说明**有过回收压力但系统还能转**；
- `full` 高：整个系统在等内存，已经卡到所有任务都在 stall；
- 用 `avg10` 判断"最近是否紧张"，用 `total` 做差值得到"这段时间内累计 stall"；
- PSI 是**压力指标不是使用率指标**，内存利用率高但 PSI 低 = 健康；反过来 PSI 高说明已经影响体验。

## 6. 和 App 开发的关系

- App 的 `onTrimMemory(TRIM_MEMORY_RUNNING_LOW/CRITICAL)` 正是系统内存紧张时 AMS 下发的提醒；
- 后台进程被杀，几乎都是 LMKD 依据 `oom_score_adj` 决策的结果；
- 想让你的 App 不容易被杀：**提升 adj**（前台服务/可见 Activity/绑定关系），而不是应用层"保活黑科技"；
- 反过来，从治理角度：某些"保活"造成的内存常驻，就是系统性能团队要治理的对象。

## 7. 面试重点问题

1. lmkd 在 Android 11 之后基于 PSI 的 kill 策略和老版本基于水位有什么区别？
2. `ro.lmk.low/medium/critical` 的语义是什么？为什么 `low` 默认是 1001（禁用）？
3. `kill_heaviest_task` 开与不开的权衡是什么？
4. 怎么证明一次 kill 是 LMKD 干的而不是内核 OOM killer？
5. 内存压力大时，为什么 `some` 比 `full` 更早触发？

## 8. 自查清单

- [ ] 能在真机上 `cat /proc/pressure/memory` 并解释四个字段
- [ ] 能读懂 `lmkd` 日志，找到被杀的进程、分数、原因
- [ ] 能说清 `ro.lmk.*` 中至少 5 个属性作用
- [ ] 能用 `scripts/parse_lmkd.py` 统计出 kill 热点进程
- [ ] 读过 `system/memory/lmkd/lmkd.cpp` 的 `init_psi_monitors()` 与 victim 选择逻辑
