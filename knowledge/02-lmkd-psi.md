# 02 LMKD 与 PSI：系统内存压力的"裁判"

> JD 能力点：深度修改与定制 LMKD 策略、理解 oom_adj、内存压力感知（PSI）。
> 对应代码验证：`code/python/sysperf/lmkd.py` + `code/python/sysperf/lmkd_policy.py`（策略模型）+ `code/c/psi_parse.c`（PSI 文本解析）。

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

真实 lmkd 还会考虑：PSI monitor 的 `POLLPRI` 事件唤醒、`ro.lmk.swap_free_low_percentage`、thrashing/refault 比例、`ro.lmk.kill_timeout_ms` 冷却、`ro.lmk.upgrade_pressure` 升降级等（见上文属性表）。`lmkd.py` 本身没有覆盖这些；其中 PSI 等级滞回、swap 余量、thrashing（pgscan/pgsteal）与 kill_timeout 冷却已在 `code/python/sysperf/lmkd_policy.py`（`LmkdStrategy`）里做成了状态机模型，见 4.3 节——它同样是教学简化，面试时要主动说明边界。`LmkdStrategy` 也已接入 `reclaim_sim.py` 的策略模式（`SimConfig.lmkd` + `SimConfig.swap_total_kb`，一次 poll 最多杀一个进程、PSI 由 `SimConfig.psi` 提供；`MemorySample` 的 `mem_available_kb / mem_total_kb / direct_reclaim_ms` 运行时输入也已由仿真传入，见第 7.5 节），端到端走查与 what-if 见 `knowledge/12-end-to-end-reclaim-simulation.md` 第 7.3、7.5 节。

另：PSI 读数随时间怎么涨落（direct reclaim 推高 some、连续 direct 才推高 full、ok 步指数衰减、kill 后折扣释放）由 `code/python/sysperf/psi_dynamics.py` 的教学动态模型表达，并被 `reclaim_sim.py` 的 `SimConfig.psi` 开关接入杀进程判定；规则、走查与 what-if 见 `knowledge/12-end-to-end-reclaim-simulation.md` 第 7 节。同一模块里的 `PsiBackpressureConfig` / `PsiBackpressure` 给 `reclaim_sim.py` 提供 PSI 反压回收开关（`SimConfig.psi_backpressure`）：some/full 达阈值且空闲低于 `low + target_margin_kb` 时提前回收/换出，打断连续 direct 让 full 起不来，走查见第 7.4 节。反压换出不是免费的：`PsiBackpressureConfig` 的 `swap_cost_some_per_mb`（每 MB 换出额外推高多少 some 点，经 `PsiDynamics.add_some` 叠加并封顶）与 `compress_ms_per_mb`（每 MB 压缩耗时 ms，累计到 `backpressure_compress_ms`）可选建模换出代价，默认 0.0 保持旧行为，走查与差距见 knowledge/12 第 7.9 节。`code/python/sysperf/swap_cost.py` 的 `SwapCostConfig` / `SwapCostModel`（经 `SimConfig.swap_cost` 接入）把同一代价推广到全部换出：`scope="all"` 时常规 kswapd/direct 换出与反压换出一起计压缩耗时（`swap_compress_ms`）与 some 增量（`swap_cost_some`），`scope="backpressure"` 等价旧口径；代价-收益联合扫描预设（`some_threshold × swap_cost_some_per_mb` + 帕累托前沿）见 `code/python/sysperf/cost_benefit.py`，走查与基准见 knowledge/12 第 7.10 节。`lmkd_whatif` 的扫描轴已扩展到 `sim.<SimConfig 标量字段>`（`zram_limit_kb / compress_ratio / low_watermark_kb` 等 11 个字段），并新增三轴交叉表 `pivot3` 与多指标 min–max 加权评分 `score`（走查 H：zram 上限 20 kB 卡死换出量、压缩比 4.0 比 2.0 少换出近一半），见 knowledge/12 第 7.11 节。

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

### 4.3 高级策略模型（`code/python/sysperf/lmkd_policy.py`）：滞回、thrashing、swap 余量、kill_timeout

`lmkd.decide_kill_level` 是纯阈值函数（一次输入 → 一个等级，不记历史）。真实 lmkd 的 `mp_event_common` 还会记住状态：压力等级会滞回、用 vmstat 判断文件页是否在“抖动”、看 swap 余量、两次 kill 之间有冷却、每个等级有不同的 `oom_score_adj` 门槛。`lmkd_policy.LmkdStrategy` 把这几条做成可单测的状态机：

`decide(MemorySample(now_ms, psi_some_avg10, psi_full_avg10, swap_total_kb, swap_free_kb, pgscan, pgsteal), processes) -> LmkdReclaimDecision`

#### 规则表（配置 → 行为）

| `LmkdConfig` 字段 | 对应的 `ro.lmk.*`（参考） | 默认值 | 模型里的含义 |
| --- | --- | --- | --- |
| `psi_partial_stall_ms` | `ro.lmk.psi_partial_stall_ms` | 70（低内存 200） | some stall ≥ 该值 → MEDIUM；`stall_ms = avg10 × 10` |
| `psi_complete_stall_ms` | `ro.lmk.psi_complete_stall_ms` | 700 | full stall ≥ 该值 → CRITICAL |
| `critical_upgrade` | `ro.lmk.critical_upgrade` | False | 为 True 时 MEDIUM 可凭 some 压力升级到 CRITICAL |
| `upgrade_pressure` | `ro.lmk.upgrade_pressure` | 100 | 升级阈值 = complete × 该百分比（100 = 要求 some 自身达到 complete 阈值） |
| `downgrade_pressure` | `ro.lmk.downgrade_pressure` | 100 | 降级滞回比例（100 = 无滞回）；跌破“入口阈值 × 比例”才降级 |
| `swap_free_low_percentage` | `ro.lmk.swap_free_low_percentage` | 10 | 可换出量 `swappable_kb` 低于 `swap_total_kb × 该值%` → `swap_low`（见 4.5） |
| `thrashing_limit` | `ro.lmk.thrashing_limit` | 100（低内存 30） | 抖动阈值基线：`100 × (scan - steal) / max(steal, 1)` 超过它才算抖动 |
| `thrashing_limit_decay` | `ro.lmk.thrashing_limit_decay` | 10（低内存 50） | 每轮调整步长（占基线 %），同时就是衰减地板 |
| `kill_timeout_ms` | `ro.lmk.kill_timeout_ms` | 100 | 两次 kill 的最小间隔 |
| `medium_adj` / `critical_adj` | `ro.lmk.medium` / `ro.lmk.critical` | 800 / 0 | 各等级允许被杀的最小 `oom_score_adj` |
| `low_adj` | `ro.lmk.low` | 1001 | LOW 等级（仅 `use_minfree_levels=True` 时可达）允许被杀的最小 `oom_score_adj`；1001 = 禁用 |
| `use_minfree_levels` | `ro.lmk.use_minfree_levels` | False | True 时改用 `lmkd.decide_kill_level` 的「可用内存比例 + PSI」门槛定级（可得 LOW，无滞回）；要求 `MemorySample.mem_total_kb > 0` |
| `direct_reclaim_threshold_ms` | `ro.lmk.direct_reclaim_threshold_ms` | 0（禁用） | `direct_reclaim_ms ≥ 该值` → `direct_reclaim_stuck`：跳过 `reclaim_effective` 门槛（不改等级） |
| `pressure_after_kill_min_score` | `ro.lmk.pressure_after_kill_min_score` | 0（禁用） | 上一轮刚杀过时，本轮候选门槛至少抬到该值；只作用于紧邻一轮 poll |
| `swap_compression_ratio` | `ro.lmk.swap_compression_ratio` | 1.0 | 可换出原始数据量 `swappable_kb = int(swap_free_kb × ratio)`；0 = 忽略余量、按 `swap_total_kb` 全量可用 |
| `lowmem_min_oom_score` | `ro.lmk.lowmem_min_oom_score` | 701 | 内存极低（MemAvailable ≤ 总内存 2%，常量 `LOWMEM_AVAILABLE_MAX_PCT`）时兜底门槛，不看 PSI 等级；≤ 1000 才启用（1001 = 禁用），合法范围 [201, 1001] |
| `kill_heaviest_task` | `ro.lmk.kill_heaviest_task` | False | 同分时是否优先杀 RSS 最大的（复用 `lmkd.select_victim`） |

`LmkdConfig.for_low_ram()` 给出低内存预设（partial 200 / thrashing_limit 30 / decay 50），对应第 3 节属性表的 low-RAM 列；其余 15 个字段沿用默认值（包括 4.5 的 6 个新字段，fixture A 里的取值就是默认值）。默认值下 `downgrade_pressure=100`、`upgrade_pressure=100`、`critical_upgrade=False`，即“无滞回、some 不能单独升 critical”；`low_adj=1001`、`use_minfree_levels=False`、`direct_reclaim_threshold_ms=0`、`pressure_after_kill_min_score=0`、`swap_compression_ratio=1.0`、`lowmem_min_oom_score=701`，即新 6 个属性在默认配置下不改变 4.3 原有行为（`ratio=1` 时 `swappable_kb == swap_free_kb`，门槛与旧版 `swap_free_pct < swap_free_low_percentage` 等价）。

#### 每轮 `decide()` 的顺序

1. **校验样本**：PSI 在 [0, 100]、swap 不为负且 `free ≤ total`、`pgscan/pgsteal` 不为负、`mem_total_kb / mem_available_kb` 不为负且 `mem_available_kb ≤ mem_total_kb`、`direct_reclaim_ms` 不为负；非法抛 `ValueError`。
2. **抖动**：用本轮 `pgscan/pgsteal` 累计值减上一轮得到增量 `scan_d / steal_d`，`thrashing_pct = 100 × (scan_d - steal_d) / max(steal_d, 1)`（未回收页相对已回收页的比例，越大越差；阈值 100 表示“未回收 : 已回收 = 1 : 1 即回收率 50%”）。首次采样、计数器变小（重启/回绕）、`scan_d ≤ 0` 时记 0；`thrashing = thrashing_pct > 当前有效阈值`。
3. **swap**：`swap_free_pct = 100 × free / total`（原始余量，仅作展示）；门槛看**可换出原始数据量** `swappable_kb`：`swap_compression_ratio == 0` → `swappable_kb = swap_total_kb`（按 README 语义忽略余量、假设配置的 swap 全量可用），否则 `swappable_kb = int(swap_free_kb × swap_compression_ratio)`（向下取整；`ratio=1` 时与旧 `swap_free_pct` 判定等价）；`swap_low = swappable_kb < swap_total_kb × swap_free_low_percentage / 100`；设备没有 swap（`total == 0`）时记 `swap_free_pct = 100.0`、`swappable_kb = 0`、`swap_low = False`。
4. **等级**：`use_minfree_levels=True` 时不用滞回状态机，直接 `lmkd.decide_kill_level(mem_available_kb, mem_total_kb, psi_some_avg10, psi_full_avg10=psi_full_avg10)`：可用比例 ≤ 10% → LOW、≤ 5% → MEDIUM、≤ 2% → CRITICAL，PSI 门槛同时生效（`mem_total_kb ≤ 0` 抛 `ValueError`）。默认 `use_minfree_levels=False` 走原滞回：先按入口阈值算 enter（full ≥ complete 或升级条件满足 → CRITICAL；some ≥ partial → MEDIUM；否则 NONE）；`enter ≥ 上一轮等级` 立即升级；否则看降级滞回——上一轮 CRITICAL 时 `full ≥ complete × g`（或 `critical_upgrade` 且 `some ≥ t_up × g`）则保持，上一轮 MEDIUM 时 `some ≥ partial × g` 则保持，否则退回 enter。
5. **三个额外门槛开关**：`direct_reclaim_stuck = direct_reclaim_threshold_ms > 0 且 direct_reclaim_ms ≥ direct_reclaim_threshold_ms`（系统卡在 direct reclaim）；`lowmem = lowmem_min_oom_score ≤ 1000 且 mem_total_kb > 0 且 mem_available_kb × 100 ≤ mem_total_kb × 2.0`（内存极低，与 `decide_kill_level` 的 `critical_ratio` 同口径）；`pressure_after_kill = 上一轮 killed 且 pressure_after_kill_min_score > 0`（保护周期只作用于紧邻一轮 poll：无论这一轮是杀、冷却还是 `no_victim`，都会被消耗掉）。
6. **门槛（按顺序判定 reason）**：先算本轮门槛 `min_adj`：普通按等级 `min_adj_for_level`（LOW → `low_adj`、MEDIUM → `medium_adj`、CRITICAL → `critical_adj`、NONE 占位 `medium_adj`）；`lowmem` 时 `min_adj = max(critical_adj, lowmem_min_oom_score)`；`pressure_after_kill` 时再 `min_adj = max(min_adj, pressure_after_kill_min_score)`。判定：
   1. `lowmem` → 冷却中 `kill_timeout`；否则直接进入杀进程分支（不看 PSI 等级，level=NONE 也杀）；
   2. 否则等级 NONE → `no_pressure`；
   3. 否则等级低于 CRITICAL 且“不抖动、`swap_low` 为假、未 `direct_reclaim_stuck`” → `reclaim_effective`（内核回收/换出仍有效，不抢着杀）；
   4. 否则距上次 kill 不足 `kill_timeout_ms` → `kill_timeout`；
   5. 否则在 `oom_score_adj ≥ min_adj` 的进程里复用 `lmkd.select_victim` 选 victim：没有候选 → `no_victim`（`kill_allowed=True`），有 → `killed` 并记录 `last_kill_ms`、`kill_count += 1`、冷却归零。`killed` 后 `_after_kill_cycle=True`（下一轮 poll 处于保护周期）。CRITICAL 跳过抖动/swap/direct 门槛：complete stall 说明系统已经卡死，等内核回收来不及。
7. **调整抖动阈值（供下一轮用）**：等级 NONE（压力解除）→ 减一个步长，不低于地板（地板 = 步长 = 基线 × decay%）；本轮抖动命中 → 加一个步长，不超过基线。`LmkdReclaimDecision.thrashing_limit` 返回的是**本轮判定时使用的**阈值，`strategy.thrashing_limit` 才是调整后的下一轮阈值。`LmkdReclaimDecision` 另带 `swappable_kb / direct_reclaim_stuck / lowmem / pressure_after_kill` 四个诊断字段，方便看某一轮为什么被杀 / 没被杀。

#### 走查：默认配置下从 MEDIUM 到 kill 与冷却

| 轮次 | 输入 | 判定 |
| --- | --- | --- |
| 1 | now=0，some=6.9%（69ms），pgscan=pgsteal=1000 | NONE，`no_pressure`；首次采样无增量 → 抖动 0；判定阈值 100 → 衰减为 90 |
| 2 | now=10，some=10%（100ms），增量 scan=1000 / steal=500 | 抖动 `100×500/500 = 100.0 > 90` → True；MEDIUM；空进程表 → `no_victim`；阈值回升到 100 |
| 3 | now=20，some=10%，增量 scan=steal=1000 | 抖动 0 → `reclaim_effective`（先交给内核回收） |
| 4 | now=30，some=10%，增量 scan=100 / steal=0 | `100×100/max(0,1) = 10000.0` → 抖动，`kill_allowed=True` |
| 5 | now=40，full=70%（700ms），500 个进程 | CRITICAL 跳过抖动/swap 门槛；`adj ≥ 0` 里 `adj=999` 的进程被杀（`killed`） |
| 6 | now=90（距上次 kill 50ms < 100ms） | `kill_timeout`，`cooldown_remaining_ms=50` |
| 7 | now=140（距上次 kill 100ms） | 冷却结束，可再次 kill |

滞回示例（`downgrade_pressure=50`）：MEDIUM 入口 70ms、滞回门槛 35ms → some 从 100ms 掉到 50ms 时仍保持 MEDIUM，掉到 34ms 才回 NONE；CRITICAL 滞回门槛 `full ≥ 350ms`，full 从 750ms 掉到 400ms 仍保持 CRITICAL，掉到 300ms 才按 enter 退回 MEDIUM（若 `critical_upgrade=True` 则还要看 `some ≥ t_up × 0.5`）。

#### 与真实 lmkd 的差距

- avg10 → ms 是线性换算（×10），真实内核的 PSI 是按窗口衰减的指数统计；
- thrashing 公式是方向性近似（`(scan - steal) / steal`），真实 lmkd 的 `thrashing_limit_decay` 衰减细节不完全相同；
- 工作集 refault（`workingset_refault`）未单独建模，仅用 pgscan/pgsteal 近似“抖了又回收不动”；
- `use_minfree_levels` 用 `decide_kill_level` 的「MemAvailable/总内存比例 + PSI」门槛近似（可到 LOW、无滞回），不是真的 minfree 水位数组（`/sys/module/lowmemorykiller/parameters/minfree` 那套 6 档阈值）；
- `lowmem` 的「内存极低」用固定常量 `LOWMEM_AVAILABLE_MAX_PCT = 2.0`（MemAvailable ≤ 总内存 2%），真实 lmkd 用内核水位 + `lowmem_min_oom_score` 兜底；
- `pressure_after_kill_min_score` 的保护周期只作用于紧邻一轮 poll（教学简化）；真实 lmkd 在 kill 后按 PSI monitor 重新评估、并结合 swap/thrashing 条件决定是否保持；
- `swap_compression_ratio` 只折算“可换出原始数据量 = 剩余 swap × 压缩比”，不模拟 zram 实际占用 / 压缩后物理内存；
- `direct_reclaim_threshold_ms` 只用于绕过 `reclaim_effective` 门槛，不会单独抬升等级或单独触发 kill；
- `reclaim_sim.py` 的策略模式已接入 `mem_available_kb / mem_total_kb / direct_reclaim_ms` 三个样本字段（`knowledge/12` 第 7.5 节）：`mem_available_kb = min(mem_total_kb, free + cached/frozen 剩余 file_kb)`（不含 active 文件页与可换出匿名页）、`direct_reclaim_ms` 按 `SimConfig.direct_reclaim_step_ms` 随连续 direct 步累加 / 非 direct 步清零（默认 0 = 不模拟），均为教学近似；
- lmkd README 的 18 个 `ro.lmk.*` 属性现已全部建模，4.4 的 `UNMAPPED_PROPERTIES` 为空表（结构保留，供将来登记新属性）。

### 4.4 `ro.lmk.*` 属性解析、校验与 A/B diff（`code/python/sysperf/lmkd_props.py`）

真机调参最先拿到的是一份 `adb shell getprop`（或 `adb shell getprop | grep ro.lmk`）。4.3 的模型参数是 `LmkdConfig` 的 Python 字段，而设备上是 18 个字符串属性；`lmkd_props.py` 把「抓属性 → 喂模型 → 对比调参前后」做成可单测的流水线：

1. **解析**：`parse_getprop(text)` 读 `adb shell getprop` 全量格式 `[key]: [value]`，也接受手写的 `key=value` / `key: value`；忽略空行、`#` 注释与无法识别的行，重复 key 后者覆盖；`parse_lmkd_props` 只保留 `ro.lmk.` 前缀（全量 getprop 通常上千行，非 `ro.lmk.` 属性全部丢弃）。
2. **值解析**：`int` 只认十进制整数（`1.5`、`1_000`、`0x10`、`abc` 都判非法）；`float` 拒绝 `nan`/`inf` 与下划线写法；`bool` 接受 `true/false/1/0`（忽略大小写），`yes/no` 判非法。
3. **校验与诊断**：先整体 `LmkdConfig` 校验（`replace(base, **overrides)`）。整体失败再**逐字段相对 base 试探**——所以「`psi_partial_stall_ms` 70→800 与 `psi_complete_stall_ms` 700→900 同时上调」不会因为单独看越过 base 的 complete=700 而误报；只丢弃真正非法的字段（`invalid_value`），其余照常生效。若两个字段各自合法但合并后跨字段冲突（如 `medium=500` 与 `critical=600`，违反 `medium_adj > critical_adj`，或 `low=700` 与 `medium=800`，违反 `low_adj ≥ medium_adj`），记 `invalid_config` 并把 `config` 置为 `None`，`overrides` 保留这些值方便排查。
4. **归类不报错**：lmkd README 的 18 个 `ro.lmk.*` 属性已全部建模（`UNMAPPED_PROPERTIES` 为空表，不再有 `unmapped` 分类）；不认识的 `ro.lmk.*`（如真机上的 `ro.lmk.use_psi`、`ro.lmk.debug`、`ro.lmk.use_new_strategy`、`ro.lmk.swap_util_max`、`ro.lmk.filecache_min_kb`、`ro.lmk.force_low_ram`）进 `unknown`，不影响 `ok`（`ok == 无诊断且 config 非 None`）。
5. **反向渲染**：`render_getprop(LmkdConfig)` 输出 18 行 `getprop` 文本（bool → `true/false`，整数值 float 去掉 `.0`，如 `[ro.lmk.psi_partial_stall_ms]: [200]`），`parse_lmkd_props(render_getprop(cfg)).config == cfg` 往返一致，可直接贴进 `device.mk` / `system.prop` 或作为期望配置基线。
6. **A/B diff**：`diff_lmkd_props(a_text, b_text, base=...)` 输出原始属性 `added / removed / changed`，并在两侧 config 都构建成功时输出**生效字段** `config_changes`（字段名 → (a 值, b 值)）；非法属性被丢弃，不会出现在 `config_changes` 里。

属性 → `LmkdConfig` 映射（18 项，字段名与类型见 `PROPERTY_SPECS`）：

| 属性 | 字段 | 类型 |
| --- | --- | --- |
| `ro.lmk.psi_partial_stall_ms` / `ro.lmk.psi_complete_stall_ms` | `psi_partial_stall_ms` / `psi_complete_stall_ms` | float |
| `ro.lmk.critical_upgrade` / `ro.lmk.kill_heaviest_task` | 同名字段 | bool |
| `ro.lmk.upgrade_pressure` / `ro.lmk.downgrade_pressure` / `ro.lmk.swap_free_low_percentage` | 同名字段 | float |
| `ro.lmk.thrashing_limit` / `ro.lmk.thrashing_limit_decay` | 同名字段 | float |
| `ro.lmk.kill_timeout_ms` | `kill_timeout_ms` | int |
| `ro.lmk.medium` / `ro.lmk.critical` | `medium_adj` / `critical_adj` | int |
| `ro.lmk.low` | `low_adj` | int |
| `ro.lmk.use_minfree_levels` | `use_minfree_levels` | bool |
| `ro.lmk.direct_reclaim_threshold_ms` | `direct_reclaim_threshold_ms` | int |
| `ro.lmk.pressure_after_kill_min_score` | `pressure_after_kill_min_score` | int |
| `ro.lmk.swap_compression_ratio` | `swap_compression_ratio` | float |
| `ro.lmk.lowmem_min_oom_score` | `lowmem_min_oom_score` | int |

**走查（fixtures：`getprop_lmkd_a.txt` 低内存默认 → `getprop_lmkd_b.txt` 调参后）**

| 属性 | A（低内存默认） | B（调参后） | 生效配置变化 |
| --- | --- | --- | --- |
| `ro.lmk.medium` | 800 | 700 | `medium_adj` 800 → 700 |
| `ro.lmk.critical_upgrade` | false | true | False → True |
| `ro.lmk.upgrade_pressure` | 100 | 80 | 100.0 → 80.0 |
| `ro.lmk.downgrade_pressure` | 100 | 150（非法） | 无变化（B 丢弃该字段，回落 base=100） |
| `ro.lmk.thrashing_limit` | 30 | 60 | 30.0 → 60.0 |
| `ro.lmk.thrashing_limit_decay` | 50 | 20 | 50.0 → 20.0 |
| `ro.lmk.kill_timeout_ms` | 100 | 250 | 100 → 250 |
| `ro.lmk.kill_heaviest_task` | false | true | False → True |
| `ro.lmk.experimental_psi_window` | — | 500（未知） | 无（`unknown`，不影响 `ok`） |

- A 的 18 个合法属性解析后恰好等于 `LmkdConfig.for_low_ram()`（新 6 个属性在 A 里的取值就是 `LmkdConfig` 默认值），`unmapped` 为空，无诊断（`ok=True`）。
- B 有一条 `invalid_value` 诊断（`ro.lmk.downgrade_pressure=150`），其余 17 个属性照常生效（`ok=False`、`config` 非 None）；`diff_lmkd_props` 的 `changed` 有 8 项、`config_changes` 只有 7 项——差额就是被丢弃的 `downgrade_pressure`。新增 6 个属性在 A/B 两份 fixture 里取值相同（均为合法值），不产生 diff。
- 联动效果（同一输入 `MemorySample(now_ms=0, psi_some_avg10=60)` → 600ms stall）：A 配置（partial=200ms、不允许升级）→ **MEDIUM**，不抖动且 swap 不紧张 → `reclaim_effective` 不杀；B 配置（`critical_upgrade=true`、`upgrade_pressure=80` → some 门槛 700×0.8=560ms ≤ 600ms）→ 直接 **CRITICAL**，跳过抖动/swap 门槛进入杀进程分支（空进程表 → `no_victim`）。这就是工业上调 `ro.lmk.*` 做 A/B 时「同一段 trace 在模型里跑出不同等级/不同 kill 时机」的最小验证。

> 真机调参提示：`ro.` 前缀是只读属性，init 早期设定后运行期 `setprop` 会被拒绝；要改得在 `device.mk` / `system.prop` / vendor `build.prop` 或 vendor init `.rc` 里改，重启后 `adb shell getprop | grep ro.lmk` 抓两份对比（配合 `diff_lmkd_props` 与 `reclaim_sim` 策略模式做 what-if）。
>
> 联合 what-if：单参数 A/B 只能看主效应。多参数一起调（如 `ro.lmk.thrashing_limit` × PSI 反压阈值）用 `code/python/sysperf/lmkd_whatif.py` 的 `run_grid` 做笛卡尔积扫描——轴名可直接写 `ro.lmk.<属性>`（内部按 `PROPERTY_SPECS` 归一成 `lmkd.<字段>`）、`backpressure.<PsiBackpressureConfig 字段>`、`swap_cost.<SwapCostConfig 字段>`（7.10 节：全部换出代价模型的 `swap_cost_some_per_mb / compress_ms_per_mb / scope`）或 `sim.<SimConfig 标量数值字段>`（7.11 节：`zram_limit_kb / compress_ratio / low_watermark_kb` 等），`marginal` 给单轴均值、`pivot` 给两轴交叉表、`pivot3` 给三轴交叉表、`score` 给多指标归一化加权评分排名，`first_kill_step` / `kill_steps` 比较谁先杀。走查与交叉效应见 `knowledge/12` 7.8 节：`thrashing_limit=50` 在反压阈值 40（不触发）时第 2 步杀进程，反压阈值调到 6 后第 2 步变成 kswapd、thrashing 0 → 不再杀；`sim.*` 三轴走查 H 见 7.11 节。

### 4.5 剩余 6 个 `ro.lmk.*` 属性建模（`LmkdConfig` 18 字段全覆盖）

4.3 第一版把这 6 个属性归入 4.4 的 `unmapped`（只解析不建模）；本节把它们按 AOSP lmkd README 语义补进 `LmkdConfig` / `LmkdStrategy`（`lmkd_policy.py`），至此 `getprop` 里的 18 个 `ro.lmk.*` 与 `LmkdConfig` 18 个字段一一对应。

#### 属性语义与默认值（对照 AOSP lmkd README）

| 属性 | README 语义 | 默认 | 模型字段 | 默认行为 |
| --- | --- | --- | --- | --- |
| `ro.lmk.use_minfree_levels` | 用可用内存 + 文件缓存阈值（类似内核 lowmemorykiller 的 minfree 水位）决策，而不是 PSI 等级 | false | `use_minfree_levels: bool` | False：走 4.3 的 PSI 滞回状态机 |
| `ro.lmk.low` | 低 vmpressure/压力等级下允许被杀的最小 `oom_score_adj` | 1001（禁用） | `low_adj: int` | 1001：LOW 等级无人可杀（adj 上限 1000） |
| `ro.lmk.pressure_after_kill_min_score` | kill 后一轮的压力评估里，候选进程的最小 `oom_score_adj` 阈值，防止释放不足时立刻继续杀更关键的进程 | 0（禁用） | `pressure_after_kill_min_score: int` | 0：不启用保护 |
| `ro.lmk.direct_reclaim_threshold_ms` | direct reclaim 持续超过该时长判定系统卡在 direct reclaim | 0（禁用） | `direct_reclaim_threshold_ms: int` | 0：不判定卡死 |
| `ro.lmk.swap_compression_ratio` | 估算可换出数据量时的压缩比；0 表示忽略剩余余量、假设配置的 swap 可全量利用 | 1（无压缩） | `swap_compression_ratio: float` | 1.0：`swappable_kb = swap_free_kb`，与旧判定等价 |
| `ro.lmk.lowmem_min_oom_score` | 内存极低时选 victim 的最小 `oom_score_adj`；1001 禁止此类杀，最小可接受 201 | 701 | `lowmem_min_oom_score: int` | 701：可用内存 ≤ 总内存 2% 时只看 adj ≥ 701 的进程 |

`MemorySample` 新增 3 个输入字段（默认 0，不传即不触发）：`mem_available_kb`、`mem_total_kb`、`direct_reclaim_ms`。`LmkdReclaimDecision` 新增 4 个诊断字段：`swappable_kb`、`direct_reclaim_stuck`、`lowmem`、`pressure_after_kill`。模块常量：`MAX_OOM_SCORE_ADJ = 1000`、`LOWMEM_AVAILABLE_MAX_PCT = 2.0`。

#### 配置校验（`LmkdConfig.__post_init__`）

| 字段 | 约束 | 违反时 |
| --- | --- | --- |
| `low_adj` | `medium_adj ≤ low_adj ≤ 1001` | `ValueError` |
| `direct_reclaim_threshold_ms` | `≥ 0` | `ValueError` |
| `pressure_after_kill_min_score` | `[0, 1001]` | `ValueError` |
| `swap_compression_ratio` | `≥ 0`（0 = 忽略余量、全量可用） | `ValueError` |
| `lowmem_min_oom_score` | `[201, 1001]`（1001 = 禁用；小于 201 会把可感知进程也纳入兜底） | `ValueError` |
| `MemorySample.mem_total_kb / mem_available_kb` | 非负且 `available ≤ total` | `ValueError` |
| `MemorySample.direct_reclaim_ms` | `≥ 0` | `ValueError` |
| `use_minfree_levels=True` 但 `mem_total_kb ≤ 0` | `decide()` 抛 `ValueError` | `ValueError` |

#### 模型规则表（每条对应一个可单测分支）

| 规则 | 行为 |
| --- | --- |
| 水位定级（`use_minfree_levels=True`） | `level = lmkd.decide_kill_level(mem_available_kb, mem_total_kb, psi_some_avg10, psi_full_avg10=psi_full_avg10)`：可用比例 ≤ 10% → LOW、≤ 5% → MEDIUM、≤ 2% → CRITICAL，且 PSI 门槛同时生效；无滞回（每轮直接取 `decide_kill_level` 的结果） |
| 等级门槛 | `min_adj_for_level(level)`：LOW → `low_adj`，MEDIUM → `medium_adj`，CRITICAL → `critical_adj`，NONE → `medium_adj`（占位，不会杀） |
| 可换出量与 swap 门槛 | `swappable_kb = swap_total_kb`（ratio==0）否则 `int(swap_free_kb × ratio)`；`swap_low = swappable_kb < swap_total_kb × swap_free_low_percentage / 100`；`swap_free_pct` 仍按原始 `free/total` 记录；无 swap 时 `swap_free_pct=100.0、swappable_kb=0、swap_low=False` |
| 内存极低兜底（lowmem） | `lowmem_min_oom_score ≤ 1000 且 mem_total_kb > 0 且 mem_available_kb × 100 ≤ mem_total_kb × 2.0`：不管 PSI 等级（level=NONE 也杀），`min_adj = max(critical_adj, lowmem_min_oom_score)`，冷却中仍 `kill_timeout`，否则直接选 victim |
| direct reclaim 卡死 | `direct_reclaim_threshold_ms > 0 且 direct_reclaim_ms ≥ 阈值` → `direct_reclaim_stuck=True`：在“等级低于 CRITICAL”时跳过 `reclaim_effective` 门槛（让 MEDIUM/LOW 也进入冷却/杀分支）；不改等级、NONE 仍是 `no_pressure` |
| kill 后保护 | 上一轮 `reason == "killed"` → `_after_kill_cycle=True`，仅紧邻这一轮 poll 且 `pressure_after_kill_min_score > 0` 时 `min_adj = max(min_adj, pressure_after_kill_min_score)`、`pressure_after_kill=True`；该轮结束后标志清零（无论这轮是杀、`kill_timeout` 还是 `no_victim`） |
| 分支顺序 | 校验 → 抖动 → swap → 等级 → `min_adj`（等级 → lowmem → after-kill 逐级 `max`）→ `lowmem`（冷却中 `kill_timeout`，否则杀分支）→ `level==NONE` 为 `no_pressure` → 低于 CRITICAL 且（不抖动、不 `swap_low`、未 `direct_reclaim_stuck`）为 `reclaim_effective` → 冷却中 `kill_timeout` → 杀分支（候选 `adj ≥ min_adj`，`no_victim` / `killed`）；`killed` 后记 `last_kill_ms`、`kill_count += 1`、`_after_kill_cycle=True`，再 `_apply_limit_decay` |

#### 走查

统一进程表（`test_lmkd_extra_attrs.py` 的 `PROCS`）：`com.cached.a` adj 900 / `com.cached.b` adj 850 / `com.perceptible` adj 500 / `com.fg` adj 100 / `system_server` adj -900（adj < 0 永不入选）。

**走查 1：水位模式 LOW + `low_adj=900`（`use_minfree_levels=True, low_adj=900`，默认 `ratio=1.0`、`kill_timeout_ms=100`）**

| 轮 | 样本 | 判定 |
| --- | --- | --- |
| 1 | now=0，available 800 / total 10000（8%），swap 40/1000 | `decide_kill_level` → LOW（≤10%）；swap 余量 4% → `swappable=40 < 100` → `swap_low=True`；`lowmem=False`（8% > 2%）；跳过 `reclaim_effective` → 冷却为空 → `min_adj=low_adj=900` → 只有 a(900) 够格 → `killed`，victim=`com.cached.a`，`kill_count=1` |
| 2 | now=50，available 400（4%），swap 40/1000 | 水位口径 MEDIUM（≤5%）；`min_adj=800`；距上次 kill 50ms < 100ms → `kill_timeout`，`cooldown_remaining_ms=50`，`kill_allowed=False` |
| 3 | now=100，available 300（3%），swap 40/1000 | 冷却归零；MEDIUM + `swap_low` → `min_adj=800` → `killed`，a(900) 仍是最高分 → `kill_count=2` |
| 4 | now=200，available 5000（50%），swap 500/1000 | 水位口径 NONE → `no_pressure`（`min_adj` 占位 800） |
| 5 | 另起新策略：`lowmem_min_oom_score=1001`（禁用兜底）、`kill_timeout_ms=0`，available 100（1%） | 水位口径 CRITICAL；`lowmem=False` → `min_adj=critical_adj=0` → 在 adj ≥ 0 里选 a(900) → `killed`；无 swap 样本字段 → `swap_free_pct=100.0、swappable_kb=0` |

**走查 2：内存极低兜底（默认配置 `lowmem_min_oom_score=701`）**

| 轮 | 样本 | 判定 |
| --- | --- | --- |
| 1 | now=0，available 200 / total 10000（恰为 2.0%） | PSI 为 0 → `level=NONE`，但 `lowmem=True` → 不入 `no_pressure`，`min_adj = max(critical_adj=0, 701) = 701` → 候选 a(900)/b(850) → `killed` a，`kill_count=1` |
| 2 | now=50，available 200（2.0%） | `lowmem=True`，冷却中 → `kill_timeout`，`cooldown_remaining_ms=50`，`min_adj=701` |
| 3 | now=100，available 201（2.01%） | `lowmem=False` → `level=NONE` → `no_pressure`，`min_adj=800`（占位），`kill_count` 仍为 1 |
| 对照 | `lowmem_min_oom_score=1001`，available 100（1%） | 兜底被禁用 → `level=NONE` → `no_pressure`，不杀 |
| 对照 | 仅可感知进程（adj 500 / 100 / -900）：available 100（1%）+ full PSI 70 → CRITICAL | `lowmem=True` 优先：`min_adj=701` → 无候选 → `kill_allowed=True` 但 `no_victim`（保护可感知进程）；同样输入但 available 1000（10%，不触发 lowmem）→ 走 CRITICAL 普通分支 `min_adj=0` → 杀 `com.perceptible`(500) |

**走查 3：`direct_reclaim_threshold_ms=30`**

| 样本 | 判定 |
| --- | --- |
| now=0，some=10%（100ms → MEDIUM），`direct_reclaim_ms=29.9` | 29.9 < 30 → `direct_reclaim_stuck=False`；不抖动、`swap_low=False` → `reclaim_effective` 不杀 |
| now=10，some=10%（MEDIUM），`direct_reclaim_ms=30.0` | 30.0 ≥ 30 → `direct_reclaim_stuck=True` → 跳过 `reclaim_effective` → 冷却为空 → `min_adj=medium_adj=800` → `killed` a(900) |
| now=0，默认配置（阈值 0），some=10%，`direct_reclaim_ms=1000` | 阈值 0 = 禁用 → `direct_reclaim_stuck=False` → `reclaim_effective` |
| now=0，阈值 30，PSI 全 0，`direct_reclaim_ms=100` | `level=NONE` → `no_pressure`（`direct_reclaim_stuck=True` 只绕过门槛，不抬等级也不单独触发 kill） |

**走查 4：`pressure_after_kill_min_score=850`（`kill_timeout_ms=100`，每轮 full=70% → CRITICAL）**

| 轮 | 时刻 | 进程表 | 判定 |
| --- | --- | --- | --- |
| 1 | t=0 | PROCS | 不在保护周期（初始 `_after_kill_cycle=False`）→ `min_adj=critical_adj=0` → 杀 a(900)；`kill_count=1`，`_after_kill_cycle=True` |
| 2 | t=50 | PROCS | 保护周期开启：`min_adj=max(0, 850)=850`、`pressure_after_kill=True`；但冷却中（50 < 100）→ `kill_timeout`；这一轮消耗掉保护周期（下一轮失效），`kill_count=1` |
| 3 | t=150 | 去掉 a | 不在保护周期 → `min_adj=0`；`150-0 ≥ 100` 冷却结束 → 杀 b(850)；`kill_count=2`，`_after_kill_cycle=True` |
| 4 | t=300 | 只剩 c(500)/d(100)/system | 保护周期 + 冷却已过（300-150=150）→ `min_adj=850` → 无候选 → `kill_allowed=True`、`no_victim`；不杀 → 下一轮不再保护 |
| 5 | t=400 | 同上 | `min_adj=0` → 杀 c(500)；`kill_count=3` |

**走查 5：`swap_compression_ratio`（swap_total 1000，`swap_free_low_percentage=10` → 门槛 100，some=10% → MEDIUM）**

| ratio | swap_free | `swappable_kb` | 判定 |
| --- | --- | --- | --- |
| 1.0（默认） | 60 | 60 | 60 < 100 → `swap_low=True` → 放行杀 a(900)；`swap_free_pct=6.0` |
| 2.0 | 60 | 120 | 120 ≥ 100 → `swap_low=False` → `reclaim_effective`（压缩比高，剩余 swap 能装下更多原始数据） |
| 0.5 | 60 | 30 | 30 < 100 → `swap_low=True` → 杀 |
| 0.0 | 0 | 1000 | README 语义：忽略余量、按配置的 swap 全量可用 → `swap_low=False` → `reclaim_effective`（对照默认 ratio 同一输入：`swappable=0` → `swap_low=True` → 杀） |
| 1.5 | 99 | 148（`int(148.5)`） | 148 ≥ 100 → 不紧张（原始百分比 9.9% 仍低于 10，折算后放行） |
| 2.0 | 无 swap（total=0） | 0 | `swap_free_pct=100.0`、`swap_low=False` → `reclaim_effective` |

**走查 6：属性 → 配置 → 策略串联（`getprop` 文本直接驱动 `LmkdStrategy`）**

`getprop`：`[ro.lmk.medium]=700`、`[ro.lmk.low]=900`、`[ro.lmk.use_minfree_levels]=true`、`[ro.lmk.swap_compression_ratio]=2`、`[ro.lmk.swap_free_low_percentage]=10`、`[ro.lmk.kill_timeout_ms]=0` → `parse_lmkd_props` 全 `ok`，得到 `medium_adj=700、low_adj=900、use_minfree_levels=True、swap_compression_ratio=2.0、kill_timeout_ms=0`。同一份 `MemorySample(available 800/10000 → LOW, swap 1000)`：swap_free=60 → `swappable=120 ≥ 100` → `reclaim_effective`；swap_free=40 → `swappable=80 < 100` → `swap_low=True` → `min_adj=low_adj=900` → 杀 `com.cached.a`。

#### 与真实 lmkd 的差距（针对本节 6 个属性）

- `use_minfree_levels` 是对 `decide_kill_level`「可用比例 + PSI」门槛的复用，不是内核 lowmemorykiller 的 6 档 minfree 数组；`ro.lmk.low` 在真实 lmkd 里来自 vmpressure 等级，模型用 LOW 等级统一表达；
- `lowmem` 的阈值固定为总内存 2%（与 `critical_ratio` 同口径），真实 lmkd 依据内核 `min_free_kbytes` 水位等更细的判定；
- `pressure_after_kill_min_score` 只保护紧邻一轮 poll，真实 lmkd 会持续评估直到压力回落；
- `swap_compression_ratio` 不模拟 zram 实际占用与压缩后物理内存，只把“剩余 swap × 压缩比”当作可换出原始数据量（ratio=0 按 README 语义取全量 `swap_total_kb`）；
- `direct_reclaim_threshold_ms` 在模型里只绕过 `reclaim_effective`，不会改等级；真实 lmkd 把它作为“回收已卡死”的独立信号参与 kill 判定；
- `reclaim_sim.py` 策略模式已接入 `mem_available_kb / mem_total_kb / direct_reclaim_ms`（`knowledge/12` 第 7.5 节）：仿真里 `lowmem` 只在回收资源耗尽、可用内存被打到 ≤ 2% 总内存时触发；`direct_reclaim_stuck` 需要 `SimConfig.direct_reclaim_step_ms > 0`（连续 direct 步累计，默认 0 时恒 False）。

#### 面试题与自查（补充）

- 问：`ro.lmk.low` 默认是 1001，`ro.lmk.lowmem_min_oom_score` 默认是 701、最小 201，这两个“最小 adj 门槛”为什么下限不同？答：1001 是“禁用”哨兵（adj 最大 1000，任何进程都不满足 `adj ≥ 1001`）；`lowmem` 兜底面对的是“系统已经没有可用内存”，门槛要低到能杀到 cached 甚至部分 perceptible 进程（201 ≈ `PERCEPTIBLE_APP_ADJ` 附近），但又要高于 `VISIBLE_APP_ADJ`/前台（< 200），避免把用户正在看的界面杀掉；调参时用 701 起步、压到 201 是最后手段。
- 自查：能解释 `swap_compression_ratio=2` 时为什么“同样的剩余 swap 余量，`swap_low` 可能从 True 变 False”，以及 ratio=0 的“忽略余量”语义与默认值 1 的区别。

### 4.6 workingset refault 与 lmkd 窗口 thrashing 口径（`code/python/sysperf/refault.py`）

4.3 节反复强调：`LmkdStrategy` 的 thrashing 用的是 `pgscan/pgsteal` 增量比（`100 × (scan−steal) / max(steal,1)`），
那是**方向性近似**。AOSP lmkd README 对 `ro.lmk.thrashing_limit` 的原话是：

> number of workingset refaults as a percentage of the file-backed pagecache size used as a threshold to consider system thrashing its pagecache.

`lmkd.cpp`（`mp_event_psi` 更新段）的实现口径是：

```
thrashing = (workingset_refault_file - init_ws_refault) * 100 / (base_file_lru + 1)
thrashing += prev_thrash_growth
```

- `workingset_refault_file`：`/proc/vmstat` 累计计数（页）——文件页被回收后再次缺页回读、且 workingset 影子项判定它仍属活跃工作集时 +1；
- `base_file_lru`：窗口起点采样的 `nr_inactive_file + nr_active_file`（页）；
- `init_ws_refault`：窗口起点的 refault 累计值；分母 `+1` 防止除零；
- 跨过 `THRASHING_RESET_INTERVAL_MS`（本模型 `RefaultConfig.window_ms`，教学默认 60000 ms，不同版本取值不同）时结算上一窗口：
  `prev_thrash_growth = 上窗口 growth`，若 `windows_passed > 1` **或** `growth < 当前 thrashing_limit` 就 `prev_thrash_growth >>= windows_passed` 衰减；
  然后 `base_file_lru` / `init_ws_refault` 重设到当前值，`thrashing_limit` 回到基线；
- **击杀进程后** lmkd 会重设窗口基线并把 `prev_thrash_growth` 清零（`reset_after_kill()`）。

#### 模块接口（`refault.py`）

| 符号 | 说明 |
| --- | --- |
| `RefaultConfig(page_kb=4, window_ms=60_000)` | 页大小（kB，用于 kB→refault 页数）；thrashing 统计窗口（ms）；校验 `page_kb > 0`、`window_ms > 0` |
| `kb_to_pages(kb, page_kb=4)` | kB→页数（向上取整，0→0；负数/`page_kb<=0` 抛 `ValueError`） |
| `WorkingsetThrashTracker.observe(now_ms, refault_pages, file_cache_pages, thrashing_limit=100.0)` | 推进一轮，返回整数 thrashing%；首次调用建基线返回 0；`refault_pages` 低于窗口基线按无增量处理（计数器回绕）；`now_ms` 早于窗口起点抛 `ValueError` |
| `WorkingsetThrashTracker.reset_after_kill(now_ms, refault_pages, file_cache_pages)` | 重设窗口基线并清零 `prev_thrash_growth` / `thrashing`（`max_thrashing` 保留） |
| 状态字段 | `window_start_ms / base_file_pages / init_refault_pages / prev_thrash_growth / thrashing / max_thrashing / windows` |

#### 走查（`tests/test_workingset_refault.py`，手算值）

窗口 1000 ms、`thrashing_limit=100`、基线 file cache 999 页（分母 1000）：

| 调用 | 计算 | 返回值 |
| --- | --- | --- |
| `observe(0, 0, 999)` | 首次建基线：`init=0`、`base=999` | 0 |
| `observe(1500, 500, 1999)` | 跨窗：`growth = 500×100//1000 = 50 < 100` → `50 >> 1 = 25`；`base=1999`、`init=500`、`windows=1` | 25 |
| `observe(1600, 700, 1999)` | 窗内：`200×100//2000 = 10`，`+ prev(25)` | 35 |
| `observe(1700, 1300, 1999)` | 窗内：`800×100//2000 = 40`，`+25` | 65 |

对照：`thrashing_limit=30`、一次跨窗 `growth=50 ≥ 30` 时不衰减，`prev_thrash_growth` 保留并在下一轮叠成 `10 + 50 = 60`；
一次跨 2 个窗口时 `growth=100` 右移 2 位得 `25`。
`reset_after_kill(500, 300, 1999)` 后（原 `thrash=30`）：`max_thrashing` 仍 30，`thrashing=0`、`prev_thrash_growth=0`，
下一轮 `(500−300)×100//2000 = 10` 不再叠加旧增长率。

#### 在 `reclaim_sim` 里的联跑（`SimConfig.refault` / `refault_kb_per_step`）

- `_reclaim_file` 回收的文件页记入 `SimProcess.evicted_kb`（被回收但可被工作集回读的页）；
- 每步 alloc 之后、水位判定之前，从 cached/frozen 存活进程的 `evicted_kb` 里按 `oom_score_adj` 降序、pid 升序回读最多
  `refault_kb_per_step` kB（`evicted_kb -= x`、`file_kb += x`、`free_kb = max(0, free_kb − x)`）；
- 累计 `workingset_refault_pages += kb_to_pages(x, page_kb)`；每步 observe 时 `file_cache_pages = kb_to_pages(Σ存活 file_kb)`、
  `thrashing_limit` 取策略模式 `LmkdConfig.thrashing_limit`（无策略时 100.0）；
- 本步有 kill → `reset_after_kill()`；
- `StepResult` +`refault_kb / workingset_refault_pages / refault_thrashing`，`summary()` +`refault_kb / workingset_refault_pages /
  refault_thrashing_pct / refault_max_thrashing_pct / refault_windows / evicted_file_kb`（未启用 refault 恒 0）。
- **注意**：默认 `lmkd_thrashing_source="pgscan"` 时它是一条**并行诊断口径**——`LmkdStrategy.decide` 内部的 thrashing
  仍用 `pgscan/pgsteal`（保持 4.3 节 18 例行为不变）；把 `lmkd_thrashing_source` 设为 `"refault"` 即回接成策略门槛，
  见下节。

#### 回接成 `LmkdStrategy` 的 thrashing 门槛（`thrashing_source="refault"`）

`LmkdStrategy(config, *, thrashing_source="pgscan", refault=None, tracker=None)`：

| 参数 / 字段 | 说明 |
| --- | --- |
| `thrashing_source` | `"pgscan"`（默认，`pgscan/pgsteal` 增量比）或 `"refault"`（lmkd.cpp 窗口口径）；其他值抛 `ValueError` |
| `refault` | 仅 `"refault"` 时可用，`RefaultConfig`（默认 `RefaultConfig()`），用于建 `WorkingsetThrashTracker` |
| `tracker` | 仅 `"refault"` 时可用：传入现成 `WorkingsetThrashTracker`（与 `reclaim_sim` 诊断共享同一实例）；与 `refault` 同时传抛 `ValueError` |
| `MemorySample.workingset_refault_pages / file_cache_pages` | vmstat 累计 refault 页数 / 当前 file cache 页数（默认 0，负数抛 `ValueError`）；只在 `"refault"` 口径下参与 thrashing |
| `LmkdReclaimDecision.thrashing_source` | 本轮 thrashing 口径（诊断字段） |

`decide()` 在 `"refault"` 口径下的行为：

1. `_update_thrashing` 改用 `self.refault_tracker.observe(s.now_ms, s.workingset_refault_pages, s.file_cache_pages, 有效阈值)`
   得到整数百分比，`self.thrashing_pct = float(pct)`，`self.thrashing = thrashing_pct > 有效阈值`；`pgscan/pgsteal` 不参与；
2. 门槛与 4.3 节相同：MEDIUM 下 `thrashing` / `swap_low` / `direct_reclaim_stuck` 任一为真才放行杀进程；
3. `reason == "killed"` 时策略内部调 `refault_tracker.reset_after_kill(now_ms, pages, file_cache_pages)`（重设窗口、清 `prev_thrash_growth`）；
4. 阈值升降仍走 `_apply_limit_decay`（NONE 每轮减步长、抖动命中每轮加步长回基线），因此 refault 口径用的是**有效阈值**——
   走查（`test_refault_source_uses_effective_decayed_limit`）：基线 100、步长 10；两轮 NONE 后有效阈值 100 → 90 → 80；
   随后 MEDIUM 下 `860×100//1000 = 86 > 80` → 抖动放行杀进程（若仍按基线 100 就不会放行），kill 后回升到 90。

`reclaim_sim` 侧（`SimConfig.lmkd_thrashing_source`，见 knowledge/12 7.7 节）：默认 `"pgscan"`；设为 `"refault"` 时必须同时
设置 `SimConfig.lmkd` 与 `SimConfig.refault`，策略与诊断共享同一个 tracker（`sim.strategy.refault_tracker is sim.refault_tracker`），
每步只在 `decide` 里 observe 一次（诊断的 `refault_thrashing` 取决策里 kill 前的百分比，`summary()` 的 `refault_thrashing_pct`
仍是 tracker 当前值、kill 后为 0）；`StepResult` +`lmkd_thrashing_pct / lmkd_thrashing`，`summary()` +`lmkd_thrashing_source /
lmkd_thrashing_steps / lmkd_max_thrashing_pct`。

#### 与真实 lmkd 的差距（针对本节）

- `workingset_refault_file` 在仿真里来自「回收的 cached/frozen 文件页被回读」，真机 vmstat 还包含可执行页、共享页等更复杂来源；
- `file_cache_pages` 用「存活进程 `file_kb` 之和」近似 `nr_active_file + nr_inactive_file`；
- `THRASHING_RESET_INTERVAL_MS` 默认取 60000 ms（不同 Android 版本可能不同），真机应按目标版本 `lmkd.cpp` 核对；
- 真机上 `thrashing_limit` 还会在 kill 后按 `thrashing_limit_decay` 下调（4.3 节 `LmkdStrategy` 的衰减逻辑），本模块只复刻窗口与 `prev_thrash_growth` 的位移衰减；
- 已通过 `LmkdStrategy(thrashing_source="refault")` 把 `WorkingsetThrashTracker.thrashing > 有效 thrashing_limit` 回接为策略门槛（默认仍保留 `pgscan/pgsteal` 口径以兼容既有用例）；仍未建模 zram 换入（swap-in）与压缩 CPU 耗时、per-cgroup PSI。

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
6. 内存压力（MEDIUM）已经到了阈值，lmkd 为什么不一定马上杀进程？（答：先看内核回收是否还有效——不抖动且 swap 还有余量时换出能解决，LMKD 不抢着杀；只有抖动或 swap 见底才进入杀进程分支，`lmkd_policy.py` 第 4.3 节）
7. lmkd 越杀越卡（杀完 cached 进程马上又抖动）可能是什么原因？（答：kill 释放的 anon 页让活跃进程重新从 zram/闪存换入文件页，反复 refault/抖动；lmkd 用 thrashing 判定 + 阈值衰减抑制杀循环，`kill_timeout_ms` 限速，根因通常在 zram/swap 配置或缓存任务过碎）
8. 真机上想改 `ro.lmk.thrashing_limit` 做 A/B，`adb shell setprop ro.lmk.thrashing_limit 60` 为什么改不动？怎么验证改了？（答：`ro.` 前缀是只读系统属性，init 阶段设定后运行期 `setprop` 被拒绝；要在 `device.mk` / `system.prop` / vendor `build.prop` 或 vendor init `.rc` 里改，重启后 `getprop | grep ro.lmk` 抓两份，用 `lmkd_props.diff_lmkd_props` 看原始差异和生效 `LmkdConfig` 字段变化，再用 `reclaim_sim` 策略模式在合成 trace 上做 what-if，最后真机 `dumpsys`/lmkd 日志确认 kill 数变化）
9. `ro.lmk.use_minfree_levels`、`ro.lmk.swap_compression_ratio`、`ro.lmk.lowmem_min_oom_score` 各自解决什么问题？放在一起怎么判一次 kill？（答：`use_minfree_levels` 切回“可用内存比例 + PSI”的水位口径定级（可达 LOW，按 `ro.lmk.low` 门槛）；`swap_compression_ratio` 把剩余 swap 折算成可换出的原始数据量再和 `swap_free_low_percentage` 比，压缩比高时可换出更多、不急着杀；`lowmem_min_oom_score` 是 MemAvailable ≤ 2% 的兜底门槛，不看 PSI 等级直接杀 adj ≥ 该值的进程；完整顺序见 4.5 的规则表与走查）
10. `ro.lmk.thrashing_limit` 在 AOSP lmkd 里到底怎么算？和 `pgscan/pgsteal` 口径有什么区别？（答：lmkd.cpp 用 `thrashing = (workingset_refault_file − init_ws_refault) × 100 / (base_file_lru + 1) + prev_thrash_growth`——`workingset_refault` 是“文件页被回收后又被回读”的累计页数，`base_file_lru = nr_inactive_file + nr_active_file` 是窗口起点的 file cache 页数；跨过 `THRASHING_RESET_INTERVAL_MS` 窗口时把本窗口增长率折算进 `prev_thrash_growth` 并按 `windows_passed` 右移衰减（增长率 ≥ `thrashing_limit` 时保留），kill 后重设基线并清零 `prev_thrash_growth`。`pgscan/pgsteal` 口径衡量的是“扫描了多少页才回收到一页”，适合表达同步回收效率；`workingset_refault` 口径直接衡量“被回收的页又被缺页读回来”，更贴近 `ro.lmk.thrashing_limit` 的 README 语义。`refault.py`（4.6 节）按 lmkd.cpp 口径建模，`LmkdStrategy(thrashing_source="refault")` 已可把该口径作为 thrashing 门槛输入（默认仍为 `pgscan` 口径以兼容既有用例））
11. `LmkdStrategy(thrashing_source="refault")` 和默认 `pgscan` 口径在什么场景下会给出不同判定？`thrashing_limit_decay` 怎么作用到 refault 口径？（答：`pgscan/pgsteal` 同步增长时 pgscan 口径恒为 0%、`reclaim_effective` 一直放行内核回收，而把 `lmkd_thrashing_source` 换成 `refault` 后，被回收文件页反复回读会让窗口 thrashing 超过有效阈值 → 放行 MEDIUM 杀进程；`knowledge/12` 7.7 节走查里同一 7 步序列 pgscan 口径 7 步全 `reclaim_effective`、victim 存活，refault 口径第 7 步 `121% > 100%` 杀掉 victim。`thrashing_limit` 在 NONE 时每轮减步长、抖动命中时加步长，refault 口径用这个**有效阈值**做比较和窗口衰减，所以压力解除后阈值降低、更早把回读判成抖动）

## 8. 自查清单

- [ ] 能在真机上 `cat /proc/pressure/memory` 并解释四个字段
- [ ] 能读懂 `lmkd` 日志，找到被杀的进程、分数、原因
- [ ] 能说清 `ro.lmk.*` 中至少 5 个属性作用
- [ ] 能用 `scripts/parse_lmkd.py` 统计出 kill 热点进程
- [ ] 读过 `system/memory/lmkd/lmkd.cpp` 的 `init_psi_monitors()` 与 victim 选择逻辑
- [ ] 能说清 `ro.lmk.thrashing_limit` 与 `swap_free_low_percentage` 分别在什么时候阻止 LMKD 杀进程
- [ ] 能用 `lmkd_policy.LmkdStrategy` 复现一次「滞回降级」与「kill_timeout 冷却」
- [ ] 能用 `lmkd_props.parse_lmkd_props` 把 `getprop` 的 `ro.lmk.*` 解析成 `LmkdConfig`（18 个属性全覆盖），识别非法/未知属性，并用 `diff_lmkd_props` 对比调参前后两套属性
- [ ] 能解释 `swap_compression_ratio=2` 时 `swap_low` 可能从 True 变 False 的原因、ratio=0 的“忽略余量”语义，以及 `lowmem` 兜底为何在 level=NONE 也会杀按 701 门槛（4.5）
- [ ] 能手算 `WorkingsetThrashTracker` 的窗口跨窗衰减：基线 file 999 页、`observe(1500, 500, 1999)` 得 `50 >> 1 = 25`，窗内再叠 `prev_thrash_growth` 得 35 / 65；并说清 kill 后 `reset_after_kill` 为什么要清零 `prev_thrash_growth`（4.6）
- [ ] 能说清 `thrashing_source="pgscan"` 与 `"refault"` 的区别、`MemorySample.workingset_refault_pages / file_cache_pages` 的语义，以及 `LmkdStrategy` 在 refault 口径下为什么用**有效阈值**（衰减后的 `thrashing_limit`）做比较并在 kill 后 `reset_after_kill`（4.6）
- [ ] 能用 `lmkd_whatif.run_grid` 对两个 `ro.lmk.*` / 反压参数做联合扫描，并用 `pivot` 解释为什么单轴 `marginal` 均值会掩盖交叉效应（4.4、knowledge/12 7.8）
