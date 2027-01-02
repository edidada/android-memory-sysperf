# 04 Cgroup v1 / v2 与内存控制

> JD 能力点：理解 cgroup v1/v2，结合 PSI 做进程组内存治理。
> 对应代码验证：`code/python/sysperf/cgroup.py`（解析 `memory.events` 与 `/proc/<pid>/cgroup`）；`code/python/sysperf/memcg.py`（per-group 内存控制模型：`memory.high` 节流 / `memory.max` 组内 OOM / `memory.oom.group` 整组 OOM 击杀 / 按组 PSI / 换出代价 `compress_ms` · `swap_cost_some` / 换入代价 `swap_in_kb` · `swap_in_ms` · `swap_in_cost_some`，见第 4.2、4.5、4.6 节）；`code/python/sysperf/memcg_whatif.py`（限额调参 what-if 扫描：`memory.high` / `memory.max` / `memory.oom.group` / 共享 zram 上限 / 压缩比 / 换出代价系数 / 换入预算与换入代价系数，见第 4.3、4.5、4.6 节）；`code/python/sysperf/memcg_cost_benefit.py`（限额的代价-收益预设扫描与帕累托 / 评分：换出代价 `compress_ms` · `swap_cost_some` + 换入代价 `swap_in_kb` · `swap_in_ms` · `swap_in_cost_some` · `total_swap_ms` 与 `memcg.swap_in_kb_per_group_per_step` / `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb` 三条可选换入轴，见第 4.4、4.7 节）；`code/python/sysperf/whatif_query.py`（what-if 查询层公共实现，与 `lmkd_whatif` 共用，见 knowledge/12 第 7.15 节）。

## 1. cgroup 是什么

- Linux 内核机制，把进程按"组"组织起来，对整组做资源控制（内存、CPU、IO、freezer 等）；
- Android 用它在 App 之间做资源隔离和优先级控制；
- 查一个进程在哪个组：`cat /proc/<pid>/cgroup`。

示例输出（v1）：`5:memory:/uid_10123/pid_5678`

示例输出（v2）：`0::/uid_10123/pid_5678`

## 2. v1 vs v2 差异（重点对比）

| 维度 | cgroup v1 | cgroup v2 |
| --- | --- | --- |
| 层级 | 每种控制器一棵独立树 | 统一单层级（unified hierarchy） |
| 挂载 | 多个挂载点（如 `/sys/fs/cgroup/memory`） | 单个挂载点（通常 `/sys/fs/cgroup`） |
| 进程归属 | 一个进程可在不同控制器树中不同位置 | 所有控制器共享同一层级位置 |
| 内存上限接口 | `memory.limit_in_bytes` | `memory.max` |
| 软限制 | `memory.soft_limit_in_bytes` | `memory.high`（节流，不直接杀） |
| 保护 | 无对应 | `memory.min` / `memory.low` |
| 事件统计 | `memory.oom_control`、`memory.failcnt` | `memory.events`（聚合 `low/high/max/oom/oom_kill`） |
| PSI | 无 | 每个 cgroup 有 `memory.pressure` |

> Android 侧：内核版本（GKI）与厂商配置决定启用 v1 还是 v2；新设备/新内核更多采用 v2。以你实际机器的 `/proc/cgroups`、`/proc/<pid>/cgroup` 为准，不要死背"某版本一定用 v2"。

## 3. v2 内存控制器关键文件

| 文件 | 含义 |
| --- | --- |
| `memory.current` | 当前内存使用量 |
| `memory.max` | 硬上限，超过触发回收，仍不够则 OOM kill（组内） |
| `memory.high` | 软上限，超过会被节流（throttle）并增加回收压力，不直接杀 |
| `memory.low` / `memory.min` | 保护：回收时尽量不回收这里的内存 |
| `memory.stat` | 细分统计（anon/file/slab/…） |
| `memory.events` | 事件计数：`low`、`high`、`max`、`oom`、`oom_kill`、`oom_group_kill` |
| `memory.pressure` | 该 cgroup 的 PSI（some/full） |

`memory.events` 样例：

```
low 0
high 1024
max 3
oom 0
oom_kill 0
oom_group_kill 0
```

**读法**：`high` 很大说明该组长期被节流（体验可能变差）；`max` 非零说明触顶回收；`oom_kill` 非零说明组内已发生 OOM 杀进程。

## 4. Android 中的实际用法

- 每个 App（uid）有自己的 cgroup 路径，如 `/uid_10123/pid_5678`；
- 系统按进程重要性把进程分到不同 cgroup，用内存限制/保护实现"重要进程不被回收、不重要进程被优先回收"；
- 结合 LMKD：LMKD 可以用 cgroup 信息辅助判断，cgroup 也承担部分"按组限制"的职责；
- freezer 控制器：Android 的 Cached App Freezer 依赖 cgroup freezer（v2 用 `cgroup.freeze`），见 `knowledge/05-freezer-cached-keepalive.md`。

> 具体 Frameworks 层代码可搜 `Process.setProcessProfile`、`Cgroup` 相关 native/JNI 实现，以及 `ActivityManagerConstants` 中与 cgroup 相关的配置。

### 4.1 hybrid 环境：`/proc/<pid>/cgroup` 同时出现 v1 与 v2 行时怎么选

部分机型/内核同时挂了 cgroup v1 控制器与 v2 统一层级，`/proc/<pid>/cgroup` 会像这样混着输出（**行顺序不保证**）：

```
0::/user.slice/user-0.slice          ← v2 统一层级（controllers 为空）
3:cpu,io:/uid_10123/pid_5678         ← v1 的 cpu/io 控制器
5:memory:/uid_10123/pid_5678         ← v1 的 memory 控制器（真正要用的内存组）
```

解析规则（`code/python/sysperf/cgroup.py: find_memory_cgroup`，已由单测覆盖）：

1. **先按控制器精确匹配**：`controllers` 按逗号切分（去空白）后包含 `memory` 的条目优先返回；
2. **找不到再回退统一层级**：`hierarchy == "0"` 的条目（纯 v2 设备只有这一行）；
3. 两者都没有才报错 `ValueError`。

反面教材（修复前的写法）：`if "memory" in controllers or entry["hierarchy"] == "0": return ...`，遍历到第一行 `0::` 就直接返回了 v2 路径，后续读 `memory.events` / `memory.max` 会读错文件甚至不存在。面试时这也是一个好例子：**"存在性判断"和"优先级判断"不能混在一个 if 里**。

真机核对命令：`adb shell cat /proc/<pid>/cgroup` + `adb shell cat /proc/cgroups` + `adb shell mount | grep cgroup`（`scripts/mem_snapshot.sh` 已自动采集为 `proc_cgroups.txt`、`cgroup_mounts.txt`）。

### 4.2 per-group 内存控制模型：`memory.high` 节流 / `memory.max` 组内 OOM / 按组 PSI（`memcg.py`）

`cgroup.py` 只解析 `memory.events` 文本；`memcg.py` 把「每个 App 一个内存组」这一层的语义做成可回放的教学模型
（整机视角的回收仍是 `reclaim_sim.py` 的职责，两者目前互不替代）。

**对象与配置**

| 对象 | 口径 |
| --- | --- |
| `MemcgGroupConfig(name, high_kb=0, max_kb=0, oom_group=False, low_kb=0)` | 一个组的限额（0 = 未设置）；`name` 非空、数值非负；`oom_group` 对应 `memory.oom.group`（True = 整组一起杀，必须 bool，见 4.5）；`low_kb` 对应 `memory.low`（`memory.low` 保护线，默认 0 = 不保护；加在字段表末尾，旧位置参数 `(name, high_kb, max_kb, oom_group)` 仍兼容）——组内 high / max 回收**不看**它（自己的限额触发的回收不受 low 保护），只被 `memcg_global.py` 的整机回收供体计划读取（见 4.8） |
| `MemcgMember` | 组内进程账本：`name / pid / group / oom_score_adj / anon_kb / file_kb / state / killed / swapped_kb / zram_kb` |
| `MemcgConfig(zram_limit_kb=0, compress_ratio=2.0, psi=PsiDynamicsConfig(), kill_adj=900, kill_heaviest=True, compress_ms_per_mb=0.0, swap_cost_some_per_mb=0.0, swap_in_kb_per_group_per_step=0, swap_in_decompress_ms_per_mb=0.0, swap_in_cost_some_per_mb=0.0)` | 全机共享 zram 上限与压缩比（必须 > 1）、per-cgroup PSI 配置、组内 OOM 的 adj 门槛、换出代价系数（见 4.4）、组内换入预算与换入代价系数（默认 0 = 不换入，见 4.6） |
| `MemcgCharge(pid, anon_kb=0, file_kb=0)` | 一次内存分配（charge）；两项都为 0 视为空操作，不算「本步收到 charge」 |
| `MemcgSimulator(groups, members, config=..., free_kb=...)` | `step(charges, ts_ms) / run(steps)`：按步 charge → （`swap_in_kb_per_group_per_step > 0` 时）每组从 zram 换入（见 4.6）→ 对本步收到 charge **或发生换入**的组做限额检查 → 输出 `MemcgStepResult`（每组 `MemcgGroupStep` + 宿主 `free_kb / zram_used_kb`）；组内回收拆成两个原语：`_reclaim_files(group, need_kb)`（只收文件页，1:1 释放 `free_kb`）与 `_swap_out(group, need_kb)`（只换出匿名页到共享 zram，净释放 `x − int(x / ratio)`），`_reclaim(group, need_kb) = _reclaim_files + _swap_out`（行为与旧实现逐字段一致）——整机回收层 `memcg_global.py` 的两段阶梯直接调这两个原语（见 4.8）；访问器 `group_names`（组配置顺序元组）与 `group_config(group)`（未知组 `KeyError`） |

**单步判定（`MemcgSimulator._enforce`）**

1. **`memory.high`（软上限）**：入口 usage > `high_kb` → 记 `high` 事件一次 → 组内回收 `usage − high_kb`：先回收 cached/frozen
   成员的文件页（按 `oom_score_adj` 降序、pid 升序），不够再把匿名页换出到共享 zram（净释放 `x − int(x / ratio)`）；回收后仍
   > high → 记一次**节流**（`high_throttled=True`、`throttled_steps += 1`，不杀进程）；
2. **`memory.max`（硬上限）**：max 检查时 usage > `max_kb` → 记 `max` 事件一次 → 再组内回收 `usage − max_kb`；仍 > max →
   记 `oom` 事件一次，并在组内选 victim：存活且 `oom_score_adj >= kill_adj` 的成员按 `lmkd.select_victim`（adj 最大；同分
   `kill_heaviest=True` 取 rss 最大、再取 pid 最大，`False` 取 pid 最小）→ 杀触发者（`oom_kill += 1`，释放 `anon + file + zram_kb`），
   一次 charge 最多触发一次 OOM；没有够格候选就只记 `oom`、不杀（同 `reclaim_sim` 的 `blocked_reason="no_victim"` 思路）。
   `oom_group=True`（`memory.oom.group=1`）时同一次触发里先杀触发者、再把组内其余 adj 达标存活成员按 `(-adj, pid)` 全部杀掉
   （`oom_kill += 被杀进程数`、`oom_group_kill += 1`，触发者之外的 pid 记在 `MemcgOomKill.group_killed_pids`，详见 4.5）；
3. **per-cgroup PSI**：每组持有一份 `psi_dynamics.PsiDynamics`。本步触发过 high 或 max 回收 → `observe(direct_reclaim)`
   （some +15、连续两步起 full +12）；发生了组内 OOM kill → 再 `relieve()`（×0.4，整组杀也只 `relieve()` 一次）；本步未触发任何限额（含没收到 charge、
   或只发生了换入而没超限）→ `observe(ok)` 衰减。叠加顺序固定为 `observe` → `add_some(换出代价 swap_cost_some)` →
   `add_some(换入代价 swap_in_cost_some)` → `relieve()`（见 4.4 / 4.6，与 `reclaim_sim` 的 swap_cost / swap_in 顺序同口径）。
   一个组被自己的 high 节流时，**全机 `/proc/pressure/memory` 可能很低，但该组 `memory.pressure` 的 some 很高**——
   per-cgroup PSI 就是用来定位「是哪个组在 stall」的；
4. **事件计数按「步」**（不是内核内部事件次数）：`low` 恒 0；`oom_kill` 按**被杀进程数**（单杀 +1、整组杀 N 个 +N，`oom_kills == len(killed_pids)`）；
   `oom_group_kill` 按整组杀触发次数；`events()` 的键与 `cgroup.parse_memory_events`
   一致，`memory_events_text()` / `memory_pressure_text()` 可被 `cgroup.parse_memory_events` / `psi.parse_psi` 原样解析回去
   （单测做往返对账），因此真机 `cat .../memory.events` / `memory.pressure` 的结果可以直接用同一套解析器对比。

**走查 M：`memory.high` 节流 + 组间隔离（`tests/test_memcg.py`）**

配置：组 `bg`（high=1 000，max 未设）、`fg`（无限额）；`MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)`、初始 `free_kb=5 000`；
成员 `bg_ui`（pid 101，adj 500，anon 300，ACTIVE）、`bg_worker`（pid 102，adj 900，anon 400 + file 200，CACHED）、`fg_app`（pid 201，adj 0，anon 500，ACTIVE）。
5 步 charge：`(0) 101 +300 / 201 +200`、`(1 000) 102 +500 / 201 +300`、`(2 000) 101 +300 / 201 +200`、`(3 000) 101 +400 / 201 +100`、`(4 000) 空`：

| 步 | bg 入口 usage | bg 动作（回收 / 换出） | bg 结束 usage | bg some / full | fg usage | 宿主 free / zram_used |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 200 | high 回收文件页 200（bg_worker 200→0） | 1 000 | 15.0 / 0.0 | 700 | 4 700 / 0 |
| 2 | 1 500 | 换出 500（cost 250） | 1 000 | 30.0 / 12.0 | 1 000 | 4 150 / 250 |
| 3 | 1 300 | 换出 300（cost 150） | 1 000 | 45.0 / 24.0 | 1 200 | 3 800 / 400 |
| 4 | 1 400 | 换出剩余 100（cost 50），仍超 300 全是 active 的 bg_ui → **节流** | 1 300 | 60.0 / 36.0 | 1 300 | 3 350 / 450 |
| 5 | —（无 charge） | 不检查，PSI 按 ok 步衰减（60×0.5、36×0.5） | 1 300 | 30.0 / 18.0 | 1 300 | 3 350 / 450 |

汇总：`bg` `high_events=4 / throttled_steps=1 / reclaimed_file_kb=200 / swapped_kb=900 / peak_usage_kb=1 500 / psi_peak=60.0 / 36.0`；
`fg` 事件与 PSI 全 0、`peak_usage_kb=1 300`；`zram_peak_kb=450`、`free_kb=3 350`；末尾 `bg_worker` 的 900 kB 匿名页全在 zram
（`zram_kb=450`），`bg_ui` 的 1 300 kB active 页不可回收。

**同场景无限额基线**（`bg` 不设 high/max，其余完全相同）：`bg` usage `1 200 → 1 700 → 2 000 → 2 400 → 2 400`、`peak=2 400`、
事件与 PSI 全 0、宿主 `free_kb=2 700`、zram 0。对比：

- `memory.high` 把 `bg` 的常驻占用从 2 400 钉到 1 300（超出的 300 = 不可回收的 active 匿名页）；`fg` 的 usage 两轮完全相同
  （700 → 1 300，邻居被节流不影响它）；
- 宿主 `free_kb` 3 350 vs 2 700：多出的 650 = 回收文件页 200 + 换出净释放（250 + 150 + 50）；代价是 900 kB 匿名页被压进
  zram 450 kB，且该组自己的 `memory.pressure` some 峰值到 60.0（`fg` 仍是 0.0）——全机 PSI 看不到这份 stall，只有该组的
  `memory.pressure` 看得到；
- 台账不变量：`free_kb + Σ存活成员(anon + file) + zram_used_kb` 全程恒为 6 400（charge 只是把空闲搬进成员，回收 / 换出 / kill
  只是搬回去；单测与基准都断言这一条）。

**走查 N：`memory.max` 触顶 → 组内 OOM kill → 无可杀候选**

组 `app`（high=1 000、max=1 300）；`MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)`、`free_kb=4 000`；成员 `app_ui`
（301，adj 300，anon 400，ACTIVE）、`app_cache`（302，adj 900，anon 400，CACHED）、`app_service`（303，adj 600，anon 100 + file 100，CACHED）；
初始 usage 1 000：

| 步 | charge | 入口 usage | high 段 | max 段 | 结束 usage | some / full |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 303 +300 file | 1 300 | 文件页 300 → 1 000 | 未触顶 | 1 000 | 15.0 / 0.0 |
| 2 | 301 +500 anon | 1 500 | 文件 100 + 换出 app_cache 400（cost 200）→ 1 000 | 未触顶 | 1 000 | 30.0 / 12.0 |
| 3 | 301 +500 anon | 1 500 | 换出 app_service 100（cost 50）→ 1 400，**节流** | 1 400 > 1 300、回收 0 → **OOM**：杀 `app_cache`（组内唯一 adj ≥ 900；无常驻页，只释放 zram 压缩块 200） | 1 400 | 45×0.4 = 18.0 / 24×0.4 = 9.6 |
| 4 | 301 +100 anon | 1 500 | 无可回收页，**节流** | 1 500 > 1 300 → `oom` 事件再 +1，但存活成员 adj 只有 300 / 600（< 900）→ **不杀** | 1 500 | 33.0 / 9.6 |
| 5 | 空 | — | 不检查 | — | 1 500 | 16.5 / 4.8 |

汇总：`high_events=4 / max_events=2 / oom_events=2 / oom_kills=1 / throttled_steps=2 / reclaimed_file_kb=400 / swapped_kb=500 /
killed_pids=[302] / psi_peak_some=45.0 / psi_peak_full=24.0`；宿主 `free_kb=3 450`、`zram_used_kb=50`、`zram_peak_kb=250`。
注意步 3 里 `app_cache` 的 400 kB 换出页随进程死亡一起消失（zram 里剩的 50 kB 压缩块属于 `app_service`），而 `oom`（OOM 条件成立）
与 `oom_kill`（真的杀到了）是两个独立计数。

**边界与教学简化**（与内核真实实现的差距）

- 只有收到 charge 的组才检查限额（内核也是在 charge 路径触发 high/max 回收）；没有分配但 usage 仍超 high 的组不会被反复
  「节流」，也不记事件；
- 组内回收只动 cached / frozen 成员（同 `reclaim_sim` 的教学口径），active 进程的页不回收——这正是走查 M 步 4 节流、
  走查 N 步 4 停在 1 500 的原因；
- `memory.low`（组间相对保护）在本模块里只作为 `MemcgGroupConfig.low_kb` 字段存在、组内限额检查不看它；整机水位（kswapd / direct reclaim）
  与「整机回收遵守各组 `memory.low`」的联动在 4.8 的 `memcg_global.py`（`MemcgGlobalLink`）里建模，LMKD 杀进程仍是 `reclaim_sim.py` 的职责；
  本模块只有「组内限额 + 共享 zram + 组内 OOM + per-cgroup PSI」；
- 事件计数按「步」近似内核按事件计数的 `memory.events`；`memory.oom.group`（整组一起杀）的建模与走查 S / T 见 4.5，默认 `oom_group=False` 时 `oom_group_kill` 恒 0；
- 组内换入（swap-in）默认关闭（`swap_in_kb_per_group_per_step=0`，旧行为逐字段不变）；开启后的换回路径、换入代价与走查 U / V 见 4.6：
  本步发生换入的组视同收到 charge 做一次限额检查，所以「换入 → usage 回升超 high → 又被换出」的组内抖动会自然出现；
- 所有数值都是教学取值下的确定性回放，不是真机标定；真机对比请用 `cat /sys/fs/cgroup/<path>/memory.events` 与
  `memory.pressure` 的实测文本走同一套解析器。

### 4.3 限额调参 what-if 扫描：`memory.high` / `memory.max` / 共享 zram 上限 / 压缩比（`memcg_whatif.py`）

4.2 的 `MemcgSimulator` 只能回放一组给定的限额；真机调优更常问的是「换一个取值会怎样」：给后台组 `memory.high` 设 1 000 还是 1 600？
共享 zram 上限从 0 加到 1 000 能不能把那 3 步节流换成 1 步换出？`memory.max` 卡在 1 300 会不会换来一次组内 OOM kill，还是留到 1 600
让它只节流不杀？`memcg_whatif.py` 把 4.2 的仿真器当成内核，对「限额参数 → 取值序列」的笛卡尔积逐点新建成员账本回放同一段 charge，
把结果汇总成可查询、可评分、可求帕累托前沿的表。

**对象与轴**

| 对象 | 口径 |
| --- | --- |
| 轴 `memcg.<字段>` | `MemcgConfig` 的标量数值字段：`zram_limit_kb / compress_ratio / kill_adj / compress_ms_per_mb / swap_cost_some_per_mb / swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`（嵌套的 `psi` 与 bool 的 `kill_heaviest` 不是轴；换入三轴见 4.6） |
| 轴 `group.<组名>.<字段>` | 某个组的限额字段 `high_kb`（`memory.high`）/ `max_kb`（`memory.max`）/ `oom_group`（`memory.oom.group` 的 bool 轴，见 4.5）/ `low_kb`（`memory.low` 保护线，默认 0；纯组内回放里它不改变任何指标——只有 4.8 的 `MemcgGlobalLink` 读它）；组名必须在 `base_groups` 里，否则 `ValueError` |
| `parse_axis` / `canonical_axis_name` | 解析成 `(kind, group, field)` 与规范名 `memcg.<字段>` / `group.<组名>.<字段>` |
| `apply_axes(groups, config, params)` | `dataclasses.replace` 生成新组限额与新配置（frozen，不改原对象）；负限额、`compress_ratio <= 1`、`kill_adj` 越界、`oom_group` 非 bool、换入三字段越界在构造校验时 `ValueError` |
| `flatten_memcg_summary(summary)` | 把 `summary()` 扁平化成指标：`group.<组名>.<字段>`（usage / peak_usage / high·max·oom·oom_kills·oom_group_kills 事件 / throttled_steps / reclaimed_file_kb / swapped_kb / compress_ms / swap_cost_some / swap_in_kb / swap_in_ms / swap_in_cost_some / PSI 当前与峰值 / killed_pids）+ 跨组汇总 `oom_kills_total / oom_group_kills_total / throttled_steps_total / reclaimed_file_kb_total / swapped_kb_total / compress_ms_total / swap_cost_some_total / swap_in_kb_total / swap_in_ms_total / swap_in_cost_some_total` |
| `run_memcg_grid(base_groups, members_factory, steps, axes, *, config=None, free_kb=0, max_points=256)` | 逐点 `apply_axes` → `members_factory()`（新成员账本）→ `MemcgSimulator(...).run(steps)` → 扁平指标 + 派生 `free_floor_kb`（全程宿主空闲最低点）+ `kill_steps`（出现组内 OOM kill 的 1-based 步号）；非法组合包成 `参数组合 {...} 非法: ...`；空轴 / 空取值 / 未知组 / 总点数超 `max_points` → `ValueError` |
| `MemcgWhatIfPoint` | `params`（规范轴名 → 值）、`summary`（扁平指标）、`kill_steps`；派生 `first_oom_kill_step`（无 kill 为 None）/ `oom_kill_steps`（发生 kill 的步数） |
| `MemcgWhatIfResult` | `find`（可只给部分轴；不唯一 / 无匹配 / 未知轴分别 `ValueError` / `KeyError` / `ValueError`）、`values`、`best(minimize=)`、`marginal`（单轴均值 = 主效应）、`pivot`（两轴交叉表）、`pivot3`（三轴交叉表，其余轴取均值）、`pivot_n(axes, metric)`（通用 N 轴交叉表：1 轴 == `marginal`、2 轴 == `pivot`、3 轴 == `pivot3`；键按 `axes` 顺序做 product，未选轴取均值）、`pareto(metrics, maximize=())`（多指标帕累托前沿：`a` 支配 `b` ⇔ 全部指标不差于 `b` 且至少一项严格更优，向量完全相同的只留先出现的）、`score(weights, maximize=())`（min–max 归一化加权评分、`round(…, 6)` 升序稳定排序）、`rows`；这些方法都委托公共模块 `whatif_query.py`（与 `lmkd_whatif.WhatIfResult` 共用同一份实现与报错文案，见 knowledge/12 第 7.15 节） |

**走查 O：`group.bg.high_kb × memcg.zram_limit_kb`（6 点全字段手算，底配置同走查 M）**

底：组 `bg`（high 基准 1 000，被轴替换）、`fg`（无限额）；`MemcgConfig(zram_limit_kb=1 000, compress_ratio=2.0)`、`free_kb=5 000`；成员与 5 步 charge 同走查 M
（`bg_ui` 101 adj 500 anon 300 ACTIVE、`bg_worker` 102 adj 900 anon 400 + file 200 CACHED、`fg_app` 201 adj 0 anon 500 ACTIVE）。
网格轴 `group.bg.high_kb ∈ {0, 1 600}`、`memcg.zram_limit_kb ∈ {0, 1 000}`（`high` 外层、`zram` 内层的笛卡尔积顺序）：

| high_kb | zram_limit_kb | bg 峰值 | bg 末尾 usage | high 事件 | 节流步 | 回收文件页 | 换出 | bg PSI 末态 some/full | bg PSI 峰值 some/full | fg usage | 宿主 free | zram_used / peak | free 底 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 0 | 2 400 | 2 400 | 0 | 0 | 0 | 0 | 0.0 / 0.0 | 0.0 / 0.0 | 1 300 | 2 700 | 0 / 0 | 2 700 |
| 0 | 1 000 | 2 400 | 2 400 | 0 | 0 | 0 | 0 | 0.0 / 0.0 | 0.0 / 0.0 | 1 300 | 2 700 | 0 / 0 | 2 700 |
| 1 000 | 0 | 2 200 | 2 200 | 4 | 3 | 200 | 0 | 30.0 / 18.0 | 60.0 / 36.0 | 1 300 | 2 900 | 0 / 0 | 2 900 |
| 1 000 | 1 000 | 1 500 | 1 300 | 4 | 1 | 200 | 900 | 30.0 / 18.0 | 60.0 / 36.0 | 1 300 | 3 350 | 450 / 450 | 3 350 |
| 1 600 | 0 | 2 200 | 2 200 | 3 | 2 | 200 | 0 | 22.5 / 12.0 | 45.0 / 24.0 | 1 300 | 2 900 | 0 / 0 | 2 900 |
| 1 600 | 1 000 | 2 000 | 1 600 | 3 | 0 | 200 | 600 | 22.5 / 12.0 | 45.0 / 24.0 | 1 300 | 3 200 | 300 / 300 | 3 200 |

读表（行号 1–6）：

- 不设 high（第 1、2 行）：两组都不回收，`bg` 涨到 2 400、宿主 `free` 只剩 2 700，zram 有没有容量都用不上（没触发回收，两行逐字段相同）；
- 只设 high=1 000、zram=0（第 3 行）：步 1 回收文件页 200 后 `bg` 回到 1 000，但步 2–4 需要换出的匿名页无处可放，停在 2 200
  （1 300 active + 900 cached 匿名页），节流 3 步、`free` 2 900；
- high=1 000 + zram=1 000（第 4 行，即走查 M）：换出 900（cost 450）把 `bg` 钉回 1 300、节流降到 1 步、`free` 3 350、`zram_peak` 450；
- high=1 600（第 5、6 行）：步 1 入口 1 700 才第一次超限（回收文件页 100），步 2 又要「文件页 100 + 换出 200」，步 3 再换出 400，
  `high` 事件 3 次；zram=0 时节流 2 步（第 5 行），zram=1 000 时零节流、`free` 3 200、`zram_peak` 300，但入口峰值 2 000 比 high=1 000 的 1 500 高
  （`peak_usage_kb` 在回收前的入口 usage 上记）。

查询示例（`tests/test_memcg_whatif.py` 断言）：

- `marginal("group.bg.high_kb", "free_kb")` → `{0: 2 700.0, 1 000: 3 125.0, 1 600: 3 050.0}`（high=1 000 的主效应最好：1 600 只有配 zram 时才能把 `bg` 压住）；
- `pivot("group.bg.high_kb", "memcg.zram_limit_kb", "group.bg.peak_usage_kb")` 六格即上表峰值；
- `pareto(("group.bg.peak_usage_kb", "group.bg.throttled_steps", "zram_peak_kb"))` 前沿 = 第 1、4、5、6 行
  （第 2 行与第 1 行向量相同只留第 1 行；第 3 行 `(2 200, 3, 0)` 被第 5 行 `(2 200, 2, 0)` 支配）；
- `score({"group.bg.peak_usage_kb": 1.0, "group.bg.throttled_steps": 1.0})` 排名分数 `[0.333333, 0.555556, 1.0, 1.0, 1.444444, 1.777778]`
  （第 4 行最优、第 3 行最差）；`pareto(("group.bg.throttled_steps", "free_kb"), maximize=("free_kb",))` 只剩第 4、6 行。

**走查 P：`group.app.max_kb × memcg.compress_ratio`（6 点：只节流 / 组内 OOM kill / max 留到 1 600 / 压缩比 4.0）**

底：组 `app`（high=1 000、max 基准 1 300 被轴替换）；`MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)`、`free_kb=4 000`；成员与 5 步 charge 同走查 N。
轴 `group.app.max_kb ∈ {0, 1 300, 1 600}` × `memcg.compress_ratio ∈ {2.0, 4.0}`，6 点的 `high` 段行为一致（`high_events=4`、末尾 usage 1 500、峰值 1 500、回收文件页 400、换出 500、节流 2 步）：

| max_kb | ratio | max / oom 事件 | oom_kill | 被杀 pid（步） | PSI 末态 some/full | PSI 峰值 some/full | 宿主 free | zram_used / peak | free 底 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2.0 | 0 / 0 | 0 | — | 30.0 / 18.0 | 60.0 / 36.0 | 3 250 | 250 / 250 | 3 250 |
| 0 | 4.0 | 0 / 0 | 0 | — | 30.0 / 18.0 | 60.0 / 36.0 | 3 375 | 125 / 125 | 3 375 |
| 1 300 | 2.0 | 2 / 2 | 1 | 302（步 3） | 16.5 / 4.8 | 45.0 / 24.0 | 3 450 | 50 / 250 | 3 450 |
| 1 300 | 4.0 | 2 / 2 | 1 | 302（步 3） | 16.5 / 4.8 | 45.0 / 24.0 | 3 475 | 25 / 125 | 3 475 |
| 1 600 | 2.0 | 0 / 0 | 0 | — | 30.0 / 18.0 | 60.0 / 36.0 | 3 250 | 250 / 250 | 3 250 |
| 1 600 | 4.0 | 0 / 0 | 0 | — | 30.0 / 18.0 | 60.0 / 36.0 | 3 375 | 125 / 125 | 3 375 |

读表（行号 1–6）：

- `max=0`（不设硬上限，第 1、2 行）：`high` 段照常回收 / 换出、节流 2 步，宿主 `free` 3 250（ratio 4.0 时 3 375，
  压缩块从 250 降到 125，少占 125）；
- `max=1 300`（第 3、4 行，ratio 2.0 即走查 N）：步 3 触顶、回收 0 → 组内 OOM 杀 `app_cache`（唯一 adj ≥ 900，只剩 zram 压缩块可释放：
  ratio 2.0 释放 200、ratio 4.0 释放 100），`free` 比不设 max 多 200（3 450 vs 3 250；ratio 4.0 时只多 100：3 475 vs 3 375），
  组内 PSI 峰值从 60.0 / 36.0 降到 45.0 / 24.0、末态 16.5 / 4.8（kill 后 `relieve()` 把该组压力打下去）；
- `max=1 600`（第 5、6 行）：`high` 段稳不住的 1 500 一直低于 1 600，max 永不触顶，与 `max=0` 逐字段相同
  （`1 600` 实际只起「不杀」的作用；要让它触发 OOM 得压到 ≤ 1 500 这个 high 回收后仍可能达到的值）；
- `marginal("memcg.compress_ratio", "free_kb")`：ratio 2.0 均值 3 316.666…、4.0 均值 3 408.333…，主效应 +275/3 ≈ +91.67
  （max=0/1 600 各 +125，被杀点只 +25：压缩块小了解压 / 释放账也小）。

**边界与教学简化**

- 内核仍是 4.2 的 `MemcgSimulator`：只在本步收到 charge（或发生换入）的组上检查限额、只回收 cached/frozen 成员、事件按步计数；
  `memory.low` 已作为 `group.<组名>.low_kb` 轴出现（见 4.8），但纯组内回放不看它——`memory.low` 只在整机回收（`memcg_global.MemcgGlobalLink`）里生效，
  整机水位与 `memcg` 的联动也只在 4.8 的联动层里做（`memcg_whatif` 本身仍是纯组内 what-if；`memory.oom.group` 见 4.5、换入预算与代价见 4.6），what-if 只负责「换参数重放」；
- 每个点调用一次 `members_factory()` 新建成员账本（`MemcgMember` 会被仿真改写，跨点复用会串账）；`MemcgCharge` 是 frozen 的，可在各点共享；
- 轴值不做类型转换：`compress_ratio` 传整数 2 也能跑，但 `find` 用 `==` 匹配，轴值与查询值请用同一种数值类型；
- 点数由 `max_points`（默认 256）守住，避免轴 / 取值过多把 CI 拖垮；所有数值是教学取值下的确定性回放，不是真机标定。

### 4.4 限额的代价-收益账本：换出压缩耗时 + some 代价 + `memcg_cost_benefit.py`（走查 Q / R）

4.3 只回答「换一个限额取值会怎样」，没有给"代价"定价。把后台组 `memory.high` 压到 1 000：宿主 `free` 多 650、组峰值从 2 400
降到 1 500，但这不是免费的——更多的节流步数（`throttled_steps`，分配被放慢）和更多的 zram 换出（`swapped_kb` → 压缩 CPU 耗时
`compress_ms`、换出推高的该组 some `swap_cost_some`）。4.2 的 `MemcgConfig` 新增两个换出代价系数（默认 0.0 = 不计代价，旧行为逐字段不变），
4.4 在其上做「限额 × zram 上限（× 压缩代价 / 压缩比）」的代价-收益预设扫描。

**对象与口径**

| 对象 | 口径 |
| --- | --- |
| `MemcgConfig.compress_ms_per_mb` / `swap_cost_some_per_mb` | 换出代价系数（默认 0.0）；`compress_ms(kb) = swap_cost_some(kb) = round(kb × 系数 / 1024, 3)`，`kb <= 0` 或系数为 0 → 0.0；负值 / NaN → `ValueError`（`not (x >= 0.0)`） |
| 结算时机（`MemcgSimulator._enforce`） | 组内 `_reclaim`（high / max 两段**各自**结算一次）换出 `s` kB 原始匿名页 → 本步 `compress_ms += compress_ms(s)`、`swap_cost_some += swap_cost_some(s)`；PSI 顺序：`observe(direct/ok)` → 若 `swap_cost_some > 0` 则 `add_some(swap_cost_some)` → 若本步有 kill 则 `relieve()`（与 `reclaim_sim` 的 swap_cost 顺序同口径，kill 后折扣把叠加的代价一起 ×`relief_factor`） |
| `MemcgGroupStep.compress_ms` / `.swap_cost_some` | 本步该组换出代价（未收到 charge 的组为 0.0） |
| `summary()["groups"][组]["compress_ms" / "swap_cost_some"]` | 该组累计换出代价；`flatten_memcg_summary` 原样进 `group.<组名>.compress_ms` / `group.<组名>.swap_cost_some`，并新增跨组 `compress_ms_total` / `swap_cost_some_total`（逐组累加后 `round(…, 3)`） |
| `memcg.<字段>` 轴 | 新增可扫字段 `compress_ms_per_mb` / `swap_cost_some_per_mb`（`MEMCG_CONFIG_FIELDS` 现有 5 个：`zram_limit_kb / compress_ratio / kill_adj / compress_ms_per_mb / swap_cost_some_per_mb`） |
| `run_memcg_cost_benefit_scan(base_groups, members_factory, steps, *, group, high_kb=(0,1 000,1 600), zram_limit_kb=(0,1 000), compress_ms_per_mb=None, compress_ratio=None, config=None, free_kb=0, max_points=256)` | 固定扫 `group.<组>.high_kb × memcg.zram_limit_kb`，`None` 的可选轴不扫（行里取 `config` 的基准值）；空序列 → `ValueError("<轴名> 不能为空")`，`group` 不在 `base_groups` → `ValueError("未知的组: ...")`；其余交给 `run_memcg_grid`（非法组合 `参数组合 {...} 非法: ...`、超 `max_points`） |
| `MemcgCostBenefitRow` | 轴快照 `high_kb / zram_limit_kb / compress_ms_per_mb / compress_ratio`；收益 `group_peak_usage_kb / free_floor_kb / reclaimed_file_kb / swapped_kb / total_reclaimed_kb`（= 文件页 + 换出）；代价 `throttled_steps / high_events / compress_ms / swap_cost_some / oom_kills`（`oom_kills_total`）；体验 `psi_peak_some_avg10 / zram_peak_kb` |
| `MemcgCostBenefitReport` | `find(high_kb, zram_limit_kb, *, compress_ms_per_mb=None, compress_ratio=None)`（无匹配 `KeyError`；没给齐可选轴且多行匹配 → `ValueError` 提示补全）、`pareto(metrics=PARETO_METRICS, maximize=())`（默认 `group_peak_usage_kb / throttled_steps / compress_ms`）、`score(weights, maximize=())`、`grid`（底层 `MemcgWhatIfResult`，可继续 `marginal / pivot / pivot_n`）；`pareto / score` 委托 `whatif_query.py`（未知指标报 `未知的 MemcgCostBenefitRow 指标 ...`） |

**走查 Q：走查 O 6 点 × `compress_ms_per_mb ∈ {0.0, 5.12}`（12 点代价-收益表）**

底：同走查 O（组 `bg` high 被轴替换、`fg` 无限额；`MemcgConfig(zram_limit_kb=1 000, compress_ratio=2.0)`、`free_kb=5 000`；成员与 5 步 charge 同走查 M）。
系数 `5.12 ms/MB` = `0.005 ms/kB`（`round(kb × 5.12 / 1024, 3)`：500→2.5、300→1.5、200→1.0、100→0.5、400→2.0）。本走查只扫系数，
`swap_cost_some_per_mb` 保持 0.0，所以 PSI 与走查 O 逐点相同。行顺序 = `high_kb 外层 × zram 中层 × coef 内层`：

| 行 | high_kb | zram | coef | bg 峰值 | free 底 | 节流步 | high 事件 | 回收文件页 | 换出 | `compress_ms` | bg PSI 峰值 some | zram_peak |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 0 | 0.0 | 2 400 | 2 700 | 0 | 0 | 0 | 0 | 0.0 | 0.0 | 0 |
| 2 | 0 | 0 | 5.12 | 2 400 | 2 700 | 0 | 0 | 0 | 0 | 0.0 | 0.0 | 0 |
| 3 | 0 | 1 000 | 0.0 | 2 400 | 2 700 | 0 | 0 | 0 | 0 | 0.0 | 0.0 | 0 |
| 4 | 0 | 1 000 | 5.12 | 2 400 | 2 700 | 0 | 0 | 0 | 0 | 0.0 | 0.0 | 0 |
| 5 | 1 000 | 0 | 0.0 | 2 200 | 2 900 | 3 | 4 | 200 | 0 | 0.0 | 60.0 | 0 |
| 6 | 1 000 | 0 | 5.12 | 2 200 | 2 900 | 3 | 4 | 200 | 0 | 0.0 | 60.0 | 0 |
| 7 | 1 000 | 1 000 | 0.0 | 1 500 | 3 350 | 1 | 4 | 200 | 900 | 0.0 | 60.0 | 450 |
| 8 | 1 000 | 1 000 | 5.12 | 1 500 | 3 350 | 1 | 4 | 200 | 900 | 4.5 | 60.0 | 450 |
| 9 | 1 600 | 0 | 0.0 | 2 200 | 2 900 | 2 | 3 | 200 | 0 | 0.0 | 45.0 | 0 |
| 10 | 1 600 | 0 | 5.12 | 2 200 | 2 900 | 2 | 3 | 200 | 0 | 0.0 | 45.0 | 0 |
| 11 | 1 600 | 1 000 | 0.0 | 2 000 | 3 200 | 0 | 3 | 200 | 600 | 0.0 | 45.0 | 300 |
| 12 | 1 600 | 1 000 | 5.12 | 2 000 | 3 200 | 0 | 3 | 200 | 600 | 3.0 | 45.0 | 300 |

读表：

- 没有换出就没有压缩代价：行 1–6、9–10 的 `compress_ms` 恒 0（不设 high 不触发回收；zram=0 无处换出）；
- 行 8 = 走查 M 的换出 900（步 2/3/4 = 500/300/100）→ `2.5 + 1.5 + 0.5 = 4.5 ms`；行 12 = 走查 O 第 6 行的换出 600
  （步 3/4 = 200/400）→ `1.0 + 2.0 = 3.0 ms`；`total_reclaimed_kb` 行 8 = 200 + 900 = 1 100；
- 代价系数不影响内存账面：同一 `(high, zram)` 的 0.0 档与 5.12 档峰值 / free 底 / 节流 / 换出 / zram_peak 逐字段相同，只多出 `compress_ms`。

查询（`tests/test_memcg_cost_benefit.py` 断言）：

- `pareto()` 默认三指标前沿 = 行 7、行 11：`(1 000, 1 000, 0.0)`（峰值 1 500、节流 1、压缩 0）与 `(1 600, 1 000, 0.0)`
  （峰值 2 000、节流 0、压缩 0）——行 8 / 12 与各自 0.0 档同峰值同节流但压缩 4.5 / 3.0 ms 被支配；无 zram 的 5 / 6 / 9 / 10 被行 11
  （峰值 2 000 < 2 200、节流 0 < 2 / 3、压缩 0）支配；不设 high 的 1–4 也被行 11 支配（峰值 2 400 更差、节流同为 0、free 底 2 700 更差）；
- `pareto(("free_floor_kb", "group_peak_usage_kb"), maximize=("free_floor_kb",))` → 只剩行 7（free 最高 3 350 且峰值最低 1 500）；
- `pareto(("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",))` → 三档权衡：行 1 `(0, 0, 0.0)`（some 0.0、free 2 700）、
  行 7 `(1 000, 1 000, 0.0)`（some 60.0、free 3 350）、行 11 `(1 600, 1 000, 0.0)`（some 45.0、free 3 200）；行 12 与行 11 同 some 但 free 低 150 被支配；
- `score({"group_peak_usage_kb": 1.0, "throttled_steps": 1.0})`（span 峰值 900、节流 3）→ 分数 `[0.333333×2, 0.555556×2, 1.0×4, 1.444444×2, 1.777778×2]`，
  前两行是行 7 / 8（`(1 000, 1 000)` 两档，不关心压缩时 `high=1 000 + zram` 最优），最差两行是行 5 / 6（`(1 000, 0)`：峰值 2 200 且节流 3）；
- `score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))`（span 650）→ `0.0`（行 7 / 8）、`0.230769`（行 11 / 12）、`0.692308`（行 5 / 6 / 9 / 10）、`1.0`（行 1–4）；
- `grid.marginal("memcg.compress_ms_per_mb", "compress_ms_total")` = `{0.0: 0.0, 5.12: 1.25}`（5.12 档 6 行合计 7.5 ÷ 6）；
  `grid.pivot("group.bg.high_kb", "memcg.zram_limit_kb", "group.bg.compress_ms")` 在 `(1 000, 1 000)` 为 2.25、`(1 600, 1 000)` 为 1.5、其余 0.0。

**走查 R：走查 M + 换出代价（`compress_ms_per_mb=5.12`、`swap_cost_some_per_mb=2.56`）**

系数 `2.56 点/MB` = `0.0025 点/kB`（500→1.25、300→0.75、100→0.25）。PSI 顺序 `observe(DIRECT)` → `add_some(本步代价)`（无 kill，不 `relieve`）：

| 步 | 本步换出 | `compress_ms` | `swap_cost_some` | 该组 PSI 末态 some / full | 说明 |
| --- | --- | --- | --- | --- | --- |
| 1 | 0 | 0.0 | 0.0 | 15.0 / 0.0 | 回收文件页 200，direct 15.0 |
| 2 | 500 | 2.5 | 1.25 | 31.25 / 12.0 | direct 30.0、连续 2 步 full 12.0 → +1.25 |
| 3 | 300 | 1.5 | 0.75 | 47.0 / 24.0 | 46.25 → 47.0 / 24.0 |
| 4 | 100 | 0.5 | 0.25 | 62.25 / 36.0 | 62.0 → 62.25 / 36.0 |
| 5 | 0 | 0.0 | 0.0 | 31.125 / 18.0 | ok 步 ×0.5 |

合计：`compress_ms=4.5`、`swap_cost_some=2.25`、`swapped_kb=900`、`free=3 350`、`zram_used=450`（与零代价走查 M 逐字节一致，代价只动 PSI）；
some 峰值 60.0 → 62.25、末态 30.0 → 31.125，full 峰值 36.0 / 末态 18.0 不变（`add_some` 不改 full 与连续 direct 计数）；
`fg` 组没有被回收，`compress_ms / swap_cost_some` 与 PSI 全程 0.0。

**走查 N + 代价（kill 后 `relieve` 把叠加的换出代价一起 ×0.4 打折）**

底同走查 N（`app` high=1 000、max=1 300；`zram_limit_kb=400`、`compress_ratio=2.0`、`free_kb=4 000`），系数 5.12 / 2.56：

| 步 | 本步换出 | `compress_ms` | `swap_cost_some` | 该组 PSI 末态 some / full | 说明 |
| --- | --- | --- | --- | --- | --- |
| 1 | 0 | 0.0 | 0.0 | 15.0 / 0.0 | 回收文件页 300 |
| 2 | 400 | 2.0 | 1.0 | 31.0 / 12.0 | 文件页 100 + 换出 400（cost 200）；direct 30.0 → +1.0 |
| 3 | 100 | 0.5 | 0.25 | 18.5 / 9.6 | high 段换出 100 → 1 400 节流；max 段回收 0 → OOM 杀 `app_cache`（302）；46.25 / 24.0 后 relieve ×0.4 |
| 4 | 0 | 0.0 | 0.0 | 33.5 / 9.6 | 18.5 + 15.0；连续 direct 1 步，full 仍 9.6 |
| 5 | 0 | 0.0 | 0.0 | 16.75 / 4.8 | ok 步 ×0.5 |

合计：`compress_ms=2.5`、`swap_cost_some=1.25`、`swapped_kb=500`、`free=3 450`、`zram_used=50`、`killed_pids=[302]`；
some 峰值 45.0 → 46.25（full 峰值 24.0 不变）、末态 16.5 → 16.75（full 4.8 不变）；内存账面无变化。

**压缩比轴：`high_kb ∈ {1 000, 1 600}` × `compress_ratio ∈ {2.0, 4.0}`（zram 上限 1 000，4 点）**

| high_kb | compress_ratio | bg 峰值 | free 底 | 节流步 | 回收文件页 | 换出 | zram_peak | `compress_ms` / `swap_cost_some` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 000 | 2.0 | 1 500 | 3 350 | 1 | 200 | 900 | 450 | 0.0 / 0.0 |
| 1 000 | 4.0 | 1 500 | 3 575 | 1 | 200 | 900 | 225 | 0.0 / 0.0 |
| 1 600 | 2.0 | 2 000 | 3 200 | 0 | 200 | 600 | 300 | 0.0 / 0.0 |
| 1 600 | 4.0 | 2 000 | 3 350 | 0 | 200 | 600 | 150 | 0.0 / 0.0 |

读表：压缩比 4.0 下换出量不变（900 / 600），压缩块占 `int(x / 4)` 减半（450 → 225、300 → 150），宿主 `free` 底各 +225 / +150；
`grid.marginal("memcg.compress_ratio", "group.bg.swapped_kb") = {2.0: 750.0, 4.0: 750.0}`（压缩比不改变换出量，只改变 zram 占用与 free 底）。
`compress_ms` 按**原始换出量**线性折算，与压缩比无关（解压 / 压缩耗时随算法和数据可压缩性变化，这里不做二阶建模）。

**边界与教学简化**

- 压缩耗时按原始换出量线性折算、每次 `_reclaim` 单独结算并 `round(…, 3)`，不建模 zram 压缩算法（lz4 / lzo-rle / zstd）、并发与 CPU 争抢；
  `swap_cost_some` 经 `add_some` 线性叠加并受 `some_max` 封顶，不改变 full 与连续 direct 计数；
- 与 `reclaim_sim` 的 `SwapCostModel` / `SwapInModel` 同公式同顺序，但对象不同：这里叠加在**该组**的 per-cgroup PSI 上，不是全机 `/proc/pressure/memory`；
  换入路径与换入代价已按同口径接到组内（`swap_in_kb_per_group_per_step` / `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb`，
  走查 U / V 见 4.6），整机侧 `SwapInConfig`（`SimConfig.swap_in`，knowledge/12 7.13）仍是全局口径；换入代价已并入本账本
  （`swap_in_kb / swap_in_ms / swap_in_cost_some / total_swap_ms` 与 `memcg.swap_in_*` 三条可选轴，走查 W / X / Y 见 4.7）；
- `pareto / score` 仍在本网格内做支配比较 / min–max 归一化（跨网格不可比），`pareto` 为 O(n²·d) 暴力、无剪枝；`max_points=256` 护栏同 4.3；
- 系数 5.12 ms/MB、2.56 点/MB 与 knowledge/12 走查 H / L 同口径，都是教学取值，不是真机标定。

### 4.5 `memory.oom.group`：整组一起杀（`oom_group` / `oom_group_kill` / 走查 S / T）

4.2 的组内 OOM 默认**一次触发只杀一个** victim（与 `lmkd` / `reclaim_sim` 一步最多杀一个同口径）；内核还提供
`memory.oom.group`：写 1 后该组一旦触发 cgroup OOM，内核会把**整个组**一起杀掉，避免「同组里被杀了一个进程、剩下的兄弟进程继续
触发 OOM / 占着内存」的反复震荡（Android 上 `system_server` / 关键进程组关掉它是不想整组被连坐，一次性任务组打开它是想让整组干净退出）。
`memcg.py` 现在把它建模成 `MemcgGroupConfig.oom_group: bool = False`，`memcg_whatif.py` 把 `group.<组名>.oom_group` 作为 bool 轴。

**对象与口径**

| 对象 / 字段 | 口径 |
| --- | --- |
| `MemcgGroupConfig.oom_group` | `memory.oom.group` 开关，默认 `False`（只杀触发者）；`True` 时改走「整组一起杀」；**必须 bool**（0 / 1 / None / 字符串 → `ValueError("oom_group 必须是 bool")`，`apply_axes` 与 what-if 网格都会拦下） |
| 整组杀的成员范围 | 触发者先按 `select_victim` 规则选出并杀掉（与单杀同一个 victim）；随后组内**其余仍存活且 `oom_score_adj >= kill_adj`** 的成员按 `(-oom_score_adj, pid)` 顺序全部杀掉——低于 `kill_adj` 的成员（如前台 UI）受保护、不参与整组杀；没有够格候选时与单杀一样只记 `oom` 不杀 |
| `MemcgOomKill.freed_kb` | 本次 OOM 触发（单杀或整组杀）释放的常驻 anon + file + zram 压缩块总量；整组杀时是触发者 + 其他被杀成员之和 |
| `MemcgOomKill.group_killed_pids` | 整组杀时随触发者一起被杀的其他 pid（按击杀顺序 `(-adj, pid)`）；单杀为空元组 `()`；`MemcgOomKill.pid` 在整组杀时仍是触发者 |
| `MemcgGroupStep.oom_group_kill` | 本步该组是否发生了整组击杀（`oom_group=True` 且确实杀到了） |
| `memory.events["oom_kill"]` | 按**被杀进程数**计：单杀 +1、整组杀 N 个 +N；不变量 `oom_kills == len(killed_pids)` 在两种模式下都成立 |
| `memory.events["oom_group_kill"]` | 按**整组杀触发次数**计：一次 OOM 触发只记一次（与内核「本 cgroup 发生了整组 OOM kill」语义对齐，按步近似）；`summary()["groups"][组]["oom_group_kills"]` / 扁平化 `group.<组名>.oom_group_kills` / 跨组 `oom_group_kills_total` |
| `summary()` | 每组在 `oom_kills` 后新增 `oom_group_kills`；`flatten_memcg_summary` 自动带 `group.<组名>.oom_group_kills` 与 `oom_group_kills_total` |
| what-if 轴 | `group.<组名>.oom_group`（bool 轴，`GROUP_FIELDS` 由 `MemcgGroupConfig` 字段推导自动纳入）；`parse_axis("group.app.oom_group") == ("group", "app", "oom_group")` |
| PSI | 整组杀仍然「一次 OOM 触发只 `relieve()` 一次」（×0.4），但被杀进程多、后续步 usage 更低 → 可能不再触顶，PSI 尾部整体更低（见走查 S） |

**走查 S：两次触顶 → 单杀杀 2 次 vs 整组杀 1 次（`tests/test_memcg_oom_group.py`）**

场景：组 `app` 只有 `max=1 000`（`high=0`，无软上限）；`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0, kill_adj=500)`、`free_kb=3 000`；
成员 `app_cache_hi`（401，adj 900，anon 600，CACHED）、`app_cache_lo`（402，adj 600，anon 600，CACHED）、`app_ui`（403，adj 300，anon 600，ACTIVE）；
初始 usage 1 800、池 4 800。3 步 charge：`(0) 403 +100 anon`、`(1 000) 403 +100 anon`、`(2 000) 空`；zram 上限 0 所以 max 段无页可回收。

单杀（`oom_group=False`）：

| 步 | 入口 usage | max 段 | 结束 usage | 被杀 | PSI some / full | free |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 900 | 1 900 > 1 000 → 回收 0 → `max` / `oom` → 杀 401（释放 600） | 1 300 | 401（`freed_kb=600`） | 6.0 / 0.0 | 3 500 |
| 2 | 1 400 | 1 400 > 1 000 → `max` / `oom` → 杀 402（释放 600） | 800 | 402（`freed_kb=600`） | 8.4 / 0.0 | 4 000 |
| 3 | 空 | 不检查，ok 步衰减 | 800 | — | 4.2 / 0.0 | 4 000 |

整组杀（`oom_group=True`）：

| 步 | 入口 usage | max 段 | 结束 usage | 被杀 | PSI some / full | free |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 900 | `max` / `oom` → 触发者 401 + 其余 adj ≥ 500 的 402 一起杀（释放 1 200） | 700 | 401（计 `group_killed_pids=(402,)`，`freed_kb=1 200`） | 6.0 / 0.0 | 4 100 |
| 2 | 800 | 800 ≤ 1 000 → **不触顶**（无 max / oom 事件，observe ok） | 800 | — | 3.0 / 0.0 | 4 000 |
| 3 | 空 | ok 步衰减 | 800 | — | 1.5 / 0.0 | 4 000 |

对比：

| 指标 | 单杀 | 整组杀 |
| --- | --- | --- |
| `max_events` / `oom_events` | 2 / 2 | 1 / 1 |
| `oom_kills`（被杀进程数） | 2 | 2 |
| `oom_group_kills` | 0 | 1 |
| `killed_pids` | `[401, 402]` | `[401, 402]` |
| 压力尾部 `psi_some_avg10` | 4.2 | 1.5 |
| `psi_peak_some_avg10` | 21.0 | 15.0 |
| 宿主 `free_kb`（末态）/ 池 | 4 000 / 4 800 | 4 000 / 4 800 |

读表：

- 两版最终被杀的都是 401、402（`app_ui` adj 300 < `kill_adj=500` 两版都活着），但整组杀把 2 次击杀压缩到**同一次触发**里：
  步 2 不再触顶，`max` / `oom` 事件 2 → 1，`oom_group_kill=1` 而 `oom_kill` 仍是 2（按进程数）；
- 步 2 单杀版再吃一次 direct 15.0 再 ×0.4 `relieve`，PSI 末态 4.2；整组杀版步 2 是 ok 步 ×0.5（6.0 → 3.0）、步 3 → 1.5；
- what-if 派生指标 `free_floor_kb`（全程宿主空闲最低点）：单杀版 3 500、整组杀版 4 000（整组杀提前释放了 402 的 600）；
- 事件文本：整组杀 `memory_events_text("app") == "low 0\nhigh 0\nmax 1\noom 1\noom_kill 2\noom_group_kill 1\n"`，
  可被 `cgroup.parse_memory_events` 原样解析回来；what-if 扫 `group.app.oom_group ∈ {False, True}`：
  `values("group.app.oom_group_kills") == [0, 1]`、`marginal("group.app.oom_group", "free_floor_kb") == {False: 3 500.0, True: 4 000.0}`、
  `kill_steps` 单杀 `(1, 2)` vs 整组杀 `(1,)`，`pareto(("free_floor_kb", "group.app.max_events"), maximize=("free_floor_kb",))` 只剩 True 点。

**走查 T：走查 N 场景 + `kill_adj=500`（单杀 2 次 vs 步 3 整组杀 2 个 / 步 4 只记 `oom`）**

场景同走查 N（组 `app` high=1 000、max=1 300；`MemcgConfig(zram_limit_kb=400, compress_ratio=2.0, kill_adj=500)`、`free_kb=4 000`；
成员 `app_ui` 301 adj 300 anon 400 ACTIVE、`app_cache` 302 adj 900 anon 400 CACHED、`app_service` 303 adj 600 anon 100 + file 100 CACHED；
5 步 charge 同走查 N），只把 `kill_adj` 从默认 900 改成 500 并对比 `oom_group=False / True`。
前两步两版一致：步 1 回收文件页 300 → usage 1 000、PSI 15.0 / 0.0、`free` 4 000；步 2 文件 100 + 换出 `app_cache` 400（cost 200）→
usage 1 000、PSI 30.0 / 12.0、`free` 3 800、`zram_used` 200。

单杀：

| 步 | 入口 usage | high 段 | max 段 | 被杀 | 结束 usage | PSI some / full | free / zram_used |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 3 | 1 500 | 换出 `app_service` 100（cost 50）→ 1 400，节流 | 1 400 > 1 300、回收 0 → OOM：杀 `app_cache` 302（无常驻页，只释放 zram 200） | 302（`freed_kb=200`） | 1 400 | 18.0 / 9.6 | 3 550 / 50 |
| 4 | 1 500 | 无可回收页，节流 | 1 500 > 1 300 → `oom` 再 +1 → 杀 `app_service` 303（释放 zram 50） | 303（`freed_kb=50`） | 1 500 | 13.2 / 3.84 | 3 500 / 0 |
| 5 | 空 | 不检查 | — | — | 1 500 | 6.6 / 1.92 | 3 500 / 0 |

整组杀：

| 步 | 入口 usage | high 段 | max 段 | 被杀 | 结束 usage | PSI some / full | free / zram_used |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 3 | 1 500 | 换出 `app_service` 100（cost 50）→ 1 400，节流 | 1 400 > 1 300 → OOM：触发者 302 + 其余 adj ≥ 500 的 303 一起杀（释放 200 + 50 = 250） | 302（计 `group_killed_pids=(303,)`，`freed_kb=250`） | 1 400 | 18.0 / 9.6 | 3 600 / 0 |
| 4 | 1 500 | 无可回收页，节流 | 1 500 > 1 300 → `oom` 再 +1；存活只剩 adj 300 的 `app_ui` → **不杀**、不 `relieve` | — | 1 500 | 33.0 / 9.6 | 3 500 / 0 |
| 5 | 空 | 不检查 | — | — | 1 500 | 16.5 / 4.8 | 3 500 / 0 |

汇总（两版相同部分）：`high_events=4 / max_events=2 / oom_events=2 / oom_kills=2 / throttled_steps=2 / reclaimed_file_kb=400 /
swapped_kb=500 / killed_pids=[302, 303] / zram_peak_kb=250 / psi_peak_some=45.0 / psi_peak_full=24.0 / free_kb=3 500`；池 5 000。
差别只在 `oom_group_kills`（0 vs 1）、PSI 末态（6.6 / 1.92 vs 16.5 / 4.8）与步 3 的 `free`（3 550 vs 3 600）。

读表：

- `oom_group` 不越过 `kill_adj`：步 4 整组杀版存活成员只有 `app_ui`（adj 300 < 500）→ 只记 `oom` 事件、不杀也不 `relieve` →
  PSI 从 18.0 直接 +15 到 33.0，末态 16.5 / 4.8，反而比单杀版的 6.6 / 1.92 高——整组杀在步 3 就把两个候选杀光了，步 4 的触顶没有任何缓解手段；
- 两版被杀 pid 相同（`[302, 303]`）但时机不同：单杀步 3 / 步 4 各杀一个，整组杀在步 3 一次杀完（提前释放 `app_service` 的 zram 50，步 3 `free` 3 600）；
  `oom_kills` 两版都是 2（按进程数），`oom_group_kill` 只在整组杀版 +1。

**事件与 PSI 顺序**

- OOM 分支顺序：记 `oom` 事件 → 选触发者 → 杀触发者（`oom_kill += 1`）→ 若 `oom_group` 把其余达标存活成员按 `(-adj, pid)` 逐个杀（每个 `oom_kill += 1`）→ `oom_group_kill += 1`；
- PSI 仍按 `observe(DIRECT / OK)` → `add_some(swap_cost_some)` → `relieve()`：只要本步确实杀到了进程（无论单杀还是整组杀）只 `relieve()` 一次；
- 没有够格候选时只记 `oom`，`oom_group=True` 也不会杀低于 `kill_adj` 的前台成员（走查 T 步 4、`test_oom_group_respects_kill_adj`）；
- 整组杀只对**本步**触发的那个组生效，不会跨组连坐；被杀进程不能再收 charge（`已杀，不能再 charge`）。

**边界与教学简化**

- 内核的 `memory.oom.group=1` 是把 cgroup 下**所有**进程一起杀；本模型用 `kill_adj` 作为保护门槛——低于门槛的成员不参与整组杀，
  与默认单杀的「`kill_adj` 保护」保持同一条教学口径；
- 整组杀按「一次触发」近似：内核在 kill 过程中可能因并发 charge 多次进入 OOM 路径，这里一步内只做一次整组判定；
- `high` 段行为完全不变（只回收 + 节流，不杀），整组杀只在 `max` 段的 OOM 分支发生；
- what-if 的 `group.<组>.oom_group` 是 bool 轴：取值必须传 Python 布尔 `[False, True]`（0 / 1 会在 `MemcgGroupConfig` 校验报
  `oom_group 必须是 bool`，网格包成 `参数组合 {...} 非法: ...`），`marginal` 返回的键是 `False` / `True`；
- 组内高 / 低水位之外仍不做整机联动：`memory.low` 的组间保护与整机水位（kswapd / direct reclaim）的联动在 4.8 的 `memcg_global.py` 里，不在本模块；
- 数值均为教学取值下的确定性回放（`tests/test_memcg_oom_group.py` + `bench_memcg.py` 第 4 项 `memcg_oom_group_cycle` +
  `bench_memcg_whatif.py` 第 4 项 `memcg_whatif_oom_group`），不是真机标定。

### 4.6 组内换入（zram swap-in）：换入预算 / 换入代价 / 走查 U / V

4.4 把「换出」的代价（压缩耗时 + some 增量）记了账，但 `MemcgMember.swapped_kb` 只增不减：被换出的匿名页永远不会被「再次访问」回到物理内存。
内核里进程访问一个已在 zram 里的页会触发**换入缺页**（`do_swap_page`）：从 zram 解压回匿名页（解压 CPU 耗时）、分配物理页并**计入该 memcg**（换入也是 charge，
同样会触发该组的 `memory.high` / `memory.max` 回收）。如果组的 `memory.high` 压得很低、换入的页马上又把 usage 顶过 high，就会出现
「换入 → 超 high → 又被换出同一批页」的**组内抖动**（thrashing）。`memcg.py` 把这条路径建模成三个 `MemcgConfig` 字段：
`swap_in_kb_per_group_per_step`（每组每步换入预算，默认 0 = 不换入）、`swap_in_decompress_ms_per_mb`、`swap_in_cost_some_per_mb`（换入代价系数），
`memcg_whatif.py` 的 `MEMCG_CONFIG_FIELDS` 由 dataclass 自动推导，因此三者自动成为 `memcg.swap_in_*` 三个 what-if 数值轴。

**对象与口径**

| 对象 / 字段 | 口径 |
| --- | --- |
| `MemcgConfig.swap_in_kb_per_group_per_step` | **每组每步**最多从本组 zram 换回多少 kB 原始匿名页（默认 0 = 不换入，旧行为逐字段不变）；负数 `ValueError("swap_in_kb_per_group_per_step 不能为负")` |
| `MemcgConfig.swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb` | 换入代价系数（默认 0.0 = 不计代价），必须 `>= 0` 且非 NaN；`swap_in_ms(x) = round(x × 系数 / 1024, 3)`、`swap_in_cost_some(x) = round(x × 系数 / 1024, 3)`（`x <= 0` 或系数 0 → 0.0） |
| 换入的时机 | 每步在**施加 charge 之后、限额检查之前**，按组配置顺序对每个组调用 `_swap_in(group, 预算)`（预算按组独立，不跨组共享）；发生换入（换入 kB > 0）的组**视同收到 charge**做一次限额检查（内核换入缺页也是 charge） |
| 换入候选 | 本组存活、`state in RECLAIMABLE_STATES`（cached / frozen，active 不参与，与 `_reclaim` 的 anon 候选同口径）且 `zram_kb > 0`（仍在 zram 里有压缩块）的成员，按 `oom_score_adj` 降序、pid 升序取 |
| 单个成员换入量与账本 | 可换回上限 `orig_backed = min(swapped_kb, ceil(zram_kb × compress_ratio))`；换入 `x = min(剩余预算, orig_backed)` 原始页：取完（`x >= orig_backed`）释放全部 `zram_kb`，否则释放 `c = min(zram_kb, int(x / compress_ratio))`（与换出 `int(x / ratio)` 的截断对称）。`anon_kb += x`、`swapped_kb −= x`、`zram_kb −= c`、`zram_used_kb −= c`、宿主 `free_kb` 净减 `x − c`（恢复 x kB 物理页、释放 c kB 压缩块，触底钳制为 0）；`zram_peak_kb` 只升不降、不受换入影响 |
| 代价与记步 | `MemcgGroupStep` 末尾新增 `swap_in_kb / swap_in_ms / swap_in_cost_some`（本步值）；`summary()` 每组同名累计键；`flatten_memcg_summary` 另有 `swap_in_kb_total / swap_in_ms_total / swap_in_cost_some_total` |
| PSI 顺序 | `observe(DIRECT / OK)` → `add_some(swap_cost_some)` → `add_some(swap_in_cost_some)` →（有 kill 才）`relieve()`；换入本身不改变 observe 的动作（是否 direct 只看 high / max 是否触发），只经 `add_some` 叠加 some |

**走查 U：组内换入 → 再超 high → 又被换出（抖动循环，`tests/test_memcg_swap_in.py`）**

配置：组 `app`（high=1 000，max 未设）；`MemcgConfig(zram_limit_kb=600, compress_ratio=2.0, swap_in_kb_per_group_per_step=300)`（代价系数 0）；成员
`app_cache`（pid 601，adj 900，anon 800，CACHED）、`free_kb=3 000`。3 步 charge：`(0) 601 +300 anon`、`(1 000) 空`、`(2 000) 空`：

| 步 | charge / 换入 | 入口 usage | 动作（回收 / 换出） | 结束 usage | some / full | 宿主 free / zram_used |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 601 +300 | 1 100 | high 1 100 > 1 000 → 换出 100（压缩块 50）→ 1 000；此时 zram 里还没有可换回的页（换入 0） | 1 000 | 15.0 / 0.0 | 2 750 / 50 |
| 2 | 无 charge，换入 100 | 1 100（换入后） | 换入 100：anon 1 000→1 100、swapped 100→0、zram 50→0、free 2 750→2 700；换入视同 charge → high 1 100 > 1 000 → 又换出 100（zram 50、free 回 2 750） | 1 000 | 30.0 / 12.0 | 2 750 / 50 |
| 3 | 无 charge，换入 100 | 1 100（换入后） | 同第 2 步：换入 100 → 又换出 100 | 1 000 | 45.0 / 24.0 | 2 750 / 50 |

汇总：`high_events=3 / throttled_steps=0 / swapped_kb=300（每步 100）/ swap_in_kb=200（步 2、3 各 100）/ swap_in_ms=0.0 / swap_in_cost_some=0.0 /
peak_usage_kb=1 100 / psi_some_avg10=45.0 / psi_full_avg10=24.0`；宿主 `free_kb=2 750`、`zram_used_kb=zram_peak_kb=50`。末尾 `app_cache`：
`anon 1 000 + swapped 100 + zram_kb 50`。台账不变量：`free 2 750 + 常驻 1 000 + zram 50 = 3 800`（= 初始 `free 3 000 + anon 800`）。

- 抖动的成因：`memory.high` 是**上限而不是「禁止换入」**——换入的页本身就是该组的 charge，只要 usage 又被顶过 high，回收器只能再换出；
  预算越大、每步换入越多，被反复换出 / 换入的页就越多（走查 U 的预算 300 已经能把 100 kB 全换回，预算再大一样）；
- 内置的「代价」是 PSI：每步换入 → 超 high → direct reclaim，连续 direct 让 some 一路 15 → 30 → 45、full 0 → 12 → 24；实际还叠加解压 CPU（走查 V 的 `swap_in_ms`）。

**走查 V：换入预算截断 + 成员顺序 `(-adj, pid)` + 换入代价**

配置：组 `app`（无限额，high=0、max=0，只看换入本身）；`MemcgConfig(zram_limit_kb=2 000, compress_ratio=2.0, swap_in_kb_per_group_per_step=400,
swap_in_decompress_ms_per_mb=5.12, swap_in_cost_some_per_mb=2.56)`、`free_kb=4 000`；成员（初始常驻合计 800、zram 合计 550）：

| 成员 | pid | adj | state | anon | swapped | zram_kb |
| --- | --- | --- | --- | --- | --- | --- |
| `app_a` | 701 | 900 | CACHED | 200 | 600 | 300 |
| `app_b` | 702 | 900 | CACHED | 100 | 300 | 150 |
| `app_c` | 703 | 500 | CACHED | 0 | 200 | 100 |
| `app_ui` | 704 | 300 | ACTIVE | 500 | 0 | 0 |

4 步 charge 全空（`(0) (1 000) (2 000) (3 000)`），观察换入逐步消化 zram：

| 步 | 换入明细（预算 400） | 换入 kB | swap_in_ms | swap_in_cost_some | 结束 usage | some / full | 宿主 free / zram_used |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `app_a` 截断 400（orig_backed 600，释放 200）→ 预算用尽 | 400 | 2.0 | 1.0 | 1 200 | 1.0 / 0.0 | 3 800 / 350 |
| 2 | `app_a` 取完剩余 200（释放其全部 100）→ 剩 200 给 `app_b` 截断 200（释放 100） | 400 | 2.0 | 1.0 | 1 600 | 1.5 / 0.0 | 3 600 / 150 |
| 3 | `app_b` 取完剩余 100（释放 50）→ `app_c` 取完 200（释放 100），共 300 | 300 | 1.5 | 0.75 | 1 900 | 1.5 / 0.0 | 3 450 / 0 |
| 4 | 无成员在 zram 里 → 不换入 → 纯 ok 步衰减 | 0 | 0.0 | 0.0 | 1 900 | 0.75 / 0.0 | 3 450 / 0 |

汇总：`swap_in_kb=1 100 / swap_in_ms=5.5（2.0 + 2.0 + 1.5）/ swap_in_cost_some=2.75（1.0 + 1.0 + 0.75）/ swapped_kb=0 / high·max·oom 事件 0 /
peak_usage_kb=1 900 / psi_some_avg10=0.75 / psi_peak_some_avg10=1.5 / psi_full_avg10=0.0`；宿主 `free_kb=3 450`、`zram_used_kb=0`、`zram_peak_kb=550`。
末尾成员：`app_a (800, 0, 0)`、`app_b (400, 0, 0)`、`app_c (200, 0, 0)`、`app_ui (500, 0, 0)`。台账不变量：`free 3 450 + 常驻 1 900 + zram 0 = 5 350`（= `4 000 + 800 + 550`）。

- PSI 读法：无限额 → 每步先 `observe(ok)`（×0.5），再叠换入代价：步 1 `0 → 0 → +1.0 = 1.0`（峰值 1.0）；步 2 `1.0 → 0.5 → +1.0 = 1.5`（峰值 1.5）；
  步 3 `1.5 → 0.75 → +0.75 = 1.5`（峰值仍 1.5）；步 4 没换入 → 纯 ok 步 `1.5 → 0.75`；
- 注意 `swap_in_ms` 是「解压 CPU 耗时」的账本，**不影响** PSI 与内存台账（与 `compress_ms` 同口径：只记时间，不拖慢仿真）。

**换入代价与 kill 在同一步时的 PSI 顺序**（`test_swap_in_cost_added_before_relieve_in_kill_step`）

组 `app`（max=600、high 不设）；`MemcgConfig(zram_limit_kb=100, compress_ratio=2.0, kill_adj=500, compress_ms_per_mb=5.12, swap_cost_some_per_mb=2.56,
swap_in_kb_per_group_per_step=200, swap_in_decompress_ms_per_mb=5.12, swap_in_cost_some_per_mb=2.56)`、`free_kb=3 000`；成员 `app_cache`（901，adj 900，
anon 300，CACHED，swapped 200，zram 100）、`app_ui`（902，adj 300，anon 400，ACTIVE）。步 1 `app_ui +100`：

1. charge：`app_ui` anon 500（free 2 900）；换入 `app_cache` 全部 200（zram 100 → 0，free 2 800）→ usage 1 000；
2. `max` 段回收 400：zram 上限只剩 100 → 最多再换出 200 原始页（释放压缩块 100、净释放 100）→ usage 800 → 仍 > 600 → 组内 OOM 杀 `app_cache`
   （剩 anon 300 + zram 100 → `freed_kb=400`）→ usage 500、free 3 300；
3. 代价账本：`compress_ms=1.0`、`swap_cost_some=0.5`、`swap_in_ms=1.0`、`swap_in_cost_some=0.5`；
4. PSI：direct 15.0 → `+ swap_cost_some 0.5 = 15.5` → `+ swap_in_cost_some 0.5 = 16.0`（峰值 16.0）→ `relieve() ×0.4 = 6.4`；
   步 2 无 charge 无换入 → ok 步 `6.4 × 0.5 = 3.2`。**若顺序反了**（先 relieve 再叠代价）会得 `15.0 × 0.4 + 0.5 + 0.5 = 7.0`，单测专门用 6.4 vs 7.0 区分两种顺序。

**what-if：`memcg.swap_in_*` 三轴（`tests/test_memcg_swap_in.py`）**

- 预算轴：走查 U 场景（底配置 `swap_in_kb_per_group_per_step=0` 被轴替换）`memcg.swap_in_kb_per_group_per_step ∈ {0, 100, 300}` 3 点：

| 预算 | high 事件 | swapped_kb | swap_in_kb | PSI 末态 some / full | free 底 |
| --- | --- | --- | --- | --- | --- |
| 0 | 1 | 100 | 0 | 3.75 / 0.0 | 2 750 |
| 100 | 3 | 300 | 200 | 45.0 / 24.0 | 2 750 |
| 300 | 3 | 300 | 200 | 45.0 / 24.0 | 2 750 |

  `values("group.app.swap_in_kb") == [0, 200, 200]`、`values("group.app.high_events") == [1, 3, 3]`、
  `marginal("memcg.swap_in_kb_per_group_per_step", "group.app.high_events") == {0: 1.0, 100: 3.0, 300: 3.0}`；预算 0 点同时支配另外两点
  （high 1 ≤ 3 且 some 3.75 ≤ 45.0）→ `pareto(("group.app.high_events", "group.app.psi_some_avg10"))` 只剩预算 0 点、`best("group.app.psi_some_avg10")` 也是它。
  说明 100 kB 预算已把可换回的页换完，再加大预算不再改变结果（主效应在 0 → 100 处跳变、100 → 300 处为 0）。
- 代价轴：走查 V 场景 `memcg.swap_in_decompress_ms_per_mb ∈ {0.0, 5.12}` × `memcg.swap_in_cost_some_per_mb ∈ {0.0, 2.56}` 4 点（乘积顺序）：
  `values("swap_in_ms_total") == [0.0, 0.0, 5.5, 5.5]`、`values("swap_in_cost_some_total") == [0.0, 2.75, 0.0, 2.75]`、
  `values("group.app.psi_some_avg10") == [0.0, 0.75, 0.0, 0.75]`、`values("group.app.psi_peak_some_avg10") == [0.0, 1.5, 0.0, 1.5]`——
  解压耗时轴只动 `swap_in_ms`，some 代价轴才动 PSI 与 `swap_in_cost_some_total`；`marginal("memcg.swap_in_decompress_ms_per_mb", "swap_in_ms_total") == {0.0: 0.0, 5.12: 5.5}`。

**边界与教学简化**

- 换入预算是**每组每步独立**的固定预算，不是「哪个进程真的访问了哪一页」的事件驱动——内核由缺页异常驱动，本模型用预算近似访问热度；
- 换入候选只看 `zram_kb > 0` 且 cached / frozen 的成员；active 成员即使构造时带着 `zram_kb` 也不会被换入（`test_swap_in_skips_active_members`）；
- `orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`：构造成员时若 `zram_kb` 与 `swapped_kb` 不自洽（例如 `swapped_kb=0` 但 `zram_kb>0`），换入 0、不会凭空换出页来；
- 换入的 `swap_in_ms` 只记 CPU 时间账，不影响 PSI 与内存台账（与 `compress_ms` 同口径）；换入的「非解压」代价只有 `swap_in_cost_some` 叠加 some；
- 换入本身不会跨组（换入预算是本组每步独立、直接从本组 zram 拿页，不做组间协调）；「整机回收时各组的 `memory.low` 保护与共享 zram 争用」在 4.8 的 `memcg_global.py` 里，与 `reclaim_sim` 的整机水位 / LMKD 联动仍不做；
- 数值均为教学取值下的确定性回放（`tests/test_memcg_swap_in.py` 9 例 + `bench_memcg.py` 第 4 项 `memcg_swap_in_cycle`、第 5 项 `memcg_swap_in_thrash_cycle` +
  `bench_memcg_whatif.py` 第 5 项 `memcg_whatif_swap_in_axis`），不是真机标定。

### 4.7 代价-收益账本接入换入（swap-in）代价：`memcg.swap_in_*` 三条可选轴 + 走查 W / X / Y

4.4 的 `memcg_cost_benefit.py` 原来只把换出代价（`compress_ms` / `swap_cost_some`）记进账本；4.6 给 `memcg.py` 接上组内换入之后，
同一本「限额换来的宿主 free 值不值」的账必须把换入的代价也算上：换入量 `swap_in_kb`、解压 CPU 耗时 `swap_in_ms`、叠加到该组 some 的
`swap_in_cost_some`，以及「换入 → 又超 high → 又换出」的抖动（`high_events` / `psi_peak_some_avg10` 抬升）。本轮把 `MemcgCostBenefitRow`
扩 9 个字段 + 1 个派生属性，把 `memcg.swap_in_kb_per_group_per_step` / `memcg.swap_in_decompress_ms_per_mb` /
`memcg.swap_in_cost_some_per_mb` 做成 3 条可选换入轴（`report.find` 的 `OPTIONAL_AXES` 同步扩到 5 条）。

**对象与口径**

| 改动 | 口径 / 行为 |
| --- | --- |
| `MemcgCostBenefitRow.swap_in_kb / swap_in_ms / swap_in_cost_some` | 把被扫组回放 `summary()` 的 `group.<组名>.swap_in_kb / swap_in_ms / swap_in_cost_some` 原样搬进行（默认 `0 / 0.0 / 0.0`） |
| `MemcgCostBenefitRow.swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb` | 本点 3 个换入轴快照：扫了该轴取轴取值，没扫该轴取 `config` 的基准值（`base_config.swap_in_*`） |
| `MemcgCostBenefitRow.total_swap_ms`（property） | `round(compress_ms + swap_in_ms, 3)`：换出压缩 + 换入解压的 CPU 耗时合计；登记进 `_row_summary`，可作 `pareto` / `score` 指标名 |
| `run_memcg_cost_benefit_scan(..., swap_in_kb_per_group_per_step=None, swap_in_decompress_ms_per_mb=None, swap_in_cost_some_per_mb=None)` | 3 条可选换入轴；空序列 → `ValueError("<名> 不能为空")`；负预算 / 负系数 / NaN 经 `apply_axes` → `MemcgConfig` 校验报错，被网格包成 `参数组合 {...} 非法: ...`；轴顺序固定 `high_kb → zram_limit_kb → [compress_ms_per_mb] → [compress_ratio] → [swap_in_kb_per_group_per_step] → [swap_in_decompress_ms_per_mb] → [swap_in_cost_some_per_mb]`（`itertools.product` 顺序、最外层在前，超 `max_points` 仍由 `run_memcg_grid` 拦） |
| `MemcgCostBenefitReport.swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb` | 报告级轴取值元组（未扫该轴 → `()`），进入 `axis_names` |
| `report.find(high_kb, zram_limit_kb, *, …)` | 多给一个换入轴就多筛一层；没给齐可选轴且匹配多行 → `ValueError("… 匹配到 N 行，请补全其余轴: …")`；取值不存在 → `KeyError` |
| `_row_summary` | 新增 `swap_in_kb / swap_in_ms / swap_in_cost_some / total_swap_ms` 四个指标名；`PARETO_METRICS` 不变（仍 `group_peak_usage_kb / throttled_steps / compress_ms`），已有 `grid.marginal / pivot / pivot_n` 汇总不变 |

**走查 W（走查 U × 换入预算轴 {0, 100, 300}，3 点）**：组 `app`（high 由轴固定 1 000），`MemcgConfig(zram_limit_kb=600, compress_ratio=2.0)`（换入代价系数 0），`free_kb=3 000`，成员 `app_cache`（pid 601，adj 900，anon 800，CACHED），3 步 `(0) 601 +300 anon`、`(1 000) 空`、`(2 000) 空`；轴 `group.app.high_kb=(1 000,)` × `memcg.zram_limit_kb=(600,)` × `memcg.swap_in_kb_per_group_per_step=(0, 100, 300)`：

| 预算 | 组峰值 | free 底 | 节流步 | high 事件 | 换出 | zram_peak | some 峰值 | `swap_in_kb` / `swap_in_ms` / `swap_in_cost_some` / `total_swap_ms` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 1 100 | 2 750 | 0 | 1 | 100 | 50 | 15.0 | 0 / 0.0 / 0.0 / 0.0 |
| 100 | 1 100 | 2 750 | 0 | 3 | 300 | 50 | 45.0 | 200 / 0.0 / 0.0 / 0.0 |
| 300 | 1 100 | 2 750 | 0 | 3 | 300 | 50 | 45.0 | 200 / 0.0 / 0.0 / 0.0 |

读表：预算 100 kB 已把可换回的页换完，100 与 300 两行除轴快照外逐字段相同（主效应在 0 → 100 处跳变）；预算 0 行的 `swap_in_kb=0`、`high_events=1`、`some 峰值=15.0`，在
`pareto(("high_events", "psi_peak_some_avg10"))` 与 `pareto(("swap_in_kb", "swap_in_ms", "swap_in_cost_some"))` 里支配另外两点；默认三指标（组峰值 / 节流 / 压缩耗时）三行向量都是 `(1 100, 0, 0.0)` → 只留预算 0 行。
从「换出越多、宿主 free 越有保障」的收益最大化视角看 `pareto(("psi_peak_some_avg10", "swapped_kb"), maximize=("swapped_kb",))` → 预算 0 行 `(15.0, 100)` 与预算 100 行 `(45.0, 300)` 两行（300 行与 100 行同向量被 100 行支配）。
`score({"psi_peak_some_avg10": 1.0})` 与 `score({"swap_in_kb": 1.0})` 都是 `[0.0, 1.0, 1.0]`（按网格顺序）；`grid.values("group.app.swap_in_kb") == [0, 200, 200]`、`grid.marginal("memcg.swap_in_kb_per_group_per_step", "group.app.high_events") == {0: 1.0, 100: 3.0, 300: 3.0}`（与 4.6 what-if 同口径）。

**走查 X（走查 V × 解压耗时 × some 代价，2 × 2 = 4 点）**：走查 V 的组 `app`（无限额）+ 4 个成员（初始常驻 800、zram 550），base 配置 `MemcgConfig(zram_limit_kb=2 000, compress_ratio=2.0, swap_in_kb_per_group_per_step=400, swap_in_decompress_ms_per_mb=5.12, swap_in_cost_some_per_mb=2.56)`、`free_kb=4 000`、4 步空 charge；轴 `group.app.high_kb=(0,)` × `memcg.zram_limit_kb=(2 000,)` × `memcg.swap_in_decompress_ms_per_mb=(0.0, 5.12)` × `memcg.swap_in_cost_some_per_mb=(0.0, 2.56)`（乘积顺序）：

| 解压系数 | some 系数 | 组峰值 | free 底 | some 峰值 | zram_peak | `swap_in_kb` | `swap_in_ms` | `swap_in_cost_some` | `total_swap_ms` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0.0 | 0.0 | 1 900 | 3 450 | 0.0 | 550 | 1 100 | 0.0 | 0.0 | 0.0 |
| 0.0 | 2.56 | 1 900 | 3 450 | 1.5 | 550 | 1 100 | 0.0 | 2.75 | 0.0 |
| 5.12 | 0.0 | 1 900 | 3 450 | 0.0 | 550 | 1 100 | 5.5 | 0.0 | 5.5 |
| 5.12 | 2.56 | 1 900 | 3 450 | 1.5 | 550 | 1 100 | 5.5 | 2.75 | 5.5 |

读表：4 行内存账面完全一致（组峰值 1 900 / free 底 3 450 / zram_peak 550 / 换入 1 100、无换出代价、high·max·oom 事件全 0），**解压耗时轴只动 `swap_in_ms` 与 `total_swap_ms`（5.5）**，**some 代价轴只动 `swap_in_cost_some`（2.75）与 `psi_peak_some_avg10`（1.5）**；
行里的换入预算快照取 base 配置 400（未扫该轴），未扫的压缩轴回退 base（0.0 / 2.0）。`score({"swap_in_ms": 1.0, "swap_in_cost_some": 1.0})` → `[0.0, 1.0, 1.0, 2.0]`（`(5.12, 0.0)` 与 `(0.0, 2.56)` 同分 1.0，按网格顺序）；`score({"total_swap_ms": 1.0})` → `[0.0, 0.0, 1.0, 1.0]`；
`find(0, 2 000)` 与 `find(0, 2 000, swap_in_decompress_ms_per_mb=5.12)` 均报「请补全其余轴」（4 行 / 2 行），两轴都补才唯一：`swap_in_ms=5.5 / swap_in_cost_some=2.75 / some 峰值=1.5`。
不扫任何换入轴时（单点走查 V 报告）行直接带出 base 配置的代价：`swap_in_kb=1 100 / swap_in_ms=5.5 / swap_in_cost_some=2.75 / total_swap_ms=5.5`（`psi_peak_some_avg10=1.5`、组峰值 1 900、free 底 3 450）；base 配置为默认（换入预算 0）时换入指标全 0、组占用停在初始常驻 800、`free_floor_kb=4 000`、`zram_peak_kb=550`。

**走查 Y（`group.app.high_kb ∈ {0, 1 000}` × `memcg.swap_in_kb_per_group_per_step ∈ {0, 300}`，2 × 2 = 4 点）**：走查 U 场景，`MemcgConfig(zram_limit_kb=600, compress_ratio=2.0)`、`free_kb=3 000`，轴 `group.app.high_kb=(0, 1 000)` × `memcg.zram_limit_kb=(600,)` × `memcg.swap_in_kb_per_group_per_step=(0, 300)`：

| `high_kb` | 预算 | 组峰值 | free 底 | high 事件 | 换出 | some 峰值 | zram_peak | `swap_in_kb` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0（不设） | 0 | 1 100 | 2 700 | 0 | 0 | 0.0 | 0 | 0 |
| 0（不设） | 300 | 1 100 | 2 700 | 0 | 0 | 0.0 | 0 | 0 |
| 1 000 | 0 | 1 100 | 2 750 | 1 | 100 | 15.0 | 50 | 0 |
| 1 000 | 300 | 1 100 | 2 750 | 3 | 300 | 45.0 | 50 | 200 |

读表：不设 `memory.high` 两行完全等价（charge 后 1 100 不超限 → 零换出、zram 里没有可换回的页 → 零事件 / 零 PSI，free 底 2 700、常驻全留 1 100）；
设 `high=1 000` 后换出 100 → free 底 +50（2 700 → 2 750）；**再给换入预算 300 只多抖出 200 kB 换入 / 300 kB 换出，free 底仍是 2 750，代价是 high 事件 1 → 3、some 峰值 15.0 → 45.0**——收益（free 底）在 `high=1 000`、预算 0 处已经拿满，预算 300 是纯代价。
`pareto(("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",))` → 不设 high 行 `(0.0, 2 700)` 与 `high=1 000 + 预算 0` 行 `(15.0, 2 750)` 两行（`high=1 000 + 预算 300` 行 `(45.0, 2 750)` 被前者支配）；默认三指标四行向量相同 → 只留 `(0, 0)` 行。
`score({"psi_peak_some_avg10": 1.0})` → `[0.0, 0.0, 0.333333, 1.0]`；`score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))` → 不设 high 两行 1.0（最差）、设 high 两行 0.0；`score({"psi_peak_some_avg10": 1.0, "free_floor_kb": 1.0}, maximize=("free_floor_kb",))` → `(1 000, 0)` 行 0.333333 排第一、其余三行 1.0（`(0, 0)` 的 some 归一化 0.0 + free 最差 1.0 = 1.0，`(1 000, 300)` 的 1.0 + 0.0 = 1.0）。
`grid.marginal("group.app.high_kb", "free_floor_kb") == {0: 2 700.0, 1 000: 2 750.0}`、`grid.marginal("memcg.swap_in_kb_per_group_per_step", "group.app.psi_peak_some_avg10") == {0: 7.5, 300: 22.5}`、`grid.marginal("memcg.swap_in_kb_per_group_per_step", "group.app.high_events") == {0: 0.5, 300: 1.5}`、`grid.pivot("group.app.high_kb", "memcg.swap_in_kb_per_group_per_step", "group.app.high_events") == {(0, 0): 0.0, (0, 300): 0.0, (1 000, 0): 1.0, (1 000, 300): 3.0}`。

**边界与教学简化**

- 换入代价只进账本与 PSI 峰值（`swap_in_cost_some` 叠加 some → 抬 `psi_peak_some_avg10`），不改内存台账（与 4.4 / 4.6 同口径）；`total_swap_ms` 只是「压缩 + 解压」两项 CPU 耗时相加，不含并发、IO 等待与 zram 读延迟；
- 换入轴扫的是 `memcg.swap_in_*` 三个全局配置字段（不是按组覆盖）；换入抖动仍由 4.6 的「换入视同 charge」机制产生，不是按访问热度的事件驱动；
- 走查 X 的 4 行在内存账面完全相同，`pareto(("swap_in_ms", "swap_in_cost_some"))` 只剩 `(0.0, 0.0)` 行——要看换入代价的取舍得用 `score` 或 `pareto(..., maximize=("swapped_kb",))` 这类「收益最大化」组合（走查 W / Y）；
- 数值均为教学取值下的确定性回放（`tests/test_memcg_cost_benefit_swap_in.py` 7 例 + `bench_memcg_cost_benefit.py` 第 3 项 `memcg_cost_swap_in`），不是真机标定。

### 4.8 整机水位 × cgroup 限额联动：`memory.low` 保护 + 共享 zram 全局回收 + 整机 PSI（`memcg_global.py`）

4.2~4.7 的 `MemcgSimulator` 只做**组内**限额：本步收到 charge 的组超过自己的 `memory.high` / `memory.max` 才在组内回收 / OOM，宿主 `free_kb`
只是一本被扣减 / 回补的账；`reclaim_sim.py` 的 `MemorySimulator` 又只做**整机**（一个全局 `free_kb` + 整机水位 → 全局回收 → LMKD 杀进程）。
真机上这两层是叠在一起的：**整机空闲跌破 low 水位时 kswapd 触发全局回收，跨所有 cgroup 扫描；但每个组的 `memory.low` 是一份软保护——
组 usage 不超过 `memory.low` 时，别的组（父组 / 兄弟组）触发的回收尽量不从它拿页**。Android 的 vendor 配方里正是用 `memory.low` 保护
前台 / 系统关键组、用 `memory.high` 压后台组。本轮新增 `sysperf/memcg_global.py` 把这层联动补上：`MemcgGlobalLink` 在 `MemcgSimulator`
之上每步叠加「整机水位判定 → 跨组全局回收（遵守 `memory.low`、共用同一共享 zram）→ 整机 PSI」。

**对象与口径**

| 对象 / 字段 | 口径 |
| --- | --- |
| `MemcgGroupConfig.low_kb`（`memory.low` 保护线，默认 0 = 不保护） | 加在字段表**末尾**（`(name, high_kb=0, max_kb=0, oom_group=False, low_kb=0)`，旧位置参数仍兼容）；非负校验 `low_kb 不能为负`；组内 high / max 回收**不看**它——自己的限额触发的回收不受 low 保护，low 只在整机回收时由 `memcg_global` 读取；`memcg_whatif` 的 `GROUP_FIELDS` 由 dataclass 自动推导，因此自动多出 `group.<组名>.low_kb` 轴（纯组内回放里它不改变任何指标） |
| `MemcgSimulator.group_names` / `group_config(group)` | 组名元组（组配置顺序）与组配置访问器（未知组 `KeyError`）；供 `MemcgGlobalLink` 与测试读组顺序 / 组 low_kb |
| `MemcgSimulator._reclaim_files(group, need_kb)` / `_swap_out(group, need_kb)` | 组内回收拆出的两个原语（**行为与旧 `_reclaim` 逐字段一致**，旧 `_reclaim = _reclaim_files + _swap_out`）：前者只收 `state in RECLAIMABLE_STATES`（cached / frozen）且 `file_kb > 0` 的成员（`(-adj, pid)`），1:1 释放宿主空闲；后者只把 `anon_kb > 0` 的成员换出到共享 zram（`x = min(anon_kb, need, int(zram_free × ratio))`、`cost = int(x / ratio)`、`free += x − cost`），zram 满（`zram_free <= 0`）即停。整机回收的两段阶梯直接调它们，因此整机回收与组内回收共用同一份 zram / free 账本 |
| `GlobalLinkConfig(min_kb=0, low_kb=0, protect_low=True, psi=PsiDynamicsConfig())` + `validate_global_link_config` | 整机 min / low 水位（默认 0 / 0 = **不启用整机联动**：判定恒 ok、不做全局回收，逐字段等价裸 `MemcgSimulator`）；校验：`min_kb 不能为负` / `low_kb 不能为负` / `low_kb 不能小于 min_kb` / `protect_low 必须是 bool`（`GlobalLinkConfig.__post_init__` 直接调用 `validate_global_link_config`，非法配置构造时就抛 `ValueError`，与 `MemcgGroupConfig` / `MemcgConfig` 同口径）；`psi` 是**整机** PSI（`/proc/pressure/memory`）的 `PsiDynamics` 配置，独立于各组 `memory.pressure`（`psi` 本身的校验在 `PsiDynamics(...)` 构造时做，如 `decay_factor=1.0` 报 `decay_factor 必须在 (0, 1) 之间`） |
| `MemcgGlobalLink(groups, members, *, config=None, link=None, free_kb=0)` | 内部持 `sim = MemcgSimulator(...)`、`sys_psi = PsiDynamics(link.psi)`；属性 `link / sim / sys_psi / history / watermarks`（`{"min": min_kb, "low": low_kb}`，可直接喂 `watermark.reclaim_action`）；`group_excess_kb(group)` = `max(0, usage − (low_kb if protect_low else 0))`（未保护余量）；`step(charges, ts_ms)` / `run(steps)` / `summary()` |
| 单步流程（`step`） | ① **组内结算**：`sim.step(charges, ts_ms)`——charge、组内换入、各组 high / max 回收、组内 OOM（含 `oom_group` 整组杀）、组 PSI 全部照旧；② **整机水位判定**：`reclaim_action(sim.free_kb, {"min": min_kb, "low": low_kb})` 得 `ok / kswapd / direct_reclaim`（与 `reclaim_sim` / `watermark.py` 同口径，读的是组内结算**之后**的宿主空闲）；③ **全局回收（仅 `action != "ok"`）**：把宿主空闲补到整机 `low_kb`（`gap = low_kb − free_kb`）；④ **整机 PSI**：`sys_psi.observe(action)`；⑤ `under_min_kb = max(0, min_kb − free_kb)`（全局回收后仍低于整机 min 的缺口，只记账不杀进程） |
| 供体计划（`_donor_plan`） | 对每个组算 `excess = usage_kb(group) − (组 low_kb if protect_low else 0)`；`protect_low=True` 且 `low_kb > 0` 且 `usage <= low_kb` 的组进 `protected_groups`（整机回收跳过，按组配置顺序）；其余按 `(−excess, 组配置顺序)` 排供体顺序——**未保护余量越大的组越先被回收**，同余量按配置顺序 |
| 两段阶梯（`_global_reclaim`） | 阶梯一（文件页，1:1）：按供体顺序调 `sim._reclaim_files(name, min(excess, gap))`，回收过的组把剩余 excess 留给阶梯二；阶梯二（匿名页换出）：按供体顺序，把还差的 `gap` 折成原始页需求 `x_need = ceil(gap × r / (r − 1))` 后**回退**：`while x_need > 1 and (x_need − 1) − int((x_need − 1) / r) >= gap: x_need -= 1`，取满足净释放 ≥ gap 的最小整数，再 `sim._swap_out(name, min(该组剩余 excess, x_need))`；共享 zram 满时换不出去，缺口留下 |
| `GlobalLinkStep` | `ts_ms / action / groups / free_kb / zram_used_kb / reclaimed_file_kb / swapped_kb / donor_groups / protected_groups / under_min_kb / sys_psi_some_avg10 / sys_psi_full_avg10`。`groups` 是 `sim.step()` 产出（**组内结算后、整机回收前**的时点）；`reclaimed_file_kb / swapped_kb` 只算**整机回收**的量（不含组内 high / max 与组内换入）；`donor_groups` 按首次被动用的先后（先阶梯一后阶梯二、段内按供体顺序）；`protected_groups` 在 `action == ok` 或 `protect_low=False` 时为空 |
| `summary()` | `sim.summary()` 全额（steps / free_kb / zram_used_kb / zram_peak_kb / groups）+ 整机键：`global_reclaimed_file_kb / global_swapped_kb / global_ok_steps / global_kswapd_steps / global_direct_steps / global_donor_steps`（每组被整机回收动过的步数）/ `under_min_steps`（`under_min_kb > 0` 的步数）/ `global_min_kb / global_low_kb / protect_low / sys_psi_some_avg10 / sys_psi_full_avg10 / sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10` |

为什么 `x_need` 要回退：`x − int(x / r)` 是换出 x kB 原始页后的**净**释放（`free += x − cost`），它是关于 x 的阶梯函数（每 `r` 个原始页才多 1 kB 净释放），
`ceil(gap × r / (r − 1))` 只是连续近似、可能过冲（走查 AN：压缩比 2.5 时该式给 500，而 499 已净释放 300 ≥ gap 300）；回退到最小整数既不浪费换出量，
也不让「多换出的页」错误地占用供体的 excess 预算。

**走查 AH：`memory.low` 保护 vs `protect_low=False`（`test_walkthrough_ah_memory_low_protection_skips_protected_group` / `..._without_protection_drains_bg`）**

配置：组 `bg`（`low_kb=600`）、`fg`（无任何限额）；成员 `bg_worker`（pid 201，adj 900，anon 600，CACHED）、
`fg_cached`（pid 301，adj 500，anon 300，CACHED）、`fg_app`（pid 302，adj 0，anon 100，**ACTIVE**）；
`MemcgConfig(zram_limit_kb=1 000, compress_ratio=2.0)`、`free_kb=800`；`GlobalLinkConfig(min_kb=200, low_kb=500)`。步 1：charge `MemcgCharge(302, anon_kb=500)`。

组内结算：`fg_app` anon 100 → 600，fg usage 900、bg usage 600，宿主 free 300，组内两个组都无 high / max（组 PSI 都 0.0）。
整机：`min 200 ≤ 300 < low 500` → **kswapd**，`gap = 200`。

| 版本 | 供体计划 | 阶梯一（文件页） | 阶梯二（匿名页换出） | 结果 |
| --- | --- | --- | --- | --- |
| `protect_low=True`（默认） | bg usage 600 ≤ low 600 → **protected**；fg 余量 900 → `[(fg, 900)]` | 无文件页 | fg：`x_need` 400 → 回退 399（399 − 199 = 200 ≥ 200），budget 399；`_swap_out("fg", 399)` 只能拿 `fg_cached` 300（cost 150，`fg_app` 是 ACTIVE 不参与）→ free 450 | swapped 300、free 450、zram_used 150、donors `("fg",)`、protected `("bg",)`、`under_min=0`（450 ≥ 200）、sys PSI 2.0 / 0.0；`bg_worker` 一页没动（600 / 0 / 0） |
| `protect_low=False` | bg 也被当供体（余量 = usage 600）→ 供体序 fg (900) → bg (600) | 无文件页 | fg 同上给 300 → free 450；gap 50 → bg：`x_need` 100 → 回退 99（99 − 49 = 50 ≥ 50）→ `_swap_out("bg", 99)`：`bg_worker` anon 600 → 501、cost 49 → free 500 | swapped 399、free 500、zram_used 199、donors `("fg", "bg")`、protected `()`；`bg_worker` anon 501 / swapped 99 / zram_kb 49 |

两版的内存台账都守恒（`free + Σ存活成员(anon+file) + zram_used` = 800 + 600 + 300 + 100 = 1 800）。读表：保护开时整机回收只能把空闲补到 450（fg 的可回收页只有
`fg_cached` 的 300，剩余 99 kB 预算落在 ACTIVE 的 `fg_app` 上换不出去），但 bg 受 `memory.low` 保护、一页不被拿走；保护关时 bg 被多拿走 99 kB 原始页才把空闲补到
low 500——**low 保护买的不是「能回收更多」，而是「整机紧张时不优先牺牲被保护组」**。注意 `usage == low`（600 == 600）也算受保护（`usage <= low`）。

**走查 AI：供体按未保护余量降序 + 文件页 → 匿名页两段阶梯（`test_walkthrough_ai_file_then_anon_ladder_and_donor_order`）**

配置：组配置顺序 `alpha`（`alpha_cache` 301，adj 100，anon 100 + file 100，CACHED，usage 200）、`beta`（`beta_cache` 201，adj 800，anon 400 + file 100，CACHED，usage 500）、
`gamma`（`gamma_big` 101，adj 300，anon 300，CACHED，usage 300）；`MemcgConfig(zram_limit_kb=1 000, compress_ratio=2.0)`、`free_kb=700`；`GlobalLinkConfig(min_kb=200, low_kb=600)`。
步 1：charge `MemcgCharge(101, anon_kb=400)` → gamma usage 700，宿主 free 300 → kswapd，`gap = 300`。

余量：gamma 700（配置序号 2）、beta 500（1）、alpha 200（0）→ 供体顺序 **gamma → beta → alpha**（与配置顺序正好相反）：

| 段 | gamma | beta | alpha | 段后 free |
| --- | --- | --- | --- | --- |
| 阶梯一（文件页） | 无文件页 → 0 | 收 100（`beta_cache` file 100 → 0），余量 500 → 400 | gap 200 → 收 100（`alpha_cache` file 100 → 0），余量 200 → 100 | 500 |
| 阶梯二（匿名页） | gap 100 → `x_need` 200 → 回退 199（199 − 99 = 100），budget 199 → 换出 199（cost 99）→ 停 | 不进入（gap 已 ≤ 0） | 不进入 | 600 |

结果：`reclaimed_file_kb=200`、`swapped_kb=199`、`donor_groups=("beta", "alpha", "gamma")`（按首次被动用先后）、`free_kb=600`、`zram_used_kb=99`；
`alpha_cache`(anon 100, file 0) / `beta_cache`(anon 400, file 0) / `gamma_big`(anon 501, swapped 199, zram_kb 99)；台账 700 + 200 + 500 + 300 = 1 700 守恒。
读表：**文件页优先**（1:1 释放、无压缩代价）先跨组扫完，才轮到匿名页换出；供体顺序由「未保护余量」而不是组配置顺序决定。

**走查 AJ：整机 PSI 的 kswapd / 连续 direct 累 full / kswapd 衰减（`test_walkthrough_aj_system_psi_direct_full_and_kswapd_decay`）**

配置：组 `app`（无限额），成员 `app_cache`（101，adj 500，anon 1 000，CACHED）；`MemcgConfig(zram_limit_kb=5 000, compress_ratio=2.0)`、`free_kb=600`；
`GlobalLinkConfig(min_kb=200, low_kb=500)`。5 步 charge：`400 / 400 / 400 / 100 / 空`：

| 步 | charge | 入口 free | 整机 action | gap → 换出（cost） | 结束 free | anon | zram_used | 整机 some / full |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | +400 | 200 | kswapd（200 ≥ min 200） | 300 → `x_need` 599（cost 299） | 500 | 801 | 299 | 2.0 / 0.0 |
| 2 | +400 | 100 | direct_reclaim（< min 200） | 400 → `x_need` 799（cost 399） | 500 | 402 | 698 | 17.0 / 0.0（连续 direct 第 1 步，full 不累） |
| 3 | +400 | 100 | direct_reclaim | 400 → 799（cost 399） | 500 | 3 | 1 097 | 32.0 / 12.0（连续第 2 步，full 开始累） |
| 4 | +100 | 400 | kswapd | 100 → `x_need` 199，但余量只有 103 → budget 103（cost 51） | 452 | 0 | 1 148 | 34.0 / 6.0（kswapd：some +2、full ×0.5） |
| 5 | 空 | 452 | kswapd（452 < low 500） | 无供体（余量 0） | 452 | 0 | 1 148 | 36.0 / 3.0（full 再 ×0.5） |

汇总：`global_swapped_kb=2 300`、`zram_peak_kb=1 148`、`global_kswapd_steps=3`、`global_direct_steps=2`、`global_donor_steps={"app": 4}`（步 5 没动账本）、`under_min_steps=0`、
`sys_psi` 末态 36.0 / 3.0、峰值 36.0 / 12.0；台账 600 + 1 000 = 1 600 = 452 + 0 + 1 148 守恒。
注意第 4 步 free 452 < low 500 仍判 kswapd——本层只记录缺口、不做「补不满就杀」；真机上这种持续 kswapd 会推高 `/proc/pressure/memory` 的 some，
由 LMKD / `reclaim_sim` 兜底（本模块不做整机杀进程）。

**OK 步衰减到 0（`test_sys_psi_ok_decay_after_global_reclaim_reaches_low`）**：同一场景，步 1 后 free 恰好 500 = low → 后续空步 action 全是 ok，
some 依次 `2.0 → 1.0 → 0.5 → 0.25 → 0.125 → 0.062 → 0.0`（`_scale` 每步 `round(…, 3)`：`round(0.0625, 3) = 0.062`，再乘 0.5 得 0.031 < `min_reported=0.05` 归零），
full 恒 0.0，`global_ok_steps=6`、`sys_psi_peak_some_avg10=2.0`。

**走查 AK：组内 OOM kill 先把空闲拉回 low 以上 → 整机 ok（`test_walkthrough_ak_group_oom_kill_clears_global_pressure`）**

配置：组 `app`（`max_kb=1 000`）；成员 `app_cache`（101，adj 500，anon 600，CACHED）、`app_hog`（102，adj 950，anon 300，CACHED）；`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)`、
`free_kb=900`；`GlobalLinkConfig(min_kb=200, low_kb=500)`。步 1：charge `MemcgCharge(102, anon_kb=200)`：
组内：app usage 1 100 > max 1 000 → `max` 事件 → `_reclaim("app", 100)`（无文件页，zram 上限 0 换不出去）→ 0 → 仍 1 100 → `oom` 事件 → victim `app_hog`（唯一 adj ≥ 900）→ 杀，
释放 500 → 宿主 free 700 → 1 200、usage 600；组 PSI：`observe(direct_reclaim)` 15.0 → `relieve()` ×0.4 = **6.0**（full 0.0）。
整机：free 1 200 ≥ low 500 → **ok**，不做全局回收、`sys_psi` 仍 **0.0 / 0.0**——**组 PSI（memory.pressure）和整机 PSI（/proc/pressure/memory）是两份独立的账**：
组内 OOM 杀进程不会让整机 some 升高，反之整机回收也不回写组 PSI。汇总：`groups["app"]["oom_kills"]=1`、`oom_killed.pid=102`、`freed_kb=500`、`groups["app"]["psi_some_avg10"]=6.0`、`global_ok_steps=1`。

**走查 AL：共享 zram 满 → 换不出去 → `under_min_kb` 缺口（`test_walkthrough_al_under_min_when_shared_zram_full`）**

配置：组 `app`，成员 `app_cache`（101，adj 500，anon 1 000，CACHED）；`MemcgConfig(zram_limit_kb=100, compress_ratio=2.0)`、`free_kb=400`；`GlobalLinkConfig(min_kb=300, low_kb=500)`：

| 步 | charge | 入口 free | action | 整机换出 | 结束 free / zram_used | `under_min_kb` | 整机 some / full |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | +300 | 100（< min 300） | direct_reclaim | gap 400 → `x_need` 799，budget 799，但 zram 只剩 100 kB → `orig_capacity = int(100 × 2.0) = 200` → 只换出 200（cost 100，zram 满） | 200 / 100 | 100（300 − 200） | 15.0 / 0.0 |
| 2 | 空 | 200（< min 300） | direct_reclaim | `zram_free = 0` → 换出 0，donors `()` | 200 / 100 | 100 | 30.0 / 12.0（连续第 2 步 direct，full 开始累） |

汇总：`under_min_steps=2`、`global_direct_steps=2`、`global_swapped_kb=200`、`global_donor_steps={"app": 1}`（步 2 没动账本）、`zram_peak_kb=100`、`sys_psi_peak_full_avg10=12.0`；
台账 400 + 1 000 = 1 400 = 200 + 1 100 + 100 守恒。`under_min_kb` 就是「整机已到 min 以下、kswapd / direct 回收都用尽（zram 满 / 保护组不能动 / 没有可回收页）后仍差的量」——真机上这正是 LMKD 的压力来源。

**走查 AM：组内 high 回收先结算，整机再补 gap（`test_walkthrough_am_group_high_reclaim_first_then_global_topup`）**

配置：组 `bg`（`high_kb=500`）、`fg`（无限额）；成员 `bg_worker`（201，adj 900，anon 800，CACHED）、`fg_cache`（301，adj 400，anon 500，CACHED）；
`MemcgConfig(zram_limit_kb=2 000, compress_ratio=2.0)`、`free_kb=800`；`GlobalLinkConfig(min_kb=200, low_kb=600)`。步 1：`MemcgCharge(201, anon_kb=500)` + `MemcgCharge(301, anon_kb=200)`：
① 组内：`bg` usage 1 300 > high 500 → 组内换出 800（`bg_worker` anon 1 300 → 500，cost 400 → zram_used 400），宿主 free 100 → 500，bg usage 500（不再节流），bg 组 PSI 15.0；`fg` usage 700、组 PSI 0.0；
② 整机：free 500 < low 600 → kswapd，`gap = 100`；供体余量 fg 700 > bg 500 → fg 先：`x_need` 100 → 回退 199，budget 199 → 换出 199（cost 99）→ free 600；
结果：`reclaimed_file_kb=0`、`swapped_kb=199`（整机）、`donor_groups=("fg",)`、`protected_groups=()`、`free_kb=600`、`zram_used_kb=499`、整机 PSI 2.0 / 0.0；
成员：`bg_worker`(anon 500, swapped 800, zram_kb 400) / `fg_cache`(anon 501, swapped 199, zram_kb 99)；台账 800 + 800 + 500 = 2 100 = 600 + 1 001 + 499 守恒。
汇总：`zram_peak_kb=499`、`global_swapped_kb=199`、`groups["bg"]["swapped_kb"]=800`、`groups["bg"]["high_events"]=1`、`groups["fg"]["swapped_kb"]=0`、`global_donor_steps={"bg": 0, "fg": 1}`。
读表：`step.groups` 快照是组内结算后、整机回收前的时点（bg usage 500、swapped 800），整机回收的 199 kB 只从 `link.sim.members[...]` / `link.summary()` 读；组内换出记组 PSI（15.0），整机换出不记组 PSI（fg 组 PSI 仍 0.0）。

**走查 AN：非整数压缩比 2.5 的 `x_need` 回退（`test_walkthrough_an_non_integer_ratio_steps_back_to_minimal_x`）**

配置：组 `app`，`app_cache`（101，adj 500，anon 1 000，CACHED）；`MemcgConfig(zram_limit_kb=2 000, compress_ratio=2.5)`、`free_kb=500`；`GlobalLinkConfig(min_kb=200, low_kb=500)`。步 1：charge +300 → anon 1 300、free 200 → kswapd（200 ≥ min 200）、`gap = 300`。
`x_need = ceil(300 × 2.5 / 1.5) = 500` → 回退检查：499 − `int(499 / 2.5) = 199` → 净 300 ≥ 300 → 取 **499**（再试 498 − 199 = 299 < 300 → 停）。`_swap_out("app", 499)`：cost = `int(499 / 2.5) = 199`，净释放 300 → free 500；`app_cache` anon 801 / swapped 499 / zram_kb 199；台账 500 + 1 000 = 1 500 = 500 + 801 + 199 守恒。

**确定性、多步回放与 summary（`test_link_run_determinism_and_summary` / `test_link_default_config_is_sim_passthrough` / `test_global_link_config_validation` / `test_low_kb_field_and_group_accessors` / `test_reclaim_is_reclaim_files_plus_swap_out`）**

- 默认 `GlobalLinkConfig()`（0 / 0）下 `MemcgGlobalLink` 每步与裸 `MemcgSimulator` 逐字段一致（`groups / free_kb / zram_used_kb` 相同，`action` 恒 ok，`sys_psi` 恒 0.0，`summary()` 含 `sim.summary()` 全部键且 global 计数全 0、`global_donor_steps = {每组: 0}`）；
- 走查 AH 场景再跑一步空步：free 450 仍 < low 500 → 再判 kswapd，但 fg 只剩 ACTIVE 的 `fg_app`、bg 受保护 → 一页都回收不到（`swapped_kb=0`、`donors=()`、`protected=("bg",)`），整机 some 2.0 → 4.0；两次全新构造回放结果相同（确定性）；
- `group_config("nope")` 抛 `KeyError("未知的组: nope")`；`low_kb` 为负 → `ValueError("low_kb 不能为负")`；`MemcgGlobalLink([], [], ...)` → `groups 不能为空`；整机 `psi` 配置非法（如 `decay_factor=1.0`）→ `PsiDynamics` 的 `decay_factor 必须在 (0, 1) 之间`；
- `_reclaim = _reclaim_files + _swap_out` 重构护栏：`need 500`、file 300、anon 400、zram 上限 100、free 100 → 两者都 `(300, 200)`，`free 500 / zram_used 100`，成员 `(anon 200, file 0, swapped 200, zram_kb 100)`；`need <= 0` 返回 `(0, 0)`。

**边界与教学简化**

- 整机回收只做**一轮扫描**（每段阶梯对每个供体组各调用一次原语），不做 kswapd 的循环扫描 / 优先级衰减 / 多轮 aging；供体组顺序是组层近似（`(−excess, 组配置顺序)`），不是内核的 `mem_cgroup` 树后序遍历与 `memory.low` 相对保护权重（effective protection）；
- `memory.low` 只按「`usage <= low_kb` 的组跳过、组最多被回收 `usage − low_kb`」这一种口径建模：不建模 `memory.min`（硬保护，本层不区分 min 与 low 的差别，min 只对整机水位有意义）、不建模父组 low 向下分给子组的层级权重、不建模访问热度加权；
- 整机回收**不回写 `step.groups`**（快照时点是组内结算后、整机回收前），不回写组 PSI、不产生 `memory.events` 计数（`events` 仍只按组内 high / max 触发计）；整机回收后的状态用 `link.sim.usage_kb(...)` / `link.summary()` 读；
- 整机 PSI 的 some / full 是 `PsiDynamics` 教学模型（direct 连续 2 步才累 full、ok 步 ×0.5 衰减、低于 0.05 归零），不代表真机 10s / 60s / 300s 窗口，也不与组 PSI 相互折算；
- 整机回收**只用文件页 + 匿名页换出**，不做整机 LMKD 杀进程、不建模 `reclaim_sim` 的 refault / workingset / 反压；`under_min_kb` 只记缺口（真机此时 LMKD 兜底）；
- 不做整机回收的代价记账（整机换出不计 `compress_ms` / `swap_cost_some`，也不计整机换入），zram 写回 / 多流压缩 / zram 上限动态调整都不建模；
- 所有默认值（水位、zram 上限、压缩比、PSI 增益）都是教学取值，不是真机标定；真机对齐用 `cat /sys/fs/cgroup/<path>/memory.low`、`memory.current`、`memory.events`、`memory.pressure` 与 `cat /proc/pressure/memory` 做同一套口径的对照；
- 测试与基准：`tests/test_memcg_global.py` 14 例（含 `test_memcg_whatif.py` 的 `GROUP_FIELDS` 断言同步加上 `low_kb`）+ `benchmarks/bench_memcg_global.py` 两项（`memcg_global_low_protection`：走查 AH 保护开 / 关各一次 × 200 轮；`memcg_global_psi_steps`：走查 AJ 5 步 × 200 轮），预算 3 000 ms / 3 000 ms，由 GitHub Actions 运行。

### 4.9 整机联动的 what-if 扫描：`link.min_kb / link.low_kb / link.protect_low` × `group.<组名>.low_kb`（`memcg_global_whatif.py`，走查 AO ~ AV）

4.8 的 `MemcgGlobalLink` 只能一次回放一组整机联动配置（走查 AH ~ AN 手算）；4.3 的 `memcg_whatif` 只扫 `MemcgSimulator`（**纯组内**，`group.<组名>.low_kb` 在那里不改变任何指标）。
`memcg_global_whatif.py` 把 4.3 的 what-if 方法原样套到 4.8 的整机联动层上：`run_memcg_global_grid(base_groups, members_factory, steps, axes, *,
config=None, link=None, free_kb=0, max_points=256)` 对 `axes` 的笛卡尔积逐点 `apply_global_axes`（frozen `replace`）→ `members_factory()` 新建成员账本 →
`MemcgGlobalLink(...).run(steps)` → `flatten_global_link_summary(link.summary())`。

**轴写法**（`parse_global_axis` / `canonical_global_axis_name`）：

| 轴 | 取值 | 说明 |
| --- | --- | --- |
| `link.min_kb` | 整数 ≥ 0 | 整机 min 水位（`GlobalLinkConfig.min_kb`）；与 `link.low_kb` 组合须满足 `low_kb >= min_kb`，否则该点报 `参数组合 {...} 非法: low_kb 不能小于 min_kb` |
| `link.low_kb` | 整数 ≥ 0 | 整机 low 水位（全局回收目标 = 它） |
| `link.protect_low` | bool | True = 全局回收遵守各组 `memory.low`；False = 忽略各组 low_kb（0 / 1 会报 `protect_low 必须是 bool`） |
| `group.<组名>.low_kb` | 整数 ≥ 0 | 某组的 `memory.low`（`MemcgGroupConfig.low_kb`）；组名必须出现在 `base_groups` 里（否则 `未知的组: ...`）；组内 `high_kb / max_kb / oom_group` 与 `memcg.*` **不是**本模块的轴（仍归 `memcg_whatif`） |

其他写法（`link.psi`、`group.bg.high_kb`、`group.low_kb`、`memcg.zram_limit_kb`）分别报 `未知的 GlobalLinkConfig 轴字段` / `未知的组轴` / `无法识别的轴名`。

**扁平化指标**（`flatten_global_link_summary` = `flatten_memcg_summary(summary)` + 下列键）：

| 组 | 键 |
| --- | --- |
| 组内口径（沿用 4.3） | `steps / free_kb / zram_used_kb / zram_peak_kb`、`group.<组名>.<组内字段>`（含 `usage_kb / swapped_kb / psi_*` 等）、`*_total`（`swapped_kb_total / reclaimed_file_kb_total / ...` 仍是**组内**回收合计） |
| 整机累计（13 键） | `global_reclaimed_file_kb / global_swapped_kb / global_ok_steps / global_kswapd_steps / global_direct_steps / under_min_steps / global_min_kb / global_low_kb / protect_low / sys_psi_some_avg10 / sys_psi_full_avg10 / sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10` |
| 供体计数 | `global_donor_steps.<组名>`（该组被整机回收动过的步数）+ `global_donor_steps_total`（Σ 各组） |
| 派生（每点现算） | `free_floor_kb`（全程宿主空闲最低点）、`under_min_peak_kb`（全程 `under_min_kb` 最大值）、`protected_steps_total`（Σ 每步 `len(protected_groups)`）、`first_under_min_step`（首次 `under_min_kb > 0` 的 1-based 步号，没有则 None——与 `first_oom_kill_step` 同口径） |

注意 `group.<组名>.usage_kb` 是 `summary()` 时点（**整机回收之后**）的组用量（成员账本已被整机回收改写），而 `step.groups` 快照是整机回收**前**的时点（4.8 边界）；
`group.<组名>.swapped_kb / psi_*` 仍只记组内回收（整机回收不进组账）。`MemcgGlobalWhatIfResult` 的 `find / values / best / marginal / pivot / pivot3 / pivot_n /
pareto / score / rows` 全部委托 `whatif_query.py`（与 4.3 同一份实现、同一套报错文案）。

**走查 AO：`link.protect_low` 单轴 [True, False] = 走查 AH 的保护开 / 关两版（`test_grid_protect_low_axis_on_ah`）**

场景同走查 AH：bg `low_kb=600`、bg_worker ad 900 anon 600 CACHED；fg_cached adj 500 anon 300 CACHED、fg_app adj 0 anon 100 ACTIVE；`MemcgConfig(zram_limit_kb=1 000, compress_ratio=2.0)`、
`free_kb=800`、`link=GlobalLinkConfig(min_kb=200, low_kb=500)`；步 1 charge `MemcgCharge(302, anon_kb=500)`：

| `link.protect_low` | `global_swapped_kb` | `free_kb` | `zram_used_kb` | `global_donor_steps.fg / .bg / total` | `protected_steps_total` | `sys_psi_some_avg10` | `group.bg.usage_kb` | `group.fg.usage_kb` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| True | 300 | 450 | 150 | 1 / 0 / 1 | 1 | 2.0 | 600 | 600 |
| False | 399 | 500 | 199 | 1 / 1 / 2 | 0 | 2.0 | 501 | 600 |

两点的 `swapped_kb_total`（组内口径）都是 0、`under_min_steps` 都是 0、`first_under_min_step` 都是 None；`best("global_swapped_kb")` 取 protect True（300 < 399），
`best("free_kb", minimize=False)` 取 protect False（500 > 450）。

**走查 AP：`group.bg.low_kb` [0, 600] 与保护开关等价（`test_grid_group_low_kb_axis_equals_protect_toggle_on_ah`）**：同一 AH 场景（`protect_low` 默认 True）：

| `group.bg.low_kb` | bg 余量 / 是否受保护 | `global_swapped_kb` | `free_kb` | `zram_used_kb` | `global_donor_steps.bg` | total | `protected_steps_total` | `group.bg.usage_kb` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 余量 600、不保护（low=0 不算受保护） | 399 | 500 | 199 | 1 | 2 | 0 | 501 |
| 600 | usage 600 ≤ 600 → 受保护 | 300 | 450 | 150 | 0 | 1 | 1 | 600 |

读表：`group.bg.low_kb=0` 与走查 AO 的 `protect_low=False` 逐字段一致，`group.bg.low_kb=600` 与 `protect_low=True` 逐字段一致——**「组的 low 线」和「整机是否遵守 low」是同一件事的两个旋钮**；
`protect_low=False` 时即使组设了 low 600 也无效（走查 AO / AR 的 False 列）。

**走查 AQ：`link.low_kb` [400, 500, 600]（AH 场景、protect 开、bg low 600 受保护）（`test_grid_link_low_kb_axis_on_ah`）**

fg 可回收的只有 `fg_cached` 的 300 kB（`fg_app` 是 ACTIVE 不参与）；入口 free 300（≥ min 200 → 三点都是 kswapd）：

| `link.low_kb` | `gap = low − free` | `x_need`（回退后） | 实际换出 | `free_kb` | `zram_used_kb` | `group.fg.usage_kb`（整机回收后） |
| --- | --- | --- | --- | --- | --- | --- |
| 400 | 100 | 200 → 199（199 − 99 = 100） | 199（`fg_cached` 被换 199） | 400 | 99 | 701（fg_cached 101 + fg_app 600） |
| 500 | 200 | 400 → 399（399 − 199 = 200） | 300（`fg_cached` 上限，budget 399 只拿到 300） | 450 | 150 | 600 |
| 600 | 300 | 600 → 599（599 − 299 = 300） | 300（同样被上限卡住） | 450 | 150 | 600 |

三点 `global_kswapd_steps` 都是 1、`global_ok_steps` 都是 0、`protected_steps_total` 都是 1（bg 受保护）、`under_min_steps` 都是 0、`sys_psi_some_avg10` 都是 2.0；
`best("global_swapped_kb")` 取 low 400。读表：把整机 low 从 600 降到 400 少换 101 kB 原始页、多留 101 kB 在 `fg_cached`（`free_kb` 450 → 400 恰好等于 low）。

**走查 AR：`link.low_kb` [400, 500] × `link.protect_low` [True, False] 4 点 + `marginal` / `pivot` / `pivot_n`（`test_grid_two_axes_pivot_and_marginal_on_ah`）**

点序 = `itertools.product(low_kb, protect_low)` = `(400, T) (400, F) (500, T) (500, F)`：

| 点 | `global_swapped_kb` | `free_kb` | `protected_steps_total` | `global_donor_steps_total` |
| --- | --- | --- | --- | --- |
| (400, True) | 199 | 400 | 1 | 1 |
| (400, False) | 199 | 400 | 0 | 1 |
| (500, True) | 300 | 450 | 1 | 1 |
| (500, False) | 399 | 500 | 0 | 2 |

- `marginal("link.protect_low", "global_swapped_kb")` = `{True: 249.5, False: 299.0}`（(199+300)/2、(199+399)/2）；`marginal("link.low_kb", "global_swapped_kb")` = `{400: 199.0, 500: 349.5}`；
  `marginal("link.protect_low", "free_kb")` = `{True: 425.0, False: 450.0}`；
- `pivot("link.low_kb", "link.protect_low", "global_swapped_kb")` = `{(400, True): 199.0, (400, False): 199.0, (500, True): 300.0, (500, False): 399.0}`；`pivot(..., "free_kb")` = `{(400, True): 400.0, (400, False): 400.0, (500, True): 450.0, (500, False): 500.0}`；
- `pivot_n(["link.low_kb"], "free_kb")` = `{(400,): 400.0, (500,): 475.0}`（`pivot_n` 的键恒为元组，数值与 `marginal("link.low_kb", "free_kb") == {400: 400.0, 500: 475.0}` 相同）；`pivot_n(["link.low_kb", "link.protect_low"], "free_kb") == pivot(...)`。

读表：**low 400 时保护开 / 关的换出量与空闲完全相同（199 / 400）**——此时 fg 是被动用的第一供体且刚好够补 gap，bg 只是「被记为受保护」而没轮上；只有 `protected_steps_total`（1 vs 0）能区分两点。
low 500 时保护关让步数多 99 kB（399 vs 300）、free 高 50 kB（500 vs 450）——**保护开是用更低的 free 换「不牺牲受保护组」**；做 what-if 时 `global_swapped_kb` 与 `free_kb` 不是同向指标，不能只看一个。

**走查 AS：走查 AI 场景上 `group.gamma.low_kb` [0, 400] 改供体顺序与换出对象（`test_grid_group_low_kb_on_ai_changes_donor_order`）**

场景同走查 AI（alpha / beta / gamma 三组，`free_kb=700`、`link=GlobalLinkConfig(min_kb=200, low_kb=600)`、`MemcgConfig(zram_limit_kb=1 000, compress_ratio=2.0)`，步 1 charge 101 anon 400 → gamma usage 700、free 300、gap 300）：

| `group.gamma.low_kb` | 余量（降序） | 阶梯一（文件页） | 阶梯二（匿名页） | `global_swapped_kb` / `free_kb` / `zram` | `global_donor_steps` alpha / beta / gamma | `group.*.usage_kb`（整机回收后） |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | gamma 700 → beta 500 → alpha 200 | gamma 0；beta 100（余 400）；alpha 100（余 100）→ free 500 | gap 100 → gamma `x_need` 199 → `gamma_big` 换出 199（cost 99）→ free 600 | 199 / 600 / 99 | 1 / 1 / 1（total 3） | gamma 501、beta 400、alpha 100 |
| 400 | beta 500 → gamma 300 → alpha 200 | beta 100（余 400）；gamma 0；alpha 100（余 100）→ free 500 | gap 100 → beta `x_need` 199 → `beta_cache` 换出 199（cost 99）→ free 600 | 199 / 600 / 99 | 1 / 1 / 0（total 2） | gamma 700、beta 201、alpha 100 |

读表：两点 `global_reclaimed_file_kb` 都是 200、换出量都是 199、free 都是 600、zram 都是 99——**只看总量完全看不出 gamma 的 low 起了作用**；差别在「谁被换出」（gamma 501 vs 700、beta 400 vs 201）与
`global_donor_steps.gamma`（1 → 0）、`global_donor_steps_total`（3 → 2）。这就是「`memory.low` 是组间相对保护」的直接量化：gamma 的 low 从 0 抬到 400 后，它从「最肥的第一供体」退到第二供体，
剩下 100 kB 的 gap 由 beta 承担（阶梯一 beta / alpha 仍先收文件页，与 low 无关）。

**走查 AT：非法组合的报错带 `参数组合 {...} 非法:` 与 `__cause__`（`test_grid_invalid_combo_raises_with_params`）**

| 轴 | 首个非法组合 | 报错（`str(e)` 开头 / `__cause__`） |
| --- | --- | --- |
| `link.min_kb: [200, 500]` × `link.low_kb: [400, 500]` | 第 3 点 `{link.min_kb=500, link.low_kb=400}` | `参数组合 {link.min_kb=500, link.low_kb=400} 非法: low_kb 不能小于 min_kb`，`__cause__` 是 `ValueError("low_kb 不能小于 min_kb")`（来自 `GlobalLinkConfig.__post_init__`） |
| `group.bg.low_kb: [-1, 0]` | `{group.bg.low_kb=-1}` | `参数组合 {group.bg.low_kb=-1} 非法: low_kb 不能为负`（来自 `MemcgGroupConfig` 校验） |
| `link.protect_low: [1]` | `{link.protect_low=1}` | `参数组合 {link.protect_low=1} 非法: protect_low 必须是 bool` |

与 `memcg_whatif` 同口径：前两个点合法就先算完、遇到非法点即抛（不吞掉、不产半点结果）。网格级校验另有：`axes 不能为空`、`max_points 必须 >= 1`、
`轴 'link.low_kb' 的取值不能为空`、`未知的组: 'nope'`、`未知的 GlobalLinkConfig 轴字段`、`参数网格共 6 个点，超过 max_points=4`（`test_grid_validation_errors`）。

**走查 AU：走查 AL 场景上 `link.min_kb` [200, 300] → `under_min_*` 指标与整机 PSI（`test_under_min_metrics_on_al_min_kb_axis`）**

场景同走查 AL：1 组 app、`app_cache`（101，adj 500，anon 1 000，CACHED）、`MemcgConfig(zram_limit_kb=100, compress_ratio=2.0)`、`free_kb=400`、`link=GlobalLinkConfig(min_kb=300, low_kb=500)`；
2 步：步 1 charge 101 anon 300、步 2 空：

| `link.min_kb` | 步 1（free 100） | 步 2（free 200） | `global_swapped_kb` / `free_kb` / `zram_peak_kb` | `global_direct_steps` / `global_kswapd_steps` | `under_min_steps` / `under_min_peak_kb` / `first_under_min_step` | 整机 some / full 末态（峰） |
| --- | --- | --- | --- | --- | --- | --- |
| 200 | 100 < 200 → direct；gap 400 → `x_need` 799，zram 剩 100 kB → `orig_capacity` 200 → 换出 200（cost 100）→ free 200；`under_min` 0；some 15.0 | 200 ≥ 200 且 < 500 → kswapd；zram 满 → 换出 0；free 200；some 17.0 | 200 / 200 / 100 | 1 / 1 | 0 / 0 / None | 17.0 / 0.0（峰 17.0 / 0.0） |
| 300 | 100 < 300 → direct；同上换出 200 → free 200；`under_min` = 300 − 200 = **100**；some 15.0 | 200 < 300 → direct（连续第 2 步）；换出 0；`under_min` 100；some 30.0 / full 12.0 | 200 / 200 / 100 | 2 / 0 | 2 / 100 / **1** | 30.0 / 12.0（峰 30.0 / 12.0） |

两点 `global_donor_steps.app` 都是 1（只有步 1 动过账本，步 2 换出 0 不算动）、`free_floor_kb` 都是 200、`zram_peak_kb` 都是 100。
读表：`under_min_steps` 数「有缺口的步数」（0 vs 2）、`under_min_peak_kb` 记最深的缺口（0 vs 100）、`first_under_min_step` 记首次出现的步号（None vs 1）；
min 从 300 降到 200 后步 2 的 action 从 direct 变 kswapd（同一份场景、同一份 zram 满状态），整机 some 末态 30.0 → 17.0、full 12.0 → 0.0。
`first_under_min_step` 在 min 200 点为 None，所以 `best("first_under_min_step")` 抛 `指标 'first_under_min_step' 在该点为 None…`（与 `first_oom_kill_step` 同口径）。

**走查 AV：`pareto` / `score` 与 `maximize` 方向（`test_pareto_and_score_on_group_low_kb_grid`）**

用走查 AP 的两点（`group.bg.low_kb` [0, 600] → `(399, 500)` 与 `(300, 450)`）：

| 调用 | 结果 |
| --- | --- |
| `pareto(["global_swapped_kb", "free_kb"])`（默认越小越好） | 只留 `group.bg.low_kb=600`：`(300, 450)` 两项都 ≤ `(399, 500)`，支配保护关点 |
| `pareto(["global_swapped_kb", "free_kb"], maximize=["free_kb"])` | `[0, 600]` 两点都在前沿：保护关换出更多但空闲更高，互不支配 |
| `score({"global_swapped_kb": 1.0, "free_kb": 1.0})` | `[(600, 0.0), (0, 2.0)]`（保护开两点归一化都是 0，保护关都是 1） |
| `score({"global_swapped_kb": 1.0, "free_kb": 1.0}, maximize=["free_kb"])` | `[(0, 1.0), (600, 1.0)]`（各得 1 分，并列按网格顺序） |

读表：**「free_kb 越小越好」在整机联动里是反的**——真机上 free 变低不是收益（走查 AP / AQ 里保护开总把 free 压得更低）。评估整机联动的收益时要把 `free_kb` 标 `maximize`，
或直接用 `under_min_steps / under_min_peak_kb / sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10` 这类「压力越小越好」的指标做默认口径。`pareto(["nope"])` 抛 `未知指标`。

**确定性、校验与边界（`test_grid_rows_len_and_find_partial` / `test_grid_determinism_and_default_link_passthrough` / `test_apply_global_axes_and_validation` / `test_parse_global_axis_and_canonical_names`）**

- 同一网格跑两次 `MemcgGlobalWhatIfResult` 逐字段相等（含 `params` / `summary` / `under_min_steps`）；`axis_values` 是取值元组，点序是 `itertools.product` 按 `axis_names` 顺序；
- 默认 `link=None`（`GlobalLinkConfig()`，min 0 / low 0）= 不启用整机联动：单点网格的 `group.*` / `*_total` / `steps / free_kb / zram_*` 与裸 `MemcgSimulator.summary()` 扁平化逐键相等，
  `global_swapped_kb=0`、`global_ok_steps=1`、`sys_psi_*=0.0`、`global_donor_steps={每组: 0}`、`global_donor_steps_total=0`、`protected_steps_total=0`、`under_min_peak_kb=0`、`free_floor_kb=300`、`first_under_min_step=None`；
- `find`：可只给部分轴（唯一才返回，否则 `匹配到 2 个点，请补全其余轴`）；无匹配 `KeyError("没有参数组合 …")`；不属于本网格的轴（如 `group.bg.low_kb` 不在只扫 `link.*` 的网格里）→ `未知轴`；`values("nope")` → `未知指标`；
- `best("protect_low")` 抛 `不是数值`（bool 指标不是数值指标，与 `numeric_metric` 同口径）；
- `apply_global_axes` 用 frozen `replace`：原 `groups` / `link` 不被修改；`link.min_kb` 超 `low_kb`、`group.*.low_kb` 为负、`protect_low=1` 都在 `apply_global_axes` 当场报错；
- 教学简化 / 边界：本模块只扫 `link.min_kb / low_kb / protect_low` 与 `group.<组名>.low_kb`；组内限额轴（`high_kb / max_kb / oom_group / memcg.*`）请用 4.3 的 `memcg_whatif`；两点之间的组内 high / max 结算仍会通过 `sim.free_kb` 影响整机回收，但本模块不把组内轴做成网格维度；
  `*_total` / `group.*.swapped_kb` / `group.*.psi_*` 仍是组内口径（整机回收不看它们，看 `global_*` 与 `global_donor_steps.*`）；`group.*.usage_kb` 是整机回收**后**的时点（与 `step.groups` 的快照时点不同，见 4.8）；
  `pareto` 仍是 `whatif_query` 的 O(N²) 两两比较、无剪枝；`max_points` 默认 256 只防呆不防大网格耗时；所有取值都是教学取值（水位 200 / 400 / 500 / 600、zram 1 000、ratio 2.0），不是真机标定；
- 测试与基准：`tests/test_memcg_global_whatif.py` 14 例（轴解析 / 替换 / 扁平化 + 走查 AO ~ AV + 确定性 / 默认透传 / rows / find）+ `benchmarks/bench_memcg_global_whatif.py` 两项
  （`memcg_global_grid_scan`：走查 AH 场景 18 点三轴网格 `link.low_kb [400, 500, 600]` × `link.protect_low [True, False]` × `group.bg.low_kb [0, 300, 600]` × 200 轮，
  每轮 18 点、换出合计 6 784 kB、空闲合计 8 800 kB，并断言 6 个代表点（如 `(400, True, 600) → 199 / 400`、`(500, True, 600) → 300 / 450`、`(600, False, 300) → 599 / 600`）；
  `memcg_global_psi_grid`：走查 AJ 5 步场景 4 点网格 `link.min_kb [200, 300]` × `link.low_kb [400, 500]` × 200 轮，断言 `global_swapped_kb = [2 196, 2 300, 2 196, 2 300]`、`free_kb = [400, 452, 400, 452]`、
  `sys_psi_some_avg10 = [17.0, 36.0, 23.5, 49.0]`、`sys_psi_full_avg10 = [3.0, 3.0, 6.0, 6.0]`、`sys_psi_peak_full_avg10 = [12.0, 12.0, 24.0, 24.0]`、`global_kswapd_steps = [2, 3, 1, 2]`、`global_direct_steps = [2, 2, 3, 3]`、
  `free_floor_kb = [400, 452, 400, 452]`，每轮换出合计 8 992 kB、some 末态合计 125.5、some 峰合计 166.0），预算 3 000 ms / 3 000 ms，由 GitHub Actions 运行。

### 4.10 整机联动的换出代价账本与代价-收益预设扫描（7.23）

4.9 的整机联动只算「换出了多少页、整机 PSI 怎么走」，没有给换出定价——走查 AO ~ AV 的所有前沿里，换出多和换出少的点在「代价」维度上是平手，帕累托前沿只能靠 `under_min_*` 与 zram 峰值区分。4.10 补两件事：
① `memcg_global.py` 的 `GlobalLinkConfig` 新增两个整机换出代价系数（`compress_ms_per_mb` / `swap_cost_some_per_mb`，默认 0.0 不计），把整机回收每步换出的 `swapped_kb` 折成 CPU 压缩耗时与叠加到整机 some 的压力代价；`memcg_global_whatif.py` 的 `LINK_AXIS_FIELDS` 3 → 5、`GLOBAL_SUMMARY_KEYS` 13 → 17（4.9 的「13 键 / 3 轴」说法以本节为准）；
② 新建 `memcg_global_cost_benefit.py`，把「整机 low 水位 × `protect_low` 保护开关」做成固定的代价-收益预设扫描（可选追加两条整机换出代价轴），每行带轴快照 / 收益 / 代价 / 体验四段账本，支持 `pareto` / `score` / `find`。

#### 4.10.1 整机换出代价的配置与折算口径

- `GlobalLinkConfig(min_kb=0, low_kb=0, protect_low=True, psi=PsiDynamicsConfig(), compress_ms_per_mb=0.0, swap_cost_some_per_mb=0.0)`：两个系数加在字段表末尾，旧位置参数 `GlobalLinkConfig(200, 500, False, PsiDynamicsConfig())` 仍兼容；校验用 `not (x >= 0.0)` → `compress_ms_per_mb 不能为负` / `swap_cost_some_per_mb 不能为负`（同时拦 NaN）。
- `compress_ms(swapped_kb)` / `swap_cost_some(swapped_kb)` = `round(swapped_kb × 系数 / 1024.0, 3)`；`swapped_kb <= 0` 或系数为 0 → `0.0`（与 `memcg.py` 4.4 / `swap_cost.py` / `swapin.py` 的 `round(kb × 系数 / 1024, 3)` 口径一致，只是「1024」把 kB 折成 MB）。
- `MemcgGlobalLink.step()`：先 `some, full = self.sys_psi.observe(action)`，再算本步代价；`swap_cost_some > 0.0` 时 `some = self.sys_psi.add_some(swap_cost_some)`（封顶 `some_max`、刷新 `peak_some_avg10`、不动 full 与连续 direct 计数）；`compress_ms` 只记账不反馈 PSI（压缩 CPU 耗时的非线性反馈由 4.11 / 7.26 补上：`GlobalLinkConfig.zram_compress` + `some_per_compress_ms`；`memcg_cost_benefit` 侧的非线性 zram 轴仍是后续可做项）。`GlobalLinkStep` 末尾加 `compress_ms: float = 0.0` / `swap_cost_some: float = 0.0`（旧位置参数兼容）。
- 累计：`_global_compress_ms` / `_global_swap_cost_some` 逐 step `round(prev + x, 3)`；`summary()` 追加 `global_compress_ms / global_swap_cost_some / global_compress_ms_per_mb / global_swap_cost_some_per_mb`（后两个是系数快照）。
- **只记整机账**：整机换出代价不进组内 `groups.<名>.compress_ms` / `groups.<名>.psi_*`（组内代价账本仍是 4.4 `MemcgSimulator` 自己的 `compress_ms_per_mb / swap_cost_some_per_mb`）；`memcg_global_whatif.py` 的 `LINK_AXIS_FIELDS` 3 → 5（加 `compress_ms_per_mb / swap_cost_some_per_mb`）、`GLOBAL_SUMMARY_KEYS` 13 → 17（加上述 4 键），4.9 的轴解析报错文案同步成 `支持 link.min_kb、low_kb、protect_low、compress_ms_per_mb 或 swap_cost_some_per_mb`。

**走查 AW：走查 AH 场景 + 整机换出代价 4.0 ms/MB、8.0 点/MB（`test_walkthrough_aw_global_swap_cost_feeds_system_psi`）**

| `protect_low` | 步 `(action, swapped_kb, free_kb, zram_used_kb)` | 步 `compress_ms` / `swap_cost_some` | 整机 some / full | `summary` 4 键 `(compress_ms, swap_cost_some, 系数, 系数)` |
| --- | --- | --- | --- | --- |
| True（保护开） | `(KSWAPD, 300, 450, 150)` | 1.172 / 2.344 | **4.344** / 0.0（峰 4.344 / 0.0） | `(1.172, 2.344, 4.0, 8.0)` |
| False（保护关） | `(KSWAPD, 399, 500, 199)` | 1.559 / 3.117 | **5.117** / 0.0（峰 5.117 / 0.0） | `(1.559, 3.117, 4.0, 8.0)` |
| 系数 0.0（默认 `GlobalLinkConfig(min_kb=200, low_kb=500)`） | `(KSWAPD, 300, 450, 150)` | 0.0 / 0.0 | 2.0 / 0.0 | `(0.0, 0.0, 0.0, 0.0)` |

读表：整机 some = `observe(kswapd)` 的 2.0 + `add_some(换出代价)`（300 kB → `round(300×8/1024, 3) = 2.344`，2.0 + 2.344 = 4.344；399 kB → 3.117 → 5.117）；保护关换出 399 kB 比保护开多 99 kB，some 也从 4.344 抬到 5.117。
组内仍是空白账：`summary["groups"]["fg"]["compress_ms"] == 0.0`、`summary["groups"]["fg"]["psi_some_avg10"] == 0.0`（bg 同理）。

**走查 AX：走查 AJ 5 步场景 + 系数 4.0 / 8.0（`test_walkthrough_ax_cost_accumulates_over_aj_steps`）**

| 步 | action | `swapped_kb` | 步 `compress_ms` | 步 `swap_cost_some` | 整机 some | 整机 full |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | KSWAPD | 599 | 2.34 | 4.68 | 6.68 | 0.0 |
| 2 | DIRECT_RECLAIM | 799 | 3.121 | 6.242 | 27.922 | 0.0 |
| 3 | DIRECT_RECLAIM | 799 | 3.121 | 6.242 | 49.164 | 12.0 |
| 4 | KSWAPD | 103 | 0.402 | 0.805 | 51.969 | 6.0 |
| 5 | KSWAPD | 0 | 0.0 | 0.0 | 53.969 | 3.0 |

`summary()`：`global_swapped_kb=2 300`、`global_compress_ms=8.984`、`global_swap_cost_some=17.969`、`sys_psi_some_avg10=53.969` / `sys_psi_full_avg10=3.0`、峰值 `some 53.969 / full 12.0`；组内 `groups.app.compress_ms == 0.0`、`groups.app.psi_some_avg10 == 0.0`。
读表：换出量序列与走查 AJ 逐项相同（代价只记账 + 叠加整机 some，不改回收决策）；步 2 是 direct：`6.68 + 15.0 = 21.68` 再 `+ 6.242 = 27.922`，full 要等连续第 2 步 direct（步 3）才到 12.0。

#### 4.10.2 代价-收益预设扫描 `memcg_global_cost_benefit.py`

`run_memcg_global_cost_benefit_scan(base_groups, members_factory, steps, *, low_kb=(400, 500, 600), protect_low=(True, False), compress_ms_per_mb=None, swap_cost_some_per_mb=None, config=None, link=None, free_kb=0, max_points=256)`：

- 固定扫 `link.low_kb` × `link.protect_low`，可选追加 `link.compress_ms_per_mb` / `link.swap_cost_some_per_mb` 两条整机换出代价轴（`None` = 不扫、行里取 `link` 基准值；空序列报 `low_kb 不能为空` / `protect_low 不能为空` / `compress_ms_per_mb 不能为空` / `swap_cost_some_per_mb 不能为空`）；底层直接委托 4.9 的 `run_memcg_global_grid`，轴顺序 `low_kb → protect_low → [compress_ms_per_mb] → [swap_cost_some_per_mb]`（点序 = `itertools.product`，最后一个轴变化最快），非法组合 / 超 `max_points` 的报错与 4.9 同一套（负系数是 `参数组合 {link.low_kb=…, link.protect_low=…, link.compress_ms_per_mb=-1.0} 非法: compress_ms_per_mb 不能为负`，`__cause__` 是 `GlobalLinkConfig` 的 `ValueError`）。
- `MemcgGlobalCostBenefitRow`（frozen dataclass）：轴快照 `low_kb / protect_low / compress_ms_per_mb=0.0 / swap_cost_some_per_mb=0.0`；收益 `free_floor_kb / under_min_peak_kb / protected_steps_total / reclaimed_file_kb / swapped_kb` + 属性 `total_reclaimed_kb = reclaimed_file_kb + swapped_kb`；代价 `compress_ms / swap_cost_some`；体验 `under_min_steps / zram_peak_kb / sys_psi_some_avg10 / sys_psi_full_avg10 / sys_psi_peak_some_avg10 / sys_psi_peak_full_avg10 / donor_steps_total`。
- `MemcgGlobalCostBenefitReport(grid, low_kb, protect_low, rows, compress_ms_per_mb=(), swap_cost_some_per_mb=())`：`__len__`、`axis_names`（= `grid.axis_names`）、`find(low_kb, protect_low, *, compress_ms_per_mb=None, swap_cost_some_per_mb=None)`（扫了可选轴时必须给齐才能唯一命中，多行匹配报 `参数 {…} 匹配到 {n} 行，请补全其余轴: …`、无匹配 `KeyError("没有 … 对应的行")`）、`pareto(metrics=PARETO_METRICS, *, maximize=())`（默认 6 键 `("under_min_peak_kb", "compress_ms", "swap_cost_some", "zram_peak_kb", "zram_compress_ms", "zram_compress_cost_some")` 全部越小越好；后两键 7.27 补入，见 4.12.1）、`score(weights, *, maximize=())`、`grid`；`pareto / score / 指标取值` 都委托 `whatif_query.py`（指标名不在 `_row_summary` 报 `未知的 MemcgGlobalCostBenefitRow 指标 …`）。`grid` 的 `free_kb` 仍是末态空闲、`free_floor_kb` 是全程最低点（同 4.9）。

**走查 AY：走查 AH + 系数 4.0 / 8.0，默认两轴 4 行（`test_cost_benefit_scan_default_axes_on_ah`）**

`low_kb=(400, 500)`、`protect_low=(True, False)`、`config=MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, compress_ms_per_mb=4.0, swap_cost_some_per_mb=8.0)`、`free_kb=800`，点序 `(400, True) (400, False) (500, True) (500, False)`：

| 点 | swapped | free_floor | protected | donor | zram_peak | compress_ms | swap_cost_some | some（峰） | full | 系数快照 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `(400, True)` | 199 | 400 | 1 | 1 | 99 | 0.777 | 1.555 | 3.555（3.555） | 0.0 | `(4.0, 8.0)` |
| `(400, False)` | 199 | 400 | 0 | 1 | 99 | 0.777 | 1.555 | 3.555（3.555） | 0.0 | `(4.0, 8.0)` |
| `(500, True)` | 300 | 450 | 1 | 1 | 150 | 1.172 | 2.344 | 4.344（4.344） | 0.0 | `(4.0, 8.0)` |
| `(500, False)` | 399 | 500 | 0 | 2 | 199 | 1.559 | 3.117 | 5.117（5.117） | 0.0 | `(4.0, 8.0)` |

四行 `reclaimed_file_kb = 0`、`total_reclaimed_kb = swapped_kb`、`under_min_steps = 0` / `under_min_peak_kb = 0`；`report.compress_ms_per_mb == ()`、`report.swap_cost_some_per_mb == ()`（没扫代价轴 → 行里取 base link 的两系数）；两轴都在网格里所以 `report.find(400, True) is report.rows[0]` 等四行都能直接定位。读表：`protect_low` 只在 low 500 档产生账面差异（swapped 300 vs 399），low 400 档保护开 / 关换出同为 199（fg 的未保护余量已经卡住），只有 `protected_steps_total` 1 vs 0 区分。

**走查 AZ：两条整机换出代价轴 4 点（`test_cost_benefit_optional_cost_axes_on_ah`）**

走查 AH、`low_kb=(500,)`、`protect_low=(True,)`、`compress_ms_per_mb=(0.0, 4.0)`、`swap_cost_some_per_mb=(0.0, 8.0)`，base `link=GlobalLinkConfig(min_kb=200, low_kb=500)`（两系数 0.0）；点序 `(0,0) (0,8) (4,0) (4,8)`：

| 点 `(compress, swap_cost)` | swapped / free_floor / zram_peak / protected / donor | compress_ms | swap_cost_some | 整机 some（峰） | full | 行系数快照 |
| --- | --- | --- | --- | --- | --- | --- |
| `(0.0, 0.0)` | 300 / 450 / 150 / 1 / 1 | 0.0 | 0.0 | 2.0（2.0） | 0.0 | `(0.0, 0.0)` |
| `(0.0, 8.0)` | 同上 | 0.0 | 2.344 | **4.344**（4.344） | 0.0 | `(0.0, 8.0)` |
| `(4.0, 0.0)` | 同上 | 1.172 | 0.0 | 2.0（2.0） | 0.0 | `(4.0, 0.0)` |
| `(4.0, 8.0)` | 同上 | 1.172 | 2.344 | **4.344**（4.344） | 0.0 | `(4.0, 8.0)` |

读表：**两条代价轴各管一段**——`compress_ms_per_mb` 只动 CPU 耗时账本（`compress_ms` 0.0 → 1.172），完全不改回收量、zram 峰值与整机 PSI；`swap_cost_some_per_mb` 经 `add_some` 真正改写整机 some 与峰值（2.0 → 4.344）。
`report.axis_names == ("link.low_kb", "link.protect_low", "link.compress_ms_per_mb", "link.swap_cost_some_per_mb")`、`report.compress_ms_per_mb == (0.0, 4.0)`、`report.swap_cost_some_per_mb == (0.0, 8.0)`；`find(500, True, compress_ms_per_mb=4.0, swap_cost_some_per_mb=8.0)` 命中第 4 行，`find(500, True, compress_ms_per_mb=0.0, swap_cost_some_per_mb=8.0)` 命中第 2 行。

**走查 BA：走查 AL 场景（zram 上限 100、2 步）+ 系数 4.0 / 6.0，两行都带 under_min 缺口（`test_cost_benefit_under_min_rows_on_al`）**

`config=MemcgConfig(zram_limit_kb=100, compress_ratio=2.0)`、`free_kb=400`、`link=GlobalLinkConfig(min_kb=300, low_kb=500, compress_ms_per_mb=4.0, swap_cost_some_per_mb=6.0)`、`low_kb=(400, 500)`、`protect_low=(True,)`；两步 charge 101 anon 300 / 空：

| 行（`low_kb∈{400, 500}` 逐字段相同） | 值 |
| --- | --- |
| 步 1（free 100 → 100 < min 300 → direct；gap 300 / 400 都 > zram 可换出 200 → 只换 200、cost 100 → free 200） | some `15.0 + 1.172 = 16.172`，full 0.0 |
| 步 2（free 200 < 300 → direct 连续第 2 步；zram 满换出 0、代价 0） | some `16.172 + 15.0 = 31.172`，full 12.0 |
| 行字段 | `free_floor_kb=200`、`under_min_steps=2`、`under_min_peak_kb=100`、`protected_steps_total=0`、`reclaimed_file_kb=0`、`swapped_kb=200`、`total_reclaimed_kb=200`、`compress_ms=0.781`、`swap_cost_some=1.172`、`zram_peak_kb=100`、`donor_steps_total=1`、`some 31.172 / full 12.0`、峰值 `31.172 / 12.0`、系数快照 `(4.0, 6.0)` |
| 网格派生 | `grid.values("under_min_steps") == [2, 2]`、`values("under_min_peak_kb") == [100, 100]`、`values("first_under_min_step") == [1, 1]` |

读表：zram 满导致两步都没补满 min（每步缺口 100），换出代价 200 kB → `round(200×4/1024, 3) = 0.781` ms、`round(200×6/1024, 3) = 1.172` 点只叠加在步 1（步 2 换出 0 → 代价 0、不调 `add_some`）；两行默认帕累托向量完全相同（`(100, 0.781, 1.172, 100)`）→ `report.pareto()` 只留先出现的 low 400。

**走查 BB：`pareto` / `score` 与 `maximize` 方向（`test_cost_benefit_pareto_and_score`，用走查 AY 的 4 行）**

| 调用 | 结果 |
| --- | --- |
| `pareto()`（默认 `under_min_peak_kb / compress_ms / swap_cost_some / zram_peak_kb`） | 只留 `(400, True)`：向量 `(0, 0.777, 1.555, 99)` 支配其余三点；`(400, False)` 向量相同只留先出现的 |
| `pareto(("compress_ms", "free_floor_kb"), maximize=("free_floor_kb",))` | `[(400, True), (500, True), (500, False)]`（压缩耗时越小 vs 空闲越高是真权衡；`(400, True)` 压 `(400, False)`，`(500, True)` 压 `(500, False)`） |
| `pareto(("compress_ms", "free_floor_kb"))`（不标 maximize） | `[(400, True)]`（空闲被当成越小越好 → 反了） |
| `score({"zram_peak_kb": 1.0, "protected_steps_total": 0.5})` | `[(400, False, 0.0), (400, True, 0.5), (500, False, 1.0), (500, True, 1.01)]`（zram span 100：99→0 / 150→0.51 / 199→1.0；protected span 1：1→1 / 0→0） |
| `score({"under_min_peak_kb": 1.0})` | 四行全 `0.0`（span 0 → 归一化 0，按网格顺序稳定排序） |

报错：`pareto(["nope"])` / `score({"nope": 1.0})` → `未知的 MemcgGlobalCostBenefitRow 指标`；`pareto(("compress_ms",), maximize=("free_floor_kb",))` → `maximize 含有不在 metrics 中的指标: 'free_floor_kb'`。

**走查 BC：`find` 缺轴 / 无匹配报错（`test_cost_benefit_find_partial_and_missing`，用走查 AZ 的 4 行）**

| 调用 | 结果 / 报错 |
| --- | --- |
| `find(500, True)` | `ValueError`：`参数 {low_kb=500, protect_low=True} 匹配到 4 行，请补全其余轴: compress_ms_per_mb, swap_cost_some_per_mb` |
| `find(500, True, compress_ms_per_mb=4.0)` | `ValueError`：`匹配到 2 行，请补全其余轴: swap_cost_some_per_mb` |
| `find(500, True, swap_cost_some_per_mb=8.0)` | `ValueError`：`匹配到 2 行，请补全其余轴: compress_ms_per_mb` |
| `find(500, True, compress_ms_per_mb=99.0)` | `KeyError`：`没有 low_kb=500, protect_low=True, compress_ms_per_mb=99.0 对应的行` |
| `find(400, True)`（low 只有 500） | `KeyError`：`没有 low_kb=400, protect_low=True 对应的行` |
| `grid.rows(["global_compress_ms", "free_kb", "sys_psi_some_avg10"])` | 第 1 行 `{link.low_kb: 500, link.protect_low: True, link.compress_ms_per_mb: 0.0, link.swap_cost_some_per_mb: 0.0, global_compress_ms: 0.0, free_kb: 450, sys_psi_some_avg10: 2.0}`；第 4 行同轴但 `global_compress_ms: 1.172`、`sys_psi_some_avg10: 4.344` |
| `grid.marginal("link.compress_ms_per_mb", "global_compress_ms")` | `{0.0: 0.0, 4.0: 1.172}`（两档各 2 点） |
| `grid.marginal("link.swap_cost_some_per_mb", "sys_psi_some_avg10")` | `{0.0: 2.0, 8.0: 4.344}` |

**校验、确定性与默认 base link（`test_cost_benefit_validation_errors` / `test_cost_benefit_determinism_and_default_base_link` / `test_constants_and_axis_names`）**

- 空轴：`low_kb=()` / `protect_low=()` / `compress_ms_per_mb=()` / `swap_cost_some_per_mb=()` → 各自 `<名> 不能为空`；
- 非法组合：`compress_ms_per_mb=(-1.0,)` → `参数组合 {link.low_kb=500, link.protect_low=True, link.compress_ms_per_mb=-1.0} 非法: compress_ms_per_mb 不能为负`（`__cause__` 是 `ValueError`）；`swap_cost_some_per_mb=(-0.5,)` 同理；`protect_low=(1,)` → `参数组合 {link.low_kb=400, link.protect_low=1} 非法: protect_low 必须是 bool`；base link `min_kb=200` + `low_kb=(100, 500)` → 首个点即 `参数组合 {link.low_kb=100, link.protect_low=True} 非法: low_kb 不能小于 min_kb`；`low_kb=(400, 500) × protect_low=(True, False)` + `max_points=2` → `参数网格共 4 个点，超过 max_points=2`；
- 确定性：同一调用两次 `report` 逐字段相等；默认 `link=None`（`GlobalLinkConfig()`，min 0 / low 0 / 两系数 0.0）时每行 `compress_ms / swap_cost_some / compress_ms_per_mb / swap_cost_some_per_mb` 恒 0.0，且与 4.9 同参数 `run_memcg_global_grid`（`{"link.low_kb": [400, 500], "link.protect_low": [True, False]}`）逐点逐指标对齐（`free_floor_kb / under_min_steps / under_min_peak_kb / protected_steps_total / global_reclaimed_file_kb / global_swapped_kb / global_compress_ms / global_swap_cost_some / zram_peak_kb / global_donor_steps_total / sys_psi_*` 四项），`swapped_kb == [199, 199, 300, 399]`、`sys_psi_some_avg10 == [2.0, 2.0, 2.0, 2.0]`；
- 常量：`DEFAULT_LOW_KB == (400, 500, 600)`、`DEFAULT_PROTECT_LOW == (True, False)`、`LOW_KB_AXIS == "link.low_kb"`、`PROTECT_LOW_AXIS == "link.protect_low"`、`COMPRESS_MS_AXIS == "link.compress_ms_per_mb"`、`SWAP_COST_SOME_AXIS == "link.swap_cost_some_per_mb"`、`OPTIONAL_AXES == ("compress_ms_per_mb", "swap_cost_some_per_mb")`、`PARETO_METRICS == ("under_min_peak_kb", "compress_ms", "swap_cost_some", "zram_peak_kb", "zram_compress_ms", "zram_compress_cost_some")`（后两键 7.27 补入，见 4.12.1）；
- 教学简化 / 边界：换出代价只记整机账（`global_*`），组内 `groups.*` 的口径仍不含它；`compress_ms` 是线性折算、不反推整机 PSI（想接非线性压缩 CPU some 反馈需另加系数，见 `zram_compress.py` 7.19）；`compress_ms_per_mb` 与 `swap_cost_some_per_mb` 默认 0.0 → 与 4.9 逐字段等价（向后兼容）；`pareto / score` 仍是 O(N²) / O(N) 教学实现；
- 测试与基准：`tests/test_memcg_global.py` 加 3 例（配置校验 + 走查 AW / AX，共 17 例）、`tests/test_memcg_global_whatif.py` 同步精确断言（14 例）、新建 `tests/test_memcg_global_cost_benefit.py` 8 例（常量 + 走查 AY / AZ / BA / BB / BC + 校验 + 确定性）；新建 `benchmarks/bench_memcg_global_cost_benefit.py` 两项（各 200 轮、预算 3 000 ms）：
  `memcg_global_cost_scan`（走查 AH + 系数 4.0 / 8.0，默认 6 点 `link.low_kb [400, 500, 600] × link.protect_low [True, False]`：swapped `[199, 199, 300, 399, 300, 599]`、free_floor `[400, 400, 450, 500, 450, 600]`、compress_ms `[0.777, 0.777, 1.172, 1.559, 1.172, 2.34]`、swap_cost_some `[1.555, 1.555, 2.344, 3.117, 2.344, 4.68]`、some `[3.555, 3.555, 4.344, 5.117, 4.344, 6.68]`、protected `[1, 0, 1, 0, 1, 0]`、donor `[1, 1, 1, 2, 1, 2]`、zram_peak `[99, 99, 150, 199, 150, 299]`，默认 `pareto()` 唯一前沿 `(400, True)`，每轮合计 swapped 1 996 / free 2 800 / compress 7.797 ms / swap_cost_some 15.595 / some 27.595）；
  `memcg_global_cost_psi_steps`（走查 AJ 5 步 + 系数 4.0 / 8.0：逐步 compress `[2.34, 3.121, 3.121, 0.402, 0.0]`、swap_cost_some `[4.68, 6.242, 6.242, 0.805, 0.0]`、some `[6.68, 27.922, 49.164, 51.969, 53.969]`、full `[0.0, 0.0, 12.0, 6.0, 3.0]`，summary 累计 `swapped 2 300 / compress 8.984 / swap_cost_some 17.969 / some 53.969 / full 3.0 / 峰值 53.969 · 12.0`），由 GitHub Actions 运行。

### 4.11 整机联动层接入组可压缩性与非线性 zram 压缩（7.26）

4.8 ~ 4.10 的整机回收都按全局 `compress_ratio` 线性折算（换出 x kB 的压缩块恒为 `int(x / r)`、压缩耗时恒按 `compress_ms_per_mb × 换出量` 线性计），4.10.1 也留了口子：`compress_ms` 只记账不反推 PSI，非线性压缩 CPU 反馈还没接。真实 zram 里不同组的页可压缩性差别很大（`zram_compress.py` 7.19 已对 `reclaim_sim` 做了进程级建模）：后台组若大都是已压缩图片 / 高熵数据（可压缩页比例 c 低），换出同样的原始页**既省不了多少内存**（有效压缩比趋近 1）**又更费 CPU**（不可压缩页要跑完整算法才判不可压缩）。7.26 把「非线性 zram + 压缩 CPU → some 反馈」接到整机联动层：

① `MemcgGroupConfig` 末尾加组级可压缩页比例 `compressibility`（c ∈ (0, 1]，默认 1.0）；`MemcgSimulator._swap_out(group, need_kb, ratio=None)` 加可选压缩比；
② `GlobalLinkConfig` 末尾加 `zram_compress: Optional[ZramCompressConfig] = None`（默认不启用，旧行为逐字段不变）；
③ 启用后 `MemcgGlobalLink` 的整机回收阶梯二按组有效压缩比 `r_eff = R / (R − c·(R − 1))`（`R = MemcgConfig.compress_ratio`）申请与换出，本步换出再按 `ZramCompressModel.compress_ms(kb, c)` 折出 `zram_compress_ms`、按 `cost_some = round(zram_compress_ms × some_per_compress_ms, 3)` 叠加到整机 some（在**线性** `swap_cost_some` 的 `add_some` 之后，只在 > 0.0 时调用）；
④ `GLOBAL_SUMMARY_KEYS` 17 → 19、`MemcgGlobalCostBenefitRow` 末尾加 `zram_compress_ms / zram_compress_cost_some`；`memcg_whatif.GROUP_FIELDS` 由字段自动推导，多出 `group.<组名>.compressibility` 轴（纯组内回放不改变任何指标）。

#### 4.11.1 配置、口径与边界

- `MemcgGroupConfig(name, high_kb=0, max_kb=0, oom_group=False, low_kb=0, compressibility=1.0)`：加在字段表末尾，旧位置参数 `(name, high_kb, max_kb, oom_group, low_kb)` 仍兼容；校验复用 `zram_compress.validate_compressibility`（`not (c > 0.0 and c <= 1.0)` 一起拦住 0、负数、> 1 与 NaN）→ `compressibility 必须在 (0, 1] 内`。
- `GlobalLinkConfig(..., zram_compress=None)`：加在字段表末尾；`validate_global_link_config` 里 `zram_compress is not None` 时调用 `validate_zram_compress_config`（order 非法 → `order 必须是 'adj' 或 'cost' 之一`；五系数为负或 NaN → `<名> 不能为负`），`MemcgGlobalLink.__init__` 构造期即报错。
- `MemcgSimulator._swap_out(group, need_kb, ratio=None)`：`ratio=None`（默认）= `self.config.compress_ratio`（组内 high / max 回收与旧版逐字段一致）；`MemcgGlobalLink` 启用 zram 时传该组 `r_eff`，只影响本次换出的 `orig_capacity = int(zram_free × ratio)` 与 `cost = int(x / ratio)`，不改 `self.config.compress_ratio` 与成员页归属。
- `MemcgGlobalLink._global_reclaim(target_kb)` 阶梯二：`ratio = self._zram.effective_ratio(base_ratio, group_cfg.compressibility) if self._zram else base_ratio`；`x_need = ceil(gap × ratio / (ratio − 1.0))` 再回退到满足 `x − int(x / ratio) >= gap` 的最小整数（与 4.8 同一套回退，只是 r 换成 `r_eff`）；`_swap_out(name, min(excess, x_need), ratio=ratio)`；返回值多带 `swapped_by_group: Dict[str, kB]`（只含本步实际换出 > 0 的组，供非线性耗时按组取 c）。
- `MemcgGlobalLink.step()` 顺序：组内结算 → 水位判定 → 全局回收（得 `swapped` 与 `swapped_by_group`）→ `sys_psi.observe(action)` → `compress_ms = link.compress_ms(swapped)` → `swap_cost_some = link.swap_cost_some(swapped)`（> 0.0 时 `add_some`）→ **非线性**：`zram_compress_ms = round(Σ_groups zram.compress_ms(kb, c_group), 3)`（`self._zram is not None and swapped > 0` 才进）→ `zram_cost_some = zram.cost_some(zram_compress_ms)`（> 0.0 时 `add_some`，封顶 some_max、刷新峰值、不改 full 与连续 direct 计数）→ `under_min_kb` → 累计 → `GlobalLinkStep`。
- 新字段：`GlobalLinkStep` 末尾 `zram_compress_ms: float = 0.0`、`zram_compress_cost_some: float = 0.0`；`summary()` 追加 `global_zram_compress_ms / global_zram_compress_cost_some`（逐 step `round(prev + x, 3)`，未配置 `zram_compress` 时恒 0.0）；`memcg_global_whatif.GLOBAL_SUMMARY_KEYS` 17 → 19（`flatten_global_link_summary` 原样搬入两键，模块 docstring 里的「17 个」同步改「19 个」，`GLOBAL_SUMMARY_KEYS` 测试集合同步）；`memcg_global_cost_benefit.MemcgGlobalCostBenefitRow` 末尾加 `zram_compress_ms / zram_compress_cost_some`（默认 0.0，`_row_summary` 15 → 17 键、`_row_from_point` 取 `summary["global_zram_compress_*"]`），本轮**不**把这两键加进 `PARETO_METRICS`、也**不**提供 `link.zram_compress.*` / `group.<组名>.compressibility` 的 what-if 轴（`memcg_global_whatif.GLOBAL_GROUP_FIELDS` 仍 `{"low_kb"}`、`LINK_AXIS_FIELDS` 仍 5 项）。
- 边界（教学简化）：**组内** high / max 回收完全不看 `compressibility`（走查 BR：`high_kb=200`、c=0.5 时组内仍按 `compress_ratio=3.0` 换出 300 → zram 100 而不是 200，非线性两键仍 0.0）；`ZramCompressConfig.order`（"adj" / "cost"）在整机层**不生效**（供体顺序仍是 `(−excess, 组配置顺序)`、组内成员选择仍是 `(−oom_score_adj, pid)`）；线性的 `compress_ms / swap_cost_some` 账本口径不变（两本账并列，与 7.19 的 `swap_compress_ms` 并列 `zram_compress_ms` 同口径）；非线性代价只记整机账（不进组 `groups.*` 与组 PSI）；`swapped_by_group` 是本步每组的实际换出量（不是逐次 `_swap_out` 分笔，单组单步最多一次 `_swap_out`，等价）。

#### 4.11.2 走查 BN ~ BT（`tests/test_memcg_global_zram_compress.py`）

统一 zram 配置 `ZramCompressConfig(compress_ms_per_mb=5.12, incompressible_ms_per_mb=10.24, decompress_ms_per_mb=5.12, copy_ms_per_mb=0.512, some_per_compress_ms=4.0)`，默认 PSI（kswapd +2.0、direct +15.0、ok ×0.5）。

**走查 BN：单组 c = 0.5（走查 AH 场景 + `MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)`、`GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=…)`、free 800、charge(302, anon 500)）**

| 组配置 | `r_eff` | `x_need` | 步 `(action, free, zram, swapped)` | donors / protected | 步 some（full） | `zram_compress_ms` / `zram_compress_cost_some` |
| --- | --- | --- | --- | --- | --- | --- |
| fg c=0.5（主场景） | `3/(3−0.5×2)=1.5` | 598 | `(KSWAPD, 400, 200, 300)` | `("fg",)` / `("bg",)` | **11.0**（0.0） | 2.25 / 9.0 |
| fg c=1.0 + zram | 3.0 | 299 | `(KSWAPD, 500, 99, 299)` | `("fg",)` / `("bg",)` | **7.98**（0.0） | 1.495 / 5.98 |
| fg c=0.5 + `zram_compress=None` | —（忽略 c，按 3.0） | 299 | `(KSWAPD, 500, 99, 299)` | `("fg",)` / `("bg",)` | 2.0（0.0） | 0.0 / 0.0 |

读表：c=0.5 时 `r_eff = 3/(3 − 0.5×2) = 1.5`，同样把 free 从 300 补到 low 500（gap 200）需要 `x_need 598`（598 − int(598/1.5) = 200）；fg 可换出的只有 `fg_cached` 300 → 只换出 300、压缩块 `int(300/1.5) = 200`（比 c=1.0 多占 101 kB zram、少剩 100 kB free）；`compress_ms(300, 0.5) = (150×5.12 + 150×10.24)/1024 = 2.25` ms → `× 4.0 = 9.0` 点 → 整机 some `2.0 + 9.0 = 11.0`。c=1.0（或 `zram_compress=None`）时 `r_eff = R = 3.0` → 与 4.8 旧行为逐字段一致（299 / 500 / 99），只是多出 `compress_ms(299, 1.0) = 1.495 ms → 5.98 点 → some 7.98`。summary 两键 `global_zram_compress_ms = 2.25 / global_zram_compress_cost_some = 9.0`（c=0.5），`global_donor_steps = {"bg": 0, "fg": 1}`、`zram_peak_kb = 200`；组内 `groups.fg.swapped_kb / compress_ms / psi_some_avg10` 仍 0（整机账不进组内）；`step.groups` 快照仍是组内结算后、整机回收**前**时点（4.8 边界）：bg 600 / fg 900（整机回收不回写快照），整机换出 300 后 `summary()` 的 `groups.fg.usage_kb` 才是 600。

**走查 BO：两组不同 c（groups `alpha()` / `beta(compressibility=0.5)`；members `alpha_cached(501, adj 300, anon 200, CACHED)`、`alpha_app(502, adj 0, ACTIVE)` 承接 charge 400、`beta_cached(503, adj 800, anon 400, CACHED)`；config ratio 3.0 / zram 1 000；link min 200 / low 600 + zram；free 700）**

| 版本 | alpha（r_eff 3.0） | beta（r_eff 1.5 · 3.0） | 步 `(free, zram, swapped)` | 步 some | `zram_compress_ms` / `cost_some` |
| --- | --- | --- | --- | --- | --- |
| 启用 zram | gap 300、x_need 449 → 换出 200（cost 66）→ free 434 / zram 66 | gap 166、x_need 496 → 换出 400（cost 266）→ free 568 / zram 332 | `(KSWAPD, 568, 332, 600)` | **18.0**（0.0） | 4.0 / 16.0 |
| 无 zram 对照 | 同上 → free 434 / zram 66 | gap 166、r 3.0、x_need 248 → 换出 248（cost 82） | `(KSWAPD, 600, 148, 448)` | 2.0（0.0） | 0.0 / 0.0 |

读表：供体按未保护余量降序 `alpha(600) → beta(400)`；alpha 只有 200 kB 可换出（`alpha_app` 是 ACTIVE 不可换），成本 66；beta 因 c=0.5 有效压缩比只有 1.5 → `x_need 496` 把 gap 166 补齐（换出 400、成本 266、free 从 434 一步到 568）。非线性耗时按组取 c 求和：`alpha 200×5.12/1024 = 1.0` + `beta (200×5.12 + 200×10.24)/1024 = 3.0` = `4.0 ms` → `× 4.0 = 16.0` 点 → some `2.0 + 16.0 = 18.0`；`global_donor_steps = {"alpha": 1, "beta": 1}`、`zram_peak_kb = 332`。无 zram 对照说明同样的 gap 下「c 低 → 要换出更多原始页才够」：beta 只需 248 kB（总 448）而不是 400 kB（总 600）。

**走查 BP：线性代价 + 非线性 zram 代价叠加（groups `app(compressibility=0.5)`；members `app_cached(501, adj 500, anon 600, CACHED)` + `app_top(502, adj 0, anon 100, ACTIVE)`；config zram 1 000 / ratio 3.0；link `min_kb=300, low_kb=600, compress_ms_per_mb=5.12, swap_cost_some_per_mb=2.0` + zram；free 1 000；2 步：charge(502, anon 500) → 空）**

| 步 | action | swapped / free / zram | `compress_ms` | `swap_cost_some` | `zram_compress_ms` | `zram_compress_cost_some` | 整机 some（full） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | KSWAPD | 298 / 600 / 198 | 1.49 | 0.582 | 2.235 | 8.94 | **11.522**（0.0） |
| 2（ok 步） | OK | 0 / 600 / 198 | 0.0 | 0.0 | 0.0 | 0.0 | 5.761（0.0） |

`summary()`：`global_swapped_kb=298`、`global_compress_ms=1.49`、`global_swap_cost_some=0.582`、`global_zram_compress_ms=2.235`、`global_zram_compress_cost_some=8.94`、`sys_psi_some_avg10=5.761`（`round(11.522×0.5, 3)`）、峰值 `some 11.522` / `full 0.0`、`global_kswapd_steps=1` / `global_ok_steps=1`、`under_min_steps=0`、`zram_peak_kb=198`。读表：步 1 free 500 → gap 100 → `r_eff 1.5` → `x_need 298` → 换出 298（cost 198）→ free 600；线性两键先算（`298×5.12/1024 = 1.49`、`298×2/1024 = 0.582` → some `2.0 + 0.582 = 2.582`），非线性再叠加（`compress_ms(298, 0.5) = (149×5.12 + 149×10.24)/1024 = 2.235` → `8.94` → `2.582 + 8.94 = 11.522`）。线性-only 对照（不配 zram）：`x_need 149` → 换出 149（cost 49）→ free 600 / zram 49、`compress_ms 0.745` / `swap_cost_some 0.291` → some `2.291`。

**走查 BQ：zram 上限饱和 + under_min（groups `app(compressibility=0.5)`；members `app_cache(101, adj 500, anon 400, CACHED)`；config zram **100** / ratio 3.0；link `min_kb=100, low_kb=500` + zram；free 600；2 步各 charge(101, anon 300)）**

| 步 | action | free / zram | swapped（cost） | `zram_compress_ms` / `cost_some` | 整机 some（full） | under_min_kb |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | KSWAPD | 350 / 100 | 150（100） | 1.125 / 4.5 | **6.5**（0.0） | 0 |
| 2 | DIRECT_RECLAIM | 50 / 100 | 0（0） | 0.0 / 0.0 | **21.5**（0.0） | **50** |

`summary()`：`global_swapped_kb=150`、`global_zram_compress_ms=1.125`、`global_zram_compress_cost_some=4.5`、`sys_psi_some_avg10=21.5`、峰值 some 21.5 / full 0.0、`under_min_steps=1`、`global_kswapd_steps=1`、`global_direct_steps=1`、`zram_peak_kb=100`、`free_kb=50`。读表：步 1 free 300 → gap 200 → `x_need 598`，但 zram 只剩 100 kB → `orig_capacity = int(100×1.5) = 150` → 只换出 150（cost 100）→ free 350；`compress_ms(150, 0.5) = (75×5.12 + 75×10.24)/1024 = 1.125` → `4.5` 点 → some `2.0 + 4.5 = 6.5`。步 2 free 50 < min 100 → direct；zram 已满（`zram_free = 0`）→ 换出 0、donors 空、非线性两键 0.0；some `6.5 + 15.0 = 21.5`，连续 direct 仅 1 步（阈值 2）→ full 仍 0.0；缺口 `under_min_kb = 100 − 50 = 50`。

**走查 BR：组内 high 回收不看 `compressibility`（groups `app(high_kb=200, compressibility=0.5)`；members `app_cache(501, adj 500, anon 300, CACHED)`；config zram 1 000 / ratio 3.0；link min 0 / low 0 + zram；free 1 000；charge(501, anon 200)）**

| 项 | 值 |
| --- | --- |
| 组内 high 回收 | usage 500 > high 200 → 回收 300 → `_swap_out(app, 300)` 默认 ratio **3.0** → cost `int(300/3) = 100`（不是 c=0.5 的 200） |
| 步 | `(OK, free 1_000, zram 100, swapped 0, donors (), under_min 0)`；`zram_compress_ms=0.0` / `cost_some=0.0`；整机 some 0.0 / full 0.0 |
| 组快照 `groups.app` | `(high_hit True, high_throttled False, max_hit False, usage_kb 200, reclaimed_file_kb 0, swapped_kb 300, compress_ms 0.0, swap_cost_some 0.0, psi_some_avg10 15.0, psi_full_avg10 0.0)` |
| `summary()` | `global_swapped_kb=0`、`global_zram_compress_ms=0.0`、`global_zram_compress_cost_some=0.0`、`sys_psi_some_avg10=0.0`、`groups.app.psi_some_avg10=15.0`、`zram_peak_kb=100` |

读表：`compressibility` 与 `low_kb` 一样只服务整机回收；组内 high / max 触发的回收按组自己的限额走，不读 c、也不记非线性账本（组 PSI direct 15.0 而整机 some 仍 0.0，与 4.8 的口径一致）。

**走查 BS：`memcg_global_cost_benefit` 行指标与两新键（走查 BN 底座；`low_kb=(400, 500)`、`protect_low=(True,)`、config ratio 3.0 / zram 1 000、`link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=…)`、free 800、charge(302, anon 500)）**

| 行 | swapped | free_floor | zram_peak | `zram_compress_ms` | `zram_compress_cost_some` | some（峰） | protected / donor | 线性 `compress_ms / swap_cost_some` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| low 400 | 298 | 400 | 198 | 2.235 | 8.94 | 10.94（10.94） | 1 / 1 | 0.0 / 0.0 |
| low 500 | 300 | 400 | 200 | 2.25 | 9.0 | 11.0（11.0） | 1 / 1 | 0.0 / 0.0 |

两行 `reclaimed_file_kb = 0`、`under_min_steps = 0` / `under_min_peak_kb = 0`、`sys_psi_full_avg10 = 0.0`、`total_reclaimed_kb = swapped_kb`；`report.pareto(("zram_compress_ms", "under_min_peak_kb")) == [low 400 行]`（2.235 < 2.25 且 gap 同为 0）、`report.score({"zram_compress_cost_some": 1.0})` 为 `[low 400 → 0.0, low 500 → 1.0]`；`report.grid.points[0].summary` 含 `global_zram_compress_ms=2.235`、`global_zram_compress_cost_some=8.94`（`GLOBAL_SUMMARY_KEYS` 19 键经 `flatten_global_link_summary` 原样搬入），`run_memcg_global_grid` 的 `values("global_zram_compress_ms") == [2.25]`、`values("global_zram_compress_cost_some") == [9.0]`（`link.low_kb [500]`）。

**走查 BT：`low_kb=500` + `protect_low=False` → 一步内混合两种压缩比（走查 BN 场景，`link=GlobalLinkConfig(min_kb=200, low_kb=500, protect_low=False, zram_compress=…)`、free 800、charge(302, anon 500)）**

| 供体 | 余量 | 缺口 / `x_need` | 换出（cost） | 换后 `(free, zram)` | 压缩耗时 |
| --- | --- | --- | --- | --- | --- |
| `fg`（c=0.5、r_eff 1.5） | 900 | gap 200 → `x_need 598` | 300（200，`fg_cached` 只有 300） | 400 / 200 | `compress_ms(300, 0.5) = 2.25` |
| `bg`（c=1.0、r_eff 3.0） | 600 | gap 100 → `x_need 149` | 149（49） | 500 / 249 | `compress_ms(149, 1.0) = 0.745` |

步 `(KSWAPD, free 500, zram 249, swapped 449, donors ("fg", "bg"), protected (), under_min 0)`；`zram_compress_ms = round(2.25 + 0.745, 3) = 2.995`、`zram_compress_cost_some = 11.98` → 整机 some `2.0 + 11.98 = 13.98`（full 0.0）；`summary()`：`global_swapped_kb=449`、`global_donor_steps={"bg": 1, "fg": 1}`、`zram_peak_kb=249`、`groups.bg.usage_kb=451` / `groups.fg.usage_kb=600`（`step.groups` 快照仍是整机回收前的 600 / 900）。读表：保护关后 `bg` 也成供体、但 `fg` 余量大先上，换完只补到 400 仍差 100 → 缺口**递补**给 c=1.0 的 `bg`（`149 − int(149/3) = 100`）；非线性耗时按组取各自 c 求和（`2.25 + 0.745`），**不是**按全步 449 kB 取平均 c。4 点扫描（`low_kb (400, 500) × protect_low (True, False)`）行顺序 `(400, True) / (400, False) / (500, True) / (500, False)` → swapped `[298, 298, 300, 449]`、free_floor `[400, 400, 400, 500]`、donor_steps `[1, 1, 1, 2]`。

**校验、边界与测试/基准（`test_group_compressibility_field_and_validation` / `test_global_link_zram_compress_config_validation` / `test_zram_compress_none_ignores_compressibility` / `test_zram_some_zero_does_not_raise_peak`）**

- `MemcgGroupConfig("app")` 默认 `compressibility == 1.0`、`MemcgGroupConfig("app", 100, 200, True, 300)` 旧位置参数兼容（c 仍 1.0）；`0 / 0.0 / -0.1 / 1.5 / NaN` → `compressibility 必须在 (0, 1] 内`；`MemcgSimulator.group_config("app").compressibility` 可读。
- `GlobalLinkConfig().zram_compress is None`；旧位置参数 `GlobalLinkConfig(200, 500, True, psi=…)` 仍兼容；非法配置在 `validate_global_link_config` 与 `MemcgGlobalLink(...)` 构造期即 `ValueError`（order 非法 / `compress_ms_per_mb`、`incompressible_ms_per_mb`（NaN）、`some_per_compress_ms` 为负）。
- `zram_compress=None` 时组 c 被忽略（走查 BN 第三行）；`some_per_compress_ms=0.0` 时仍记 `zram_compress_ms=2.25`，但 `zram_compress_cost_some=0.0`、不调 `add_some`、`sys_psi_peak_some_avg10` 保持 2.0。
- 连带同步：`tests/test_memcg_whatif.py` 的 `GROUP_FIELDS == {"high_kb", "max_kb", "oom_group", "low_kb", "compressibility"}`；`tests/test_memcg_global_whatif.py` 的 `GLOBAL_SUMMARY_KEYS` 19 键（`LINK_AXIS_FIELDS` 5 项、`GLOBAL_GROUP_FIELDS == {"low_kb"}`；7.27 起 `GLOBAL_GROUP_FIELDS` 扩到 `{"low_kb", "compressibility"}` 并新增 `link.zram_compress.*` 轴，见 4.12）；其余旧测试（`test_memcg.py` / `test_memcg_swap_in.py` / `test_memcg_oom_group.py` 的 `sim.summary()` 全等、`test_memcg_global.py` 走查 AH ~ AN）逐字段不变（新字段默认 0.0 / None、旧位置参数兼容）。
- 测试与基准：新建 `tests/test_memcg_global_zram_compress.py` 12 例（`test_group_compressibility_field_and_validation`、`test_global_link_zram_compress_config_validation`、`test_zram_compress_none_ignores_compressibility`、走查 BN 两例、BO、BP、BQ、BR、BS、BT 各一例、`test_zram_some_zero_does_not_raise_peak`）；新建 `benchmarks/bench_memcg_global_zram_compress.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_zram_compress_bn`（走查 BN 主场景 500 轮：每轮 `(free 400, zram 200, swapped 300, some 11.0, ms 2.25, cost_some 9.0)`）；
  `memcg_global_zram_compress_bo`（走查 BO 500 轮：每轮 `(free 568, zram 332, swapped 600, donors ("alpha","beta"), some 18.0, ms 4.0, cost_some 16.0)`）；
  `memcg_global_zram_compress_cost_scan`（走查 BS 底座 `low_kb (400, 500) × protect_low (True, False)` 100 轮：swapped `[298, 298, 300, 449]`、free_floor `[400, 400, 400, 500]`、zram_peak `[198, 198, 200, 249]`、`zram_compress_ms [2.235, 2.235, 2.25, 2.995]`、`cost_some [8.94, 8.94, 9.0, 11.98]`、some（峰）`[10.94, 10.94, 11.0, 13.98]`、protected `[1, 0, 1, 0]`、donor_steps `[1, 1, 1, 2]`，每轮合计 swapped 1 345 / free_floor 1 700 / zram_peak 845 / ms 9.715 / cost_some 38.86 / some 46.86）。其中**第 4 行**（low 500 + 保护关）是新的复合场景：供体按余量降序 `fg(900) → bg(600)`，fg 只有 300 可换、r_eff 1.5 换完 free 400 仍差 100 → 缺口递补给 c=1.0 的 bg：r_eff 3.0、`x_need 149`（149 − 49 = 100）→ 换出 149（cost 49）→ free 500；**一步内混合两种压缩比** `zram_compress_ms = compress_ms(300, 0.5) + compress_ms(149, 1.0) = 2.25 + 0.745 = 2.995`（按组取 c 求和，不是按全步总量取平均 c）→ `11.98` 点 → some `2.0 + 11.98 = 13.98`。

### 4.12 整机联动 what-if 接入 zram / 可压缩性新轴（7.27）

7.26 把 `MemcgGroupConfig.compressibility` 与 `GlobalLinkConfig.zram_compress` 接进整机联动回放，但 what-if 还只能扫
`link.min_kb|low_kb|protect_low|compress_ms_per_mb|swap_cost_some_per_mb` 与 `group.<组名>.low_kb`。7.27 把这两组配置接到轴上，
并把非线性两本账补进 `memcg_global_cost_benefit` 的默认帕累托指标。

#### 4.12.1 两条新轴的口径与边界

| 轴写法 | `parse_global_axis` 返回 | 前提 / 报错 | 回放里改什么 |
| --- | --- | --- | --- |
| `link.zram_compress.<字段>` | `("zram_compress", "", field)` | 基准 `link.zram_compress` 必须非 None，否则 `ValueError("link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）")` | `replace(link.zram_compress, **updates)` 再 `replace(link, zram_compress=…)`（`GlobalLinkConfig.__post_init__` → `validate_zram_compress_config`） |
| `group.<组名>.compressibility` | `("group", 组名, "compressibility")` | 组名须在 `base_groups`（否则 `未知的组`）；c ∈ (0, 1]（否则 `compressibility 必须在 (0, 1] 内`） | 只替换该组 `compressibility`；`link.zram_compress=None` 时纯空转 |

- 常量：`ZRAM_COMPRESS_FIELDS == {"compress_ms_per_mb", "incompressible_ms_per_mb", "decompress_ms_per_mb", "copy_ms_per_mb", "order", "some_per_compress_ms"}`（由 `dataclasses.fields(ZramCompressConfig)` 自动推导，与 `memcg_whatif.GROUP_FIELDS` 同口径）；`LINK_AXIS_FIELDS` 仍 5 项（嵌套配置不当直接轴：`link.zram_compress` 单独出现报 `未知的 GlobalLinkConfig 轴字段`，`link.zram_compress.bogus` / `link.zram_compress.` 报 `未知的 ZramCompressConfig 轴字段`）；`GLOBAL_GROUP_FIELDS` 由 `{"low_kb"}` 扩到 `{"low_kb", "compressibility"}`；`canonical_global_axis_name` 对 zram 轴拼回 `link.zram_compress.<字段>`、组轴拼回 `group.<组名>.compressibility`。
- 三类轴的效果口径（走查 BW / BY 直接量出来）：
  - `compress_ms_per_mb` / `incompressible_ms_per_mb` / `some_per_compress_ms`：只改非线性耗时 `global_zram_compress_ms` 与 some 反馈，回收量、`free_floor_kb`、`zram_peak_kb` 逐点不变（BN 底座换出固定 300 kB）；
  - `group.<组>.compressibility`：改 `r_eff` → 改 `x_need`、换出量、压缩块、峰值、耗时与 some（走查 BV）；
  - `decompress_ms_per_mb` / `copy_ms_per_mb` / `order`：整机层**惰性**——整机回收没有换入模型（压完即写回，`ZramCompressModel.decompress_ms` 只在 `reclaim_sim` 的换入里用），供体顺序仍是 `(−excess, 组配置顺序)`、组内成员仍是 `(−oom_score_adj, pid)`（`order="cost"` 只在 `reclaim_sim` 生效）。
- 错误包络与旧轴一致：组合非法时 `参数组合 {...} 非法: <原始信息>`、`__cause__` 保留原 `ValueError`；`groups` / `link` / `link.zram_compress` 都不被修改（frozen `replace`），未改字段原样保留（如只扫 `some_per_compress_ms` 时 b/h/d/k/order 仍是 5.12 / 10.24 / 5.12 / 0.512 / "adj"）。
- `memcg_global_cost_benefit.PARETO_METRICS` 4 → 6 键：`under_min_peak_kb / compress_ms / swap_cost_some / zram_peak_kb / zram_compress_ms / zram_compress_cost_some`（全部越小越好）。未配 `link.zram_compress` 的报告里两新键恒 0.0 → 既有前沿结果不变（走查 AY / BA / BB 逐字不变）；配了 `zram_compress` 的报告里两新键会把「同样缺口、但非线性耗时 / some 代价更高」的行淘汰（走查 CA）。`OPTIONAL_AXES` 不变（仍只有 `compress_ms_per_mb / swap_cost_some_per_mb`，要扫 zram 轴请直接用 `memcg_global_whatif`；7.28 起扩到 6 条、4 条非线性轴已接进本模块，见 4.13）。

#### 4.12.2 走查 BU ~ CA（`memcg_global_whatif` / `memcg_global_cost_benefit`，`tests/test_memcg_global_zram_whatif.py`）

共用底座同走查 BN：`bg(low_kb=600)` + `fg(compressibility=0.5)`、成员 `bg_worker(201, adj 900, anon 600, CACHED)` / `fg_cached(301, adj 500, anon 300, CACHED)` / `fg_app(302, adj 0, anon 100, ACTIVE)`、`MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())`（`_zc()` = b 5.12 / h 10.24 / d 5.12 / k 0.512 / some 4.0）、free 800、一步 `charge(302, anon 500)`。

**走查 BU：`link.zram_compress.some_per_compress_ms` [0.0, 2.0, 4.0]（BN 底座）**

| k（点/ms） | swapped | 压缩块 | `zram_compress_ms` | `zram_compress_cost_some` | 整机 some（峰） |
| --- | --- | --- | --- | --- | --- |
| 0.0 | 300 | 200 | 2.25 | 0.0 | 2.0（2.0） |
| 2.0 | 300 | 200 | 2.25 | 4.5 | 6.5（6.5） |
| 4.0 | 300 | 200 | 2.25 | 9.0 | 11.0（11.0） |

三点 `free 400`、`free_floor 400`、`zram_peak 200`、`global_compress_ms = global_swap_cost_some = 0.0`、full 0.0。`marginal(some_per_compress_ms, sys_psi_some_avg10) == {0.0: 2.0, 2.0: 6.5, 4.0: 11.0}`、`marginal(…, global_zram_compress_ms) == {0.0: 2.25, 2.0: 2.25, 4.0: 2.25}`；`best("sys_psi_peak_some_avg10")` 与 `pareto(("sys_psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",))` 都只留 k=0.0；`find({"link.zram_compress.some_per_compress_ms": 2.0})` → `(ms 2.25, cost_some 4.5, some 6.5, free 400)`。读表：耗时本身由 b / h / c 决定，k 只在 > 0 时经 `add_some` 改整机 some 与峰值。

**走查 BV：`group.fg.compressibility` [0.25, 0.5, 1.0]（fg 默认 c=1.0 的 BN 底座）**

| c | `r_eff` | `x_need` | 换出（cost） | `free` / `free_floor` | `zram_used` / `zram_peak` | `zram_compress_ms` | `cost_some` | 整机 some（峰） |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0.25 | 1.2 | 1 195 | 300（250，`fg_cached` 只有 300） | 350 / 350 | 250 / 250 | 2.625 | 10.5 | 12.5（12.5） |
| 0.5 | 1.5 | 598 | 300（200） | 400 / 400 | 200 / 200 | 2.25 | 9.0 | 11.0（11.0） |
| 1.0 | 3.0 | 299 | 299（99） | 500 / 500 | 99 / 99 | 1.495 | 5.98 | 7.98（7.98） |

三点 `global_swapped_kb [300, 300, 299]`、`under_min_peak_kb [0, 0, 0]`、`global_donor_steps.fg [1, 1, 1]`、`global_donor_steps.bg [0, 0, 0]`、`protected_steps_total [1, 1, 1]`；`marginal(free_floor_kb) == {0.25: 350.0, 0.5: 400.0, 1.0: 500.0}`、`marginal(global_zram_compress_ms) == {0.25: 2.625, 0.5: 2.25, 1.0: 1.495}`；`best("free_floor_kb", minimize=False)`、`pareto(("global_zram_compress_ms", "free_floor_kb"), maximize=("free_floor_kb",))`、`pareto(("zram_peak_kb",))` 全部只留 c=1.0。读表：c=0.25 时 `x_need 1195`（1195 − int(1195/1.2) = 200）大于 fg 可换出 300，换出被成员上限截断 → free 只到 350（仍 ≥ min 200、`under_min` 仍 0，但离 low 500 还差 150）；同样补不满时 c 越低压缩块越大（250 vs 200）、some 越高（12.5 vs 11.0）。c=1.0 与走查 BN 对照逐字段一致（299 / 99 / 1.495 / 5.98），summary 里 `group.fg.usage_kb` 900 − 300 / 299 = 600 / 601。

**走查 BW：`link.zram_compress.compress_ms_per_mb` [0.0, 5.12] × `link.zram_compress.incompressible_ms_per_mb` [10.24, 20.48]（BN 底座 2×2）**

| (b, h) | 耗时 `(150b + 150h) / 1024` | `cost_some` | 整机 some（峰） |
| --- | --- | --- | --- |
| (0.0, 10.24) | 1.5 | 6.0 | 8.0（8.0） |
| (0.0, 20.48) | 3.0 | 12.0 | 14.0（14.0） |
| (5.12, 10.24) | 2.25 | 9.0 | 11.0（11.0） |
| (5.12, 20.48) | 3.75 | 15.0 | 17.0（17.0） |

四点 `swapped [300, 300, 300, 300]`、`free_floor [400] × 4`、`zram_peak [200] × 4`、`under_min_peak_kb [0] × 4`；`marginal(compress_ms_per_mb) == {0.0: 11.0, 5.12: 14.0}`、`marginal(incompressible_ms_per_mb) == {10.24: 9.5, 20.48: 15.5}`；`pivot(compress_ms_per_mb, incompressible_ms_per_mb, global_zram_compress_cost_some) == {(0.0, 10.24): 6.0, (0.0, 20.48): 12.0, (5.12, 10.24): 9.0, (5.12, 20.48): 15.0}`；`pivot_n(["link.zram_compress.incompressible_ms_per_mb", "link.zram_compress.compress_ms_per_mb"], "sys_psi_peak_some_avg10")` 键列按 `axes` 给定顺序 → `{(10.24, 0.0): 8.0, (10.24, 5.12): 11.0, (20.48, 0.0): 14.0, (20.48, 5.12): 17.0}`；`pareto(("global_zram_compress_ms", "global_swapped_kb")) == [(0.0, 10.24) 点]`；`rows(("zram_peak_kb",))[3]` 回显两轴取值与峰值 200。

**走查 BX：`link.zram_compress.some_per_compress_ms` [0.0, 4.0] × `group.fg.compressibility` [0.5, 1.0]（fg 默认 c=1.0 底座 2×2）**

| (k, c) | `ms` | `cost_some` | 整机 some（峰） | `free_floor` | `zram_peak` | `swapped` |
| --- | --- | --- | --- | --- | --- | --- |
| (0.0, 0.5) | 2.25 | 0.0 | 2.0（2.0） | 400 | 200 | 300 |
| (0.0, 1.0) | 1.495 | 0.0 | 2.0（2.0） | 500 | 99 | 299 |
| (4.0, 0.5) | 2.25 | 9.0 | 11.0（11.0） | 400 | 200 | 300 |
| (4.0, 1.0) | 1.495 | 5.98 | 7.98（7.98） | 500 | 99 | 299 |

`marginal("group.fg.compressibility", "sys_psi_some_avg10") == {0.5: 6.5, 1.0: 4.99}`、`marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10") == {0.0: 2.0, 4.0: 9.49}`（主效应是 `sum / len` 算术均值，9.49 那格末位差 1 ulp，测试统一 `round(v, 6)` 比较）；`pivot(…, "sys_psi_some_avg10") == {(0.0, 0.5): 2.0, (0.0, 1.0): 2.0, (4.0, 0.5): 11.0, (4.0, 1.0): 7.98}`；`pivot_n(["group.fg.compressibility"], "global_zram_compress_ms") == {(0.5,): 2.25, (1.0,): 1.495}`；`pareto(("sys_psi_peak_some_avg10", "zram_peak_kb")) == [(0.0, 1.0) 点]`；`score({"sys_psi_some_avg10": 1.0})` 分值 `[0.0, 0.0, 0.664444, 1.0]`（(11 − 2)/9 = 1.0，(7.98 − 2)/9 = 0.664444）；只给 `group.fg.compressibility=1.0` 调 `find` 报 `请补全其余轴: link.zram_compress.some_per_compress_ms`，给齐后 `(cost_some 5.98, some 7.98, free_floor 500)`。

**走查 BY：三条惰性轴**：`order` ["adj", "cost"] 两点 `global_zram_compress_ms [2.25, 2.25]`、`cost_some [9.0, 9.0]`、some `[11.0, 11.0]`、swapped `[300, 300]`、`free_floor [400, 400]`、`zram_peak [200, 200]`；`decompress_ms_per_mb [0.0, 5.12] × copy_ms_per_mb [0.0, 0.512]` 四点同样 `ms [2.25] × 4`、`cost_some [9.0] × 4`、some `[11.0] × 4`、swapped `[300] × 4`、`zram_peak [200] × 4`。

**走查 BZ：网格校验 + 未配 `zram_compress` 时 compressibility 轴空转**：`{"link.zram_compress.order": ["bad"]}` → `参数组合 {...'} 非法: order 必须是 'adj' 或 'cost' 之一`（`__cause__` 是 `ValueError`）；`{"group.fg.compressibility": [0.0]}` → `参数组合 … 非法: compressibility 必须在 (0, 1] 内`；未配 `zram_compress` 的 link 扫 `{"link.zram_compress.some_per_compress_ms": [1.0]}` → `参数组合 … 非法: link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）`；扫 `group.fg.compressibility` [0.25, 0.5, 1.0] 不报错但 c 被忽略 → 三点逐字段相同（swapped 299 / free 500 / `zram_peak` 99 / 两新键 0.0 / some 2.0）；`{"group.nope.compressibility": [0.5]}` 报 `未知的组`。

**走查 CA：`memcg_global_cost_benefit` 默认前沿纳入两新键（BS 底座 `low_kb (400, 500) × protect_low (True,)`）**：`PARETO_METRICS` 6 键；low 400 行 `(zram_peak 198, zram_compress_ms 2.235, cost_some 8.94, free_floor 400)` 严格支配 low 500 行 `(200, 2.25, 9.0, 400)` → `report.pareto() == [low 400 行]`；`pareto(("swap_cost_some", "zram_compress_cost_some")) == [low 400]`；`score({"zram_compress_ms": 1.0, "zram_compress_cost_some": 1.0})` 为 `[low 400 → 0.0, low 500 → 2.0]`。

**校验、测试与基准**

- 轴解析：`parse_global_axis("link.zram_compress.<6 字段>")` 全部归 `("zram_compress", "", field)` 且 `canonical_global_axis_name` 原样回写；`group.fg.compressibility` / `group.bg.low_kb` 归组轴；`link.zram_compress.bogus`、`link.zram_compress.` → `未知的 ZramCompressConfig 轴字段`；`link.zram_compress` → `未知的 GlobalLinkConfig 轴字段`；`group.bg.high_kb` / `group.fg.max_kb` → `未知的组轴`。
- `apply_global_axes`：同时改 `link.zram_compress.some_per_compress_ms=0.0` 与 `group.fg.compressibility=0.25` 时 `[g.compressibility for g in g2] == [1.0, 0.25]`、`l2.zram_compress == _zc(some_per_compress_ms=0.0)`、其余字段与 `min_kb 200 / low_kb 500 / protect_low True` 不变、原 `link.zram_compress == _zc()`、`groups[1].compressibility == 0.5`；非法 order / 5 个负或 NaN 系数（含 `decompress_ms_per_mb` / `copy_ms_per_mb`）/ c=0.0 / c=1.5 / `group.nope.compressibility` 全部在 `replace` 构造期 `ValueError`。
- 连带同步：`tests/test_memcg_global_whatif.py` 的 `GLOBAL_GROUP_FIELDS == {"low_kb", "compressibility"}`；`tests/test_memcg_global_cost_benefit.py` 的 `PARETO_METRICS` 6 键；其余旧测试（`test_memcg_global_whatif.py` 走查 AO ~ AV、`test_memcg_global_cost_benefit.py` 走查 AY ~ BC、`test_memcg_global_zram_compress.py` BN ~ BT）逐字段不变。
- 测试与基准：新建 `tests/test_memcg_global_zram_whatif.py` 9 例（`test_parse_global_axis_zram_compress_and_compressibility_fields`、`test_apply_global_axes_zram_compress_and_compressibility` 与走查 BU / BV / BW / BX / BY / BZ / CA 各一例）；新建 `benchmarks/bench_memcg_global_zram_whatif.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_zram_whatif_compressibility`（走查 BV 网格 200 轮：swapped `[300, 300, 299]`、free_floor `[350, 400, 500]`、zram_peak `[250, 200, 99]`、ms `[2.625, 2.25, 1.495]`、cost_some `[10.5, 9.0, 5.98]`、some `[12.5, 11.0, 7.98]`，每轮合计 swapped 899 / free_floor 1 250 / zram_peak 549 / ms 6.37 / cost_some 25.48 / some 31.48）；
  `memcg_global_zram_whatif_mixed`（走查 BX 网格 150 轮：swapped `[300, 299, 300, 299]`、free_floor `[400, 500, 400, 500]`、zram_peak `[200, 99, 200, 99]`、ms `[2.25, 1.495, 2.25, 1.495]`、cost_some `[0.0, 0.0, 9.0, 5.98]`、some `[2.0, 2.0, 11.0, 7.98]`，每轮合计 swapped 1 198 / free_floor 1 800 / zram_peak 598 / ms 7.49 / cost_some 14.98 / some 22.98）；
  `memcg_global_zram_whatif_queries`（BX 网格结果上 2 000 轮：2 × marginal + pivot + pareto + score + find，每轮 marginal 合计 14.48 / pivot 合计 18.98 / score(−1) 1.0 / 前沿 1 点 / swapped 300）。

### 4.13 整机联动代价-收益预设扫描接入非线性 zram 轴（7.28）

4.12 把两条新轴接到了 `memcg_global_whatif`，并把非线性两本账补进 `memcg_global_cost_benefit.PARETO_METRICS`，但预设扫描 `run_memcg_global_cost_benefit_scan` 自己还只能扫 `link.low_kb × link.protect_low` + 两条线性代价轴（`link.compress_ms_per_mb / link.swap_cost_some_per_mb`）——想在同一张代价-收益账本里比较「c 低 / k 高时同一个 low 水位的前沿怎么挪」还得手工改用 what-if 网格自己摊账。7.28 把 4.12 的 4 条轴原样接进预设扫描：`run_memcg_global_cost_benefit_scan` 加 5 个关键字参数、`MemcgGlobalCostBenefitRow` 末尾加 4 个轴快照、`MemcgGlobalCostBenefitReport` 末尾加 5 个属性、`find` 加 4 个同名关键字、`OPTIONAL_AXES` 2 → 6；`PARETO_METRICS` 仍 6 键、`_row_summary` 仍 17 键。

#### 4.13.1 4 条新轴的口径与边界

| 函数参数 | 轴名（`axes` 键） | 前提 / 报错 | 回放里改什么 |
| --- | --- | --- | --- |
| `zram_compress_ms_per_mb` | `link.zram_compress.compress_ms_per_mb` | 空序列 → `zram_compress_ms_per_mb 不能为空`；基准 `link.zram_compress` 为 None → 网格首点 `参数组合 {...} 非法: link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）` | `replace(link.zram_compress, compress_ms_per_mb=…)` → `validate_zram_compress_config`（负值 / NaN → `compress_ms_per_mb 不能为负`） |
| `zram_compress_incompressible_ms_per_mb` | `link.zram_compress.incompressible_ms_per_mb` | 同上（空序列 → `zram_compress_incompressible_ms_per_mb 不能为空`） | 改不可压缩页耗时系数 `h` |
| `zram_compress_some_per_compress_ms` | `link.zram_compress.some_per_compress_ms` | 同上（空序列 → `zram_compress_some_per_compress_ms 不能为空`） | 改 `cost_some = round(ms × k, 3)` 与整机 some 反馈 |
| `compressibility_group` + `group_compressibility` | `group.<compressibility_group>.compressibility` | 成对给：`group_compressibility` 非 None 但 `compressibility_group` 为 None → `group_compressibility 轴需要同时指定 compressibility_group`；`compressibility_group` 非 None 但 `group_compressibility` 为 None → `compressibility_group 需要同时提供 group_compressibility`；空序列 → `group_compressibility 不能为空`（先于配对检查）；组名不在 `base_groups` → `未知的组: '<名>'（可用的组: bg, fg）`（入口直接抛、不包 `参数组合`，与 `run_memcg_global_grid` 一致）；c ∉ (0, 1] → 网格 `参数组合 {link.low_kb=…, link.protect_low=…, group.fg.compressibility=0.0} 非法: compressibility 必须在 (0, 1] 内` | 只换该组 `compressibility` → 有效压缩比 `r_eff`、`x_need`、换出量、压缩块、`zram_compress_ms / zram_compress_cost_some` |

- 常量：`ZRAM_COMPRESS_MS_AXIS == "link.zram_compress.compress_ms_per_mb"`、`ZRAM_COMPRESS_INCOMPRESSIBLE_AXIS == "link.zram_compress.incompressible_ms_per_mb"`、`ZRAM_COMPRESS_SOME_AXIS == "link.zram_compress.some_per_compress_ms"`、`GROUP_COMPRESSIBILITY_AXIS_TEMPLATE == "group.{group}.compressibility"` 与 `group_compressibility_axis(group)`；4 条都是 `memcg_global_whatif.canonical_global_axis_name` 的规范名（原样回写）——预设扫描把轴名直接交给 `run_memcg_global_grid`，解析 / `apply_global_axes` / frozen `replace` 全部复用 4.12 那一套，不重复实现。
- 轴序固定：`low_kb → protect_low → [link.compress_ms_per_mb] → [link.swap_cost_some_per_mb] → [link.zram_compress.compress_ms_per_mb] → [link.zram_compress.incompressible_ms_per_mb] → [link.zram_compress.some_per_compress_ms] → [group.<组名>.compressibility]`（`None` = 不扫；点序 = `itertools.product`，最后一个轴变化最快）；其余校验（非法组合 `参数组合 {...} 非法: ...`、超 `max_points`）仍由 `run_memcg_global_grid` 给出。
- 行快照（`MemcgGlobalCostBenefitRow` 末尾 4 键，默认 `None`）：`zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms` 未配 `link.zram_compress` → `None`、配了没扫 → 取 base `link.zram_compress` 的值、扫了 → 取本点 params；`group_compressibility` 未指定 `compressibility_group` → `None`、指定了没扫 → 取该组在 `base_groups` 里的 `compressibility`、扫了 → 取本点 params。`_row_view.params` 同键名 8 键同步。快照**不进** `_row_summary`（与 `compress_ms_per_mb / swap_cost_some_per_mb` 一样只是轴快照、不是指标）。
- 报告层：`MemcgGlobalCostBenefitReport` 末尾 5 个属性 `zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms / group_compressibility`（元组，未扫为 `()`）与 `compressibility_group`（`Optional[str]`，未指定 `None`）；`find` 加 4 个同名关键字（`None` = 不参与匹配），`OPTIONAL_AXES` 2 → 6（`compress_ms_per_mb, swap_cost_some_per_mb, zram_compress_ms_per_mb, zram_compress_incompressible_ms_per_mb, zram_compress_some_per_compress_ms, group_compressibility`；7.31 起再加 3 条 LMKD 轴共 9 条，`PARETO_METRICS` 仍 6 键，见 4.16）。
- 边界（教学简化）：未配 `link.zram_compress` 时 `group.<组>.compressibility` 轴仍可扫但纯空转（c 被忽略，三点逐字段相同）；`link.zram_compress.decompress_ms_per_mb / copy_ms_per_mb / order` 三条整机层惰性轴仍**不**做成预设参数（要扫请直接用 `memcg_global_whatif`，4.12 走查 BY）；压缩耗时仍按组求和、some 反馈在线性 `swap_cost_some` 的 `add_some` 之后叠加（4.11 口径）；新轴默认 `None` 不扫、新快照默认 `None`，旧调用逐字段等价（向后兼容）。

#### 4.13.2 走查 CB ~ CG（`tests/test_memcg_global_cost_benefit_zram_axes.py`）

共用底座同走查 BN：`bg(low_kb=600)` + `fg(compressibility=0.5)`（走查 CE / CF 与 plain 用例用 `_groups_default_c()` 即 fg 默认 c=1.0）、成员 `bg_worker(201, bg, adj 900, anon 600, CACHED)` / `fg_cached(301, fg, adj 500, anon 300, CACHED)` / `fg_app(302, fg, adj 0, anon 100, ACTIVE)`、`MemcgConfig(zram_limit_kb=1_000, compress_ratio=3.0)`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, zram_compress=_zc())`（`_zc()` = b 5.12 / h 10.24 / d 5.12 / k 0.512 / some 4.0）、free 800、一步 `charge(302, anon 500)`。

**走查 CB：默认扫描（BS 底座 `low_kb (400, 500) × protect_low (True,)`）的新快照**

| 项 | 值 |
| --- | --- |
| 报告属性 | `zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms == ()`、`compressibility_group is None`、`group_compressibility == ()`；两次调用 `report == report` |
| 行快照 | `zram_compress_ms_per_mb [5.12, 5.12]`、`zram_compress_incompressible_ms_per_mb [10.24, 10.24]`、`zram_compress_some_per_compress_ms [4.0, 4.0]`、`group_compressibility [None, None]` |
| 两行指标（同走查 BS） | swapped `[298, 300]`、free_floor `[400, 400]`、zram_peak `[198, 200]`、`zram_compress_ms [2.235, 2.25]`、`zram_compress_cost_some [8.94, 9.0]`、some（峰）`[10.94, 11.0]`、protected / donor `[1, 1]`、full `[0.0, 0.0]`、under_min `[0, 0]` |
| 查询 | `find(400, True) is rows[0]`、`find(500, True) is rows[1]`、`pareto() == [rows[0]]`（low 400 行严格支配 low 500 行） |

未配 `link.zram_compress`（`GlobalLinkConfig(min_kb=200, low_kb=500)` + `_groups_default_c()` + `compressibility_group="fg"` + `group_compressibility [0.25, 0.5, 1.0]`）：3 行逐字段相同 —— swapped `[299]×3`、free_floor `[500]×3`、zram_peak `[99]×3`、`zram_compress_ms / cost_some [0.0]×3`、some `[2.0]×3`；三条 zram 快照 `[None]×3`、`group_compressibility [0.25, 0.5, 1.0]`；默认前沿只留先出现的 c=0.25（三行向量相同）；`find(500, True, group_compressibility=0.5) is rows[1]`。

**走查 CC：`zram_compress_some_per_compress_ms` [0.0, 2.0, 4.0] × low (400, 500)（6 行，点序 product(low, k)）**

| (low, k) | swapped | zram_peak | `zram_compress_ms` | `cost_some` | some（峰） |
| --- | --- | --- | --- | --- | --- |
| (400, 0.0) | 298 | 198 | 2.235 | 0.0 | 2.0（2.0） |
| (400, 2.0) | 298 | 198 | 2.235 | 4.47 | 6.47（6.47） |
| (400, 4.0) | 298 | 198 | 2.235 | 8.94 | 10.94（10.94） |
| (500, 0.0) | 300 | 200 | 2.25 | 0.0 | 2.0（2.0） |
| (500, 2.0) | 300 | 200 | 2.25 | 4.5 | 6.5（6.5） |
| (500, 4.0) | 300 | 200 | 2.25 | 9.0 | 11.0（11.0） |

六行 `free_floor 400`、`under_min_peak_kb 0`、`protected_steps_total 1`、`full 0.0`；快照 `zram_compress_some_per_compress_ms [0.0, 2.0, 4.0, 0.0, 2.0, 4.0]`、`zram_compress_ms_per_mb [5.12]×6`、`zram_compress_incompressible_ms_per_mb [10.24]×6`、`group_compressibility [None]×6`。`pareto() == [rows[0]]`、`pareto(("zram_compress_cost_some", "under_min_peak_kb")) == [rows[0]]`；`score({"zram_compress_cost_some": 1.0})` 顺序 `(400, 0.0, 0.0) / (500, 0.0, 0.0) / (400, 2.0, 0.496667) / (500, 2.0, 0.5) / (400, 4.0, 0.993333) / (500, 4.0, 1.0)`（span 9、稳定升序）；`grid.marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")`（round 6）`{0.0: 2.0, 2.0: 6.485, 4.0: 10.97}`；`grid.values("global_swapped_kb") == [298, 298, 298, 300, 300, 300]`；`find(500, True, zram_compress_some_per_compress_ms=2.0) is rows[4]`、`find(400, True, zram_compress_some_per_compress_ms=4.0) is rows[2]`，`find(400, True)` → `匹配到 3 行，请补全其余轴: zram_compress_some_per_compress_ms`。

读表：耗时由 b / h / c 决定（low 400 → 2.235、low 500 → 2.25），k 只在 > 0 时把 `round(ms × k, 3)` 经 `add_some` 叠到整机 some（k=0 不调 `add_some`）；some 与峰值会变，但回收量 / 峰值 / 缺口一动不动。

**走查 CD：`zram_compress_ms_per_mb` [0.0, 5.12] × `zram_compress_incompressible_ms_per_mb` [10.24, 20.48]（low 500 保护开 2×2）**

| (b, h) | 耗时 `(150b + 150h) / 1024` | `cost_some` | some（峰） |
| --- | --- | --- | --- |
| (0.0, 10.24) | 1.5 | 6.0 | 8.0（8.0） |
| (0.0, 20.48) | 3.0 | 12.0 | 14.0（14.0） |
| (5.12, 10.24) | 2.25 | 9.0 | 11.0（11.0） |
| (5.12, 20.48) | 3.75 | 15.0 | 17.0（17.0） |

四点 swapped `300` / free_floor `400` / zram_peak `200` / under_min `0`；快照跟随两轴；`pareto() == [rows[0]]`、`pareto(("zram_compress_ms", "zram_compress_cost_some")) == [rows[0]]`；`marginal("link.zram_compress.compress_ms_per_mb", "global_zram_compress_ms") == {0.0: 2.25, 5.12: 3.0}`、`marginal("link.zram_compress.incompressible_ms_per_mb", "global_zram_compress_ms") == {10.24: 1.875, 20.48: 3.375}`、`pivot(…, "global_zram_compress_cost_some") == {(0.0, 10.24): 6.0, (0.0, 20.48): 12.0, (5.12, 10.24): 9.0, (5.12, 20.48): 15.0}`；`find(500, True, zram_compress_ms_per_mb=5.12, zram_compress_incompressible_ms_per_mb=20.48) is rows[3]`（ms 3.75 / cost_some 15.0 / some 17.0），只给 b → `匹配到 2 行，请补全其余轴: zram_compress_incompressible_ms_per_mb`。

**走查 CE：`compressibility_group="fg"` + `group_compressibility` [0.25, 0.5, 1.0]（`_groups_default_c()`、low 500 保护开）**

| c | `r_eff` | swapped | free_floor | zram_peak | `zram_compress_ms` | `cost_some` | some（峰） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 0.25 | 1.2 | 300（`fg_cached` 只有 300） | 350 | 250 | 2.625 | 10.5 | 12.5（12.5） |
| 0.5 | 1.5 | 300 | 400 | 200 | 2.25 | 9.0 | 11.0（11.0） |
| 1.0 | 3.0 | 299 | 500 | 99 | 1.495 | 5.98 | 7.98（7.98） |

`report.compressibility_group == "fg"`、`report.group_compressibility == (0.25, 0.5, 1.0)`、`axis_names == ("link.low_kb", "link.protect_low", "group.fg.compressibility")`；未扫三条 zram 快照取 base（5.12 / 10.24 / 4.0）；`pareto() == [rows[2]]`、`pareto(("free_floor_kb",), maximize=("free_floor_kb",)) == [rows[2]]`、`score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))` 为 `[(1.0, 0.0), (0.5, 0.666667), (0.25, 1.0)]`（`(500 − x) / 150`）；`marginal("group.fg.compressibility", "free_floor_kb") == {0.25: 350.0, 0.5: 400.0, 1.0: 500.0}`、`marginal(…, "global_zram_compress_ms") == {0.25: 2.625, 0.5: 2.25, 1.0: 1.495}`；`find(500, True, group_compressibility=0.5) is rows[1]`，`find(500, True)` → `匹配到 3 行，请补全其余轴: group_compressibility`。

读表：与走查 BV 同数值（c=0.25 时 `x_need 1195` 被 `fg_cached` 300 kB 截断 → free 只到 350、zram 250、some 12.5；c=1.0 与走查 BN 对照逐字段一致 299 / 500 / 99 / 1.495 / 5.98）；差别只在走的是代价-收益账本与报告查询（`pareto / score / find`）。

**走查 CF：`zram_compress_some_per_compress_ms` [0.0, 4.0] × `group.fg.compressibility` [0.5, 1.0]（混合 2×2，点序 product(k, c)）**

| (k, c) | swapped | free_floor | zram_peak | `zram_compress_ms` | `cost_some` | some（峰） |
| --- | --- | --- | --- | --- | --- | --- |
| (0.0, 0.5) | 300 | 400 | 200 | 2.25 | 0.0 | 2.0（2.0） |
| (0.0, 1.0) | 299 | 500 | 99 | 1.495 | 0.0 | 2.0（2.0） |
| (4.0, 0.5) | 300 | 400 | 200 | 2.25 | 9.0 | 11.0（11.0） |
| (4.0, 1.0) | 299 | 500 | 99 | 1.495 | 5.98 | 7.98（7.98） |

`axis_names == ("link.low_kb", "link.protect_low", "link.zram_compress.some_per_compress_ms", "group.fg.compressibility")`；未扫 b / h 取 base；`pareto() == [rows[1]]`、`pareto(("zram_compress_ms", "zram_compress_cost_some", "zram_peak_kb")) == [rows[1]]`；`score({"zram_compress_cost_some": 1.0})` 顺序 `(0.0, 0.5, 0.0) / (0.0, 1.0, 0.0) / (4.0, 1.0, 0.664444) / (4.0, 0.5, 1.0)`；`marginal("group.fg.compressibility", "sys_psi_some_avg10")`（round 6）`{0.5: 6.5, 1.0: 4.99}`、`marginal("link.zram_compress.some_per_compress_ms", "sys_psi_some_avg10")`（round 6）`{0.0: 2.0, 4.0: 9.49}`、`pivot(…, "sys_psi_some_avg10") == {(0.0, 0.5): 2.0, (0.0, 1.0): 2.0, (4.0, 0.5): 11.0, (4.0, 1.0): 7.98}`；`find(500, True, zram_compress_some_per_compress_ms=4.0, group_compressibility=1.0) is rows[3]`（cost_some 5.98 / some 7.98 / free_floor 500），只给 some 轴 → `匹配到 2 行，请补全其余轴: group_compressibility`，只给 c → `匹配到 2 行，请补全其余轴: zram_compress_some_per_compress_ms`。与走查 BX 同 4 个点数值。

**走查 CG：校验与护栏（`test_walkthrough_cg_zram_axis_validation_and_guards`）**

- 空轴：`zram_compress_ms_per_mb=()` → `zram_compress_ms_per_mb 不能为空`；`zram_compress_incompressible_ms_per_mb=()` / `zram_compress_some_per_compress_ms=()` 同理；`compressibility_group="fg", group_compressibility=()` → `group_compressibility 不能为空`。
- 组轴配对：`group_compressibility=(0.5,)`（无组名）→ `group_compressibility 轴需要同时指定 compressibility_group`；`compressibility_group="fg"`（无取值）→ `compressibility_group 需要同时提供 group_compressibility`；`compressibility_group="nope", group_compressibility=(0.5,)` → `未知的组: 'nope'（可用的组: bg, fg）`。
- 非法系数 / c：`zram_compress_some_per_compress_ms=(-0.5,)` → `参数组合 {link.low_kb=500, link.protect_low=True, link.zram_compress.some_per_compress_ms=-0.5} 非法: some_per_compress_ms 不能为负`（`__cause__` 是 `ValueError`）；`compressibility_group="fg", group_compressibility=(0.0,)` → `参数组合 {link.low_kb=500, link.protect_low=True, group.fg.compressibility=0.0} 非法: compressibility 必须在 (0, 1] 内`；未配 `link.zram_compress` 扫 `zram_compress_some_per_compress_ms=(1.0,)` → `参数组合 {link.low_kb=500, link.protect_low=True, link.zram_compress.some_per_compress_ms=1.0} 非法: link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）`。
- 护栏：`low_kb (400, 500) × protect_low (True, False) × some (0.0, 4.0) × c (0.5, 1.0)` + `max_points=2` → `参数网格共 16 个点，超过 max_points=2`。
- 混排轴序：`compress_ms_per_mb=(4.0,)` + `zram_compress_some_per_compress_ms=(0.0, 4.0)` + `zram_compress_ms_per_mb=(5.12,)` + `compressibility_group="fg"` + `group_compressibility=(0.5,)` → `axis_names == ("link.low_kb", "link.protect_low", "link.compress_ms_per_mb", "link.zram_compress.compress_ms_per_mb", "link.zram_compress.some_per_compress_ms", "group.fg.compressibility")`；两行 `compress_ms [1.172, 1.172]`（线性只记账、`round(300 × 4 / 1024, 3)`）、`zram_compress_ms [2.25, 2.25]`、`cost_some [0.0, 9.0]`、some `[2.0, 11.0]`、`group_compressibility [0.5, 0.5]`。

**连带同步、测试与基准**

- 连带同步：`tests/test_memcg_global_cost_benefit.py` 的 `OPTIONAL_AXES` 改成 6 条（`PARETO_METRICS` 仍 6 键；7.31 起 9 条，见 4.16）；其余旧测试（走查 AY ~ BC / BS / CA 与 `bench_memcg_global_cost_benefit.py` / `bench_memcg_global_zram_whatif.py`）逐字段不变（新参数默认 `None` 不扫、新快照默认 `None`）。
- 测试与基准：新建 `tests/test_memcg_global_cost_benefit_zram_axes.py` 8 例（`test_zram_axis_constants_and_canonical_names` + 走查 CB / plain / CC / CD / CE / CF / CG 各一例）；新建 `benchmarks/bench_memcg_global_cost_benefit_zram_axes.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_cost_benefit_compressibility`（走查 CE 网格 200 轮：swapped `[300, 300, 299]`、free_floor `[350, 400, 500]`、zram_peak `[250, 200, 99]`、ms `[2.625, 2.25, 1.495]`、cost_some `[10.5, 9.0, 5.98]`、some `[12.5, 11.0, 7.98]`，每轮合计 swapped 899 / free_floor 1 250 / zram_peak 549 / ms 6.37 / cost_some 25.48 / some 31.48，`pareto()` 只留 c=1.0、`score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))` 分值 `[0.0, 0.666667, 1.0]`）；
  `memcg_global_cost_benefit_mixed`（走查 CF 网格 150 轮：swapped `[300, 299, 300, 299]`、free_floor `[400, 500, 400, 500]`、zram_peak `[200, 99, 200, 99]`、ms `[2.25, 1.495, 2.25, 1.495]`、cost_some `[0.0, 0.0, 9.0, 5.98]`、some `[2.0, 2.0, 11.0, 7.98]`，每轮合计 swapped 1 198 / free_floor 1 800 / zram_peak 598 / ms 7.49 / cost_some 14.98 / some 22.98）；
  `memcg_global_cost_benefit_queries`（CF 报告上 2 000 轮：2 × marginal + pivot + pareto + score + find，每轮 marginal 合计 14.48 / pivot 7.98 / score(−1) 1.0 / 前沿 1 点 / cost_some 5.98）。

### 4.14 整机补不满 min 水位 → LMKD 兜底（7.29）

4.8 建立整机联动层时给 `under_min_kb = max(0, min_kb − free_kb)` 留了一句「真实系统此时由 LMKD 兜底杀进程——那是 `reclaim_sim` 的职责，本模块只记录缺口，不做整机杀进程」。4.10 ~ 4.13 把整机换出代价、非线性 zram 压缩耗时和非线性轴扫都接上去以后，这个缺口更显眼：走查 BQ / AL 的 zram 满了、整机回收补不到 min，模型只能把 `under_min_kb` 记成 50 / 100 让整机 PSI 一路走高，没法回答「真机上这时候会发生什么、杀了谁、杀掉以后 some/full 回落到哪」。7.29 把 `reclaim_sim` 旧路径（水位不足 → 杀进程：冷却 + `select_victim` + kill 后 `relieve`）原样接到整机联动层：`GlobalLinkConfig` 末尾加 `lmkd: Optional[LinkLmkdConfig] = None`（默认 `None`，不做整机杀进程、旧行为逐字段不变），配置后整机回收 + 换出代价 `add_some` 之后若仍 `sim.free_kb < min_kb`，就跨全部组挑 `oom_score_adj >= min_adj` 的存活成员杀到 `>= min_kb` 或冷却挡住 / 没有候选为止。

#### 4.14.1 口径与边界

| 字段 / 出口 | 默认 | 校验 / 报错 | 作用 |
| --- | --- | --- | --- |
| `LinkLmkdConfig.min_adj` | `900` | 不在 `[0, 1000]` → `min_adj 必须在 [0, 1000] 之间` | 可被杀成员的最低 `oom_score_adj`（同 `reclaim_sim.reclaim_adj_threshold` / `memcg.kill_adj`）；`adj == min_adj` 可杀 |
| `LinkLmkdConfig.kill_timeout_ms` | `1000` | `< 0` → `kill_timeout_ms 不能为负` | 两次 LMKD 击杀的最小间隔（ms）；首次不受限；`0` 允许同一步同步连杀 |
| `LinkLmkdConfig.kill_heaviest` | `True` | 不是 bool → `kill_heaviest 必须是 bool` | 同 `oom_score_adj` 时 True 先比 rss（`anon_kb + file_kb`）再比 pid 最大、False 同分取 pid 最小（透传 `lmkd.select_victim`） |
| `GlobalLinkConfig.lmkd` | `None` | 非 None 时构造期调 `validate_link_lmkd_config` | 加在字段表末尾（`zram_compress` 之后），旧位置参数兼容；`None` = 不做整机杀进程 |
| `GlobalLinkKill` | — | — | `(ts_ms, group, pid, name, oom_score_adj, freed_kb, reason="lmkd_under_min")`；`freed_kb` = 常驻 anon + file + zram 压缩块（同 `MemcgSimulator._kill` 口径），`reason` 恒为 `LMKD_UNDER_MIN_REASON == "lmkd_under_min"` |
| `GlobalLinkStep.kills` / `.blocked_reason` | `()` / `None` | — | 本步击杀记录元组；`blocked_reason` 为 `"kill_timeout"`（冷却挡住）或 `"no_victim"`（没有 `adj >= min_adj` 的存活成员），补满 min 或 `lmkd=None` 时为 `None` |
| `summary()` 追加 4 键 | `0 / 0 / {} / []` | — | `lmkd_kills`（累计击杀成员数）、`lmkd_blocked_steps`（被挡住 / 没候选的步数）、`lmkd_blocked_reason_counts`（原因 → 次数）、`lmkd_killed_pids`（按击杀顺序的 pid 列表）；**不进** `groups.<组>.killed_pids`（那是组内 OOM 口径） |

- 单步顺序（新增一段在换出代价之后）：组内结算（charge → 组内换入 → high/max → 组内 OOM）→ `reclaim_action(free, {min, low})` → `action != ok` 时整机回收到 `low_kb` → `sys_psi.observe(action)` → 线性换出代价 `add_some` → 非线性 zram 压缩 `add_some` → **LMKD 兜底 `_lmkd_fallback(ts_ms)`** → 每杀一次 `sys_psi.relieve()` → `under_min = max(0, min_kb − free_kb)` → 计数 / 快照。
- 兜底循环（`_lmkd_fallback`）：`while sim.free_kb < min_kb`：① `_lmkd_kill_allowed(ts_ms)`（`last_lmkd_kill_ts_ms is None` 或 `ts_ms − last >= kill_timeout_ms`，否则 `blocked_reason="kill_timeout"` break）；② `_pick_lmkd_victim()`（`None` 则 `blocked_reason="no_victim"` break）；③ `freed = sim._kill(victim)`（`free_kb += freed`、`zram_used_kb −= zram_kb`，成员 `killed=True`、anon / file / zram / swapped 清零）→ `last_lmkd_kill_ts_ms = ts_ms` → 记 `GlobalLinkKill` → 追加进 `kills`；循环结束后若 `blocked_reason` 非 None 则 `lmkd_blocked_steps += 1` 并累加 `lmkd_blocked_reason_counts[reason]`（一步最多记一次）。判定顺序与 `reclaim_sim._kill_loop` 一致：**先查冷却再挑 victim**（冷却中即使有候选也记 `kill_timeout`）。
- 冷却语义：默认 `kill_timeout_ms=1000` 时同一步（同一个 `ts_ms`）杀完一个后距 `last` 为 0 < 1000，第二步必被挡 → 一步默认只杀一个成员；只有 `kill_timeout_ms=0` 才会在同一步把够格成员连续杀完（走查 CK）。`last_lmkd_kill_ts_ms` 是公开属性，`lmkd=None` 时恒 `None`。
- victim 选择：**跨全部组**（不分 donor / protected），存活且 `oom_score_adj >= min_adj` 的成员进候选表（pid → 成员），按 `lmkd.select_victim` 规则挑；`memory.low` 只拦整机回收、**不拦 LMKD**（受保护组够格的成员照样被杀，走查 CJ）；`adj < min_adj` 的成员（哪怕 ACTIVE / 占着内存）不会被选（走查 CK 的 `fg_top`）。
- PSI 与账本：每杀一次调一次 `sys_psi.relieve()`（some / full × `relief_factor=0.4`，低于 `min_reported` 记 0.0，**重置连续 direct 计数**，峰值保留）；没有 kill 的步不 relieve；`compress_ms(kb)` 等线性账本已经把「后续步骤的 observe 基线」抬高，kill 只是把当下 this step 的 some/full 打折。LMKD 击杀不进 `memory.events.oom / oom_kill` / `oom_group_kill`（那是组内 OOM 的账）、不推进组 `memory.pressure`、不回写 `step.groups` 快照（组快照仍是组内结算后的时点）。
- `under_min_kb` 口径：7.29 起 = **LMKD 兜底之后** `max(0, min_kb − free_kb)`，`under_min_steps` 同步按兜底后 > 0 计步；`lmkd=None`（默认）时与 4.8 / 4.10 ~ 4.13 的旧口径逐字段一致（默认不做整机杀进程，只记录缺口）。
- 边界（教学简化）：只覆盖「整机回收 / 换出后 `free < min`」这一条水位路径——不接 PSI 等级驱动杀进程（`psi_kill_level` / `decide_kill_level`）、不接 `LmkdStrategy`（滞回 / thrashing / swap 余量 / `use_minfree_levels` / lowmem 兜底）、没有 `oom_group` 整组杀语义、不做 kill 后保护（`kill_after_free` 等）；`GLOBAL_SUMMARY_KEYS` 7.29 时仍 19 键（新四键只在 `link.summary()`，不进 what-if 扁平化；7.30 起 21 键，`lmkd_kills / lmkd_blocked_steps` 进扁平化、原因字典摊成固定两列，见 4.15），`memcg_global_whatif` / `memcg_global_cost_benefit` 7.29 时没有新增 `link.lmkd.*` 轴（要扫杀多少请直接读每次 `summary()`；7.30 起 `memcg_global_whatif` 补上三条 `link.lmkd.*` 轴，见 4.15，`memcg_global_cost_benefit` 当时仍没有，7.31 起补上，见 4.16）。

#### 4.14.2 走查 CH ~ CL（`tests/test_memcg_global_lmkd.py`）

**走查 CH：单组整机补不满 min → LMKD 杀 `adj >= min_adj` 的成员补满**

底座：单组 `app`、成员 `app_cache(101, app, adj 500, anon 200, CACHED)` / `app_bg(102, app, adj 700, anon 300, CACHED)`、`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=600))`（冷却 1000、heaviest True 默认）、free 600、一步 `charge(102, anon 500)`（ts 0）。

| 项 | 值 |
| --- | --- |
| 结算前 | `app_bg.anon 300 → 800`、free `600 → 100`、组 usage 1000（`step.groups[0].usage_kb == 1000`）、`oom_killed is None` |
| 整机 | `action direct_reclaim`；供体 `app` 余量 1000、文件页 0、zram_free `0 − 0 = 0` 换出 0 → `reclaimed_file_kb 0 / swapped_kb 0 / donor_groups () / protected_groups ()` |
| LMKD | free 100 < 200、首次无冷却 → 候选只有 `app_bg`（adj 700 ≥ 600；`app_cache` adj 500 不够格）→ 击杀释放 `anon 800 + file 0 + zram 0 = 800` → `free 100 → 900`，`under_min_kb 0`、`blocked_reason None` |
| PSI | observe(direct) some 15.0 / full 0.0 → 一次 relieve ×0.4 → `some 6.0 / full 0.0`，峰值 15.0 |
| 击杀记录 | `GlobalLinkKill(ts_ms=0, group="app", pid=102, name="app_bg", oom_score_adj=700, freed_kb=800, reason="lmkd_under_min")` |
| 末态 | `app_bg.killed True` 且 anon / file / zram 清零，`app_cache` 存活；`summary()` app usage 200、`killed_pids []`、`under_min_steps 0`、`global_direct_steps 1`、`lmkd_kills 1`、`lmkd_blocked_steps 0`、`lmkd_blocked_reason_counts {}`、`lmkd_killed_pids [102]`、`sys_psi_some_avg10 6.0`、峰值 15.0 |

**走查 CI：冷却挡住第二步；ts 1000 再杀第二个补满 min（3 步）**

底座：单组 `app`、`v1(101, adj 900, anon 100, CACHED)` / `v2(102, adj 800, anon 100, CACHED)` / `top(103, adj 0, anon 0, ACTIVE)`、`zram_limit_kb=0`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000))`、free 200；步 1 `(ts 0, charge(103, anon 200))`、步 2 `(ts 500, 无 charge)`、步 3 `(ts 1000, 无 charge)`。

| 步 | action | free | kills | blocked_reason | under_min | some / full |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | direct | 100（charge 后 0 → 杀 v1 释放 100） | v1(101) freed 100 | `kill_timeout`（杀完剩余 100 < 200，距 kill 0 ms < 1000） | 100 | 6.0 / 0.0（observe 15.0 → relieve） |
| 2 | direct | 100 | `()` | `kill_timeout`（500 − 0 = 500 < 1000） | 100 | 21.0 / 0.0（无 kill 不 relieve；上一步 relieve 已把连续 direct 归零 → full 仍 0.0） |
| 3 | direct | 200（杀 v2 释放 100） | v2(102) freed 100 | `None` | 0 | 14.4 / 4.8（observe 36.0 / full 12.0 → relieve ×0.4） |

汇总：`global_direct_steps 3 / kswapd 0 / ok 0`、`under_min_steps 2`（步 1 杀 v1 后仍 100 < 200、步 2 仍 100）、`lmkd_kills 2`、`lmkd_blocked_steps 2`、`lmkd_blocked_reason_counts {"kill_timeout": 2}`、`lmkd_killed_pids [101, 102]`、`free_kb 200`、`sys_psi_some_avg10 14.4 / full 4.8`、峰值 `36.0 / 12.0`、app usage 200（只剩 `top`）、`killed_pids []`、`last_lmkd_kill_ts_ms == 1000`。步 1 的 `step.groups[0].usage_kb == 400`（v1 100 + v2 100 + top 200）。

**走查 CJ：`no_victim` 只记缺口；`memory.low` 保护组照样被 LMKD 杀**

- (a) 单组 `app`、`app_cache(101, adj 500, anon 200, CACHED)`、`zram_limit_kb=0`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=900))`、free 600、`charge(101, anon 500)` → anon 700 / free 100；direct、整机回收 0；LMKD 候选为空（adj 500 < 900）→ `kills ()`、`blocked_reason "no_victim"`、`under_min_kb 100`、不 relieve → `some 15.0 / full 0.0`；`app_cache.killed False`；汇总 `lmkd_kills 0 / lmkd_blocked_steps 1 / lmkd_blocked_reason_counts {"no_victim": 1} / lmkd_killed_pids [] / under_min_steps 1 / app usage_kb 700 / free_kb 100`。
- (b) 单组 `bg(low_kb=1000)`、`bg_worker(201, bg, adj 900, anon 900, CACHED)`、`MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)`、`link=GlobalLinkConfig(min_kb=200, low_kb=500, protect_low=True, lmkd=LinkLmkdConfig(min_adj=900))`、free 200、`charge(201, anon 100)` → anon 1000 / free 100；usage 1000 ≤ low 1000 → 供体计划为空、`protected_groups ("bg",)`、`donor_groups ()`、`reclaimed_file_kb 0 / swapped_kb 0`（`memory.low` 拦住了整机回收）→ 但 LMKD 不看 low：`bg_worker` adj 900 ≥ 900 → 击杀释放 1000 → `free 1100`、`zram_used_kb 0`、`under_min_kb 0`、`blocked_reason None`、some 15.0 → 6.0；汇总 `lmkd_kills 1 / lmkd_killed_pids [201] / bg usage_kb 0 / under_min_steps 0`。

**走查 CK：跨组 victim 选择 × `kill_heaviest` 分叉 × `min_adj` 边界 × 同步连杀**

底座：`bg` / `fg` 两组、`bg_a(401, bg, adj 800, anon 100, CACHED)` / `fg_a(402, fg, adj 900, anon 100, CACHED)` / `fg_b(403, fg, adj 900, anon 300, CACHED)` / `fg_top(404, fg, adj 0, anon 0, ACTIVE)`、`zram_limit_kb=0`、`link=GlobalLinkConfig(min_kb=500, low_kb=800, lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=0, kill_heaviest=…))`、free 300、`charge(404, anon 300)`（ts 0）→ free 0、usage bg 100 / fg 700（`step.groups[1].usage_kb == 700`）。

| `kill_heaviest` | 击杀顺序 `(pid, freed_kb, adj)` | 分组 | 末态 |
| --- | --- | --- | --- |
| `True`（默认） | `(403, 300, 900)` → `(402, 100, 900)` → `(401, 100, 800)` | fg, fg, bg | free 500 / `killed_pids [403, 402, 401]` / bg usage 0 / fg usage 300（只剩 `fg_top`） |
| `False` | `(402, 100, 900)` → `(403, 300, 900)` → `(401, 100, 800)` | fg, fg, bg | free 500 / `killed_pids [402, 403, 401]` / bg usage 0 / fg usage 300 |

两变体都：`kill_timeout_ms=0` 允许同一步连杀 3 次；`bg_a` 的 adj 800 == `min_adj` 够格被第 3 个杀；`fg_top` 的 adj 0 不够格且 ACTIVE 留着（fg usage 300）；每次击杀各 relieve 一次 → some `15.0 → 6.0 → 2.4 → 0.96`、full 始终 0.0（每次 observe 后连续 direct 计数 1 < 2 就被 relieve 归零；峰值 15.0）；`blocked_reason None`、`under_min_kb 0`、`lmkd_kills 3`、`lmkd_blocked_steps 0`、OOM 的 `groups.*.killed_pids` 仍为空、`sys_psi_some_avg10 0.96`、`last_lmkd_kill_ts_ms 0`。

**走查 CL：zram 满 + 非线性压缩代价叠加后被 LMKD 击杀（压缩块随 `_kill` 释放）**

底座：走查 BQ 整机单组 `app(compressibility=0.5)`、`app_cache(101, app, adj 500, anon 400, CACHED)`、`MemcgConfig(zram_limit_kb=100, compress_ratio=3.0)`、`link=GlobalLinkConfig(min_kb=100, low_kb=500, zram_compress=_zc(), lmkd=LinkLmkdConfig(min_adj=400, kill_timeout_ms=1000))`、free 600。

| 步 | charge | action | free / zram_used | 换出 / 压缩账 | some / full | LMKD |
| --- | --- | --- | --- | --- | --- | --- |
| 1（ts 0） | `charge(101, anon 300)` → anon 700 | kswapd（free 300） | 350 / 100 | 换出 150（r_eff 1.5、cost 100）；`zram_compress_ms 1.125`、`zram_compress_cost_some 4.5`（线性两键 0.0） | 2.0 + 4.5 = 6.5 / 0.0 | free 350 ≥ min 100 无需兜底：`kills ()`、`blocked_reason None`、`under_min 0` |
| 2（ts 1000） | `charge(101, anon 300)` → anon 850 | direct（free 50） | 1000 / 0 | zram 已满换出 0（`reclaimed_file 0 / swapped 0 / donors ()`） | observe 21.5 → relieve 8.6 / 0.0 | free 50 < 100 → 候选 `app_cache`（adj 500 ≥ 400）→ 击杀释放 `anon 850 + zram 块 100 = 950` → free 1000、zram_used 0；`kills` 1 条（`ts_ms 1000, pid 101, freed_kb 950, reason lmkd_under_min`）、`blocked_reason None`、`under_min 0` |

汇总：`free_kb 1000`、`zram_used_kb 0`、`zram_peak_kb 100`、`global_swapped_kb 150`、`global_zram_compress_ms 1.125`、`global_zram_compress_cost_some 4.5`、`kswapd 1 / direct 1`、`under_min_steps 0`、`lmkd_kills 1`、`lmkd_killed_pids [101]`、`sys_psi_some_avg10 8.6`、峰值 21.5、`groups.app.usage_kb 0`、`killed_pids []`、`groups.app.swapped_kb 0`；被杀成员 `anon / zram / swapped` 全清零。

**`lmkd=None` 对照**：同 CJ(a) 场景不配 `lmkd` → `kills ()`、`blocked_reason None`、`under_min_kb 100`、`some 15.0 / full 0.0`、成员未死；`summary()` 的 `lmkd_kills 0 / lmkd_blocked_steps 0 / lmkd_blocked_reason_counts {} / lmkd_killed_pids []`、`last_lmkd_kill_ts_ms is None`。与 7.28 之前逐字段一致。

**连带同步、测试与基准**

- 连带同步：`GlobalLinkConfig` 新字段加在末尾、`GlobalLinkStep` 新字段带默认值、`summary()` 只追加新键（7.29 时 `GLOBAL_SUMMARY_KEYS` 仍 19 键；7.30 起 21 键，见 4.15），旧测试（走查 AH ~ CG 与 7.26 / 7.27 / 7.28 三个基准）逐字段不变。
- 测试：新建 `tests/test_memcg_global_lmkd.py` 7 例（`test_link_lmkd_config_fields_and_validation` + 走查 CH / CI / CJ / CK / CL + `test_lmkd_none_keeps_old_under_min_behavior`）。
- 基准：新建 `benchmarks/bench_memcg_global_lmkd.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_lmkd_under_min_kill`（走查 CH 单步 500 轮：每轮 free 900 / 击杀 1 个释放 800 / some 6.0 / 峰值 15.0，合计 free 450 000 / freed 400 000 / kills 500 / some 3 000.0 / 峰值合计 7 500.0）；
  `memcg_global_lmkd_cooldown_chain`（走查 CI 三步 100 轮：每轮 kills 2 / blocked 2 / under_min_steps 2 / free 200 / some 14.4 / full 4.8，合计 kills 200 / blocked 200 / under_min 200 / some 1 440.0 / full 480.0 / free 20 000）；
  `memcg_global_lmkd_victim_choice`（走查 CK 两变体 200 轮：每轮 Heavy [403, 402, 401] + Light [402, 403, 401] 共 6 杀 / free 各 500 / some 各 0.96，合计 kills 1 200 / some 384.0 / free 200 000）。

### 4.15 整机联动 what-if 的 LMKD 兜底轴 `link.lmkd.*` 与扁平化 Lmkd 指标（7.30）

7.29 把 LMKD 兜底接进了 `MemcgGlobalLink`（4.14），但 what-if 扫描面还看不到它：`GLOBAL_SUMMARY_KEYS` 停在 7.26 的 19 键，`link.lmkd.*` 也没有轴。7.30 把这条能力点补进 `memcg_global_whatif.py`：**三条 LMKD 轴 + 两个整机标量键 + 两个固定原因列**。

**4.15.1 口径**

- 轴前缀 `LMKD_AXIS_PREFIX = "link.lmkd."`，字段集 `LMKD_FIELDS = frozenset(f.name for f in fields(LinkLmkdConfig))` = `{"min_adj", "kill_timeout_ms", "kill_heaviest"}`（由 dataclass 字段自动推导，加字段自动成轴）；`parse_global_axis` 在 `link.` 分支里先判 `zram_compress.` 再判 `lmkd.`，命中返回 `("lmkd", "", 字段)`；`link.lmkd.bogus` / `link.lmkd.` 报 `未知的 LinkLmkdConfig 轴字段: …（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）`，`link.lmkd`（缺字段）仍落到 `LINK_AXIS_FIELDS` 报 `未知的 GlobalLinkConfig 轴字段`，`lmkd.min_adj`（缺 `link.`）报 `无法识别的轴名`；`canonical_global_axis_name` 把 `kind == "lmkd"` 规范成 `link.lmkd.<字段>`；
- `apply_global_axes`：先按轴分桶（`link_updates / zram_updates / lmkd_updates / group_updates`），`lmkd_updates` 非空时要求基准 `link.lmkd` 非 None（否则 `ValueError("link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）")`），`replace(link.lmkd, **lmkd_updates)` 派生的 `LinkLmkdConfig` 走 `__post_init__` → `validate_link_lmkd_config`（`min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`），frozen `replace` 不改原对象；基准 `lmkd=None` 时网格照旧不杀进程；
- `GLOBAL_SUMMARY_KEYS` 19 → 21：末尾追加 `lmkd_kills`、`lmkd_blocked_steps`（都是整机标量，直接进 `flatten_global_link_summary` 与 `pareto / score`）；`lmkd_blocked_reason_counts` 是字典、`lmkd_killed_pids` 是列表，都不进扁平化——前者由 `flatten_global_link_summary` 摊成固定两列 `lmkd_blocked_reason_counts.kill_timeout` 与 `lmkd_blocked_reason_counts.no_victim`（`LMKD_BLOCKED_REASONS`，未出现的原因记 0、`lmkd=None` 时两列均 0；未来出现未知原因也追加成 `lmkd_blocked_reason_counts.<reason>` 列、不吞数据），后者要看请直接构造 `MemcgGlobalLink` 读 `summary()["lmkd_killed_pids"]`（7.32 起点级明细字段 `lmkd_killed_pids / lmkd_blocked_reason_counts / lmkd_kill_records` 与 `detail_rows()` 已把这两项下沉到点 / 行，见 4.17）；
- 边界（教学简化）：本模块只把 4.14 的单条水位路径接进扫描面——不接 PSI 等级驱动 / `LmkdStrategy` / `oom_group` 整组杀；`memcg_global_cost_benefit` 的预设扫描（4.13）此时**没有**新增 `link.lmkd.*` 映射轴（7.31 起已接三条轴，见 4.16）；`lmkd_kills` 不进 `groups.<组>.killed_pids`（那是组内 OOM 口径）。

**4.15.2 走查 CM ~ CR**

公共底座（同 7.29 走查 CI）：单组 `app`、`v1(101, adj 900, anon 100, CACHED)` / `v2(102, adj 800, anon 100, CACHED)` / `top(103, adj 0, anon 0, ACTIVE)`、`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)`、`GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000))`、`free_kb=200`、steps `(0, charge(103, anon 200)) / (500, []) / (1000, [])`。

| 走查 | 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| CM | `link.lmkd.min_adj [750, 800, 850]` | 750 / 800：`kills 2`、`blocked 2`（kill_timeout 2 / no_victim 0）、`under_min_steps 2`、free 200、some 14.4 / full 4.8、peak 36.0 / 12.0、usage 200、`killed_pids [101, 102]`；850：`kills 1`、`blocked 3`（2 / 1）、`under_min_steps 3`、free 100、some 36.0 / full 12.0、usage 300、`killed_pids [101]` | 750 与 800 完全等价（v2 adj 800 在两个阈值下都够格）；阈值抬到 850 后 v2 永不够格，步 3 冷却解除也只剩 `no_victim` |
| CN | `link.lmkd.kill_heaviest [True, False]`（min 300 / low 500、min_adj 900 / timeout 0、free 500、`charge(304, anon 500)`；l1 301 / l2 302 各 adj 900 anon 100、h 303 adj 900 anon 400、top 304 adj 0 ACTIVE） | True：`kills 1`（pid 303 重 400 先杀，释放 400 → free 400 停）、some 6.0、usage 700、`killed_pids [303]`；False：`kills 3`（301 → 302 → 303 各释放 100 / 100 / 400 → free 600）、relieve ×3 some 15 → 6.0 → 2.4 → 0.96、usage 500、`killed_pids [301, 302, 303]`；两点 blocked 0、under_min 0、peak 15.0、direct 1、protected 0 | 同 adj 下 `kill_heaviest` 决定「一刀砍最肥的」还是「从 pid 最小往下割」：一个 1 杀补满，一个 3 杀补满但 some 被 relieve 压到 0.96（代价是 3 条进程） |
| CO | `link.lmkd.kill_timeout_ms [0, 1000, 2000]`（CI 底座） | 0：step1 连杀 v1 + v2 → free 200 停、step2 / step3 kswapd，kills 2 / blocked 0 / under_min 0 / free 200 / some 6.4 / full 0.0 / direct 1 / kswapd 2 / first_under_min None；1000 = CI：kills 2 / blocked 2 / under_min 2 / free 200 / some 14.4 / full 4.8 / peak 36.0 / 12.0 / first 1；2000：step1 杀 v1 后挡 3 步 `kill_timeout`（0 → 500 → 1000 都 < 2000），kills 1 / blocked 3 / under_min 3 / free 100 / some 36.0 / full 12.0 / usage 300 | 冷却 0 = 同步连杀补满，代价是两步 kswapd 与 some 6.4；冷却越长缺口拖得越久，2000 三步全 blocked、连续 direct 2 次把 full 推到 12.0 |
| CP | `link.lmkd.min_adj [800, 850] × link.lmkd.kill_timeout_ms [0, 1000]` 2×2 | 点序 (800,0) / (800,1000) / (850,0) / (850,1000)：kills `[2, 2, 1, 1]`、blocked `[0, 2, 3, 3]`、kill_timeout `[0, 2, 0, 2]`、no_victim `[0, 0, 3, 1]`、under_min `[0, 2, 3, 3]`、free `[200, 200, 100, 100]`、some `[6.4, 14.4, 36.0, 36.0]`、full `[0.0, 4.8, 12.0, 12.0]`、peak some `[15.0, 36.0, 36.0, 36.0]`、usage `[200, 200, 300, 300]` | 交互：`(850, 0)` 是「无冷却但没候选」→ no_victim 3；`(850, 1000)` 是「冷却挡两步 + 步 3 no_victim」→ 2 / 1；`marginal("link.lmkd.min_adj", "lmkd_kills") = {800: 2.0, 850: 1.0}`、`marginal("link.lmkd.kill_timeout_ms", "sys_psi_some_avg10") = {0: 21.2, 1000: 25.2}`；`pivot(min_adj, kill_timeout_ms, "lmkd_blocked_reason_counts.kill_timeout") = {(800,0): 0.0, (800,1000): 2.0, (850,0): 0.0, (850,1000): 2.0}`；`pareto(("lmkd_kills", "lmkd_blocked_steps", "under_min_steps", "sys_psi_some_avg10", "sys_psi_peak_some_avg10")) == [点 0, 点 2]`（点 1 被点 0 支配；点 3 与点 2 指标向量相同只留先出现的）；`score({"lmkd_blocked_steps": 1.0, "lmkd_blocked_reason_counts.kill_timeout": 1.0})` 顺序 `[点 0 0.0, 点 2 1.0, 点 1 1.666667, 点 3 2.0]`；`find({"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000}) is 点 3`；只给 `min_adj=850` 报 `… 匹配到 2 个点，请补全其余轴: link.lmkd.kill_timeout_ms` |
| CQ | 扁平化与默认值 | (a) CI 底座直接跑：`summary()` 里 `lmkd_killed_pids [101, 102]`、`lmkd_blocked_reason_counts {"kill_timeout": 2}`，`flatten_global_link_summary` 后 `lmkd_kills 2 / lmkd_blocked_steps 2 / .kill_timeout 2 / .no_victim 0`，且 `lmkd_blocked_reason_counts`、`lmkd_killed_pids` 不在 flat 里；未知原因 `oom_group` 也摊成列；(b) 基准 `lmkd=None` 扫 `link.low_kb [500]`：四列全 0，且 3 步连续 direct → some 45.0 / full 24.0 / under_min_steps 3 / usage 400；(c) 基准 `lmkd` 配好扫 `link.low_kb [500]`：`values("lmkd_kills") == [2]`、reason 列 2 / 0、some 14.4 | 非 lmkd 轴也带着基准 lmkd 口径进扁平化；`lmkd=None` 是零值基线（旧网格逐字段不变） |
| CR | 校验与护栏 | 基准 lmkd=None 扫 `{"link.lmkd.min_adj": [900]}` → `参数组合 {link.lmkd.min_adj=900} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`、`__cause__` 是 ValueError；`min_adj=-1 / 1001` → `… 非法: min_adj 必须在 [0, 1000] 之间`；`kill_timeout_ms=-1` → `… 非法: kill_timeout_ms 不能为负`；`kill_heaviest=1` → `… 非法: kill_heaviest 必须是 bool`；`max_points=2` 扫 3 × 2 → `参数网格共 6 个点，超过 max_points=2`；边界合法值 `min_adj [0, 1000]`：0 与 800 同口径（kills 2 / some 14.4 / full 4.8 / usage 200），1000 没候选（kills 0 / no_victim 3 / under_min 3 / free 0 / some 45.0 / full 24.0 / usage 400） | 三条轴的非法值全部被 `LinkLmkdConfig` 构造期拦下并包成 `参数组合 … 非法`；`min_adj=0` 时 adj 优先于 rss（top 的 rss 再大也排在 v1 / v2 后面） |

**连带同步、测试与基准**

- 连带同步：`memcg_global_whatif` 的 `GLOBAL_SUMMARY_KEYS` 19 → 21（追加 `lmkd_kills / lmkd_blocked_steps` 在末尾）、新常量 `LMKD_AXIS_PREFIX / LMKD_FIELDS / LMKD_BLOCKED_REASONS`、`flatten_global_link_summary` 增两列 + 未知原因列；`tests/test_memcg_global_whatif.py` 的 19 键集合断言同步加两键（docstring 19 键 → 21 键）；`memcg_global.py` 本模块无改动（7.29 已就位）；`memcg_global_cost_benefit` 当时未加 `link.lmkd.*` 轴（7.31 已加，见 4.16）。
- 测试：新建 `tests/test_memcg_global_lmkd_whatif.py` 7 例（`test_parse_global_axis_lmkd_fields_and_validation` + 走查 CM / CN / CO / CP / CQ / CR）。
- 基准：新建 `benchmarks/bench_memcg_global_lmkd_whatif.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_lmkd_whatif_min_adj`（走查 CM 3 点网格 150 轮：每轮 kills 合计 5 / blocked 7 / under_min 7 / free 合计 500 / some 合计 64.8，合计 kills 750 / blocked 1 050 / under_min 1 050 / free 75 000 / some 9 720.0）；
  `memcg_global_lmkd_whatif_kill_heaviest`（走查 CN 2 点网格 200 轮：每轮 kills 合计 4 / free 合计 1 000 / some 合计 6.96 / peak 合计 30.0，合计 kills 800 / free 200 000 / some 1 392.0 / peak 6 000.0）；
  `memcg_global_lmkd_whatif_mixed_queries`（走查 CP 2×2 网格 + 查询层 100 轮：每轮 kills 6 / blocked 8 / under_min 8 / some 92.8 + marginal / pivot / pareto / score / find / rows，合计 kills 600 / blocked 800 / under_min 800 / some 9 280.0）。

### 4.16 整机联动代价-收益预设扫描接入 LMKD 兜底轴 `link.lmkd.*`（7.31）

7.30 把 `link.lmkd.min_adj / kill_timeout_ms / kill_heaviest` 接进了 `memcg_global_whatif`（4.15），但代价-收益预设扫描 `memcg_global_cost_benefit`（4.13）仍只能扫水位与代价系数轴，看不到 LMKD 兜底。7.31 把三条 LMKD 轴接进 `run_memcg_global_cost_benefit_scan`：行多 7 个字段（LMKD 账本 4 个 + 快照 3 个），`OPTIONAL_AXES` 6 → 9，`PARETO_METRICS` 与 `GLOBAL_SUMMARY_KEYS` 不变。

**4.16.1 口径**

- 常量与轴名：`LMKD_MIN_ADJ_AXIS == "link.lmkd.min_adj"`、`LMKD_KILL_TIMEOUT_AXIS == "link.lmkd.kill_timeout_ms"`、`LMKD_KILL_HEAVIEST_AXIS == "link.lmkd.kill_heaviest"`（与 4.15 `memcg_global_whatif` 同名，扫描层直接复用 `parse_global_axis / apply_global_axes`，换出的 `LinkLmkdConfig` 走 `validate_link_lmkd_config`，非法取值文案同 4.15.1：`min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`）；扫描层只校验空序列（`lmkd_min_adj 不能为空` / `lmkd_kill_timeout_ms 不能为空` / `lmkd_kill_heaviest 不能为空`），基准 `link.lmkd is None` 的守卫**不提前做**，由网格第 1 个点 `apply_global_axes` 抛 `link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）` 再被 `run_memcg_global_grid` 包成 `参数组合 {link.low_kb=500, link.protect_low=True, link.lmkd.min_adj=900} 非法: …`（`__cause__` 保留原始 ValueError）；`max_points` 护栏同 4.13（`参数网格共 8 个点，超过 max_points=6`）；
- 轴序固定：`link.low_kb → link.protect_low → [compress_ms_per_mb] → [swap_cost_some_per_mb] → [link.zram_compress.* 3 条] → [group.<组>.compressibility] → [link.lmkd.min_adj] → [link.lmkd.kill_timeout_ms] → [link.lmkd.kill_heaviest]`（三条 LMKD 轴追加在 `group.<组>` 之后）；
- 行 `MemcgGlobalCostBenefitRow` 末尾追加 7 个带默认值的字段（旧位置参数兼容）：LMKD 账本 `lmkd_kills / lmkd_blocked_steps / lmkd_blocked_kill_timeout / lmkd_blocked_no_victim`（取自该点扁平化 summary 的 `lmkd_kills / lmkd_blocked_steps` 与 `lmkd_blocked_reason_counts.kill_timeout / .no_victim`，未配 `link.lmkd` 时四键全 0；满足 `lmkd_blocked_steps == lmkd_blocked_kill_timeout + lmkd_blocked_no_victim`）与快照 `lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`（基准 `link.lmkd is None` → 三个 None；配了没扫该轴 → 取基准 lmkd 的值）；`_row_summary` 加上 4 个 LMKD 指标（`pareto / score` 可读），`_row_view.params` 带 3 个快照（`report.find` 按快照匹配、`grid.rows` 输出含它们）；
- 报告层：`MemcgGlobalCostBenefitReport` 末尾追加 `lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`（元组，未扫为 `()`），`find(low_kb, protect_low, *, …, lmkd_min_adj=None, lmkd_kill_timeout_ms=None, lmkd_kill_heaviest=None)`；`OPTIONAL_AXES` 6 → 9（末尾追加三条 LMKD 轴），多行匹配时「请补全其余轴: …」按 `OPTIONAL_AXES` 顺序提示（如只给 `min_adj` → `请补全其余轴: lmkd_kill_timeout_ms`）；
- `PARETO_METRICS` 仍 6 键（`under_min_peak_kb / compress_ms / swap_cost_some / zram_peak_kb / zram_compress_ms / zram_compress_cost_some`），默认前沿口径与 7.27 / 4.12 / 4.13 一致（3 个旧测试对 6 元组的精确断言零改动即过）；LMKD 四键要用前沿 / 评分时显式传 `metrics=` / `weights=`（如 `pareto(("lmkd_kills", "lmkd_blocked_steps", "under_min_steps", "sys_psi_some_avg10", "sys_psi_peak_some_avg10"))`）；
- 边界（与 4.14 / 4.15 一致）：只接「整机回收 / 换出后 `free < min`」的单条水位路径——不接 PSI 等级驱动 / `LmkdStrategy` / `oom_group` 整组杀；`lmkd_kills` 不进 `groups.<组>.killed_pids`；行只保留 `kill_timeout / no_victim` 两列原因（`LMKD_BLOCKED_REASONS`），未知原因不进行字段（要看全量请看 `grid` 的 `lmkd_blocked_reason_counts.<reason>` 列；7.32 起点级明细字段 `lmkd_blocked_reason_counts` 原字典 / `lmkd_killed_pids` / `lmkd_kill_records` 与 `detail_rows()` 也承载全量，见 4.17）。

**4.16.2 走查 CS ~ CX**

公共底座（同 7.29 走查 CI / 7.30 走查 CO ~ CP）：单组 `app`、`v1(101, adj 900, anon 100, CACHED)` / `v2(102, adj 800, anon 100, CACHED)` / `top(103, adj 0, anon 0, ACTIVE)`、`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)`、`GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True))`、`free_kb=200`、steps `(0, charge(103, anon 200)) / (500, []) / (1000, [])`。CN 底座（同 7.30 走查 CN）：`l1(301, adj 900, anon 100)` / `l2(302, adj 900, anon 100)` / `h(303, adj 900, anon 400)` / `top(304, adj 0, ACTIVE)`、一步 `(0, charge(304, anon 500))`、`GlobalLinkConfig(min_kb=300, low_kb=500, lmkd=LinkLmkdConfig(min_adj=900, kill_timeout_ms=0, kill_heaviest=True))`、`free_kb=500`。

| 走查 | 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| CS | 默认扫描 `link.low_kb (500,) × link.protect_low (True,)`（CI 底座，不扫 LMKD 轴）与 `link.lmkd=None` 对照 | 配了 lmkd：1 行，报告三轴属性均 `()`、快照 `(800, 1000, True)`、`lmkd_kills 2 / blocked 2（kill_timeout 2 + no_victim 0）`、`free_floor 100 / under_min_steps 2 / under_min_peak 100`、`protected_steps_total 0 / reclaimed_file 0 / swapped 0 / compress_ms 0.0 / swap_cost_some 0.0 / zram_peak 0 / donor 0`、some 14.4 / full 4.8、峰值 36.0 / 12.0；`lmkd=None`：快照 `(None, None, None)`、四键全 0、`free_floor 0 / under_min_steps 3 / under_min_peak 200`、some 45.0 / full 24.0、峰值 45.0 / 24.0 | 配了没扫 → 快照取 base `link.lmkd`；`lmkd=None` 是零值基线（旧网格逐字段不变） |
| CT | CI 底座 `lmkd_kill_timeout_ms [0, 1000, 2000]` | 3 轴（`link.low_kb / link.protect_low / link.lmkd.kill_timeout_ms`）；快照 timeout `[0, 1000, 2000]`、min_adj 全 800、heaviest 全 True；kills `[2, 2, 1]`、blocked `[0, 2, 3]`（kill_timeout `[0, 2, 3]` / no_victim 全 0）、under_min_steps `[0, 2, 3]`、under_min_peak `[0, 100, 100]`、free_floor `[200, 100, 100]`、some `[6.4, 14.4, 36.0]`、full `[0.0, 4.8, 12.0]`、峰值 some `[15.0, 36.0, 36.0]` / full `[0.0, 12.0, 12.0]`；`pareto()`（默认 6 键）`== [timeout 0 行]`、`pareto(("under_min_peak_kb", "lmkd_kills", "lmkd_blocked_steps")) == [timeout 0 行, timeout 2000 行]`；`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})` 顺序 `[timeout 0 行 1.0, timeout 2000 行 1.0, timeout 1000 行 1.666667]`；`find(500, True, lmkd_kill_timeout_ms=2000) is timeout 2000 行` | 冷却 0：步 1 连杀 v1 + v2 补满、后两步 kswapd（some 2.4 → 4.4 → 6.4）；1000 = 7.29 走查 CI；2000：只杀 v1、三步全 `kill_timeout`、连续 direct 2 次把 full 推到 12.0 |
| CU | CI 底座 `lmkd_min_adj [800, 850] × lmkd_kill_timeout_ms [0, 1000]` 2×2 | 4 轴；点序 (800,0) / (800,1000) / (850,0) / (850,1000)；快照 `(min_adj, timeout)` 按点、heaviest 全 True；kills `[2, 2, 1, 1]`、blocked `[0, 2, 3, 3]`（kill_timeout `[0, 2, 0, 2]` + no_victim `[0, 0, 3, 1]`）、under_min_steps `[0, 2, 3, 3]`、under_min_peak `[0, 100, 100, 100]`、free_floor `[200, 100, 100, 100]`、some `[6.4, 14.4, 36.0, 36.0]`、full `[0.0, 4.8, 12.0, 12.0]`、峰值 some `[15.0, 36.0, 36.0, 36.0]` / full `[0.0, 12.0, 12.0, 12.0]` | 与 7.30 CP 同点序同数值（7.30 是 what-if 扁平化，这里是代价-收益账本）；`pareto(("lmkd_kills", "lmkd_blocked_steps", "under_min_steps", "sys_psi_some_avg10", "sys_psi_peak_some_avg10")) == [(800,0), (850,0)]`；(850,0) 是「无冷却但没候选」→ 3 步 no_victim、some 36.0 / full 12.0；(850,1000) 冷却挡两步 + 步 3 退化为 no_victim → kill_timeout 2 / no_victim 1；`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.5})` 顺序 `[(800,0) 1.0, (850,0) 1.5, (850,1000) 1.5, (800,1000) 2.0]`；`score({"lmkd_blocked_kill_timeout": 1.0})` 顺序 `[(800,0) 0.0, (850,0) 0.0, (800,1000) 1.0, (850,1000) 1.0]`；`find(500, True, lmkd_min_adj=850, lmkd_kill_timeout_ms=0) is (850,0) 行`；只给 `lmkd_min_adj=800` 报 `参数 {'low_kb': 500, 'protect_low': True, 'lmkd_min_adj': 800} 匹配到 2 行，请补全其余轴: lmkd_kill_timeout_ms`；`find(..., lmkd_min_adj=999, lmkd_kill_timeout_ms=0)` → `KeyError`；`grid.marginal("link.lmkd.min_adj", "lmkd_kills") == {800: 2.0, 850: 1.0}`、`grid.pivot("link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "lmkd_kills") == {(800,0): 2.0, (800,1000): 2.0, (850,0): 1.0, (850,1000): 1.0}`、`values("lmkd_kills") == [2, 2, 1, 1]`、`values("lmkd_blocked_reason_counts.no_victim") == [0, 0, 3, 1]` |
| CV | CN 底座 `lmkd_kill_heaviest [True, False]` | 3 轴（`link.low_kb / link.protect_low / link.lmkd.kill_heaviest`）；快照 heaviest `[True, False]`、min_adj 全 900、timeout 全 0；kills `[1, 3]`、blocked `[0, 0]`、under_min 全 0、free_floor `[400, 600]`、some `[6.0, 0.96]`、full 全 0.0、峰值 some 全 15.0 / full 全 0.0；`pareto()` `== [True 行]`、`pareto(("lmkd_kills", "sys_psi_some_avg10")) == [True 行, False 行]`；`find(500, True, lmkd_kill_heaviest=True/False)` 各命中对应行 | True 一刀杀最重的 h(303) 释放 400 → free 400；False 按 pid 升序 301 → 302 → 303 连杀 3 个释放 600、relieve ×3 some 15.0 → 6.0 → 2.4 → 0.96；少杀 vs 末态 some 低两端都留在前沿 |
| CW | CN 底座 `lmkd_min_adj [800, 900, 950]` + 单值 `lmkd_kill_timeout_ms=(0,)` + `lmkd_kill_heaviest=(True,)` | 5 轴 `link.low_kb / link.protect_low / link.lmkd.min_adj / link.lmkd.kill_timeout_ms / link.lmkd.kill_heaviest`；快照 min_adj `[800, 900, 950]`、timeout 全 0、heaviest 全 True；kills `[1, 1, 0]`、blocked `[0, 0, 1]`（kill_timeout 全 0 / no_victim `[0, 0, 1]`）、under_min_steps `[0, 0, 1]`、under_min_peak `[0, 0, 300]`、free_floor `[400, 400, 0]`、some `[6.0, 6.0, 15.0]`、full 全 0.0、峰值 some 全 15.0 / full 全 0.0；`pareto()` `== [800 行]`、`pareto(("lmkd_kills", "lmkd_blocked_steps", "under_min_peak_kb")) == [800 行, 950 行]`；`find(500, True, lmkd_min_adj=950, lmkd_kill_timeout_ms=0, lmkd_kill_heaviest=True) is 950 行` | 800 与 900 等价（候选都是 adj 900 的 l1 / l2 / h）；950 没候选 → 一步 `no_victim`、缺口 300、free 0；三轴都扫时轴序按 `min_adj → kill_timeout_ms → kill_heaviest` |
| CX | 校验与护栏 | 空轴三参数各报 `<名> 不能为空`；基准 `lmkd=None` 扫三轴各报 `参数组合 {link.low_kb=500, link.protect_low=True, link.lmkd.min_adj=900} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`（`kill_timeout_ms=0` / `kill_heaviest=False` 同形，`__cause__` 为同文案 ValueError）；CI 基准扫非法值 `min_adj=1001` / `-1` → `… 非法: min_adj 必须在 [0, 1000] 之间`、`kill_timeout_ms=-1` → `… 非法: kill_timeout_ms 不能为负`、`kill_heaviest=1` → `… 非法: kill_heaviest 必须是 bool`；2×2×2 = 8 点 `max_points=6` → `参数网格共 8 个点，超过 max_points=6`；边界合法值 `lmkd_min_adj [0, 1000]`：0 与 800 同口径（kills 2 / blocked 2 / under_min_steps 2 / some 14.4 / full 4.8 / 峰值 36.0 / 12.0），1000 没候选（kills 0 / no_victim 3 / under_min_steps 3 / under_min_peak 200 / free_floor 0 / some 45.0 / full 24.0 / 峰值 45.0 / 24.0） | 三类非法值被 `validate_link_lmkd_config` 拦下并包成 `参数组合 … 非法`；`min_adj=0` 时 adj 优先于 rss（top 的 adj 0 排在 v1 / v2 后面）；`lmkd=None` 的守卫由网格首个点给出并保留 `__cause__` |

**连带同步、测试与基准**

- 连带同步：`memcg_global_cost_benefit.py` 新常量 `LMKD_MIN_ADJ_AXIS / LMKD_KILL_TIMEOUT_AXIS / LMKD_KILL_HEAVIEST_AXIS`、`OPTIONAL_AXES` 6 → 9、`MemcgGlobalCostBenefitRow` 末尾 7 个默认字段、`_row_summary` 加 4 个 LMKD 指标、`_row_view.params` 加 3 个快照、`MemcgGlobalCostBenefitReport` 末尾 3 个属性、`find` 加 3 个关键字、`run_memcg_global_cost_benefit_scan` 加 3 个关键字参数（空序列 → `<名> 不能为空`，轴序追加在 `group.<组>.compressibility` 之后）；`PARETO_METRICS` 仍 6 键、`GLOBAL_SUMMARY_KEYS` 仍 21 键，`memcg_global.py` / `memcg_global_whatif.py` / `zram_compress.py` 零改动；旧测试 `tests/test_memcg_global_cost_benefit.py` 与 `tests/test_memcg_global_cost_benefit_zram_axes.py` 的 `OPTIONAL_AXES` 断言 6 → 9 条（`PARETO_METRICS` 6 元组断言不动），其余旧测试与旧基准零改动。
- 测试：新建 `tests/test_memcg_global_cost_benefit_lmkd_axes.py` 7 例（`test_lmkd_axis_constants_and_canonical_names` + 走查 CS / CT / CU / CV / CW / CX）。
- 基准：新建 `benchmarks/bench_memcg_global_cost_benefit_lmkd_axes.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_cost_benefit_lmkd_timeout`（走查 CT 3 点网格 100 轮：每轮 kills 5 / blocked 5 / under_min_steps 5 / under_min_peak 200 / free_floor 400 / some 56.8 / full 16.8 / 峰值 some 87.0 / 峰值 full 24.0 + 默认前沿 1 点 / 3 指标前沿 2 点 / find，合计 kills 500 / blocked 500 / under_min_steps 500 / under_min_peak 20 000 / free_floor 40 000 / some 5 680.0 / full 1 680.0 / 峰值 some 8 700.0 / 峰值 full 2 400.0）；
  `memcg_global_cost_benefit_lmkd_mixed`（走查 CU 2×2 网格 + 查询层 80 轮：每轮 kills 6 / blocked 8 / kill_timeout 4 / no_victim 4 / under_min_steps 8 / some 92.8 / 峰值 some 123.0 / free_floor 500 / score(-1) 2.0 + 5 指标前沿 / marginal / pivot / find，合计 kills 480 / blocked 640 / kill_timeout 320 / no_victim 320 / under_min_steps 640 / some 7 424.0 / 峰值 some 9 840.0 / free_floor 40 000 / score(-1) 合计 160.0）；
  `memcg_global_cost_benefit_lmkd_heaviest`（走查 CW / CV 6 点网格 60 轮：每轮 kills 8 / blocked 2 / no_victim 2 / under_min_steps 2 / under_min_peak 600 / free_floor 2 000 / some 43.92 / 峰值 some 90.0 + 默认前沿 1 点 / 4 指标前沿 3 点 / find，合计 kills 480 / blocked 120 / no_victim 120 / under_min_steps 120 / under_min_peak 36 000 / free_floor 120 000 / some 2 635.2 / 峰值 some 5 400.0）。

### 4.17 整机联动 LMKD 击杀明细下沉到点级 / 行级输出（7.32）

7.31 把 `link.lmkd.*` 三条轴接进代价-收益预设扫描（4.16），但 `lmkd_killed_pids`（pid 列表）与 `lmkd_blocked_reason_counts`（原因原字典）仍只在 `MemcgGlobalLink.summary()` 里，what-if 点 `MemcgGlobalWhatIfPoint` 与代价-收益行 `MemcgGlobalCostBenefitRow` 都看不到「到底杀了哪些 pid、每个阻断原因各几次、每次击杀发生在哪一步 / 释放多少」。7.32 不动扁平化口径（`summary` / `_row_summary` / `pareto` / `score` 只放标量），把非标量明细做成**点级 / 行级带默认值的字段**，再补 `detail_rows()` 明细表输出与访问器（闭合 7.30 / 7.31 报告遗留「`lmkd_killed_pids` / 原因原字典不进扁平化与行」）。

**4.17.1 口径**

- `memcg_global_whatif.py`：
  - 常量 `LMKD_DETAIL_KEYS = ("lmkd_killed_pids", "lmkd_blocked_reason_counts", "lmkd_kill_records")`（点级 3 个明细字段名）；
  - `MemcgGlobalWhatIfPoint` 末尾追加 3 个带默认值的字段（旧位置参数 `(params, summary, under_min_steps)` 兼容）：`lmkd_killed_pids: Tuple[int, ...] = ()`（按击杀顺序的 pid，来自该点 `summary()["lmkd_killed_pids"]` 列表元组化）；`lmkd_blocked_reason_counts: Dict[str, int] = field(default_factory=dict)`（原因 → 次数**原字典**，只含真实出现过的原因、不补 0；与扁平化固定两列 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 不同：`summary` 缺省补 0、原字典缺省就没有该键）；`lmkd_kill_records: Tuple[GlobalLinkKill, ...] = ()`（该点全部 `GlobalLinkKill` 记录按步序 + 击杀序的元组，每条含 `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`，取 `history[*].kills` 展平）；`lmkd=None` 或没杀没被挡时恒 `()` / `{}` / `()`；
  - 模块级 `kill_record_dict(kill: GlobalLinkKill) -> Dict[str, Any]`：键序固定 `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`（`reason` 恒 `lmkd_under_min`），供明细表输出可 JSON 化的记录；
  - `MemcgGlobalWhatIfResult` 新增 4 个方法：`killed_pids(params)` / `blocked_reason_counts(params)`（返回 **dict 副本**）/ `kill_records(params)`（返回元组本身），三者都委托 `find(params)`（可只给部分轴；报错同 `find`：未知轴 `ValueError("未知轴 ...")`、无匹配 `KeyError("没有参数组合 ... 对应的点")`、多匹配 `ValueError("参数 ... 匹配到 n 个点，请补全其余轴: ...")`）；`detail_rows()` 按 `points` 顺序把每点展开成 `{**point.params, "lmkd_kills", "lmkd_killed_pids"（list 副本）, "lmkd_blocked_reason_counts"（dict 副本）, "lmkd_kill_records"（`kill_record_dict` 列表）}`（行键顺序固定 = 点参数 → `lmkd_kills` → `lmkd_killed_pids` → `lmkd_blocked_reason_counts` → `lmkd_kill_records`），返回的都是副本，改返回值不影响 `points`；与只出标量指标的 `rows(metrics)` 互补、互不混入；
- `memcg_global_cost_benefit.py`：
  - `MemcgGlobalCostBenefitRow` 末尾追加 3 个同名带默认值字段（旧 16 个必填位置参数 + 7.31 的默认字段全部兼容）：`lmkd_killed_pids: Tuple[int, ...] = ()` / `lmkd_blocked_reason_counts: Dict[str, int] = field(default_factory=dict)` / `lmkd_kill_records: Tuple[GlobalLinkKill, ...] = ()`（`_row_from_point` 直接取同名 what-if 点；未配 `link.lmkd` 或没杀没被挡 → `()` / `{}` / `()`）；
  - `_row_summary` 仍 21 键、`PARETO_METRICS` 仍 6 键、`OPTIONAL_AXES` 仍 9 条——明细字段**不进** `_row_summary`，当 `pareto / score` 指标会报 `未知的 MemcgGlobalCostBenefitRow 指标 'lmkd_killed_pids'`（`lmkd_blocked_reason_counts` / `lmkd_kill_records` 同形）；`grid` 层同样拿得到 `values("lmkd_killed_pids")` → `未知指标 'lmkd_killed_pids'（可用扁平化 summary 字段、first_under_min_step）`；
  - `MemcgGlobalCostBenefitReport.detail_rows()`：按 `rows` 顺序每行 = `_row_view(row).params`（11 键：`low_kb / protect_low / compress_ms_per_mb / swap_cost_some_per_mb / zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms / group_compressibility / lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`）+ `lmkd_kills / lmkd_blocked_steps / lmkd_killed_pids（list 副本）/ lmkd_blocked_reason_counts（dict 副本）/ lmkd_kill_records（kill_record_dict 列表）` = **16 键**，全副本；
- 连带：`memcg_global.py` / `zram_compress.py` / 7.29 ~ 7.31 的既有字段与 `summary()` 键零改动；`summary()` 的 `lmkd_killed_pids` 仍是列表、`lmkd_blocked_reason_counts` 仍是原字典（点级 / 行级只是复制 / 元组化，不是新口径）；`GLOBAL_SUMMARY_KEYS` 仍 21、`_row_summary` 仍 21；
- 边界（与 4.14 ~ 4.16 一致）：只把「整机回收后 `free < min` 的水位路径」的 LMKD 击杀明细下沉——不接 PSI 等级驱动 / `LmkdStrategy` / `oom_group` 整组杀；LMKD 击杀仍不进 `groups.<组>.killed_pids` / `memory.events.oom` / 组 `memory.pressure` / `step.groups`。

**4.17.2 走查 CY ~ DE**

公共底座（同 7.29 走查 CI / 7.31 走查 CS ~ CT）：单组 `app`、`v1(101, adj 900, anon 100, CACHED)` / `v2(102, adj 800, anon 100, CACHED)` / `top(103, adj 0, anon 0, ACTIVE)`、`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)`、`GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True))`、`free_kb=200`、steps `(0, charge(103, anon 200)) / (500, []) / (1000, [])`。CN 底座（同 7.30 走查 CN）：`l1(301, adj 900, anon 100)` / `l2(302, adj 900, anon 100)` / `h(303, adj 900, anon 400)` / `top(304, adj 0, ACTIVE)`、一步 `(0, charge(304, anon 500))`、`GlobalLinkConfig(min_kb=300, low_kb=500, lmkd=LinkLmkdConfig(min_adj=900, kill_timeout_ms=0, kill_heaviest=True))`、`free_kb=500`。

| 走查 | 对象 / 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| CY | what-if：CI 底座 `link.lmkd.min_adj [800, 850]` | 点 800：`lmkd_killed_pids (101, 102)`、`lmkd_blocked_reason_counts {"kill_timeout": 2}`、`lmkd_kill_records (GlobalLinkKill(0, app, 101, v1, 900, 100, lmkd_under_min), GlobalLinkKill(1000, app, 102, v2, 800, 100, lmkd_under_min))`；点 850：`(101,)`、`{"kill_timeout": 2, "no_victim": 1}`、1 条记录（ts 0）；`summary` 仍只有标量键（`lmkd_kills 2 / 1`、`.kill_timeout 2`、`.no_victim 0 / 1`，3 个明细键都不在 `summary`）；访问器 `killed_pids(min_adj=800) == (101, 102)`、`kill_records(min_adj=800) is points[0].lmkd_kill_records`、`blocked_reason_counts` 返回副本（改返回值不改点） | 点级明细 = `MemcgGlobalLink.summary()` 里的 pid 列表 / 原字典 + 逐步 `kills` 展平；与 7.30 走查 CM 的标量口径（kills 2 / 1、blocked 2 / 3）对齐 |
| CZ | what-if：CN 底座 `link.lmkd.kill_heaviest [True, False]` | True：`pids (303,)`、1 条记录 `GlobalLinkKill(0, app, 303, h, 900, 400)`、原字典 `{}`、记录释放合计 400；False：`pids (301, 302, 303)`、3 条记录 `l1 / l2 / h` 各 ts 0、释放 100 / 100 / 400、合计 600、原字典 `{}`；`kill_record_dict(records[0]) == {"ts_ms": 0, "group": "app", "pid": 303, "name": "h", "oom_score_adj": 900, "freed_kb": 400, "reason": "lmkd_under_min"}` 且键序 = `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`；`detail_rows()` 的 `lmkd_kill_records` 就是 `kill_record_dict` 列表 | 同 adj 900 下 True 一刀砍最重的、False 按 pid 升序连杀 3 个；记录顺序 = pid 元组顺序 = 击杀顺序；释放合计与 7.30 走查 CN 的 free 终值（400 / 600）一致 |
| DA | what-if：CI 底座 `link.lmkd.kill_timeout_ms [0, 1000, 2000]` | 冷却 0：`pids (101, 102)`、记录 `ts [0, 0]`、原字典 `{}`；1000：`pids (101, 102)`、`ts [0, 1000]`、`{"kill_timeout": 2}`；2000：`pids (101,)`、`ts [0]`、`{"kill_timeout": 3}`；标量 `kills [2, 2, 1]`、`blocked [0, 2, 3]`、kill_timeout `[0, 2, 3]`、no_victim 全 0；`detail_rows()` 行的 `lmkd_killed_pids` / 原字典 / 记录数一致 | 冷却 0 时同一步（ts 0）同步连杀两条记录 `ts_ms` 都是 0；1000 = CI 底座跨步杀（ts 0 → 1000）；2000 三步全被冷却挡住只杀 v1 —— 击杀记录的时间戳就是冷却模拟的直接证据 |
| DB | what-if：`detail_rows()` 行键 / 行序 / 互补 / 副本隔离（CY 网格） | 2 行、每行键序 `link.lmkd.min_adj → lmkd_kills → lmkd_killed_pids → lmkd_blocked_reason_counts → lmkd_kill_records`；行 0 = `{min_adj: 800, lmkd_kills: 2, lmkd_killed_pids: [101, 102], lmkd_blocked_reason_counts: {"kill_timeout": 2}, lmkd_kill_records: [ts 0 的 101, ts 1000 的 102]}`、行 1 = `{min_adj: 850, lmkd_kills: 1, lmkd_killed_pids: [101], lmkd_blocked_reason_counts: {"kill_timeout": 2, "no_victim": 1}, 1 条记录}`；`rows(["lmkd_kills", "lmkd_blocked_steps"]) == [{800: 2, 2}, {850: 1, 3}]`（不含明细键）；改 `detail_rows()` 返回的 list / dict / 记录字典 / 行列表后重新调用仍等于快照、`points` 字段不变 | `detail_rows()` 与 `rows(metrics)` 互补：前者出非标量明细（全副本、可安全改），后者只出扁平化标量（喂 `pareto / score`）；点字段是元组 / dict（pid 与记录不可变） |
| DC | 代价-收益：CI 底座 `low_kb (500,) × protect_low (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`（= 7.31 走查 CT） | 3 行：`pids [(101, 102), (101, 102), (101,)]`、原字典 `[{}, {"kill_timeout": 2}, {"kill_timeout": 3}]`、`lmkd_kill_records` 与 `grid.points` 同名点一致、`ts [[0, 0], [0, 1000], [0]]`；`pareto(("lmkd_killed_pids",))` / `pareto(("lmkd_kill_records",))` / `score({"lmkd_blocked_reason_counts": 1.0})` 各报 `未知的 MemcgGlobalCostBenefitRow 指标 '…'`；默认 `pareto() == [row0]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})` 顺序 `[0 行 1.0, 2000 行 1.0, 1000 行 1.666667]` 不变；`report.detail_rows()` 3 行 × 16 键（参数快照 11 + 明细 5）、`lmkd_min_adj 800 / lmkd_kill_heaviest True` 每行都在；改返回值不影响 `rows` / `grid` | 行级明细 = 点级明细的镜像；7.31 的账本 / 快照 / 前沿 / 评分 / `find` 逐字段不变（向后兼容） |
| DD | `link.lmkd=None` 零值基线（代价-收益侧 + what-if 侧）与旧参数 / 默认值兼容 | 代价-收益侧 `link=GlobalLinkConfig(min_kb=200, low_kb=500)`：1 行，`lmkd_kills 0 / blocked 0`、`free_floor 0 / under_min_steps 3 / under_min_peak 200`、some 45.0 / full 24.0（= 7.31 CS 的 lmkd=None 基线），`lmkd_killed_pids ()` / 原字典 `{}` / 记录 `()`，`detail_rows()[0]` 11 个参数快照（lmkd 三轴 None）+ `lmkd_kills 0 / lmkd_blocked_steps 0 / pids [] / {} / []`；what-if 侧 `link.lmkd=None` 扫 `link.low_kb [500]`：点级空明细、`detail_rows() == [{"link.low_kb": 500, "lmkd_kills": 0, "lmkd_killed_pids": [], "lmkd_blocked_reason_counts": {}, "lmkd_kill_records": []}]`、some 45.0 / full 24.0；旧 16 个位置参数构造 `MemcgGlobalCostBenefitRow` → 新字段默认空（`default_factory` 互不共享：改一个实例的默认字典不影响新实例）；`MemcgGlobalWhatIfPoint(params=…, summary=…)` → `under_min_steps ()`、三明细默认空、`first_under_min_step None` | `lmkd=None` 时明细三字段与 `detail_rows` 全空（零值基线）；旧构造方式与旧断言零改动通过 |
| DE | 校验与报错路径 | `values("lmkd_killed_pids")` / `values("lmkd_blocked_reason_counts")` / `values("lmkd_kill_records")` / `best("lmkd_killed_pids")` 各报 `未知指标 '…'（可用扁平化 summary 字段、first_under_min_step）`；`killed_pids({})` / `blocked_reason_counts({})` / `kill_records({})` 各报 `参数 {} 匹配到 2 个点，请补全其余轴: link.lmkd.min_adj`；`killed_pids({"link.zram_compress.order": "adj"})` 报 `未知轴 'link.zram_compress.order'（本网格的轴: link.lmkd.min_adj）`；`min_adj=999` 三个访问器都 `KeyError`；基准 `lmkd=None` 扫 `link.lmkd.min_adj [800]` 报 `参数组合 {link.lmkd.min_adj=800} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`（`__cause__` 同文案 ValueError）；`link.lmkd.kill_heaviest [1]` 报 `参数组合 {link.lmkd.kill_heaviest=1} 非法: kill_heaviest 必须是 bool`；无 LMKD 轴网格 `link.low_kb [500]` 的明细照常输出（`pids [101, 102]`、`{"kill_timeout": 2}`、2 条记录） | 明细字段是「非标量」，永远不能当 `pareto / score / values` 的指标；访问器报错完全委托 `find(params)`，与 4.9 / 4.15 / 4.16 的查询层文案一致；基准 `link.lmkd` 透传到每个点 |

**连带同步、测试与基准**

- 连带同步：`memcg_global_whatif.py` 新增 `LMKD_DETAIL_KEYS`、`kill_record_dict`、`MemcgGlobalWhatIfPoint` 末尾 3 个默认字段、`MemcgGlobalWhatIfResult` 的 `killed_pids / blocked_reason_counts / kill_records / detail_rows`（`run_memcg_global_grid` 取 `raw_summary["lmkd_killed_pids"]` / `raw_summary["lmkd_blocked_reason_counts"]` 与 `history[*].kills` 展平）；`memcg_global_cost_benefit.py` 行末尾 3 个默认字段 + `_row_from_point` 透传 + 报告 `detail_rows()`（16 键）；`PARETO_METRICS` 仍 6 键、`_row_summary` 仍 21、`OPTIONAL_AXES` 仍 9、`GLOBAL_SUMMARY_KEYS` 仍 21、`memcg_global.py` / `zram_compress.py` 零改动；旧测试零改动即过。
- 测试：新建 `tests/test_memcg_global_lmkd_detail.py` 7 例（走查 CY / CZ / DA / DB / DC / DD / DE；pytest 564 → 571）。
- 基准：新建 `benchmarks/bench_memcg_global_lmkd_detail.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_lmkd_detail_whatif`（走查 CY / DB 2 点网格 120 轮：每轮 kills 3 / blocked 5 / pids 3 / records 3 / 原因原字典键 3 / 释放 300 / detail 行 2 + 访问器与 `rows(metrics)` 标量口径，合计 kills 360 / blocked 600 / pids 360 / records 360 / 原因键 360 / 释放 36 000 / detail 行 240）；
  `memcg_global_lmkd_detail_cost_benefit`（走查 DC 3 行 100 轮：每轮 kills 5 / blocked 5 / pids 5 / records 5 / 原因原字典键 2 / 释放 500 / detail 行 3（每行 16 键）+ 默认前沿 1 行 / `score(-1) 1.666667`，合计 kills 500 / blocked 500 / pids 500 / records 500 / 原因键 200 / 释放 50 000 / detail 行 300）；
  `memcg_global_lmkd_detail_scale`（CI 底座放大网格 `min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]` 6 点 80 轮：每轮 kills 6 / blocked 14 / kill_timeout 4 / no_victim 10 / pids 6 / records 6 / 原因原字典键 6 / 释放 600，合计 kills 480 / blocked 1 120 / kill_timeout 320 / no_victim 800 / pids 480 / records 480 / 原因键 480 / 释放 48 000）。

### 4.18 整机联动 LMKD 击杀跨点汇总视图：按 pid 聚合 / 击杀时间轴（7.33）

4.17 把击杀明细下沉到了点级 / 行级（`lmkd_killed_pids` / `lmkd_blocked_reason_counts` / `lmkd_kill_records` 三个字段 + 两层 `detail_rows()`），但明细是**逐点 / 逐行**展开的：一张网格跑完 3 ~ 6 个点之后，「哪个 pid 几乎每个点都被杀（调参怎么都躲不过的脆弱进程）、每个 step 时间点各杀了几刀、总共释放多少 kB」仍要靠人肉把 `detail_rows()` 逐行加总，代价-收益报告的行也一样。7.33 补齐**跨点汇总视图**（闭合 7.32 报告遗留「明细缺跨点汇总视图（按 pid 聚合 / 击杀时间轴）」）：新增两个模块级纯函数 + 两层结果对象的同名方法，把全部点的 `lmkd_kill_records` 聚合成「按 pid」与「按击杀时间戳」两张只读视图；不改任何既有标量口径、不加轴、不进 `pareto / score`。

**4.18.1 口径**

- `memcg_global_whatif.py`：
  - 常量 `KILLS_BY_PID_KEYS = ("pid", "name", "group", "oom_score_adj", "kills", "freed_kb_total", "ts_ms")`、`KILL_TIMELINE_KEYS = ("ts_ms", "kills", "freed_kb_total", "pids", "points")`（两张视图的条目键序，固定）；
  - 模块级纯函数 `aggregate_kills_by_pid(point_kills: Iterable[Sequence[GlobalLinkKill]]) -> Dict[int, Dict[str, Any]]`：入参是「每个网格点一个击杀序列」的任意可迭代对象（`[p.lmkd_kill_records for p in points]`；tuple / list / generator 均可），返回 `pid → 条目`：
    - 外层 dict 按该 pid 在整个网格里**首次被杀的先后**插入（不是按 pid 排序）；
    - `name / group / oom_score_adj` 取该 pid 首次出现时的值；
    - `kills`：该 pid 跨网格累计被杀的次数——同一网格点内一个 pid 至多被杀一次（`MemcgMember.killed` 之后不会再被 `lmkd.select_victim` 选中），所以它也等于「杀过它的网格点数」；
    - `freed_kb_total`：每次击杀 `freed_kb` 的合计 kB；`ts_ms`：每次击杀时间戳按网格顺序 + 击杀序的**元组**（跨点重复出现时保留重复，长度恒等于 `kills`）；
    - 没有任何击杀（空输入 / 各点都是空序列）→ `{}`；每次调用都新建字典，改返回值不影响再次调用；
  - 模块级纯函数 `aggregate_kill_timeline(point_kills: Iterable[Sequence[GlobalLinkKill]]) -> List[Dict[str, Any]]`：返回按 `ts_ms` **升序**的列表，每条 `{ts_ms, kills, freed_kb_total, pids, points}`：`kills` / `freed_kb_total` 是该 ts 上跨全部网格点的击杀总次数 / 释放合计 kB；`pids` 是该 ts 上被杀 pid 的**去重保序**元组（网格顺序 + 击杀序首次出现）；`points` 是该 ts 上有击杀的网格点数（同一个点在同一步连杀多刀只算 1 个点）；没有任何击杀 → `[]`；每次调用都新建列表与字典；
  - `MemcgGlobalWhatIfResult` 新增 `kills_by_pid()` / `kill_timeline()`：入参 `p.lmkd_kill_records for p in self.points`，直接委托上面两个纯函数；
- `memcg_global_cost_benefit.py`：`MemcgGlobalCostBenefitReport` 新增同名 `kills_by_pid()` / `kill_timeline()`，取自 `rows[*].lmkd_kill_records`（行 ↔ 点 1:1，故与 `report.grid` 的同名视图逐字段一致），同样委托两个纯函数；
- 约束与不变量：不改 `summary` / `_row_summary`（仍 21 键）/ `GLOBAL_SUMMARY_KEYS`（仍 21）/ `PARETO_METRICS`（仍 6 键）/ `OPTIONAL_AXES`（仍 9 条）/ `detail_rows()`（what-if 5 键 / 代价-收益 16 键）/ 7.29 ~ 7.32 的既有字段与报错文案；两张视图满足 `Σ kills_by_pid[*].kills == Σ 点 lmkd_kills == Σ kill_timeline[*].kills`、`Σ kills_by_pid[*].freed_kb_total == Σ kill_timeline[*].freed_kb_total`；没击杀的点不进两张视图（`ts` 条数 < 点数、`points` 合计可小于点数）；`memcg_global.py` / `zram_compress.py` 零改动；
- 边界（同 4.14 ~ 4.17）：仍是「整机回收后 `free < min` 水位路径」的 LMKD 击杀，不接 PSI 等级驱动 / `LmkdStrategy` / `oom_group` 整组杀；击杀仍不进组内 OOM 账本 / 组 `memory.pressure` / `step.groups`。

**4.18.2 走查 DF ~ DK**

公共底座同 4.17（CI 底座：单组 `app`、`v1(101, adj 900, anon 100)` / `v2(102, adj 800, anon 100)` / `top(103, adj 0, anon 0, ACTIVE)`、`MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)`、`GlobalLinkConfig(min_kb=200, low_kb=500, lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True))`、`free_kb=200`、steps `(0, charge(103, anon 200)) / (500, []) / (1000, [])`；CN 底座：`l1(301, 900, 100)` / `l2(302, 900, 100)` / `h(303, 900, 400)` / `top(304, 0, ACTIVE)`、一步 `(0, charge(304, anon 500))`、`GlobalLinkConfig(min_kb=300, low_kb=500, lmkd=LinkLmkdConfig(min_adj=900, kill_timeout_ms=0, kill_heaviest=True))`、`free_kb=500`）。

| 走查 | 对象 / 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| DF | what-if：CI 底座 `link.lmkd.min_adj [800, 850]`（= 走查 CY 网格） | `kills_by_pid()`：键序 `[101, 102]`；101 `{"pid": 101, "name": "v1", "group": "app", "oom_score_adj": 900, "kills": 2, "freed_kb_total": 200, "ts_ms": (0, 0)}`；102 `{"pid": 102, "name": "v2", "group": "app", "oom_score_adj": 800, "kills": 1, "freed_kb_total": 100, "ts_ms": (1000,)}`；`kill_timeline()`：`[{"ts_ms": 0, "kills": 2, "freed_kb_total": 200, "pids": (101,), "points": 2}, {"ts_ms": 1000, "kills": 1, "freed_kb_total": 100, "pids": (102,), "points": 1}]`；合计 kills 3（= `values("lmkd_kills") == [2, 1]` 之和）/ freed 300 / ts 条数 2 / points 合计 3 | 800 点杀 101@0 + 102@1000，850 点只杀 101@0 → 101 两个点都在 ts 0 被杀（`ts_ms (0, 0)` 保留重复），102 只在 800 点 ts 1000 被杀；`pids` 去重：ts 0 上 101 被两个点各杀一次，只列一次、`kills` 仍计 2 刀、`points` 记 2 个点 |
| DG | what-if：CI 底座 `link.lmkd.kill_timeout_ms [0, 1000, 2000]`（= 走查 DA 网格，3 点） | `kills_by_pid()`：101 `{kills: 3, freed 300, ts_ms: (0, 0, 0)}`、102 `{kills: 2, freed 200, ts_ms: (0, 1000)}`，键序 `[101, 102]`；`kill_timeline()`：`[(0, kills 4, freed 400, pids (101, 102), points 3), (1000, kills 1, freed 100, pids (102,), points 1)]`；合计 kills 5（= `[2, 2, 1]` 之和）/ freed 500 | 冷却 0：点 0 在 ts 0 同步连杀 101 → 102；冷却 1000：点 1 在 ts 0 杀 101、ts 1000 杀 102；冷却 2000：点 2 只杀 101（ts 0）→ 102 的 `ts_ms (0, 1000)` 正是「同步连杀 + 跨步杀」两条路径；ts 0 上 3 个点共 4 刀（点 0 两刀）但 `points` 只记 3 个点；`102 被杀 2 次 == 含 102 的 `lmkd_killed_pids` 的点数 2` |
| DH | what-if：CN 底座 `link.lmkd.kill_heaviest [True, False]`（= 走查 CZ 网格） | `kills_by_pid()`：键序 `[303, 301, 302]`（按首次被杀：True 点先杀 303，False 点再 301 → 302 → 303）；303 `{kills: 2, freed 800, ts_ms: (0, 0)}`、301 `{kills: 1, freed 100, ts_ms: (0,)}`、302 `{kills: 1, freed 100, ts_ms: (0,)}`；`kill_timeline()` 只 1 条：`(0, kills 4, freed 1000, pids (303, 301, 302), points 2)` | 外层键序是首次被杀顺序而不是 pid 升序（303 在 301 / 302 之前）；全部击杀都在 ts 0 → 时间轴只有 1 条；`pids` 去重保序（303 在两个点都出现只列一次，且排最前）；False 点同一步连杀 3 刀 `points` 只算 1 个点 → 合计 2 个点；释放 400 + 600 = 1 000 与 7.32 走查 CZ 对齐 |
| DI | 代价-收益：CI 底座 `low_kb (500,) × protect_low (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`（= 走查 DC 网格，3 行） | `report.kills_by_pid()` == 走查 DG 的 `kills_by_pid()`（101 kills 3 / freed 300 / ts (0, 0, 0)；102 kills 2 / freed 200 / ts (0, 1000)）；`report.kill_timeline()` == 走查 DG 的 `kill_timeline()`；两者与 `report.grid.kills_by_pid()` / `report.grid.kill_timeline()` 逐字段相等（但不是同一个对象）；默认 `pareto() == [rows[0]]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})` 顺序 `[0 行, 2000 行, 1000 行]` 不变；改返回值不影响 `rows` / `grid` | 报告的两个视图只是 `rows[*].lmkd_kill_records` 的聚合，行 ↔ 点 1:1 → 与网格层同名视图必然一致；7.31 / 7.32 的账本 / 快照 / 前沿 / 评分零改动（向后兼容） |
| DJ | `link.lmkd=None` 零值基线（what-if + 代价-收益）与空输入 | what-if `link.low_kb [500]` + `GlobalLinkConfig(min_kb=200, low_kb=500)`：点 `lmkd_kill_records ()` → `kills_by_pid() == {}`、`kill_timeline() == []`，some 45.0 / full 24.0 不变；代价-收益 `lmkd=None` 1 行：行记录 `()` → 报告两个视图 `{}` / `[]`、`grid` 同为空；纯函数：`[]` / `[(), ()]` / `iter([(), ()])` / `((),)` 都 → `{}` / `[]` | 没有 LMKD 就没有任何击杀记录 → 两张视图退化为空集合（零值基线）；纯函数接受任意可迭代对象、空输入不报错 |
| DK | 多组记录的模块级纯函数（不经模拟器，直接构造 `GlobalLinkKill`） | 点 a：`(0, app, 101, v1, 900, 100)` + `(0, bg, 201, w1, 950, 300)`；点 b：`(0, app, 101, v1, 900, 100)` + `(500, app, 102, v2, 800, 50)`；点 c：空；`aggregate_kills_by_pid`：键序 `[101, 201, 102]`、101 `{kills 2, freed 200, ts (0, 0), group app}`、201 `{kills 1, freed 300, ts (0,), group bg}`、102 `{kills 1, freed 50, ts (500,)}`；`aggregate_kill_timeline`：`[(0, kills 3, freed 500, pids (101, 201), points 2), (500, kills 1, freed 50, pids (102,), points 1)]`；list 入参结果相同；改返回值 / 再调用互不影响，输入序列不被改写 | 跨组记录按首次被杀混排（组名随首次出现值）；空点不参与聚合也不计入 `points`；两张视图的返回结构每次都是全新对象（副本隔离）；list / tuple 入参都支持 |

**连带同步、测试与基准**

- 连带同步：`memcg_global_whatif.py` 新增 `KILLS_BY_PID_KEYS`、`KILL_TIMELINE_KEYS`、`aggregate_kills_by_pid`、`aggregate_kill_timeline`、`MemcgGlobalWhatIfResult.kills_by_pid / kill_timeline`；`memcg_global_cost_benefit.py` 导入两个纯函数并给 `MemcgGlobalCostBenefitReport` 加同名 `kills_by_pid / kill_timeline`（取自 `rows[*].lmkd_kill_records`）；`_row_summary` 仍 21、`GLOBAL_SUMMARY_KEYS` 仍 21、`PARETO_METRICS` 仍 6、`OPTIONAL_AXES` 仍 9、`detail_rows()` 键不变；`memcg_global.py` / `zram_compress.py` 零改动；旧测试零改动即过。
- 测试：新建 `tests/test_memcg_global_lmkd_summary.py` 6 例（走查 DF / DG / DH / DI / DJ / DK；pytest 571 → 577）。
- 基准：新建 `benchmarks/bench_memcg_global_lmkd_summary.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_lmkd_summary_whatif`（走查 DF 2 点网格 120 轮：每轮 pid 条目 2 / kills 3 / freed 300 / ts 戳 3 / 时间轴 2 条 / 时间轴 kills 3 / 时间轴 pids 2 / 时间轴 points 3，合计 pid 条目 240 / kills 360 / freed 36 000 / ts 戳 360 / 时间轴 240 条 / 时间轴 kills 360 / pids 240 / points 360）；
  `memcg_global_lmkd_summary_cost_benefit`（走查 DI 3 行 100 轮：每轮 pid 条目 2 / kills 5 / freed 500 / ts 戳 5 / 时间轴 2 条 / 时间轴 kills 5 / 时间轴 pids 3 / 时间轴 points 4 + 与 `grid` 同名视图逐字段对照，合计 pid 条目 200 / kills 500 / freed 50 000 / ts 戳 500 / 时间轴 200 条 / 时间轴 kills 500 / pids 300 / points 400）；
  `memcg_global_lmkd_summary_scale`（CI 底座放大网格 `min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]` 6 点 80 轮：每轮 pid 条目 2 / kills 6 / freed 600 / ts 戳 6 / 时间轴 2 条 / 时间轴 kills 6 / 时间轴 pids 3 / 时间轴 points 5（空点 (950, 0) / (950, 1000) 不进视图），合计 pid 条目 160 / kills 480 / freed 48 000 / ts 戳 480 / 时间轴 160 条 / 时间轴 kills 480 / pids 240 / points 400）。

### 4.19 整机联动跨点视图的子网格过滤与按点归属（7.34）

4.18 的两张跨点视图（`kills_by_pid()` / `kill_timeline()`）只有**整张网格的合计**维度：既不能「只看 `link.lmkd.min_adj=800` 的那一行」再聚合（没有按参数过滤的子网格视图），也丢了「这一刀是哪个参数组合（点）杀的」——`kills_by_pid()` 不记 pid 在哪些点被杀、`kill_timeline()` 跨点合并后同一 `ts` 的 `pids` 去重，无法回答「101 是在哪几档冷却下被杀的」。7.34 补齐这两件事（闭合 7.33 报告遗留 5 的前两项）：**子网格过滤 `subset()`**（what-if 结果与代价-收益报告各一份）与**逐条击杀的按点归属明细 `kill_attribution()`**（两层各一份）；仍是只读派生输出，不加轴、不动 `summary` / `_row_summary` / `pareto / score` 的标量口径。

**4.19.1 口径**

- `memcg_global_whatif.py`：
  - 新常量 `KILL_RECORD_KEYS = ("ts_ms", "group", "pid", "name", "oom_score_adj", "freed_kb", "reason")`（= `kill_record_dict` 的 7 个击杀键，`kill_attribution()` 每行 = 该点轴参数 + 这 7 键）；
  - 模块级纯函数 `select_subgrid(points, axis_names, axis_values, criteria) -> (kept_points, narrowed_axis_values)`：`criteria` 是 `轴名 → 取值` 映射，轴名先经 `canonical_global_axis_name` 归一（任意合法写法）；`kept_points` 保持 `points` 原顺序（点对象是不可变 frozen dataclass，直接复用）；`narrowed_axis_values` **保留 `axis_names` 的全部轴**（不删轴），每个轴的取值元组收窄为「该轴在 kept 里实际出现过的取值」、仍按原 `axis_values` 顺序（被过滤的轴只剩选中的那一个取值）；
  - `MemcgGlobalWhatIfResult.subset(criteria=None, **kwargs) -> MemcgGlobalWhatIfResult`：`criteria`（映射）与关键字参数都可用（关键字形式如 `subset(**{"link.lmkd.min_adj": 800})`，因为轴名带点号不能直接写成 Python 关键字形参）；两边给同一个轴时以关键字参数为准；合并后为空 → `ValueError("subset 至少需要一个轴条件")`；返回**新的** `MemcgGlobalWhatIfResult`（`axis_names` 原样、`axis_values` 收窄、`points` 为 kept），原结果不被修改；子网格上 `find / values / best / marginal / pivot / pivot3 / pivot_n / pareto / score / rows / killed_pids / blocked_reason_counts / kill_records / detail_rows / kills_by_pid / kill_timeline / kill_attribution` 全部照常可用——`marginal` 在只剩一个取值的轴上返回该取值下的均值、`pivot` 只展开收窄后的取值、`kills_by_pid()` 等自动只统计子网格里的点；
  - `MemcgGlobalWhatIfResult.kill_attribution() -> List[Dict[str, Any]]`：逐条击杀的按点归属明细——按 `points` 顺序 + 点内击杀顺序，每行 `{**point.params, **kill_record_dict(kill)}`（键序 = 该点的轴参数 → `KILL_RECORD_KEYS`）；没有任何击杀 → `[]`；每次调用都新建字典 / 列表（副本隔离）；
  - 报错（都是 `ValueError`，`subset` 与 `select_subgrid` 共用一份实现）：条件为空 `subset 至少需要一个轴条件`；轴名无法解析 → `parse_global_axis` 的 `无法识别的轴名 ...`；格式合法但不属于本网格 → `未知轴 '...'（本网格的轴: ...）`；取值不在该轴取值序列里 → `轴 '...' 的取值 ... 不在本网格里（可选: [...]）`；过滤后没有任何点 → `按条件 {轴=值, ...} 过滤后没有任何点`（`format_params` 格式；对完整笛卡尔积网格不会走到，对空点序列 / 手工构造的不一致点集是兜底）；
- `memcg_global_cost_benefit.py`：
  - 新常量 `REPORT_FIELD_AXES`（10 条：报告字段名 → 底层网格轴名，`low_kb → link.low_kb` … `lmkd_kill_heaviest → link.lmkd.kill_heaviest`；`group_compressibility` 不在表里，它按 `compressibility_group` 拼 `group.<组名>.compressibility`）；
  - `MemcgGlobalCostBenefitReport.subset(*, low_kb=None, protect_low=None, compress_ms_per_mb=None, swap_cost_some_per_mb=None, zram_compress_ms_per_mb=None, zram_compress_incompressible_ms_per_mb=None, zram_compress_some_per_compress_ms=None, group_compressibility=None, lmkd_min_adj=None, lmkd_kill_timeout_ms=None, lmkd_kill_heaviest=None) -> MemcgGlobalCostBenefitReport`：关键字取 `None` = 不限制该轴（与 `find` 同语义；`protect_low=False`、`lmkd_kill_heaviest=False`、`lmkd_kill_timeout_ms=0` 都算「给了」）；字段映射成网格轴名后委托 `self.grid.subset(grid_criteria)`（取值合法性 / 空结果校验都在那一步）；返回**新的**报告（`dataclasses.replace`）：`rows` 只留匹配 `wanted` 字段的行（行对象不可变、直接复用）、`grid` = 子网格、10 个轴元组属性 + `group_compressibility` 收窄为子网格里的取值（本次没扫的轴仍是原空元组；`lmkd_min_adj / lmkd_kill_heaviest` 这类「配了没扫」的轴不是网格轴 → 保持原快照元组）、`compressibility_group` 不变；原报告不被修改；子报告上 `find / pareto / score / detail_rows / axis_names / kills_by_pid / kill_timeline / kill_attribution` 照常可用；
  - 报错：无任何轴条件 → `subset 至少需要一个轴条件`；`group_compressibility` 过滤但本次扫描没指定 `compressibility_group` → `group_compressibility 过滤需要本次扫描指定了 compressibility_group`；过滤的轴本次没扫 → `本次扫描没有扫轴 '...'（已扫轴: ...）`；取值非法 / 过滤后为空 → 委托 `grid.subset`（文案同 `select_subgrid`）；
  - `MemcgGlobalCostBenefitReport.kill_attribution() -> List[Dict[str, Any]]`：按 `rows` 顺序 + 行内击杀顺序，每行 `{**_row_view(row).params, **kill_record_dict(kill)}`（键序 = 11 个行参数快照 → `KILL_RECORD_KEYS`）；没有任何击杀 → `[]`；每次新建副本；与 `grid.kill_attribution()` 行数一致、7 个击杀键逐行一致，只差点参数键集合（报告是 11 个行参数快照、网格是规范轴名）；
- 约束与不变量：不改 `summary` / `_row_summary`（仍 21 键）/ `GLOBAL_SUMMARY_KEYS`（仍 21）/ `PARETO_METRICS`（仍 6 键）/ `OPTIONAL_AXES`（仍 9 条）/ `detail_rows()`（what-if 5 键 / 代价-收益 16 键）/ 7.29 ~ 7.33 的字段与报错文案；`Σ kill_attribution[*] 行数 == Σ 点 lmkd_kills == Σ kills_by_pid[*].kills`；按点归属可由归属行直接派生（按 `pid` 过滤 → 该 pid 在哪些参数组合被杀；按 `ts_ms` 过滤 → 这一刀是哪个点杀的），或先 `subset()` 再 `kills_by_pid()`；`memcg_global.py` / `zram_compress.py` 零改动；
- 边界（同 4.14 ~ 4.18）：仍是「整机回收后 `free < min` 水位路径」的 LMKD 击杀，不接 PSI 等级驱动 / `LmkdStrategy` / `oom_group` 整组杀；击杀仍不进组内 OOM 账本 / 组 `memory.pressure` / `step.groups`。

**4.19.2 走查 DL ~ DQ**

公共底座同 4.18.2（CI 底座 + CN 底座）；本轮新增的 2×2 网格 = 走查 CP / CU 的 `link.lmkd.min_adj [800, 850] × link.lmkd.kill_timeout_ms [0, 1000]`（点序 `(800,0) / (800,1000) / (850,0) / (850,1000)`，`lmkd_kills == [2, 2, 1, 1]`、`lmkd_blocked_steps == [0, 2, 3, 3]`）。

| 走查 | 对象 / 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| DL | what-if：CP 2×2 网格的 `subset()` | `subset({"link.lmkd.min_adj": 800})`：留点 `(800,0) / (800,1000)`（复用 `res.points[0] / [1]`）、`axis_values == {min_adj: (800,), kill_timeout_ms: (0, 1000)}`、`values("lmkd_kills") == [2, 2]`、`values("lmkd_blocked_steps") == [0, 2]`；子网格 `kills_by_pid()`：101 `{kills 2, freed 200, ts (0, 0)}`、102 `{kills 2, freed 200, ts (0, 1000)}`；`kill_timeline()`：`[(0, kills 3, freed 300, pids (101, 102), points 2), (1000, kills 1, freed 100, pids (102,), points 1)]`；`kill_attribution()` 4 行（pids `[101, 102, 101, 102]`）；`subset(**{"link.lmkd.min_adj": 850, "link.lmkd.kill_timeout_ms": 1000})`：1 点 `res.points[3]`、`axis_values` 两个 1 元组、`values [1]`、`kills_by_pid()` 只有 101 `{kills 1, freed 100, ts (0,)}`、`kill_timeline()` `[(0, 1, 100, (101,), 1)]`；映射 + 关键字 `(800, 1000)` → 101 `{kills 1, ts (0,)}` + 102 `{kills 1, ts (1000,)}`；链式 `(800)` 再 `(0)` → `(800, 0)` 一步连杀 `kills_by_pid()` 101 + 102 各 1 刀 `ts (0,)`、`kill_timeline()` `[(0, 2, 200, (101, 102), 1)]`；子网格上 `find / marginal / pivot / best / rows` 照常（`marginal(min_adj, kills) == {800: 2.0}`、`marginal(kill_timeout_ms, kills) == {0: 2.0, 1000: 2.0}`、`pivot` 两格 2.0、`best(blocked, minimize)` 是 `(800,0)` / maximize 是 `(800,1000)`）；原网格不变：`len 4`、`values [2, 2, 1, 1]`、101 `{kills 4, freed 400, ts (0, 0, 0, 0)}`、102 `{kills 2, freed 200, ts (0, 1000)}`、时间轴 `[(0, 5, 500, (101, 102), 4), (1000, 1, 100, (102,), 1)]` | 子网格由 `select_subgrid` 单遍过滤 + 每轴重扫取值收窄；点对象不可变共享零拷贝；查询层只读 `points / axis_values`，所以子网格天然可用；父子两层视图各自独立（原网格 4 刀 vs 子网格 2 刀 / 5 刀） |
| DM | `subset()` / `select_subgrid()` 的报错 | `subset()` / `subset({})` → `subset 至少需要一个轴条件`；`{"link.low_kb": 500}` → `未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）`；`{"low_kb": 500}` → `无法识别的轴名 'low_kb'`；`{"link.lmkd.min_adj": 999}` → `轴 'link.lmkd.min_adj' 的取值 999 不在本网格里（可选: [800, 850]）`；`{"link.lmkd.kill_timeout_ms": 500}` → `可选: [0, 1000]`；`select_subgrid((), ..., {"link.lmkd.min_adj": 800})` → `按条件 {link.lmkd.min_adj=800} 过滤后没有任何点`；正常路径 `select_subgrid(points, ..., {"link.lmkd.kill_timeout_ms": 0})` → 留 `points[0] / [2]`、`narrowed == {min_adj: (800, 850), kill_timeout_ms: (0,)}`；子网格 `find({"link.lmkd.min_adj": 800})` → `参数 {...} 匹配到 2 个点，请补全其余轴: link.lmkd.kill_timeout_ms` | 校验全部前置：归一 → 属于本网格 → 取值在该轴序列里 → 非空；报错文案复用 `whatif_query` 的 `未知轴 ...` 与 `parse_global_axis` 的 `无法识别的轴名`，与本模块既有口径一致 |
| DN | what-if `kill_attribution()` | DF（`min_adj [800, 850]`）3 行：`(800, ts 0, 101 v1 900, freed 100)`、`(800, ts 1000, 102 v2 800, 100)`、`(850, ts 0, 101 v1 900, 100)`，每行键序 = `["link.lmkd.min_adj", *KILL_RECORD_KEYS]`、`reason` 恒 `lmkd_under_min`；按 pid 派生 101 的点 `[800, 850]`、ts 0 两刀来自 `(800, 101)` 与 `(850, 101)`；`len == Σ lmkd_kills == 3`、Σ freed 300；改返回行 / pop / clear 后重算 == 快照；CN 底座 `kill_heaviest [True, False]` 4 行：pids `[303, 301, 302, 303]`（h / l1 / l2 / h，freed `400 / 100 / 100 / 400`，heaviest 标记 `[True, False, False, False]`，303 点在 `[True, False]`）；`lmkd=None` → `[]` | 归属明细就是 `detail_rows()` 的摊平行版本：逐条击杀带「哪个点（轴取值组合）杀的」；行数对账只算真实击杀、空点不出行；返回全新副本 |
| DO | 代价-收益报告 `subset()`（DI 3 行网格） | `report.subset(lmkd_kill_timeout_ms=1000)`：1 行（复用 `rows[1]`）、`low_kb (500,)` / `protect_low (True,)` / `lmkd_kill_timeout_ms (1000,)`，未扫轴（含行快照轴 `lmkd_min_adj` / `lmkd_kill_heaviest`）的报告轴元组仍 `()`、`compressibility_group is None`、`group_compressibility ()`；`grid.axis_values == {low (500,), protect (True,), timeout (1000,)}`、`grid.points[0] is report.grid.points[1]`；`kills_by_pid()` 101 `{1, 100, (0,)}` + 102 `{1, 100, (1000,)}`；`kill_timeline()` 2 条；`kill_attribution()` 2 行（每行 11 个行参数 + 7 个击杀键，行里 `lmkd_min_adj 800 / lmkd_kill_heaviest True`）；子报告 `find(500, True, lmkd_kill_timeout_ms=1000)`、`pareto() == [rows[0]]`、`score({lmkd_kills 1, blocked 1}) == [(rows[0], 0.0)]`、`detail_rows()` 1 行（`lmkd_kills 2`、2 条记录）；`subset(low_kb=500, protect_low=True)`：3 行全留、视图等于全报告、`grid.axis_values` 三轴原值；链式 `timeout=0` 再 `low_kb=500` → 第 1 行、`lmkd_kill_timeout_ms (0,)`、`kills_by_pid()` 101 + 102 各 1 刀 `ts (0,)`、时间轴 `[(0, 2, 200, (101, 102), 1)]`；原报告不变（101 `{3, 300, (0, 0, 0)}`、102 `{2, 200, (0, 1000)}`） | 报告 `subset()` 是「字段名 → 网格轴名」映射 + `grid.subset()` + `rows` 同步过滤 + 轴元组属性收窄 + `replace`；行 ↔ 点 1:1 保证报告与 `grid` 子集一致；`lmkd_min_adj / lmkd_kill_heaviest` 是行快照不是本次扫描轴 → 报告轴元组恒 `()`（行里仍是 800 / True） |
| DP | 报告 `subset()` 报错 + `lmkd=None` 基线 | `report.subset()` → `subset 至少需要一个轴条件`；`zram_compress_ms_per_mb=5.0` → `本次扫描没有扫轴 'link.zram_compress.compress_ms_per_mb'（已扫轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）`；`group_compressibility=0.5` → `group_compressibility 过滤需要本次扫描指定了 compressibility_group`；`lmkd_kill_timeout_ms=1500` → `可选: [0, 1000, 2000]`；`low_kb=600` → `可选: [500]`；`compress_ms_per_mb=0.0` → `本次扫描没有扫轴 'link.compress_ms_per_mb'`；`lmkd=None` 报告（2 轴 1 行）：`lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest` 全 `()`，`subset(lmkd_min_adj=800)` → `本次扫描没有扫轴 'link.lmkd.min_adj'（已扫轴: link.low_kb, link.protect_low）`；`subset(low_kb=500)` → 1 行、`grid.axis_values == {low (500,), protect (True,)}`、`kills_by_pid() {}` / `kill_timeline() []` / `kill_attribution() []`、`detail_rows()[0]["lmkd_kill_records"] == []`、`lmkd_kills 0` | 未扫轴 / 缺组在映射阶段就拦下，不会静默忽略；取值非法委托 `grid.subset` 文案一致；`lmkd=None` 旧报告上 `subset` 与空视图同样可用 |
| DQ | 报告 `kill_attribution()` 与 `grid` 对照 | DI 3 行 5 条归属行（timeout `[0, 0, 1000, 1000, 2000]`、pids `[101, 102, 101, 102, 101]`、ts `[0, 0, 0, 1000, 0]`、每行 freed 100、`low_kb 500 / protect_low True / lmkd_min_adj 800 / lmkd_kill_heaviest True`）；101 的 timeout `[0, 1000, 2000]`（三档都杀）、102 `[0, 1000]`；ts 0 的四刀来自 `(0, 101) / (0, 102) / (1000, 101) / (2000, 101)`（timeout 0 行同一步同步连杀 101 → 102）；与 `report.grid.kill_attribution()`（5 行、点参数 3 键 `link.low_kb / link.protect_low / link.lmkd.kill_timeout_ms`）7 个击杀键逐行一致；子报告 `subset(timeout=0)` 2 行、`subset(timeout=2000)` 1 行；改返回行 / clear 后重算 == 快照；`lmkd=None` 报告 → `[]` | 报告归属 = 行参数快照 + 击杀记录；派生「哪个 pid 在哪档参数被杀」「ts 0 的每一刀来自哪一行」；与网格归属只差参数键集合（行 ↔ 点 1:1） |

**连带同步、测试与基准**

- 连带同步：`memcg_global_whatif.py` 新增 `KILL_RECORD_KEYS`、`select_subgrid`、`MemcgGlobalWhatIfResult.subset / kill_attribution`；`memcg_global_cost_benefit.py` 新增 `REPORT_FIELD_AXES`、`MemcgGlobalCostBenefitReport.subset / kill_attribution`（`dataclasses.replace`）；`_row_summary` 仍 21、`GLOBAL_SUMMARY_KEYS` 仍 21、`PARETO_METRICS` 仍 6、`OPTIONAL_AXES` 仍 9、`detail_rows()` 键不变；`memcg_global.py` / `zram_compress.py` 零改动；旧测试零改动即过。
- 测试：新建 `tests/test_memcg_global_subset_attribution.py` 6 例（走查 DL / DM / DN / DO / DP / DQ；pytest 577 → 583）。
- 基准：新建 `benchmarks/bench_memcg_global_subset_attribution.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_subset_attribution_whatif`（CP 2×2 网格 120 轮：每轮 2 次 subset / 留 3 点 / 5 条归属行 / 3 个 pid 条目 / 3 条时间轴，合计 240 次 subset / 360 点 / 600 归属行 / 360 pid 条目 / 360 时间轴）；
  `memcg_global_subset_attribution_cost_benefit`（DI 3 行报告 100 轮：每轮 2 次 subset / 留 4 行 / 7 条归属行 / 2 个 sub pid 条目 + 与 `grid.kill_attribution()` 7 键逐行对照，合计 200 次 subset / 400 行 / 700 归属行 / 200 pid 条目）；
  `memcg_global_subset_attribution_scale`（6 点放大网格 `min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]` 80 轮：每轮 `kill_attribution` 6 行 + `subset(timeout=0)` 3 点 3 行（含空点 `(950, 0)` 不出行）+ `subset(min_adj=800)` 2 点 4 行，合计 160 次 subset / 400 点 / 1 040 归属行 / 240 时间轴）。

### 4.20 整机联动跨点视图的 LMKD 阻断原因分布与归属（7.35）

4.17 把 LMKD 阻断原因原字典 `lmkd_blocked_reason_counts` 下沉到了点级 / 行级（只含真实出现过的原因、不补 0），4.18 ~ 4.19 的跨点视图（`kills_by_pid / kill_timeline / kill_attribution`）只覆盖「击杀」、不覆盖「被挡」：一张网格跑完 4 ~ 6 个点之后，「哪种原因挡得最多（冷却挡住 `kill_timeout` 还是没候选 `no_victim`）、各占几成、哪些参数组合被它挡了、最多一个点被挡几步」仍要靠人肉把 `detail_rows()` 逐行加总，代价-收益报告的行也一样。7.35 补齐**阻断原因跨点分布视图**（闭合 7.34 报告遗留「阻断原因 `lmkd_blocked_reason_counts` 无跨点合计 / 分布视图」）：新增一个模块级纯函数 + 两层结果对象的同名方法，把全部点的阻断原因字典聚合成「按原因汇总」与「按原因归属」两张只读视图；不改任何既有标量口径、不加轴、不进 `pareto / score`。

**4.20.1 口径**

- `memcg_global_whatif.py`：
  - 常量 `BLOCKED_BY_REASON_KEYS = ("reason", "steps", "points", "max_per_point", "share")`（按原因汇总条目键序，固定）、`BLOCKED_REASON_ROW_KEYS = ("reason", "blocked_steps")`（归属行在点参数之后的 2 个键，固定）；
  - 模块级纯函数 `aggregate_blocked_reasons(point_blocked: Iterable[Mapping[str, int]]) -> Dict[str, Dict[str, Any]]`：入参是「每个网格点一个 原因 → 次数 映射」的任意可迭代对象（`[p.lmkd_blocked_reason_counts for p in points]`；list / tuple / generator 均可），按网格顺序遍历；次数 `<= 0` 的条目忽略（不建条目，也不计入 `steps / points / max_per_point / share`）；返回 `原因 → 条目`：
    - 外层 dict 按该原因在整个网格里**首次出现**的先后插入（遍历点序、每点内按映射迭代序；不按原因名字典序，也不按 `LMKD_BLOCKED_REASONS` 的固定顺序）；
    - `steps`：该原因跨网格累计被挡次数（= 各点该原因次数之和）；`points`：出现过该原因（次数 > 0）的网格点数；`max_per_point`：单点最大次数；`share`：该原因占全部阻断次数的比例 `round(steps / 全部原因 steps 之和, 6)`（保留 6 位小数；只有出现过阻断才会建条目，不会除零）；
    - 没有任何阻断（空输入 / 各点都是空映射 / 次数全 <= 0）→ `{}`；每次调用都新建字典，改返回值不影响调用方；
  - `MemcgGlobalWhatIfResult.blocked_reasons()`：入参 `p.lmkd_blocked_reason_counts for p in self.points`，直接委托 `aggregate_blocked_reasons`；
  - `MemcgGlobalWhatIfResult.blocked_reason_attribution() -> List[Dict[str, Any]]`：逐条（点 × 原因）的阻断归属明细——按 `points` 顺序 + 点内 `lmkd_blocked_reason_counts` 迭代顺序（= 该原因在该点首次被挡的步序），只出次数 > 0 的原因，每行 `{**point.params, "reason", "blocked_steps"}`（键序 = 该点轴参数 → `BLOCKED_REASON_ROW_KEYS`）；没有任何阻断 → `[]`；每次调用都新建字典 / 列表，改返回值不影响 `points` / 下一次调用；
- `memcg_global_cost_benefit.py`：`MemcgGlobalCostBenefitReport` 新增同名 `blocked_reasons()` / `blocked_reason_attribution()`，取自 `rows[*].lmkd_blocked_reason_counts`（行 ↔ 点 1:1，所以 `blocked_reasons()` 与 `report.grid.blocked_reasons()` 逐字段一致、`blocked_reason_attribution()` 与 `grid.blocked_reason_attribution()` 的 2 个归属键逐行一致，只差点参数键集合：报告是 11 个行参数快照、网格是规范轴名）；`blocked_reasons()` 委托 `aggregate_blocked_reasons`，归属行的 `reason / blocked_steps` 与网格同口径；
- 约束与不变量：不改 `summary` / `_row_summary`（仍 21 键）/ `GLOBAL_SUMMARY_KEYS`（仍 21）/ `PARETO_METRICS`（仍 6 键）/ `OPTIONAL_AXES`（仍 9 条）/ `detail_rows()`（what-if 5 键 / 代价-收益 16 键）/ 7.29 ~ 7.34 的既有字段与报错文案；两张视图满足 `Σ blocked_reasons[*].steps == Σ 点 lmkd_blocked_steps == Σ 扁平两列（lmkd_blocked_reason_counts.kill_timeout + .no_victim）`、`Σ blocked_reasons[*].points == blocked_reason_attribution() 行数`、`Σ 归属行 blocked_steps == Σ 点 lmkd_blocked_steps`；`share` 按 6 位小数四舍五入，多原因合计可能因舍入差 1e-6（断言用 `round(..., 6)`）；没被挡的点 / 行不进两张视图；`memcg_global.py` / `zram_compress.py` 零改动；
- 边界（同 4.14 ~ 4.19）：仍是「整机回收后 `free < min` 水位路径」的 LMKD 阻断，不接 PSI 等级驱动 / `LmkdStrategy` / `oom_group` 整组杀；阻断与击杀仍不进组内 OOM 账本 / 组 `memory.pressure` / `step.groups`。

**4.20.2 走查 DR ~ DW**

公共底座同 4.19.2（CI 底座 + CN 底座；CP 2×2 网格 = `link.lmkd.min_adj [800, 850] × link.lmkd.kill_timeout_ms [0, 1000]`，点序 `(800,0) / (800,1000) / (850,0) / (850,1000)`、`lmkd_blocked_steps == [0, 2, 3, 3]`；DI 报告 = 代价-收益 `low_kb (500,) × protect_low (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]` 3 行）。

| 走查 | 对象 / 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| DR | what-if：CP 2×2 网格的 `blocked_reasons()` + `blocked_reason_attribution()` | `values("lmkd_blocked_steps") == [0, 2, 3, 3]`、扁平列 `kill_timeout [0, 2, 0, 2]` / `no_victim [0, 0, 3, 1]`；`blocked_reasons()` 键序 `["kill_timeout", "no_victim"]`：kill_timeout `{"reason": "kill_timeout", "steps": 4, "points": 2, "max_per_point": 2, "share": 0.5}`、no_victim `{"reason": "no_victim", "steps": 4, "points": 2, "max_per_point": 3, "share": 0.5}`；`blocked_reason_attribution()` 4 行：`(800, 1000, kill_timeout, 2) / (850, 0, no_victim, 3) / (850, 1000, kill_timeout, 2) / (850, 1000, no_victim, 1)`，每行键序 `["link.lmkd.min_adj", "link.lmkd.kill_timeout_ms", "reason", "blocked_steps"]`；Σ steps 8 == Σ blocked_steps == Σ 扁平两列；Σ points 4 == 归属行数；按原因过滤：kill_timeout 在 min_adj `[800, 850]`（timeout 都是 1000、各 2 步）、no_victim 在 `(850, 0)` 3 步与 `(850, 1000)` 1 步；改返回值 / clear 后重算 == 快照，`points` 不变 | 外层键序是原因首次出现顺序：(800,1000) 先见 kill_timeout、(850,0) 再见 no_victim；点 (850,1000) 内按首次被挡的步序——步 1 杀完 v1 后冷却挡（kill_timeout）→ 步 3 冷却解除但没候选（no_victim）；`max_per_point` 取单点最大值（no_victim 的 3 来自 (850,0)） |
| DS | what-if：`min_adj [750, 800, 850]`（走查 CM 网格，timeout 1000 底座）+ 子网格 | `values("lmkd_blocked_steps") == [2, 2, 3]`、kill_timeout `[2, 2, 2]` / no_victim `[0, 0, 1]`；`blocked_reasons()`：kill_timeout `{steps 6, points 3, max_per_point 2, share 0.857143}`、no_victim `{steps 1, points 1, max_per_point 1, share 0.142857}`（6/7、1/7 四舍五入 6 位）；归属 4 行：`(750, kill_timeout, 2) / (800, kill_timeout, 2) / (850, kill_timeout, 2) / (850, no_victim, 1)`（每行键序 `["link.lmkd.min_adj", "reason", "blocked_steps"]`）；`subset({"link.lmkd.min_adj": 850})`：1 点、`blocked_reasons()` `{kill_timeout: {steps 2, points 1, max 2, share 0.666667}, no_victim: {steps 1, points 1, max 1, share 0.333333}}`、归属 2 行；`subset(**{"link.lmkd.min_adj": 750})`：`{kill_timeout: {steps 2, points 1, max 2, share 1.0}}`、归属 1 行；原网格不变 | 750 与 800 等价（kills 2 / blocked 2，都只被冷却挡 2 步），850 多 1 步 no_victim → 3 点合计 7 步；子网格只统计留下来的点，`share` 分母跟着变（2/3、1/3、1.0） |
| DT | what-if 零阻断：CN 底座 `kill_heaviest [True, False]`（走查 CN / CZ / DH 网格）与 `lmkd=None`（`link.low_kb [500]` 单点） | CN：`values("lmkd_blocked_steps") == [0, 0]`、两列全 0、`killed_pids(True) == (303,)` / `killed_pids(False) == (301, 302, 303)`；`blocked_reasons() == {}`、`blocked_reason_attribution() == []`、两点 `lmkd_blocked_reason_counts == {}`；子网格 `subset({"link.lmkd.kill_heaviest": True})` 1 点同样 `{}` / `[]`；`lmkd=None` 单点 `values("lmkd_blocked_steps") == [0]`、`blocked_reasons() == {}` / `blocked_reason_attribution() == []`（两次调用是不同对象） | 没有阻断就没有条目（不补 0 条目、不报除零）；heaviest 两档杀法不同（1 杀 vs 3 连杀）但都补满 min、不在冷却里卡住 → 零阻断（零值基线）；`lmkd=None` 没有阻断记录 → 视图退化为空集合 |
| DU | 代价-收益报告（DI 3 行：`low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`） | `[r.lmkd_blocked_steps for r in rows] == [0, 2, 3]`、行字典 `[{}, {"kill_timeout": 2}, {"kill_timeout": 3}]`；`blocked_reasons() == {"kill_timeout": {"reason": "kill_timeout", "steps": 5, "points": 2, "max_per_point": 3, "share": 1.0}}`（== `grid.blocked_reasons()`，但不是同一对象）；`blocked_reason_attribution()` 2 行：`(timeout 1000, kill_timeout, blocked 2) / (timeout 2000, kill_timeout, 3)`，每行 = 11 个行参数快照 + `reason / blocked_steps`（13 键，行里 `lmkd_min_adj 800 / lmkd_kill_heaviest True / low_kb 500 / protect_low True`）；与 `grid.blocked_reason_attribution()` 的 2 个归属键逐行一致（网格行参数 3 键 `link.low_kb / link.protect_low / link.lmkd.kill_timeout_ms`）；`subset(lmkd_kill_timeout_ms=0)` → `{}` / `[]`、`subset(1000)` → `{kill_timeout: {steps 2, points 1, max 2, share 1.0}}` + 1 行、`subset(2000)` → `{kill_timeout: {steps 3, points 1, max 3, share 1.0}}` + 1 行；`subset(low_kb=500, protect_low=True)` 3 行全留、视图等于全报告（新对象）；默认 `pareto() == [rows[0]]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})` 顺序 timeout `[0, 2000, 1000]`、`detail_rows()` 3 行阻断字典 / 步数不变；改返回值不影响 `rows` / `grid` | 报告视图是 `rows[*].lmkd_blocked_reason_counts` 的聚合，行 ↔ 点 1:1 → 与网格层同名视图必然一致；7.31 / 7.32 的账本 / 明细 / 前沿 / 评分零改动（向后兼容）；timeout 0 行不在冷却里卡住 → 子报告 `{}` |
| DV | 代价-收益 `lmkd=None` 基线报告（走查 DJ：`low (500,) × protect (True,)` 1 行）与子报告 | 行 `lmkd_blocked_reason_counts == {}`、`lmkd_blocked_steps == 0`；`report.blocked_reasons() == {}`、`blocked_reason_attribution() == []`、`grid` 同名视图同样为空；`subset(low_kb=500)` 1 行同样 `{}` / `[]`、`detail_rows()[0]["lmkd_blocked_reason_counts"] == {}` | 没有 LMKD 就没有阻断记录 → 分布 / 归属视图退化为空集合（零值基线），子报告同样可用 |
| DW | 模块级纯函数 `aggregate_blocked_reasons`（不经模拟器） | 入参 `[{"kill_timeout": 2}, {}, {"no_victim": 3, "kill_timeout": 1, "unknown_reason": 1}, {"kill_timeout": 0, "no_victim": -1}]`：外层键序 `["kill_timeout", "no_victim", "unknown_reason"]`；kill_timeout `{steps 3, points 2, max 2, share 0.428571}`、no_victim `{steps 3, points 1, max 3, share 0.428571}`、unknown_reason `{steps 1, points 1, max 1, share 0.142857}`；`iter(...)` / `tuple(...)` / list 入参同结果；`[]` / `[{}, {}]` / `iter([])` / 全 `<= 0` 映射 → `{}`；单原因 `[{"kill_timeout": 5}]` → share 1.0；`[{"no_victim": 1, "kill_timeout": 2}]` → 键序 `["no_victim", "kill_timeout"]`、share 0.333333 / 0.666667；改返回值 / 入参不被改写、再调用互不影响 | 0 / 负数次数忽略（不建条目）；外层键序 = 首次出现顺序（点序 + 点内映射迭代序），不按字典序也不按 `LMKD_BLOCKED_REASONS` 固定顺序；空输入不报错；副本隔离；未知原因也照常聚合（不限于内置两原因） |

**连带同步、测试与基准**

- 连带同步：`memcg_global_whatif.py` 新增 `BLOCKED_BY_REASON_KEYS`、`BLOCKED_REASON_ROW_KEYS`、`aggregate_blocked_reasons`、`MemcgGlobalWhatIfResult.blocked_reasons / blocked_reason_attribution`；`memcg_global_cost_benefit.py` 导入 `aggregate_blocked_reasons` 并给 `MemcgGlobalCostBenefitReport` 加同名 `blocked_reasons / blocked_reason_attribution`（取自 `rows[*].lmkd_blocked_reason_counts`）；`_row_summary` 仍 21、`GLOBAL_SUMMARY_KEYS` 仍 21、`PARETO_METRICS` 仍 6、`OPTIONAL_AXES` 仍 9、`detail_rows()` 键不变；`memcg_global.py` / `zram_compress.py` 零改动；旧测试零改动即过。
- 测试：新建 `tests/test_memcg_global_blocked_reasons.py` 6 例（走查 DR / DS / DT / DU / DV / DW；pytest 583 → 589）。
- 基准：新建 `benchmarks/bench_memcg_global_blocked_reasons.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行）：
  `memcg_global_blocked_reasons_whatif`（CP 2×2 网格 120 轮：每轮 2 次聚合 / 4 个原因条目 / 7 条归属行 / 13 步被挡（全网格 8 + 子网格 5），合计 240 次聚合 / 480 条目 / 840 归属行 / 1 560 步）；
  `memcg_global_blocked_reasons_cost_benefit`（DI 3 行报告 100 轮：每轮 2 次 subset / 2 个原因条目 / 3 条归属行 / 8 步被挡（全报告 5 + 子报告 3）+ 与 `grid.blocked_reasons()` 对照，合计 200 次 subset / 200 条目 / 300 归属行 / 800 步）；
  `memcg_global_blocked_reasons_scale`（6 点放大网格 `min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]` 80 轮：每轮 2 次聚合 / 4 个原因条目 / 9 条归属行 / 20 步被挡（全网格 14 + 子网格 6），合计 160 次聚合 / 320 条目 / 720 归属行 / 1 600 步）。

### 4.21 整机联动跨点视图的 JSON / CSV 导出（7.36）

4.18 ~ 4.20 已经给出 5 张跨点只读视图（`kills_by_pid / kill_timeline / kill_attribution / blocked_reasons / blocked_reason_attribution`），但返回值里还夹着 `tuple`（`ts_ms` / `pids`）、`None`、`bool`、`float`，交付给表格 / CI artifact / 排障复盘时还要再手写一遍序列化——7.35 报告遗留 ⑤ 记的正是「跨点视图无 JSON · CSV 导出」。7.36 新增独立只读导出层 `sysperf/memcg_global_export.py`（纯标准库 `json` / `csv` / `io`，不 import whatif 以避免循环依赖），并给 `MemcgGlobalWhatIfResult` / `MemcgGlobalCostBenefitReport` 各加 `export(kind, *, fmt="json", indent=2)`；不改 5 张视图本身、不加轴、不进 `summary / _row_summary / pareto / score / detail_rows()`。

**4.21.1 口径**

- 常量：`VIEW_KINDS = ("kills_by_pid", "kill_timeline", "kill_attribution", "blocked_reasons", "blocked_reason_attribution")`（名字 == 结果对象 / 报告上的同名方法名）、`EXPORT_FORMATS = ("json", "csv")`、`LIST_JOIN = "|"`；列常量 `KILLS_BY_PID_COLUMNS / KILL_TIMELINE_COLUMNS / BLOCKED_REASON_COLUMNS / KILL_RECORD_COLUMNS / BLOCKED_ATTRIBUTION_COLUMNS` 与 whatif 的 `KILLS_BY_PID_KEYS / KILL_TIMELINE_KEYS / BLOCKED_BY_REASON_KEYS / KILL_RECORD_KEYS / BLOCKED_REASON_ROW_KEYS` 逐项相等（本模块不 import whatif，测试里断言相等）；
- `view_records(kind, view) -> List[Dict[str, Any]]`：把一张视图规范成按原顺序的扁平记录列表（JSON 就绪：`tuple → list` 递归，`None / bool / int / float / str` 保留原生类型，键序保留）——`kills_by_pid` / `blocked_reasons` 入参是 `键 → 条目` 映射，逐条按键序常量重建记录（`pid` / `reason` 已在条目里）；`kill_timeline` 入参是条目序列，按 `KILL_TIMELINE_COLUMNS` 重建（`pids` 元组 → 列表）；两张归属明细保留每行原键序（点 / 行参数在前、归属键在后）。报错都是 `ValueError`：未知视图 `未知视图 'x'（可选: kills_by_pid, kill_timeline, kill_attribution, blocked_reasons, blocked_reason_attribution）`；映射类视图传入非映射 `kills_by_pid 视图必须是映射（键 → 条目）`；序列类视图不可迭代 / 传成字符串·字节·映射 `<kind> 视图必须是条目序列`；条目不是映射 `<kind> 条目必须是映射，得到 <type>`；条目缺必需键 `<kind> 条目缺少键 'x'（需要: ...）`；
- `view_columns(kind, records) -> Tuple[str, ...]`：CSV 表头——固定口径三张直接回常量列（不看记录）；两张归属明细按记录键的**首次出现顺序**求并集，空明细只有归属尾键（`KILL_RECORD_COLUMNS` / `BLOCKED_ATTRIBUTION_COLUMNS`）；
- `encode_cell(value) -> str`：`None → ""`；`bool → "true" / "false"`（小写，先于 `int` 判断）；`tuple / list` 每个元素按同一规则编码后用 `|` 连接（空元组 → `""`），如 `ts_ms (0, 0, 1000)` → `0|0|1000`、`pids (101, 102)` → `101|102`；其余 `str(value)`（`0.8` → `"0.8"`、`1.0` → `"1.0"`）；不负责加引号（交给 `csv.writer`）；
- `export_json(kind, view, *, indent=2) -> str`：`json.dumps(view_records(...), ensure_ascii=False, indent=indent) + "\n"`；`indent=None` → 单行紧凑，`indent=0` 合法；非法 `indent`（非 None、`bool`、非 int、负数）→ `indent 必须是非负整数或 None，得到 {indent!r}`；空视图 → `"[]\n"`；不转义非 ASCII；
- `export_csv(kind, view) -> str`：`csv.writer(io.StringIO(), lineterminator="\n")` 写首行表头 + 每条记录一行（字段 = 表头列，记录缺列按 `None` 编成 `""`，最少引号、`\r` 不进入文本）；空视图只有表头行（固定口径视图 7 / 5 / 5 列，归属明细回退 7 / 2 个尾键）；
- `export_view(kind, view, *, fmt="json", indent=2)`：先校验 `kind`、再校验 `fmt`（未知格式 `未知导出格式 'yaml'（可选: 'json', 'csv'）`），`csv` 分支忽略 `indent`；
- 结果对象层：`result_view(result, kind)`（`getattr(result, kind)()`，对象没有该方法 → `<TypeName> 不支持视图 'kind'`）、`export_result_view(result, kind, *, fmt="json", indent=2)`、`export_all_views(result, *, fmt="json", indent=2)`（`{kind: text}`，键序 = `VIEW_KINDS`）；`MemcgGlobalWhatIfResult.export(kind, *, fmt="json", indent=2)` 与 `MemcgGlobalCostBenefitReport.export(...)` 委托 `export_result_view`；
- 只读与不变：导出不改视图对象、不改结果 / 报告对象（视图方法本身返回副本），每次调用新字符串；不写文件（落盘由调用方决定）；模拟器 / `memcg_global.py` / whatif 标量口径 / 代价-收益账本零改动；子网格 `subset()` 与子报告 `subset(...)` 上同名导出只含子集（`lmkd=None` → `"[]\n"` 或只有表头）。

**4.21.2 走查 DX ~ EC**

公共底座同 4.20.2（CI 底座 + CN 底座 + DI 3 行报告 + `lmkd=None` 基线；DF 网格 = `link.lmkd.min_adj [800, 850]` 2 点，点序 `(800) / (850)`；DI 报告 = `low_kb (500,) × protect_low (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]` 3 行）。

| 走查 | 对象 / 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| DX | what-if：DF 网格 5 张视图的 `export(kind)`（默认 JSON） | 常量 `VIEW_KINDS` 5 项 / `EXPORT_FORMATS` `("json", "csv")` / `LIST_JOIN "|"`，5 组列常量 == whatif `*_KEYS`；`kills_by_pid` → `[{pid 101, name v1, group app, oom_score_adj 900, kills 2, freed_kb_total 200, ts_ms [0, 0]}, {pid 102, v2, app, 800, 1, 100, [1000]}]`；`kill_timeline` → `[{ts_ms 0, kills 2, freed_kb_total 200, pids [101], points 2}, {1000, 1, 100, [102], 1}]`；`kill_attribution` 3 行 `(800, 0, 101, v1, 900, 100) / (800, 1000, 102, v2, 800, 100) / (850, 0, 101, v1, 900, 100)`（每行 8 键 = `link.lmkd.min_adj` + 7 个击杀键，`reason` 全 `lmkd_under_min`）；`blocked_reasons` → `[{kill_timeout, steps 4, points 2, max_per_point 2, share 0.8}, {no_victim, 1, 1, 1, 0.2}]`；`blocked_reason_attribution` 3 行 `(800, kill_timeout, 2) / (850, kill_timeout, 2) / (850, no_victim, 1)`；文本末尾恰好 1 个 `\n`、`indent=2` 首行 `[\n  {\n    "pid": 101,`、`indent=None` 单行且回读相等、`indent=0` 回读相等；`json.loads(export) == view_records(kind, 视图)`、记录键序 == 列常量 | JSON 导出把视图原样翻成「记录数组」：元组 → 列表（`ts_ms [0, 0]`、`pids [101]`）、bool / None / float 保留原生类型、固定口径视图按键序常量重建记录、归属明细保留原键序；`res.export(kind) == export_result_view(res, kind) == export_view(kind, 视图)` 三入口同源 |
| DY | what-if：DF 网格 5 张视图的 `export(kind, fmt="csv")` | `kills_by_pid`：`pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms` / `101,v1,app,900,2,200,0\|0` / `102,v2,app,800,1,100,1000`；`kill_timeline`：`ts_ms,kills,freed_kb_total,pids,points` / `0,2,200,101,2` / `1000,1,100,102,1`；`kill_attribution`：`link.lmkd.min_adj,ts_ms,group,pid,name,oom_score_adj,freed_kb,reason` / `800,0,app,101,v1,900,100,lmkd_under_min` / `800,1000,app,102,v2,800,100,lmkd_under_min` / `850,0,app,101,v1,900,100,lmkd_under_min`；`blocked_reasons`：`reason,steps,points,max_per_point,share` / `kill_timeout,4,2,2,0.8` / `no_victim,1,1,1,0.2`；`blocked_reason_attribution`：`link.lmkd.min_adj,reason,blocked_steps` / `800,kill_timeout,2` / `850,kill_timeout,2` / `850,no_victim,1`；`res.export(kind, fmt="csv") == export_view(kind, 视图, fmt="csv") == export_csv(kind, 视图)`；`fmt="csv"` 时 `indent=0` / `None` 文本不变；无 `\r`、恰好 1 个尾换行 | CSV = 首行表头 + 每记录一行、`\n` 换行、最少引号；`ts_ms` / `pids` 这类 tuple 列用 `\|` 连接（`0\|0`、`101`、`101\|102`）；归属明细表头 = 点参数列 + 归属尾键（由记录键首次出现顺序推导） |
| DZ | what-if：CN 底座 `kill_heaviest [True, False]`（无阻断、bool 列）与 `lmkd=None` 单点（`link.low_kb [500]`） | CN：`lmkd_kills [1, 3]`、`blocked_reasons() == {}` / `blocked_reason_attribution() == []` → JSON `"[]\n"`、CSV 仅表头 `reason,steps,points,max_per_point,share\n` / `reason,blocked_steps\n`；`kill_attribution` CSV：`link.lmkd.kill_heaviest,ts_ms,group,pid,name,oom_score_adj,freed_kb,reason` / `true,0,app,303,h,900,400,lmkd_under_min` / `false,0,app,301,l1,900,100,lmkd_under_min` / `false,0,app,302,l2,900,100,lmkd_under_min` / `false,0,app,303,h,900,400,lmkd_under_min`（无 `True` / `False` 大写）；JSON 里 `link.lmkd.kill_heaviest` 是原生 `[True, False, False, False]`、pids `[303, 301, 302, 303]`；`kills_by_pid` → 303 `{2, 800, [0, 0]}`、301 `{1, 100, [0]}`、302 `{1, 100, [0]}`；`kill_timeline` → 单条 `{0, 4, 1000, [303, 301, 302], 2}`。`lmkd=None` 单点：5 张视图 `export(kind)` 全 `"[]\n"`、`export(kind, fmt="csv")` 依次仅表头 `pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms` / `ts_ms,kills,freed_kb_total,pids,points` / `ts_ms,group,pid,name,oom_score_adj,freed_kb,reason` / `reason,steps,points,max_per_point,share` / `reason,blocked_steps`；`view_columns(kind, [])` 分别回 5 组常量列（归属明细 = 7 / 2 个尾键）；子网格同样全空 | 空视图不报错、固定为 `"[]\n"` / 只有表头（归属明细表头回退尾键）；bool 在 JSON 里保持原生、在 CSV 里编成小写 `true/false`（且不先于 int 判断）；CN 无阻断 → 阻断两张视图退化为空集合 |
| EA | 代价-收益报告：DI 3 行（`lmkd_kills [2, 2, 1]`）5 张视图 JSON + CSV | JSON：`kills_by_pid` 101 `{3, 300, [0, 0, 0]}` + 102 `{2, 200, [0, 1000]}`；`kill_timeline` `[{0, 4, 400, [101, 102], 3}, {1000, 1, 100, [102], 1}]`；`kill_attribution` 5 行（timeout `[0, 0, 1000, 1000, 2000]`、pids `[101, 102, 101, 102, 101]`、ts `[0, 0, 0, 1000, 0]`，每行 18 键 = 11 个行参数快照 + 7 个击杀键；`low_kb 500 / protect_low True / compress_ms_per_mb 0.0 / swap_cost_some_per_mb 0.0 / 4 个 zram·compressibility 快照 None / lmkd_min_adj 800 / lmkd_kill_heaviest True`）；`blocked_reasons` `[{kill_timeout, 5, 2, 3, 1.0}]`；`blocked_reason_attribution` 2 行（timeout 1000 / 2000、kt、steps 2 / 3，13 键 = 11 个行参数快照 + 2 个归属键）。CSV：击杀归属表头 = `low_kb,protect_low,compress_ms_per_mb,swap_cost_some_per_mb,zram_compress_ms_per_mb,zram_compress_incompressible_ms_per_mb,zram_compress_some_per_compress_ms,group_compressibility,lmkd_min_adj,lmkd_kill_timeout_ms,lmkd_kill_heaviest,ts_ms,group,pid,name,oom_score_adj,freed_kb,reason`，首条数据行 `500,true,0.0,0.0,,,,,800,0,true,0,app,101,v1,900,100,lmkd_under_min`（None → 空串、bool → true、float 0.0 → `0.0`，文本无 `None` / `True` / `False`），每行 18 字段；`blocked_reasons` CSV 数据行 `kill_timeout,5,2,3,1.0`；阻断归属 2 行 `...,800,1000,true,kill_timeout,2` / `...,800,2000,true,kill_timeout,3`（13 字段）；`kills_by_pid` / `kill_timeline` CSV 与 `grid` 同名导出一致，`kill_attribution` CSV 表头不同（行参数快照 vs 3 个规范轴名）但行数同为 6、7 个击杀键逐行一致；`export_all_views(report)` 键序 = `VIEW_KINDS` 且与逐视图导出一致 | 报告视图取 `rows` 口径（行 ↔ 点 1:1）：固定口径视图与 grid 完全一致，归属明细只差点参数列；11 个行参数快照在前、归属键在后由 `_row_view(row).params` 的键序自然决定（不用手写列名）；`0.0` 是 float、`True` 是 bool、`None` 是缺省快照 → 三种单元格编码各走一条分支 |
| EB | 校验 / 单元格编码 / 列推导 / 引号 / 只读（what-if DF 网格 + DI 报告） | `encode_cell`：`None ""`、`True "true"`、`False "false"`、`0 "0"`、`1 "1"`、`0.8 "0.8"`、`1.0 "1.0"`、`"a,b" "a,b"`、`() ""`、`(0, 0, 1000) "0\|0\|1000"`、`(101, 102) "101\|102"`、`[True, None, 2] "true\|\|2"`；报错文案（`ValueError`）：未知视图 `未知视图 'nope'（可选: kills_by_pid, kill_timeline, kill_attribution, blocked_reasons, blocked_reason_attribution）`（`export_view` / `export_json` / `export_csv` / `export_result_view` / `result_view` / `res.export("nope")` / `res.export("nope", fmt="csv")` / `report.export("nope")` 都先报它）、未知格式 `未知导出格式 'yaml'（可选: 'json', 'csv'）`（`export_view` / `export_result_view` / `export_all_views` / `res.export` / `report.export`）、`indent 必须是非负整数或 None，得到 -1` / `True` / `1.5` / `-3`（`indent=0` / `None` 合法且回读一致）、缺键 `kills_by_pid 条目缺少键 'name'（需要: pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms）`、`kills_by_pid 条目必须是映射，得到 str`、`kills_by_pid 视图必须是映射（键 → 条目）` / `blocked_reasons 视图必须是映射（键 → 条目）`、`kill_timeline 视图必须是条目序列`（`123` / `"abc"` / `{}` 都报）、`kill_timeline 条目必须是映射，得到 int`、`kill_attribution 条目必须是映射，得到 int`、`kill_attribution 条目缺少键 'group'（需要: ts_ms, group, pid, name, oom_score_adj, freed_kb, reason）`、`blocked_reason_attribution 条目缺少键 'reason'（需要: reason, blocked_steps）`、`blocked_reason_attribution 视图必须是条目序列`（传 dict 也报）、`object 不支持视图 'kills_by_pid'`；`view_columns` 归属明细并集 `("a", "reason", "blocked_steps", "b")`（两行 `{a, reason, blocked_steps}` + `{b, a, reason, blocked_steps}`）；含逗号单元格 `"a,b"` 由 `csv.writer` 加引号 → `reason,blocked_steps,extra\n"a,b",1,x\n`；生成器 / 元组入参可导出且与视图一致；只读：导出前后 `kills_by_pid() / kill_attribution() / blocked_reasons()` 快照相等、`res.points[0].lmkd_killed_pids == (101, 102)`、`lmkd_blocked_reason_counts == {"kill_timeout": 2}` / `{"kill_timeout": 2, "no_victim": 1}`、报告行 `lmkd_kill_records` 长度 `[2, 2, 1]` 不变；`export_all_views` 键序 = `VIEW_KINDS`、`indent` 透传、CSV 与逐视图一致 | 校验分两层：`kind` / `fmt` 先校验（报错顺序固定），视图内容在 `view_records` 里校验并给出缺哪个键、需要哪些键；`indent=True` 因 `bool` 是 `int` 子类要单独拦；CSV 引号只由 `csv.writer` 负责（`encode_cell` 只做编码）；导出是纯读，重复调用结果逐字相同 |
| EC | 子网格 / 子报告导出（DF `subset(min_adj=850)`、DI `subset(timeout=1000)` / `subset(timeout=0)`、`lmkd=None` 报告 `subset(low_kb=500)`） | what-if 子网格：`kills_by_pid` 101 `{1, 100, [0]}` + CSV `101,v1,app,900,1,100,0`；`kill_timeline` `[{0, 1, 100, [101], 1}]`；`kill_attribution` 1 行 `(850, 0, app, 101, v1, 900, 100, lmkd_under_min)`；`blocked_reasons` 2 条 `kill_timeout {2, 1, 2, 0.666667}` + `no_victim {1, 1, 1, 0.333333}` + CSV 同值；阻断归属 2 行 `(850, kill_timeout, 2) / (850, no_victim, 1)`；原网格仍是 3 行击杀 / 3 行阻断 / 2 个 pid 条目。报告 `subset(timeout=1000)`：101 `{1, 100, [0]}` + 102 `{1, 100, [1000]}`、时间轴 2 行 `(ts 0：kills 1 / freed 100 / pids [101] / points 1)` 与 `(ts 1000：1 / 100 / [102] / 1)`、击杀归属 2 行（18 字段，`lmkd_kill_timeout_ms 1000`、ts `0` / `1000`）、阻断原因 `[{kill_timeout, 2, 1, 2, 1.0}]`、阻断归属 1 行 `(timeout 1000, kt, 2)`。`subset(timeout=0)`：阻断两张视图 JSON `"[]\n"` / CSV 仅表头；击杀视图照常（101 `{1, 100, [0]}` + 102 `{1, 100, [0]}`、时间轴 `[{0, 2, 200, [101, 102], 1}]`、2 行归属）；全报告仍是 5 行 / 2 条阻断。`lmkd=None` 报告：5 张视图 `"[]\n"`、CSV 仅表头（击杀归属回退 `ts_ms,group,pid,name,oom_score_adj,freed_kb,reason`、阻断归属回退 `reason,blocked_steps`），`subset(low_kb=500)` 同样空 | 子网格 / 子报告导出只把「当前对象里的视图」翻成文本，不会回头去读原网格 / 原报告；零阻断子报告只影响阻断两张视图；`lmkd=None` 下击杀与阻断两张归属明细都走「空 rows → 归属尾键表头」回退 |

**连带同步、测试与基准**

- 连带同步：新增 `code/python/sysperf/memcg_global_export.py`（`VIEW_KINDS / EXPORT_FORMATS / LIST_JOIN / 5 组列常量 / view_records / view_columns / encode_cell / export_json / export_csv / export_view / result_view / export_result_view / export_all_views`）；`memcg_global_whatif.py` 导入 `export_result_view` 并给 `MemcgGlobalWhatIfResult` 加 `export(kind, *, fmt="json", indent=2)`；`memcg_global_cost_benefit.py` 同样导入并给 `MemcgGlobalCostBenefitReport` 加 `export(...)`；`sysperf/__init__.py` 补 7.36 说明与新模块条目；`code/README.md` 对照表两行 + 基准命令链、根 `README.md` 知识点行同步；5 张视图、`summary` / `_row_summary` / `GLOBAL_SUMMARY_KEYS` / `PARETO_METRICS` / `OPTIONAL_AXES` / `detail_rows()` / `subset()` 口径全部不变；`memcg_global.py` / `zram_compress.py` 零改动；旧测试零改动即过。
- 测试：新建 `tests/test_memcg_global_export.py` 6 例（走查 DX / DY / DZ / EA / EB / EC；pytest 589 → 595）。
- 基准：新建 `benchmarks/bench_memcg_global_export.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MEMCG_GLOBAL_EXPORT ALL PASS`）：
  `memcg_global_export_whatif`（DF 网格 120 轮：每轮 `res.export` 5 JSON + 5 CSV = 10 次导出 / 12 条记录（2+2+3+2+3）/ CSV 行 3+3+4+3+4 = 17；合计 1 200 次导出 / 1 440 条记录）；
  `memcg_global_export_cost_benefit`（DI 3 行报告 100 轮：每轮 10 次导出 / 12 条记录（2+2+5+1+2）/ CSV 行 3+3+6+2+3 = 17（含 18 字段击杀归属行、13 字段阻断归属行）；合计 1 000 次导出 / 1 200 条记录）；
  `memcg_global_export_scale`（6 点放大网格 `min_adj [800, 850, 950] × kill_timeout_ms [0, 1000]` 80 轮：每轮 10 次导出 / 18 条记录（2+2+6+2+6）/ CSV 行 3+3+7+3+7 = 23，`lmkd_kills [2, 2, 1, 1, 0, 0]`、击杀归属 Σ freed 600、阻断原因 `kill_timeout {4, 2, 2, 0.285714}` + `no_victim {10, 4, 3, 0.714286}`；合计 800 次导出 / 1 440 条记录）。
### 4.22 整机联动跨点网格的区间 / 多取值切片（7.37）

4.19 / 4.20 的 `subset(criteria=None, **kwargs)` 只能按「轴 → 单个取值」做等值过滤（内部委托 `select_subgrid`，取值必须 `in axis_values[canon]`）：真机调参时更常问的是「`min_adj` 取 800 或 900 的这几档」「`kill_timeout_ms` 在 0 ~ 500 之间（含端点）」「`low_kb` 大于等于 500」——等值切片只能一次选一个值、区间要自己逐档拼。7.37 把「轴 → 切片条件」推广成 4 种写法（闭合 7.36 报告遗留②「`subset()` 只支持等值切片，不支持区间 / 多取值集合」），只新增只读纯函数层 `sysperf/memcg_global_slice.py`，`subset / select_subgrid` 与全部旧常量零改动。

**4.22.1 口径**

- 新模块 `sysperf/memcg_global_slice.py`（纯标准库，只 `from .whatif_query import format_params`，不 import `memcg_global_whatif` 避免循环依赖）：`AxisWindow` / `spec_matches` / `slice_points`，以及常量 `_SUPPORTED_SPECS`、`_EMPTY_CRITERIA_MESSAGE = "slice_grid 至少需要一个轴条件"`、`_MAPPING_CRITERIA_MESSAGE = "切片条件必须是 轴名 → 取值 映射"`。
- `AxisWindow(lo=None, hi=None, lo_inclusive=True, hi_inclusive=True)`（frozen dataclass）：显式区间条件，`lo / hi` 可为 `None` 表示该端不设界、默认两端闭；`contains(value)` 只判断**非 bool 数值**（`bool / str / None → False`；闭端 `<= / >=`、开端 `< / >`）；`matches(values)` 按原顺序返回落在区间内的取值元组（不改入参）；`repr` 形如 `AxisWindow(lo=800, hi=900, lo_inclusive=True, hi_inclusive=True)`。`__post_init__` 立即校验（按此顺序）：flags 非 bool → `AxisWindow 的 lo_inclusive / hi_inclusive 必须是 bool`；两端都 `None` → `AxisWindow 至少要给 lo 或 hi 之一`；边界是 bool 或非 `(int, float)` → `AxisWindow 的 lo|hi 必须是数值或 None，得到 ...`；两端都有时 `not (lo <= hi)` → `AxisWindow 区间非法：lo=... 大于 hi=...`（NaN 走这条）；`lo == hi` 但至少一端开区间 → `AxisWindow 区间为空：lo == hi（...）但至少一端为开区间`。
- `spec_matches(spec, value)` 单值谓词（代价-收益报告过滤行时复用）：`AxisWindow → contains`；`range` → 非 bool 数值的 `value in spec`；`list / tuple / set / frozenset` → 成员判断（元素间 OR、允许重复）；`dict` 等映射 → `ValueError("切片条件 ... 不支持（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）")`；其余标量 → `value == spec`（bool 标量按 `==` 匹配，如 `True` 只等值 `True`）。
- `slice_points(points, axis_names, axis_values, criteria, *, canonicalize=None) -> (kept_points, narrowed_axis_values)` 纯函数：`canonicalize` 为可选的轴名归一回调（what-if 侧传 `canonical_global_axis_name`；`None` 表示 `criteria` 的键已是规范轴名）；`criteria` 非 Mapping → `切片条件必须是 轴名 → 取值 映射`、空 → `slice_grid 至少需要一个轴条件`；逐轴：轴名归一后不在 `axis_names` → `未知轴 '...'（本网格的轴: ...）`；`_validate_spec` 校验（统一以 `轴 '<原始轴名>'` 起头）：`AxisWindow` 无匹配 → `轴 '...' 的区间切片 AxisWindow(...) 没有匹配任何取值（可选: [...]）`、`range` 无匹配 → `轴 '...' 的 range 切片 range(...) 没有匹配任何取值（可选: [...]）`、空多取值（4 种容器都算）→ `轴 '...' 的多取值切片不能为空`、多取值成员越界 → `轴 '...' 的取值 ... 不在本网格里（可选: [...]）`、映射条件 → `轴 '...' 的切片条件 {...} 不支持（...）`、标量越界 → `轴 '...' 的取值 ... 不在本网格里（可选: [...]）`。过滤：多轴 AND、单轴条件内部 OR；`kept_points` 保持 `points` 原顺序并复用不可变点对象；空 → `按条件 {轴=值} 过滤后没有任何点`（`format_params(canon_criteria)`）；`narrowed_axis_values` 保留 `axis_names` 的全部轴（不删轴），每个轴的取值元组收窄为「该轴在 `kept_points` 里实际出现过的取值」，仍按原 `axis_values` 顺序（例如条件 `[900, 800]` 收窄成 `(800, 900)`，与条件书写顺序无关）。
- `MemcgGlobalWhatIfResult.slice_grid(criteria=None, **kwargs)`：`criteria` 映射（非映射 → `切片条件必须是 轴名 → 取值 映射`）与关键字参数两用、同名轴以关键字为准 → 合并后委托 `slice_points(..., canonicalize=canonical_global_axis_name)` → 返回**新的** `MemcgGlobalWhatIfResult(axis_names=self.axis_names, axis_values=narrowed, points=kept)`；原网格不变，子网格上 `find / values / marginal / pivot / pivot_n / pareto / score / rows / 详情 / 跨点视图 / export / subset / slice_grid` 照常可用；单值标量条件与 `subset` 同语义（轴名、收窄、点对象逐一相同）。`subset / select_subgrid` 与旧常量零改动。
- `MemcgGlobalCostBenefitReport.slice_grid(criteria=None, **kwargs)`：行字段 → 条件（`criteria` 非映射 → `切片条件必须是 行字段 → 取值 映射`；合并后为空 → `slice_grid 至少需要一个轴条件`）；行字段 ∈ `REPORT_SLICE_FIELDS`（11 个，顺序 = `_row_view(row).params` 键序：`low_kb / protect_low / compress_ms_per_mb / swap_cost_some_per_mb / zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms / group_compressibility / lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`）：`group_compressibility` 要求本次扫描指定了 `compressibility_group`（否则 `group_compressibility 切片需要本次扫描指定了 compressibility_group`）并按 `group_compressibility_axis(group)` 拼组轴，其余经 `REPORT_FIELD_AXES` 映射；未知字段 → `未知的行字段 '...'（可用: ...）`；映射出的轴不在 `self.grid.axis_names` → `本次扫描没有扫轴 '...'（已扫轴: ...）`；`grid_sub = self.grid.slice_grid(grid_criteria)`；`rows_sub` 按 `spec_matches(spec, _row_view(row).params.get(name))` 逐字段 AND 过滤（复用原行对象）；`updates` 把 `REPORT_FIELD_AXES`（与指定组时的 `group_compressibility`）对应轴在 `grid_sub.axis_values` 里收窄后的元组写回 → `replace(self, grid=grid_sub, rows=rows_sub, **updates)`；`compressibility_group` 不变、未扫轴仍是空元组；原报告不变；单值标量条件与 `report.subset(...)` 整体相等。
- 只读与不变：切片不改原网格 / 原报告、不改模拟器与代价-收益账本；不改 `subset / select_subgrid`、`aggregate_*`、`export` 等旧实现；`whatif_query` 不变。

**4.22.2 走查 ED ~ EJ**

公共底座同 4.21.2（CI 底座 + CN 底座 + DI 3 行报告 + `lmkd=None` 基线）；主网格 G3 = `run_memcg_global_grid(..., {"link.lmkd.min_adj": [800, 850, 900], "link.lmkd.kill_timeout_ms": [0, 500, 1000]}, link=_ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True), free_kb=200)` → 9 点，点序 = `itertools.product`（min_adj 外层、timeout 内层：`(800, 0) (800, 500) (800, 1000) (850, 0) (850, 500) (850, 1000) (900, 0) (900, 500) (900, 1000)`），`axis_values = {link.lmkd.min_adj: (800, 850, 900), link.lmkd.kill_timeout_ms: (0, 500, 1000)}`。走查只断言参数组合 / 轴取值收窄 / 对象身份 / 视图结构不变量，不手算模拟数值。

| 走查 | 对象 / 网格 | 关键数值 | 读法 |
| --- | --- | --- | --- |
| ED | what-if：G3 9 点网格的 `slice_grid` 多取值 | `{min_adj: [900, 800]}` → 6 点（点序 `(800,0)…(800,1000),(900,0)…(900,1000)`），收窄 `{min_adj: (800, 900), timeout: (0, 500, 1000)}`；`**{min_adj: {800, 850}}` 6 点、`frozenset({800, 850})` 6 点、`tuple (850,)` 3 点；重复 `[800, 800, 850]` 6 点；两轴 `[800, 900] × (0, 1000)` 4 点 `{min_adj: (800, 900), timeout: (0, 1000)}`；`criteria + kwargs` 覆盖 `min_adj=850` 3 点；单值 `{min_adj: 850}` 与 `subset` 轴取值 / 点对象逐一相同；保留点 `id` 均属原网格、原 G 仍 9 点 | 容器同效、条件顺序无关、收窄按原 `axis_values` 序、点对象复用、`slice_grid` 单值 == `subset` |
| EE | what-if：G3 上 `AxisWindow` 区间 | `(800, 850)` 6 点 `{min_adj: (800, 850)}`；`lo=850` 6 点 `(850, 900)`；`hi=800` 3 点 `(800,)`；`lo=800, hi=850, hi_inclusive=False` 3 点 `(800,)`；`lo=850, hi=900, lo_inclusive=False` 3 点 `(900,)`；`(810, 860)` 3 点 `(850,)`；`(850, 850)` 3 点 `(850,)`；浮点 `(849.5, 900.5)` 6 点 `(850, 900)`；两轴 `min_adj lo=850 × timeout hi=500` 4 点 `(850,0)(850,500)(900,0)(900,500)`；`contains(799/901/True/False/"850"/None)` 全 `False`、`AxisWindow(0, 10).contains(True) False`、`AxisWindow(lo=850)` 849 `False` / 850 `True`、`matches((1000, 799, 800, 850, 900, 901)) == (800, 850, 900)`、`matches(()) == ()`、默认值相等 | 区间语义（闭 / 单边 / 开界 / 空档 / 闭点 / 浮点边界 / 两轴 AND）与 bool 不算数值 |
| EF | what-if：G3 上 `range` 切片 | `range(800, 901, 50)` 9 点（轴取值原样）；`range(800, 900)` 6 点 `(800, 850)`；`range(850, 901)` 6 点 `(850, 900)`；`range(801, 899)` 3 点 `(850,)`；`timeout range(0, 501, 500)` 6 点 `(0, 500)`；负步长 `range(900, 799, -100)` 6 点（收窄仍 `(800, 900)`）；`min_adj range(850, 901) × timeout AxisWindow(hi=500)` 4 点；单值 `range(850, 851)` == `subset(min_adj=850)` | Python 半开区间语义、负步长不影响收窄顺序、可与区间混用 |
| EG | what-if：链式切片与子网格视图 | `A = G.slice_grid(min_adj [800, 900])` 6 点 → `B = A.slice_grid(timeout range(0, 1000))` 4 点 `(800,0)(800,500)(900,0)(900,500)`，`B.find({min_adj: 800, timeout: 0}) is G.points[0]`；`B.slice_grid(min_adj [900, 800])` 幂等（轴取值 / 点对象同 B）；`C = B.slice_grid(timeout AxisWindow(lo=500))` 2 点 `(800, 500)(900, 500)`；`C.values("lmkd_kills") == [p.summary["lmkd_kills"] for p in C.points]`、`export("kill_attribution")` 行数 == `Σ len(pt.lmkd_kill_records)` 且每行 `min_adj ∈ (800, 900)` / `timeout == 500` / `reason == "lmkd_under_min"`、`blocked_reason_attribution` 行数 == 子网格非零阻断原因数、`kills_by_pid()` `Σ kills` == 归属行数、`kill_timeline() == aggregate_kill_timeline(pt.lmkd_kill_records ...)`、`C.subset({min_adj: 900})` 1 点 `(900, 500)` 且 `is G.find(...)`；G / A / B 原样 | 链式可叠加、子网格上旧查询 / 视图 / `export` / `subset` 全部照常可用、不可变 |
| EH | 校验报错（what-if 侧） | 空 `slice_grid()` / `{}` → `slice_grid 至少需要一个轴条件`；list 条件 → `切片条件必须是 轴名 → 取值 映射`；`link.lmkd.nope` → `未知的 LinkLmkdConfig 轴字段: ...`；`link.low_kb` → `未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）`；标量 999 → `轴 'link.lmkd.min_adj' 的取值 999 不在本网格里（可选: [800, 850, 900]）`；`[] / () / set() / frozenset()` → `... 的多取值切片不能为空`；`[800, 999]` → 成员 999 越界；`range(100, 200)` → `... 的 range 切片 range(100, 200) 没有匹配任何取值（可选: [800, 850, 900]）`；`AxisWindow(100, 200)` → `... 的区间切片 AxisWindow(lo=100, hi=200, lo_inclusive=True, hi_inclusive=True) 没有匹配任何取值（...）`；`{"a": 1}` → `... 的切片条件 {'a': 1} 不支持（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）`；`AxisWindow` 7 类构造报错（flags / 两端 None / `lo=True` / `hi='900'` / `lo=900 > hi=800` / `lo == hi` 开区间 / `lo=nan, hi=900`）；全部报错后 G 仍 9 点 | 文案精确、校验先于过滤、不改原网格 |
| EI | 纯函数 `slice_points` 与 `spec_matches` | 假点 `SimpleNamespace(params={"a": i})`：`[3, 2]` → kept `(pts[1], pts[2])`（同对象、保序）narrowed `{"a": (2, 3)}`；range `(1, 3)` → `(1, 2)`；`AxisWindow(lo=2)` → `(2, 3)`；标量 2 → `(2,)`；`canonicalize=str.upper` 钩子（键 `a` → 轴 `A`）→ `{"A": (2,)}`；非笛卡尔点集 `(_pt(a=1),)` 条件 `{a: 2}` → `按条件 {a=2} 过滤后没有任何点`；空 `{}` / list / 未知轴 `'b'` 各有报错；`spec_matches`：标量 800/850、list `[800, 900]`、tuple / set / frozenset、`range(800, 900)`、`range(0, 501, 500)`、`AxisWindow(800, 900)` 与开界、`True/True`、`"adj"/"adj"`，`range(0, 2)` 与 `AxisWindow(0, 1)` 对 `True / False` 均 `False`、`range(0, 10)` 对 `"5"` `False`、`AxisWindow(0, 10)` 对 `None` `False`；dict 条件 → `切片条件 {'a': 1} 不支持（...）` | 纯函数不依赖点类型、bool 不算数值、不支持的映射条件显式报错 |
| EJ | 代价-收益报告 `slice_grid` + what-if bool 轴 | `REPORT_SLICE_FIELDS` 11 项顺序；DI 3 行报告（`low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000)`）：`[0, 2000]` → 2 行复用 `rows[0] / rows[2]`、`lmkd_kill_timeout_ms (0, 2000)`、`grid.axis_values[timeout] (0, 2000)`；`lmkd_kill_timeout_ms=AxisWindow(lo=1000)` → `(rows[1], rows[2])` `(1000, 2000)`；`range(0, 1001, 1000)` → `(rows[0], rows[1])` `(0, 1000)`；单值 `1000` 与 `report.subset(lmkd_kill_timeout_ms=1000)` 整体相等且 `find(...) is rows[1]`；三字段 AND `low_kb AxisWindow(400, 600) × protect_low [True] × timeout [0, 2000]` 2 行 `(rows[0], rows[2])`；`s_one.export("kill_attribution") / export("blocked_reasons", fmt="csv") / grid.kills_by_pid() / grid.blocked_reasons()` 与 `subset` 逐字一致；报错：空 → `slice_grid 至少需要一个轴条件`、list → `切片条件必须是 行字段 → 取值 映射`、`nope` → `未知的行字段 'nope'（可用: ...11 项...）`、`group_compressibility` 缺组 → `group_compressibility 切片需要本次扫描指定了 compressibility_group`、`lmkd_min_adj` → `本次扫描没有扫轴 'link.lmkd.min_adj'（已扫轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）`、1500 → `轴 'link.lmkd.kill_timeout_ms' 的取值 1500 不在本网格里（可选: [0, 1000, 2000]）`、`[]` → `... 的多取值切片不能为空`；`_plain_report`（lmkd=None，1 行）：`low_kb AxisWindow(400, 600)` 1 行、`{protect_low: [True], low_kb: range(500, 501)}` 整网格原样；CN 底座 `kill_heaviest [True, False]`：`[False]` 1 点 `is cn.points[1]` 且与 `subset` 同，`{True, False}` 2 点，`{True}` → `points[0]`，`AxisWindow(0, 1)` 与 `range(0, 2)` 均报 `轴 'link.lmkd.kill_heaviest' 的 ... 没有匹配任何取值（可选: [True, False]）` | 行字段映射 / 复用行对象 / 单值 == `subset` / bool 轴只认等值与多取值，区间与 range 不匹配 bool |

**连带同步、测试与基准**

- 连带同步：新增 `code/python/sysperf/memcg_global_slice.py`（`AxisWindow / spec_matches / slice_points`，228 行）；`memcg_global_whatif.py` 加 `from .memcg_global_slice import slice_points` 与 `MemcgGlobalWhatIfResult.slice_grid`（`find` 风格的 `canonical_global_axis_name` 归一）；`memcg_global_cost_benefit.py` 加 `from .memcg_global_slice import spec_matches`、`REPORT_SLICE_FIELDS`（11 项）与 `MemcgGlobalCostBenefitReport.slice_grid`；`sysperf/__init__.py` / `code/README.md` / 根 `README.md` 条目；`.github/workflows/ci.yml` 的 bench 清单；`subset / select_subgrid / aggregate_* / export` 等旧实现零改动。
- 测试：新建 `tests/test_memcg_global_slice.py` 7 例（走查 ED ~ EJ；pytest 595 → 602）。
- 基准：新建 `benchmarks/bench_memcg_global_slice.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MEMCG_GLOBAL_SLICE ALL PASS`）：
  `memcg_global_slice_whatif_multi`（G3 9 点网格只构建一次，200 轮 × 每轮 12 次 `slice_grid` / 保留 49 个点（6+6+4+6+3+6+3+3+2+4+4+2），合计 2 400 次切片 / 9 800 个保留点；断言点数、首末点参数、收窄取值、点对象身份、三层链式 `is` 身份与原网格不变）；
  `memcg_global_slice_window_scale`（25 点放大网格 `min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000]` 只构建一次，100 轮 × 每轮 14 次 `slice_grid` / 保留 165 个点（15+10+10+5+15+20+20+9+10+5+20+12+9+5）+ 1 次 `subset` 等价核对，合计 1 400 次切片 / 16 500 个保留点；覆盖闭区间 / 单边 / 开界组合 / 空档 / 闭点 / 浮点 / range 正负步长 / 两轴 AND / 两层链式 / 单值 == `subset`）；
  `memcg_global_slice_cost_benefit`（DI 3 行报告只构建一次，150 轮 × 每轮 12 次 `report.slice_grid` / 保留 22 行（2+2+2+2+1+3+2+2+2+1+1+2），合计 1 800 次报告切片 / 3 300 行；断言行对象 `is report.rows[i]` 身份、收窄轴元组、`grid.axis_values`、重复元素去重、左闭右开窗口、子报告再切片与原报告不变）。

### 4.23 跨点视图的阻断原因 × 参数轴透视（7.38）

4.20 / 4.22 的 `blocked_reasons()` 给出「每个原因合计多少步、多少点、最多几步、占几成」，`blocked_reason_attribution()` 给出「每个（点 × 原因）被挡几步」，`subset / slice_grid` 能先把网格缩到关注的参数档位再读这些视图。但调参时还要问一句：「冷却挡杀（`kill_timeout`）到底主要落在 `min_adj` 的哪一档、`kill_timeout_ms` 的哪一列？把 `min_adj` 从 850 降到 800，`no_victim` 那一列会不会被压到 0？」——这需要把阻断原因计数按「原因（行）× 参数轴取值（列）」排成一张透视表，而不是每次人肉按轴分组加总 `detail_rows()`。7.38 新增只读纯函数层 `sysperf/memcg_global_reason_pivot.py`（闭合 7.37 报告遗留「阻断原因按参数列透视表未做」），给两层结果对象各加一个 `blocked_reason_pivot(axes)`；既有 `blocked_reasons / blocked_reason_attribution / subset / slice_grid / export` 与全部旧常量零改动。

**4.23.1 口径**

- 新模块 `sysperf/memcg_global_reason_pivot.py`（纯标准库，只 `from .whatif_query import require_axis`，不 import `memcg_global_whatif` 避免循环依赖）：`pivot_blocked_reasons(points, axis_names, axis_values, axes, *, canonicalize, reason_counts=None)`；`reason_counts` 是回调 `点 → 原因映射`（默认取 `point.lmkd_blocked_reason_counts`）。
- 返回 `原因 → {轴取值元组 → 阻断次数合计}`：
  - 外层原因键：只含真实出现过的原因（某点上该原因次数 > 0），按网格里**首次出现**的先后插入（遍历点序、每点按映射迭代序、次数 <= 0 的条目忽略）——与 `blocked_reasons()` 的外层键序一致；
  - 内层列键：按 `axes` 给定顺序做笛卡尔展开（第 1 个轴最外层、`itertools.product`），每个轴按 `axis_values` 顺序；**每个原因对每一列都有一格**（该列没有阻断就补 0，透视表语义；与 `blocked_reason_counts` 原字典「不补 0」区分）；
  - 单元格：该原因在该列（轴取值组合）上所有点的阻断次数合计（`int` = Σ 点 `reason_counts` 的该原因次数）；
  - 不在 `axis_values` 展开列里的点（手工构造的收窄不一致）整点跳过：不计入任何列、也不产生原因行；
  - 没有任何阻断（空点集 / 各点都空 / 只有 <= 0 的次数）→ `{}`；不修改入参；每次调用都新建嵌套字典（改返回值不影响点 / 下一次调用）。
- 校验（都是 `ValueError`）：`axes` 是字符串或字节 → `axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 '...'`；`axes` 是映射 → `axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {...}`；空序列 → `blocked_reason_pivot 至少需要一个轴`；轴名无法解析 → 由 `canonicalize`（`parse_global_axis`）自己抛（`未知的 LinkLmkdConfig 轴字段: ...` / `无法识别的轴名 ...`）；语法合法但不在本网格 → `require_axis` 的 `未知轴 '...'（本网格的轴: ...）`；归一后重复 → `blocked_reason_pivot 需要 N 个不同的轴（'...' 重复）`（报原始写法，按第 1 个重复项）。
- `MemcgGlobalWhatIfResult.blocked_reason_pivot(axes)`：委托 `pivot_blocked_reasons(..., canonicalize=canonical_global_axis_name)`；`axes` 用 `res.axis_names` 的规范网格轴名（`link.lmkd.min_adj / link.lmkd.kill_timeout_ms / link.lmkd.kill_heaviest / link.low_kb / link.protect_low / ...` 或 `group.<组>.low_kb` 等，与 `find / pivot / slice_grid` 同一套轴名）；子网格 `subset() / slice_grid()` 上列与阻断只含子网格的点（列 = 子网格收窄后的 `axis_values` 展开）。
- `MemcgGlobalCostBenefitReport.blocked_reason_pivot(axes)`：委托 `self.grid.blocked_reason_pivot(axes)`（行 ↔ 点 1:1；子报告 `subset() / slice_grid()` 的 `grid` 已是子网格，透视自动只含子网格的列与阻断）；轴名用 `report.axis_names` 的规范网格轴名（如 `["link.lmkd.kill_timeout_ms"]`、`["link.low_kb", "link.lmkd.kill_timeout_ms"]`），与 `report.blocked_reasons()` 对账：每个原因各列之和 == 该原因 `steps`。
- 只读与不变：不改原网格 / 原报告、不改模拟器与代价-收益账本；不改 `blocked_reasons / blocked_reason_attribution / aggregate_blocked_reasons / subset / slice_grid / export / kills_by_pid / kill_timeline / kill_attribution` 等旧实现；`whatif_query` 与 `memcg_global_export`、`memcg_global_slice` 不变。

**4.23.2 走查 EK ~ EP**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| EK | what-if CP 2×2 网格 `min_adj [800, 850] × kill_timeout_ms [0, 1000]`（4 点，`lmkd_blocked_steps [0, 2, 3, 3]`、点阻断原字典 `{} / {kt: 2} / {nv: 3} / {kt: 2, nv: 1}`）：单轴 / 两轴 / 轴序颠倒 / timeout 单轴 | `[min_adj]` → `{kill_timeout: {(800,): 2, (850,): 2}, no_victim: {(800,): 0, (850,): 4}}`（原因序 kill_timeout → no_victim = 首次出现序）；`[min_adj, timeout]` 4 列 `[(800,0),(800,1000),(850,0),(850,1000)]` → kill_timeout `0/2/0/2`、no_victim `0/0/3/1`；`[timeout, min_adj]` 列转置 `[(0,800),(0,850),(1000,800),(1000,850)]` → no_victim `0/3/0/1`；`[timeout]` → kill_timeout `{0: 0, 1000: 4}`、no_victim `{0: 3, 1000: 1}`；对账：各原因列合计 == `blocked_reasons()[r]["steps"]`（kt 4 / nv 4，全网格 8 == Σ `lmkd_blocked_steps`）；每一列（原因合计）== 该列点的被挡步数（800 → 2，850 → 6）；副本隔离（改返回值不影响 `points` / 下一次调用，`is not`） |
| EL | what-if CM 单轴网格 `min_adj [750, 800, 850]`（`lmkd_blocked_steps [2, 2, 3]`）与子网格 `subset(min_adj=850)` / `slice_grid(min_adj=[750, 850])` / `slice_grid(min_adj=[750])` | 全网格 `{kill_timeout: {750: 2, 800: 2, 850: 2}, no_victim: {750: 0, 800: 0, 850: 1}}`（列合计 kt 6 / nv 1 == `blocked_reasons()`）；`subset(850)` 列收窄 `(850,)` → kt 2 / nv 1；切片 `[750, 850]` → kt `{750: 2, 850: 2}`、nv `{750: 0, 850: 1}`；切片 `[750]` → 只 `{kill_timeout: {(750,): 2}}`（子网格里没出现的 no_victim 不产生原因行）；原网格不变 |
| EM | 零阻断基线：CN bool 轴底座 `kill_heaviest [True, False]`（0 阻断）、其 `subset(kill_heaviest=True)`、`lmkd=None` 的 1 点网格（`low_kb [500]`） | 全部 `{}`，每次调用都是新字典（`is not`） |
| EN | 代价-收益报告：DI 3 行 `low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`（行阻断 `{} / {kt 2} / {kt 3}`） | `report.blocked_reason_pivot(["link.lmkd.kill_timeout_ms"])` → `{kill_timeout: {(0,): 0, (1000,): 2, (2000,): 3}}`，与 `report.grid.blocked_reason_pivot` 相等且 `is not`；`["link.low_kb"]` / `["link.protect_low"]` → `{(500,): 5}` / `{(True,): 5}`；两轴 `[(500,0),(500,1000),(500,2000)]` → `0/2/3`；三轴 `[(500,True,0),...]` 同值；对账 `sum == blocked_reasons()["kill_timeout"]["steps"] == 5`；`subset(lmkd_kill_timeout_ms=1000)` → `{(1000,): 2}`、`subset(0)` → `{}`；`slice_grid(lmkd_kill_timeout_ms=[0, 2000])` → `{(0,): 0, (2000,): 3}`；副本隔离；`lmkd=None` 基线报告 → `{}` |
| EO | 校验与报错：CP 网格上 12 次非法调用 | 单个字符串 / `b"x"` / 映射 `{MIN_ADJ: 1}` / `[]` / `()` / `set()` / `link.low_kb` / `group.bg.low_kb` / `link.lmkd.nope` / `lmkd.min_adj` / 重复 `[MIN_ADJ, MIN_ADJ]` / 三轴重复，各报对应文案；报错不改原结果 |
| EP | 纯函数 `pivot_blocked_reasons`：`SimpleNamespace` 假点、`canonicalize=str.upper`、默认 / 自定义 `reason_counts` 回调 | 小写 `["a", "b"]` 归一为大写；默认读 `lmkd_blocked_reason_counts`；自定义回调下 `count <= 0` 忽略（`zero / neg` 不产生行）；原因首次出现序 `x → y`、每原因对每列补 0；稀疏点集（非笛卡尔）缺列补 0；不在 `axis_values` 展开列里的点整点跳过（不产生 `ghost` 行）；空列表 / 空生成器 → `{}`；生成器 `points` 与列表一致；副本隔离 |

**连带同步、测试与基准**

- 连带同步：新增 `code/python/sysperf/memcg_global_reason_pivot.py`（`pivot_blocked_reasons`，纯标准库只 import `require_axis`）；`memcg_global_whatif.py` 加 `from .memcg_global_reason_pivot import pivot_blocked_reasons` 与 `MemcgGlobalWhatIfResult.blocked_reason_pivot`；`memcg_global_cost_benefit.py` 加 `MemcgGlobalCostBenefitReport.blocked_reason_pivot`（委托 `self.grid`）；`sysperf/__init__.py` / `code/README.md`（对照表两行 + 新行 + bench 命令链）/ 根 `README.md` 条目；`.github/workflows/ci.yml` 的 bench 清单追加 `python benchmarks/bench_memcg_global_reason_pivot.py`（37 → 38 个脚本）。
- 测试：新建 `tests/test_memcg_global_reason_pivot.py` 6 例（走查 EK ~ EP；pytest 602 → 608）。
- 基准：新建 `benchmarks/bench_memcg_global_reason_pivot.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MEMCG_GLOBAL_REASON_PIVOT ALL PASS`）：
  `memcg_global_reason_pivot_whatif`（G3 9 点网格 `min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]` 只构建一次，150 轮 × 每轮 4 次 `blocked_reason_pivot` / 24 列（3+9+9+3：min_adj 单轴 / 两轴 / 轴序颠倒 / timeout 单轴），合计 600 次透视 / 3 600 列；断言原因键序 == `blocked_reasons()`、列键序 == `axis_values` 展开顺序、各原因列合计 == 该原因 `steps`、两轴转置不变量 `p3[r][(t, m)] == p2[r][(m, t)]`、列合计 == 全网格被挡步数、原网格不变）；
  `memcg_global_reason_pivot_scale`（25 点放大网格 `min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000]` 只构建一次，100 轮 × 每轮 4 次 `blocked_reason_pivot` / 50 列（5+5+25+15：min_adj 单轴 / timeout 单轴 / 两轴 / 先 `slice_grid(min_adj=[800, 850, 900])` 再两轴），合计 400 次透视 / 5 000 列；断言列键序、原因键序 == 子网格 `blocked_reasons()`、15 列子网格透视与子网格被挡步数对账、原网格不变）；
  `memcg_global_reason_pivot_report`（DI 3 行报告只构建一次，120 轮 × 每轮 4 次 `report.blocked_reason_pivot` / 11 列（3+3+3+2：timeout 单轴 / timeout × low 两轴 / low × protect × timeout 三轴 / `slice_grid(lmkd_kill_timeout_ms=[0, 2000])` 子报告 timeout 单轴），合计 480 次透视 / 1 320 列；断言列键序、各原因列合计 == 报告 `blocked_reasons()` 的 `steps`、子报告只含子网格的列与阻断、原报告不变）。

### 4.24 阻断原因透视表的 JSON / CSV 导出（7.39）

7.38 的 `blocked_reason_pivot(axes)` 把阻断原因按参数轴取值做成透视表，但返回值是 `原因 → {轴取值元组: 计数}` 的嵌套字典：键是元组（`(800,)` / `(800, 0)`），`json.dumps` 直接序列化会报 `TypeError`；要交给表格 / CI artifact / 排障复盘，还得手工摊平、定表头、处理 bool 与中文。7.36 的 `memcg_global_export.py` 只覆盖 5 张跨点视图（`VIEW_KINDS`），不含 7.38 新增的透视。本节把「透视表 → 文本」也收进同一个纯函数导出层，并给两层结果对象各补一个 `export_blocked_reason_pivot(axes, *, fmt="json", indent=2)`。

**4.24.1 口径**

- 新函数在既有模块 `sysperf/memcg_global_export.py` 内（不新建模块、不 import whatif；复用该模块的 `_check_indent / _check_format / _json_ready / encode_cell / EXPORT_FORMATS`）：
  - 常量：`PIVOT_REASON_COLUMN = "reason"`、`PIVOT_COUNT_COLUMN = "count"`（透视表记录的首列与末列）；
  - `pivot_columns(axes)`：列序 `("reason", *axes, "count")`；
  - `pivot_records(axes, pivot)`：把 `原因 → {轴取值元组: 计数}` 摊平成记录列表——顺序 = 外层（原因）插入序 × 内层（列键）插入序（对 `pivot_blocked_reasons` 的返回值就是「原因首次出现先后 × product 列序」）；每条记录键序 = `pivot_columns(axes)`（`reason → 各轴名 → count`），轴取值经 `_json_ready`（元组 → list，原生类型保留）；空透视表 → `[]`；不改入参、每次返回全新列表与字典；
  - `export_pivot_json(axes, pivot, *, indent=2)`：先校验 `indent`（非负整数或 `None`，`bool` 不算整数），再导出 JSON 记录数组文本（`ensure_ascii=False`、末尾一个 `\n`、`indent=None` → 单行紧凑、空透视表 `"[]\n"`）；
  - `export_pivot_csv(axes, pivot)`：首行表头 `reason,<轴 1>,...,<轴 n>,count` + 每条记录一行（`\n` 换行、`csv.writer` 默认最少引号 → 含逗号 / 双引号 / 换行的单元格加引号且双引号翻倍）；单元格编码沿用 `encode_cell`（`None → ""`、`bool → true|false`、tuple·list → `|` 连接、其余 `str`）；空透视表只剩表头一行；
  - `export_pivot(axes, pivot, *, fmt="json", indent=2)`：先校验 `fmt`（`EXPORT_FORMATS`，未知格式 `未知导出格式 '...'（可选: 'json', 'csv'）`），`csv` → `export_pivot_csv`（忽略 `indent`），其余 → `export_pivot_json`；
- 校验（都是 `ValueError`）：
  - `axes`：字符串 / 字节 → `axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 ...`；映射 → `...不能传映射 ...`；不可迭代 → `axes 必须是轴名序列（如 ['link.lmkd.min_adj']），得到 ...`；空序列 → `透视表导出至少需要一个轴名`；轴名不是非空字符串 → `轴名必须是非空字符串，得到 ...`；与保留列名冲突 → `轴名 'reason' 与保留列名冲突（'reason' / 'count'）`；重复 → `axes 不能包含重复轴名: '...'`；
  - 透视表：不是映射 → `透视表必须是 原因 → {列: 计数} 映射，得到 ...`；某原因的行不是映射 → `透视表原因 '...' 的行必须是 列 → 计数 映射，得到 ...`；列键不是元组 → `透视表列键必须是元组（如 (800,) / (800, 0)），得到 ...`；列键长度 != 轴数 → `透视表列键 (1, 2) 的长度 2 与轴数 1 不符（需要 1 个轴）`；计数不是非负整数（bool / float / str / None / 负数）→ `透视表计数必须是非负整数，得到 ...`；
  - `indent` 沿用 `_check_indent` 文案 `indent 必须是非负整数或 None，得到 ...`；`fmt` 沿用 `_check_format` 文案；校验顺序：`export_pivot` 先 `fmt`、`export_pivot_json` 先 `indent`、`export_pivot_csv` 先 `axes`（忽略 `indent`）；
- 方法：`MemcgGlobalWhatIfResult.export_blocked_reason_pivot(axes, *, fmt="json", indent=2)`：先把非 str / bytes / 映射的 `axes` 物化成列表（生成器也能用），调 `self.blocked_reason_pivot(axes)`（**校验与报错文案完全沿用 7.38**：单个字符串 / bytes / 映射 / 空序列 `blocked_reason_pivot 至少需要一个轴` / 未知轴 `未知轴 '...'（本网格的轴: ...）` / 无法解析轴 / 归一后重复）拿到表，再用 `canonical_global_axis_name` 归一轴名做表头，委托 `export_pivot`；`MemcgGlobalCostBenefitReport.export_blocked_reason_pivot(...)` 委托 `self.grid.export_blocked_reason_pivot(...)`（行 ↔ 点 1:1；子报告 `subset() / slice_grid()` 的 `grid` 已是子网格）；
- 只读与不变：不改原网格 / 原报告、不改透视表与模拟器；不改 7.36 的 `VIEW_KINDS / view_records / export_view / export_all_views / export_result_view` 与 5 视图 `export(kind)`；不写文件、不做文件 I/O（落盘由调用方决定，文本统一 `\n` 换行、`ensure_ascii=False` 保留中文）；每次调用生成新字符串。

**4.24.2 走查 EQ ~ EV**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| EQ | what-if CP 2×2 网格 `min_adj [800, 850] × kill_timeout_ms [0, 1000]`（4 点，`blocked_steps [0, 2, 3, 3]`，kill_timeout / no_victim 各 4 步）的 `export_blocked_reason_pivot` | 两轴 JSON 8 条记录（原因首次出现序 × product 列序）：kill_timeout `(800,0):0 / (800,1000):2 / (850,0):0 / (850,1000):2`、no_victim `(800,0):0 / (800,1000):0 / (850,0):3 / (850,1000):1`；键序 `reason → link.lmkd.min_adj → link.lmkd.kill_timeout_ms → count`；文本逐字 == `json.dumps(records, ensure_ascii=False, indent=2) + "\n"`；`indent=None` 单行（只有一个 `\n`）、`indent=4`；CSV 表头 `reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count` + 8 行；单轴 `[min_adj]` → kill_timeout `800:2 / 850:2`、no_victim `800:0 / 850:4`；轴序颠倒 `[timeout, min_adj]` → 键序 `reason → timeout → min_adj → count`、行序随 product 转置且 `rev_counts == two_counts`；每原因 count 之和 == `blocked_reasons()[原因]["steps"]` == 4；记录数 8 == 原因数 × 列数；与 `export_pivot / export_pivot_json / export_pivot_csv` 逐字符一致；两次调用相等且不同对象、原网格与透视表不变 |
| ER | what-if CM 单轴网格 `min_adj [750, 800, 850]`（`blocked_steps [2, 2, 3]`）与子网格 `subset(min_adj=850)` / `slice_grid([750, 850])` / `slice_grid([750])` | 全网格 JSON 6 条：kill_timeout `750:2 / 800:2 / 850:2`、no_victim `750:0 / 800:0 / 850:1`，CSV 表头 `reason,link.lmkd.min_adj,count` + 6 行；`subset(850)` → 2 条（kill_timeout 2 / no_victim 1）；`slice_grid([750, 850])` → 4 条（列序 750 → 850）；`slice_grid([750])` → 只有 kill_timeout 1 条（子网格里没出现的 no_victim 不产生记录）；原网格导出不变 |
| ES | 零阻断基线：CN bool 轴底座 `kill_heaviest [True, False]`、其 `subset(kill_heaviest=True)`、`lmkd=None` 的 1 点网格 | JSON `"[]\n"`（`indent=0 / None / fmt="json"` 同）；CSV 只剩表头 `reason,link.lmkd.kill_heaviest,count\n`（`lmkd=None` → `reason,link.low_kb,count\n`） |
| ET | 代价-收益报告：DI 3 行 `low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`，及子报告 `subset(1000) / subset(0) / slice_grid([0, 2000])`、`lmkd=None` 基线报告 | `[timeout]` JSON 3 条（`0:0 / 1000:2 / 2000:3`）、CSV 表头 `reason,link.lmkd.kill_timeout_ms,count` + 3 行；与 `report.grid.export_blocked_reason_pivot([timeout])` 逐字符一致；`[low]` CSV `kill_timeout,500,5`；`[protect]` JSON `true`（`is True`）、CSV `kill_timeout,true,5`；`[timeout, low]` 3 条（timeout 外层）；`[low, protect, timeout]` 键序 `reason → low → protect → timeout → count`、CSV 首行 `kill_timeout,500,true,0,0` 起 3 行；三轴 count 之和 == `blocked_reasons()["kill_timeout"]["steps"]` == 5；`subset(1000)` → `(1000,):2`；`subset(0)` → `"[]\n"` / 表头；`slice_grid([0, 2000])` → `0:0 / 2000:3`；`lmkd=None` 基线 → `"[]\n"` / 表头 |
| EU | 校验与报错：what-if 方法、报告方法、模块级纯函数 | 方法侧 8 类 axes 报错与 7.38 `blocked_reason_pivot` 逐字相同（单个字符串 / bytes / 映射 / `[]`·`()`·`set()` / `未知轴 'link.low_kb'（本网格的轴: ...）` / `未知的 LinkLmkdConfig 轴字段: ...` / `blocked_reason_pivot 需要 2 个不同的轴（'...' 重复）`）；`fmt="xml"` → `未知导出格式 'xml'（可选: 'json', 'csv'）`；`indent=-1` / `True` / `"2"` → `indent 必须是非负整数或 None，得到 ...`；CSV 忽略 `indent=-1` 照常导出；生成器 axes == 列表；报告侧透传（DI 没扫 min_adj → `未知轴 'link.lmkd.min_adj'（本网格的轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）`、`fmt="tsv"` 报错）；纯函数 15 类：字符串 / bytes / 映射 / 不可迭代 `123` / 空序列 / 空字符串轴 / 非字符串轴 `1` / 保留列名 `reason`·`count` / 重复轴名 / 透视表非映射 / 行非映射 / 列键非元组 `'x'` / 列键长度 `(1, 2)`·`(1,)` / 计数 `-1`·`True`·`1.0`·`"3"`·`None` / `export_pivot` 先 `fmt` / `export_pivot_json` 先 `indent` / `pivot_columns` 校验；报错不修改原结果 |
| EV | 纯函数假表（CP 表、稀疏表、特殊字符表） | `pivot_columns(["m","t"]) == ("reason","m","t","count")`、元组 / 生成器 axes 同效；`pivot_records` 8 条、每条键序 `["reason","m","t","count"]`、新对象、改返回值不影响入参；稀疏表保持外层插入序（`b_reason` 在 `a_reason` 前）× 行内插入序（不重排）；空表 `[]`；`export_pivot_json(["k"], {}) == "[]\n"`、`export_pivot_csv(["k"], {}) == "reason,k,count\n"`；`export_pivot` 按 `fmt` 分派（csv 忽略 indent）；CSV 引号：原因 `r,with"quote` + 轴取值 `a,b` → `"r,with""quote","a,b",1`（双引号翻倍）；列键元组长度为 1 且元素本身是元组 → JSON `["x","y"]` / CSV `x\|y`（列键元组长度必须 == 轴数，`("x","y")` 配 1 个轴会报 `透视表列键 ('x', 'y') 的长度 2 与轴数 1 不符`）；`None` → JSON `null` / CSV 空串；`True` / `False` → `true` / `false`；`2.5` → `2.5`；indent 2 / 0 / None 的精确 JSON 文本 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_export.py` 追加 7.39 常量（`PIVOT_REASON_COLUMN / PIVOT_COUNT_COLUMN`）与 5 个纯函数（`pivot_columns / pivot_records / export_pivot_json / export_pivot_csv / export_pivot`，复用既有 `_check_indent / _check_format / _json_ready / encode_cell`）；`memcg_global_whatif.py` 加 `export_blocked_reason_pivot(axes, *, fmt="json", indent=2)`（import 行改为 `from .memcg_global_export import export_pivot, export_result_view`）；`memcg_global_cost_benefit.py` 加 `export_blocked_reason_pivot`（委托 `self.grid`，零新 import）；`sysperf/__init__.py`、`code/README.md` 对照表与 bench 命令链、根 `README.md` 同步；不改 5 视图 `VIEW_KINDS / export_all_views / export(kind)` 与既有 608 例测试。
- 测试：新建 `tests/test_memcg_global_pivot_export.py` 6 例（走查 EQ ~ EV；pytest 608 → 614）。
- 基准：新建 `benchmarks/bench_memcg_global_pivot_export.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MEMCG_GLOBAL_PIVOT_EXPORT ALL PASS`）：
  `memcg_global_pivot_export_whatif`（G3 9 点网格只构建一次，150 轮 × 每轮 4 次导出 / 48 条记录（18+6+6+18），合计 600 次导出 / 7 200 条记录；断言记录数、键序、原因分块、各条 count 之和 == 全网格被挡步数（21）、CSV 表头与行数）；
  `memcg_global_pivot_export_scale`（25 点放大网格 `min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000]` 与 `slice_grid(min_adj=[800, 850, 900])` 15 点子网格各只构建一次，100 轮 × 每轮 4 次导出 / 160 条记录（50+50+30+30），合计 400 次导出 / 16 000 条记录；断言全网格 / 子网格记录数、列序 == product、count 之和 == 各自被挡步数）；
  `memcg_global_pivot_export_report`（DI 3 行报告与 `slice_grid(lmkd_kill_timeout_ms=[0, 2000])` 2 行子报告各只构建一次，120 轮 × 每轮 4 次导出 / 11 条记录（3+3+3+2），合计 480 次导出 / 1 320 条记录；断言记录数、三轴键序、JSON bool 保持 true、CSV `kill_timeout,500,true,0,0` 与 count 之和 == 5）。

### 4.25 阻断原因透视表的多口径：steps / points / share（7.40）

7.38 / 7.39 的透视表只按「阻断次数」计数（`steps`）。调参时还会问另外两个问题——「这一列里 `kill_timeout` 占了多少比例、是不是几乎都是冷却挡杀？」「`no_victim` 挡了几个**点**（而不是几步）？」7.40 给 `pivot_blocked_reasons` 增加关键字 `metric`，让同一张透视表支持三种口径，并把透视导出层扩展为可承载占比浮点（`allow_float`）：

**4.25.1 口径**

- `PIVOT_METRICS = ("steps", "points", "share")`：`metric` 必须是其中成员（默认 `"steps"`）；三种口径的外层原因键（首次出现顺序）与内层列键（按 `axes` 顺序做笛卡尔展开、按 `axis_values` 顺序、每列补 0）完全一致，只有单元格算法不同：
  - `"steps"`（默认，阻断次数）：该原因在该列所有点的阻断次数合计（`int`）——与 7.38 逐字段一致；
  - `"points"`（被挡点数）：该列里出现过该原因（该点该原因次数 > 0）的**网格点数**（`int`，同一列内每个点最多计 1、不重计）；各原因列合计 == `blocked_reasons()[原因]["points"]`；
  - `"share"`（列内占比）：`round(该原因在该列的阻断次数 / 该列全部原因阻断次数合计, 6)`（`float`）；列合计为 0 的列恒 `0.0`（不除零）；有阻断的列各原因占比之和 ≈ 1.0（逐格 round 尾差最多 ±n×1e-6）。注意与 `blocked_reasons()[原因]["share"]`（**全网格**占比 = 该原因 steps / 全网格被挡步数）区分：透视的 `share` 是**列内**占比，每列各自归一；
- 模块级纯函数 `memcg_global_reason_pivot.pivot_blocked_reasons(points, axis_names, axis_values, axes, *, canonicalize, reason_counts=None, metric="steps")`，新增类型别名 `PivotCell = Union[int, float]`、`PivotTable = Dict[str, Dict[Tuple[Any, ...], PivotCell]]`；**口径先于 axes 校验**：
  - 未知口径（`'bogus'` / `'SHARE'` / `'step'` / `''` / `None` / `True` / `1` / `['steps']` 等）→ `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`（axes 同时非法也先报口径错）；
  - 其余规则与 7.38 完全一致：`axes` 非法 / 重复 / 空轴、`count <= 0` 忽略、不在 `axis_values` 展开列里的点整点跳过、空点集 / 空生成器 / 全 0 次数 → `{}`（三种口径都）、每次调用新建嵌套字典、不改入参；
- 方法层（关键字 `metric` 默认 `"steps"`）：
  - `MemcgGlobalWhatIfResult.blocked_reason_pivot(axes, *, metric="steps")` 透传 `metric`；`MemcgGlobalCostBenefitReport.blocked_reason_pivot(axes, *, metric="steps")` 委托 `self.grid.blocked_reason_pivot(axes, metric=metric)`（报告与 `grid` 同口径、不同对象；子报告 `subset / slice_grid` 的 `grid` 已是子网格，列随子网格收窄）；
  - `export_blocked_reason_pivot(axes, *, metric="steps", fmt="json", indent=2)`：先调 `blocked_reason_pivot(axes, metric=metric)` 取表（口径 / axes 报错沿用上面文案，口径错先于 `fmt`），再走 `export_pivot(..., allow_float=(metric == "share"))`；
- 导出层 `memcg_global_export.py` 新增 `allow_float`（关键字，默认 `False`，必须 `bool`，非 bool 报 `allow_float 必须是 bool，得到 ...`）并贯穿 `pivot_records / export_pivot_json / export_pivot_csv / export_pivot`：
  - `allow_float=False`（默认）：`count` 仍只收非负整数，报错文案与 7.39 逐字一致（`透视表计数必须是非负整数，得到 ...`，`1.0` / `True` / 负数 / str / None / NaN 都拒）；
  - `allow_float=True`（`metric="share"` 用）：`count` 收非负有限数值（非负 `int` 或有限 `float`，`bool` 不算），负数 / NaN / ±inf / bool / str / None 报 `透视表占比必须是非负数值，得到 ...`；记录里 `count` 保留原类型（`1.0` 仍是 `float`、`1` 仍是 `int`），CSV 经 `encode_cell → str(float)` 输出 `1.0 / 0.666667 / 0.333333 / 0.0`；空表在两种格式下仍 `"[]\n"` / 只剩表头；
  - 校验顺序：`pivot_records` 先 `allow_float` → `axes` → 结构 / 单元格；`export_pivot_json` 先 `indent` → records；`export_pivot_csv` 先 `axes` → records（忽略 `indent`）；`export_pivot` 先 `fmt` → 分派；列键非元组 / 长度不符 / 行非映射等结构文案不变；
- 只读与不变：不改原网格 / 原报告 / `points` 明细 / 透视表；不改 7.36 五视图与 7.39 默认（`metric="steps"`、`allow_float=False`）任何输出。

**4.25.2 走查 EW ~ FD**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| EW | what-if CP 2×2 网格 `min_adj [800, 850] × kill_timeout_ms [0, 1000]`（`blocked_steps [0, 2, 3, 3]`，两原因 steps 各 4 / points 各 2） | 默认 == `metric="steps"` 且新对象：`kill_timeout {(800,0):0,(800,1000):2,(850,0):0,(850,1000):2}` / `no_victim {0,0,3,1}`；`points`：`kill_timeout {0,1,0,1}` / `no_victim {0,0,1,1}`（int）；`share`：`kill_timeout {0.0,1.0,0.0,0.666667}` / `no_victim {0.0,0.0,1.0,0.333333}`（float）；单轴 `[min_adj]`：steps `kt {2,2}` / `nv {0,4}`、points `kt {1,1}` / `nv {0,2}`、share `kt {1.0,0.333333}` / `nv {0.0,0.666667}`；单轴 `[timeout]`：share `kt {0.0,0.8}` / `nv {1.0,0.2}`、points `kt {0,2}` / `nv {1,1}`；轴序颠倒 `[timeout, min_adj]`：share `kt {(0,800):0.0,(0,850):0.0,(1000,800):1.0,(1000,850):0.666667}` / `nv {0.0,1.0,0.0,0.333333}`、points `kt {0,0,1,1}` / `nv {0,1,0,1}`；逐列 `share == round(steps/列合计, 6)`、非零列占比和 ≈ 1.0、零阻断列 `(800,0)` 全 0.0；各原因 steps 列合计 4 / points 列合计 2 == `blocked_reasons()`；副本隔离 |
| EX | what-if CM 单轴网格 `min_adj [750, 800, 850]`（`blocked_steps [2, 2, 3]`，kt steps 6 / points 3，nv steps 1 / points 1）及子网格 `subset(850)` / `slice_grid([750, 850])` / `slice_grid([750])` | 全网格 points `kt {(750,):1,(800,):1,(850,):1}` / `nv {0,0,1}`；share `kt {1.0,1.0,0.666667}` / `nv {0.0,0.0,0.333333}`；子网格列随 `axis_values` 收窄：`subset(850)` points `{1}` / `{1}`、share `{0.666667}` / `{0.333333}`；`slice_grid([750,850])` points `kt {1,1}` / `nv {0,1}`、share `kt {1.0,0.666667}` / `nv {0.0,0.333333}`；`slice_grid([750])` 只剩 `kt`：points `{(750,):1}` / share `{(750,):1.0}`；原网格不变 |
| EY | 零阻断基线：CN bool 轴底座 `kill_heaviest [True, False]`、其 `subset(kill_heaviest=True)`、`lmkd=None` 的 1 点网格 | 三种口径透视都 `{}`（每次新字典）、导出 JSON `"[]\n"`（`indent=None` 同）、CSV 只剩表头 `reason,link.lmkd.kill_heaviest,count\n` / `reason,link.low_kb,count\n` |
| EZ | 代价-收益报告：DI 3 行 `low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`（`kill_timeout` steps 5 / points 2，行明细 `[{}, {kt:2}, {kt:3}]`）及子报告 `subset(1000) / subset(0) / slice_grid([0, 2000])`、`lmkd=None` 基线报告 | 默认 == steps `{(0,):0,(1000,):2,(2000,):3}`；points `{(0,):0,(1000,):1,(2000,):1}`、share `{0.0,1.0,1.0}`，与 `report.grid` 同口径不同对象；单轴 `[low]` points `{(500,):2}` / share `{(500,):1.0}`、`[protect]` points `{(True,):2}` / share `{(True,):1.0}`；两轴 points `{(500,0):0,(500,1000):1,(500,2000):1}` / share `{0.0,1.0,1.0}`；三轴 `{(500,True,0):0,(500,True,1000):1,(500,True,2000):1}` / share `{0.0,1.0,1.0}`；steps / points 列合计 == 报告 `blocked_reasons()`；`subset(1000)` points `{(1000,):1}` / share `{(1000,):1.0}`、`subset(0)` 两侧都 `{}`、`slice_grid([0,2000])` points `0 / 1`、share `0.0 / 1.0`；`lmkd=None` 基线三种口径都 `{}` / `"[]\n"`；原报告 / 行不变 |
| FA | 两层 `export_blocked_reason_pivot(..., metric=...)`：CP 两轴 / 单轴 / 轴序颠倒、零阻断子网格 `subset(min_adj=800, kill_timeout_ms=0)`、DI 报告与 `subset(1000) / subset(0) / slice_grid([0,2000])` | points 两轴 JSON 8 条 == `json.dumps(..., indent=2) + "\n"`（count 全 `int`：`0,1,0,1,0,0,1,1`）、键序 `reason → min_adj → timeout → count`；share 两轴 JSON count `0.0,1.0,0.0,0.666667,0.0,0.0,1.0,0.333333`（全 `float`）、`indent=None / 0` 与 `json.dumps` 逐字一致、`indent=4` 解析相等；points 单轴 CSV `kill_timeout,800,1 / 850,1 / no_victim,800,0 / 850,2`；share 单轴 CSV `kill_timeout,800,1.0 / 850,0.333333 / no_victim,800,0.0 / 850,0.666667`；CSV 忽略 `indent=-1`；轴序颠倒 share CSV 表头 `reason,link.lmkd.kill_timeout_ms,link.lmkd.min_adj,count` + 8 行；默认 == `metric="steps"` 逐字一致；零阻断子网格三种口径 `"[]\n"` / 表头；报告 points JSON 3 条 `0 / 1 / 1`、与 `grid` 逐字一致、CSV `kill_timeout,0,0 / 1000,1 / 2000,1`；share CSV `kill_timeout,0,0.0 / 1000,1.0 / 2000,1.0`；三轴 share CSV `kill_timeout,500,true,0,0.0 / …,1000,1.0 / …,2000,1.0`；`subset(1000)` share CSV 1 行 `1.0`、points JSON 1 条；`slice_grid([0,2000])` points CSV `0,0 / 2000,1`、share CSV `0,0.0 / 2000,1.0` |
| FB | 口径校验与报错 / 优先级：what-if 方法、报告方法、纯函数、导出层 | `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`（枚举 `bogus / SHARE / step / '' / None / True / 1 / ['steps']` 与报告 `median`）；口径先于 axes（`blocked_reason_pivot(min_adj 字符串, metric="bogus")` 仍报口径错）；合法口径下 axes 沿用 7.38 文案（单个字符串 / `未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）` / `未知的 LinkLmkdConfig 轴字段: link.lmkd.nope（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）` / 重复轴 `blocked_reason_pivot 需要 2 个不同的轴（'link.lmkd.min_adj' 重复）`）；导出层 `未知导出格式 'xml'（可选: 'json', 'csv'）`、`indent 必须是非负整数或 None，得到 -1 / True`、`points indent=-1` 先于导出；口径错先于 `fmt`（`metric="bogus", fmt="xml"` 报口径错）；报告侧 `未知导出格式 'tsv'`、`indent 必须是非负整数或 None，得到 '2'`；报错不改原结果 |
| FC | 导出层 `allow_float` 纯函数（`pivot_records / export_pivot_json / export_pivot_csv / export_pivot`） | 默认 / `allow_float=False`：`-1 / True / False / 1.0 / 0.5 / "3" / None / nan` 全报 `透视表计数必须是非负整数，得到 ...`；`True`：`0.5 / 0.0 / 1.0 / 2` 通过且记录保留原类型（`1.0` float、`1` int）；JSON `1.0` 文本、CSV `0.666667 / 0.0 / 1.0`、`export_pivot(... fmt="csv"/"json", indent=None)` 与生成器 axes；空表 `"[]\n"` / 表头；非法值 `-0.001 / -1 / nan / inf / -inf / True / False / "0.5" / None` 报 `透视表占比必须是非负数值，得到 ...`；非 bool 开关 `yes / 1 / 0 / None / [] / {}` 报 `allow_float 必须是 bool，得到 ...`；顺序：`pivot_records` `allow_float` → `axes` → 结构（`透视表必须是 原因 → {列: 计数} 映射，得到 str`、`透视表列键必须是元组（如 (800,) / (800, 0)），得到 'x'`、`透视表列键 (1, 2) 的长度 2 与轴数 1 不符（需要 1 个轴）`）；`export_pivot_json` 先 `indent`；`export_pivot` 先 `fmt`；`export_pivot_csv` 先 `axes` |
| FD | 纯函数 `pivot_blocked_reasons`（`SimpleNamespace` 假点、`canonicalize=str.upper`、默认 / 自定义 `reason_counts` 回调） | `PIVOT_METRICS == ("steps", "points", "share")`；4 点 2×2 假点：steps == 7.38 默认、points `kv {(1,10):0,(1,20):1,(2,10):0,(2,20):1}` / `nv {0,0,1,1}`、share `kv {0.0,1.0,0.0,0.666667}` / `nv {0.0,0.0,1.0,0.333333}`；三种口径原因键序 / 列键序相同、int / int / float 类型；单轴 A：steps `kv {2,2}` / `nv {0,4}`、points `kv {1,1}` / `nv {0,2}`、share `kv {1.0,0.333333}` / `nv {0.0,0.666667}`；自定义回调同列两点都有 `x`：steps `x 7 / y 5`、points 都 `2`、share `x 0.583333 / y 0.416667`（`zero:0 / neg:-2` 忽略）；稀疏点集（`(2,30)` 不在展开列）整点跳过、列补 0 / 0.0：points `kv {(1,10):1, 其余 0}`、share `{(1,10):1.0, 其余 0.0}`；空列表 / 空生成器 / 全 `count <= 0` → 三种口径都 `{}`；生成器 points == 列表结果；副本隔离 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_reason_pivot.py`（整文件重写：`PIVOT_METRICS / PivotCell / PivotTable`、`pivot_blocked_reasons` 加 `metric` 口径与校验）；`memcg_global_whatif.py`（typing 加 `Union`、`blocked_reason_pivot` / `export_blocked_reason_pivot` 加 `metric` 透传与 `allow_float=(metric == "share")`）；`memcg_global_cost_benefit.py`（同上两方法）；`memcg_global_export.py`（`import math`、`_check_allow_float / _check_pivot_value`、四个导出函数加 `allow_float`）；`sysperf/__init__.py` / `code/README.md`（对照表两行 + bench 命令链）/ 根 `README.md` 条目；`.github/workflows/ci.yml` 的 bench 清单追加 `python benchmarks/bench_memcg_global_pivot_metrics.py`（39 → 40 个脚本）。
- 测试：新建 `tests/test_memcg_global_pivot_metrics.py` 8 例（走查 EW ~ FD；pytest 614 → 622）。
- 基准：新建 `benchmarks/bench_memcg_global_pivot_metrics.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MEMCG_GLOBAL_PIVOT_METRICS ALL PASS`）：
  `memcg_global_pivot_metrics_whatif`（G3 9 点网格 `min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]` 只构建一次，150 轮 × 每轮 4 次调用：两轴 points / 两轴 share / 单轴 min_adj share / 两轴 share CSV，合计 600 次调用；断言与首轮参照表逐字段一致且每次新对象、points 各原因列合计 == `blocked_reasons().points`、`share == round(steps/列合计, 6)` 且非零列和 ≈ 1.0、零阻断列全 0.0、int / float 类型、CSV 表头与 `1 + 原因数 × 9` 行、原网格不变）；
  `memcg_global_pivot_metrics_scale`（25 点放大网格 `min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000]` 与 `slice_grid(min_adj=[800, 850, 900])` 15 点子网格各只构建一次，100 轮 × 每轮 4 次调用：全网格 share / 全网格 points / 子网格 share / 子网格 share CSV，合计 400 次调用；断言 25 / 15 列键序、points 全网格合计 == `blocked_reasons().points`、子网格 CSV 只含 15 列 = `1 + 子原因数 × 15` 行、`share` 列内不变量、原网格 / 子网格不变）；
  `memcg_global_pivot_metrics_report`（DI 3 行报告与 `slice_grid(lmkd_kill_timeout_ms=[0, 2000])` 2 行子报告各只构建一次，120 轮 × 每轮 4 次调用：报告 points / 报告 share / 报告 share CSV / 子报告 share CSV，合计 480 次调用；断言 DI 精确值 `kill_timeout steps 5 / points 2`、points `{(0,):0,(1000,):1,(2000,):1}`、share `{(0,):0.0,(1000,):1.0,(2000,):1.0}`、与 `report.grid` 同口径、CSV `kill_timeout,0,0.0 / 1000,1.0 / 2000,1.0`、子报告 CSV `0,0.0 / 2000,1.0`、原报告 / 子报告不变）。

### 4.26 跨点网格的派生指标过滤：filter_grid（7.41）

7.37 的 `slice_grid` / 7.34 的 `subset` 只按「轴 / 行字段的取值」筛选网格点或代价-收益行。调参时还会问：「只看 LMKD 兜底真的杀了进程的点」「只看缺口 ≥ 2 步的点，再看它们的阻断原因透视」「只看 `first_under_min_step` 为 `None`（全程没掉到 min 以下）的点」——这些条件不是轴取值也不是行字段，而是 `values()` 口径的**派生指标**。7.41 新增纯标准库只读层 `sysperf/memcg_global_filter.py` 与两层对象的 `filter_grid(where=None, *, criteria=None, **kwargs)`：

**4.26.1 口径**

- `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`：支持的 6 个比较运算符（顺序即报错提示里的可选列表）；
- `MetricWhere(metric, op, value)`（frozen dataclass，7.41）：单条谓词 `metric <op> value`；构造期按顺序校验：
  - 指标名必须是非空 `str`（`b"k"` / `5` / `""` 报 `指标名必须是非空字符串，得到 ...`）；
  - `op` ∈ `FILTER_OPS`（否则 `未知比较运算符 'bogus'（可选: '==', '!=', '<', '<=', '>', '>='）`）；
  - 阈值不能是 `NaN`（`指标条件 'k' 的阈值不能是 NaN`，`float("nan")`，连 `==` / `!=` 也拒）；
  - `None` 阈值只配 `==` / `!=`（`比较运算符 '>=' 需要非 None 阈值（指标 'k' 得到 None）`）；
  - `bool` 阈值只配 `==` / `!=`（`bool 阈值 True 只支持 == / !=（指标 'protect_low' 用了 '>='）`）；
- `normalize_where(where)`：把条件写法统一成 `MetricWhere` 元组（幂等、保序、不改入参）：
  - `None` / `[]` / `()` / 空迭代器 → `()`；
  - 单个 `MetricWhere` → `(cond,)`；映射 `{"metric","op","value"}`（键必须恰好 3 个，否则 `指标条件映射需要且只包含 metric / op / value 三个键，得到 ['metric', 'op']`）；
  - 三元组 `(metric, op, value)` 或等长 list（`len == 3` 且首元素是 `str`，否则 `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`）；
  - 以上元素的任意可迭代序列（list / tuple / set / 生成器）逐项归一 → `MetricWhere` 元组（多条之间 AND）；序列里混入非条件元素报 `指标条件 5 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或 {"metric", "op", "value"} 映射）`；字符串 / bytes / int 等单值也报同一「不支持」文案；
- `describe_where(conditions)`：报错文案里的 `m op v 且 ...`（空序列 → `（空）`；`None` / `True` 用 `repr` → `first_under_min_step == None` / `protect_low == True` / `s == 'x'`）；
- `metric_matches(actual, cond)`：判定单个指标取值是否满足谓词：
  - `actual is None`：只认 `==` / `!=`（`==` → `cond.value is None`、`!=` → `cond.value is not None`）；大小比较报 `指标 'first_under_min_step' 在该点为 None，只支持 == / !=，不能用 '>='`；
  - `cond.value is None`（`actual` 非 None）：`==` → `False`、`!=` → `True`（构造期已禁止 None 配大小比较）；
  - `bool` 只与 `bool` 比且只认 `==` / `!=`：一侧非 bool 报 `指标 'protect_low' 的取值 True 是 bool，不能与 1 比较` 或 `指标 'lmkd_kills' 的阈值 True 是 bool，但取值 2 不是 bool`；
  - 其余按 `cond.op` 比较（`==` / `!=` 不做类型限制）；类型不可比较（`TypeError`，如 int 与 str 比大小）包成 `指标 'lmkd_kills' 的取值 2 与阈值 'a' 无法比较（>=）`；`NaN` 取值按 Python 语义（`==` / 大小比较 False、`!=` True）、`inf` 正常比较；
- `filter_by_metrics(points, where, *, metric_getter)`：纯函数按条件 AND 过滤任意点序列——保持原顺序并复用对象（返回元组）、不改入参；**短路**：某条条件已失败时不再对该点求后续条件的值（避免无谓取指标 / 避免后续未知指标或不可比较报错）；`where` 经 `normalize_where`（`None` / 空序列 → 全部保留且不求值）；未知指标由 `metric_getter` 自己抛错；
- `narrow_axis_values(axis_names, axis_values, points)`：按保留下来的点（`point.params[轴名]`）收窄 `axis_values`：不删轴、每轴按原 `axis_values` 顺序只留出现过的取值，返回新字典（未出现的轴 `()`）；
- 方法层：
  - `MemcgGlobalWhatIfResult.filter_grid(where=None, *, criteria=None, **kwargs)`：`criteria`（轴名 → 等值映射）/ 关键字参数先走 `subset()` 收窄（**轴条件先于指标条件校验**，报错沿用 `subset` 文案）；只给轴条件不给 `where`（或 `where` 为空序列）时等价 `subset()`（返回该新对象）；两者都没给报 `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；指标名同 `values()`（扁平化 summary 字段含 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 点号键，或派生 `first_under_min_step`），未知指标报 `未知指标 '...'（可用扁平化 summary 字段、first_under_min_step）`；过滤后没有任何点 → `按指标条件 lmkd_kills >= 2 过滤后没有任何点（当前子网格共 2 个点）`；返回**新的**结果（`axis_names` 保留、`axis_values` 收窄、点复用保序），原结果不变；子网格上 `find / values / pivot / blocked_reason_pivot / export / slice_grid / filter_grid` 照常可用；
  - `MemcgGlobalCostBenefitReport.filter_grid(where=None, *, criteria=None, **kwargs)`：`criteria`（行字段 → 切片条件）/ 关键字参数先走 `slice_grid()` 收窄（沿用 `slice_grid` 文案，如 `未知的行字段 'bogus_field'（可用: ...）`、取值越界 `... 的取值 999 不在本网格里（可选: [...]）`）；只给行条件等价 `slice_grid()`；指标名 = `_row_summary` 的 21 个键（`lmkd_kills / lmkd_blocked_steps / under_min_steps / lmkd_blocked_kill_timeout / lmkd_blocked_no_victim / sys_psi_*` 等），未知指标（含不在行摘要里的 `first_under_min_step` 与明细字段）报 `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；逐行 `_row_view → _view_metric → metric_matches`（同样短路）；过滤后没有任何行 → `按指标条件 lmkd_kills >= 9 过滤后没有任何行（当前子报告共 3 行）`；返回 `replace` 出的新报告（`rows` 复用保序、`grid` = 子网格且点与行 1:1 复用、`REPORT_FIELD_AXES`（+ `compressibility_group`）对应轴元组收窄）；
- 只读与不变：不改原网格 / 原报告 / 点 / 行；不改 7.34 ~ 7.40 的 `subset / slice_grid / pivot / export / blocked_reasons` 等任何输出，`summary` / `_row_summary` / `GLOBAL_SUMMARY_KEYS` 不加键。

**4.26.2 走查 FE ~ FJ**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| FE | what-if CP 2×2 网格 `min_adj [800, 850] × kill_timeout_ms [0, 1000]`（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`、`lmkd_blocked_reason_counts.no_victim [0, 0, 3, 1]`） | 6 个运算符：`kills == 1` / `< 2` / `<= 1` → `(850,0),(850,1000)`，`!= 1` / `> 1` / `>= 2` → `(800,0),(800,1000)`；四种写法（`MetricWhere` / 映射 / 三元组 / `["kills", ">=", 2]` / 单元素 list）结果逐字段一致且各自新对象；返回新结果（点对象复用、`axis_names == (MIN_ADJ, TIMEOUT)`、`axis_values == {MIN_ADJ:(800,), TIMEOUT:(0,1000)}` 且是新字典）；全保留（`kills >= 1`）也是新对象且 `axis_values` 等值不同对象；多条件 AND 混写（`kills == 2` + `blocked_steps >= 2` 三元组 + `blocked_steps <= 2` 映射）→ 仅 `(800,1000)`、`axis_values {MIN_ADJ:(800,), TIMEOUT:(1000,)}`；`first_under_min_step == None` → `(800,0)`、`!= None` → 其余 3 点；`lmkd_blocked_reason_counts.no_victim >= 1` → `(850,0),(850,1000)`（值 `[3, 1]`）；原结果不变 |
| FF | what-if 叠加 `subset` 轴条件：`criteria` / 关键字参数、同名轴关键字优先、只给轴条件等价 `subset`、子网格再过滤、过滤后视图、链式、报错优先级 | `criteria={MIN_ADJ:800}` + `kills >= 1` → `(800,0),(800,1000)`、`axis_values {MIN_ADJ:(800,), TIMEOUT:(0,1000)}`；`**{TIMEOUT:1000}` + `blocked_steps >= 2` → `(800,1000),(850,1000)`、`{MIN_ADJ:(800,850), TIMEOUT:(1000,)}`；`criteria={MIN_ADJ:850, TIMEOUT:0}, **{MIN_ADJ:800}` → `(800,0)`；只给轴条件（`criteria` / `where=None` / `where=[]` / `where=()` / `where=iter([])` / `where=[]` + 关键字）逐字段等价 `subset({MIN_ADJ:850})` 且新对象；`subset(800)` 子网格 `blocked_steps >= 2` → 只 `(800,1000)`；`f = blocked_steps >= 2`（3 点 `(800,1000),(850,0),(850,1000)`）上 `find` / `values [2,1,1] / [2,3,3]` / `blocked_reason_pivot([min_adj])` `kt {800:2, 850:2}` / `nv {800:0, 850:4}` / 两轴 share `0.0/1.0/0.0/0.666667` 与 `0.0/0.0/1.0/0.333333` / `export("kills_by_pid")` 101 `{3, 300, [0,0,0]}`、102 `{1, 100, [1000]}` / CSV 透视照常；链式 `kills >= 1` 再 `blocked_steps >= 3` == 一次性双条件（2 点 `(850,0),(850,1000)`）；空结果文案 `按指标条件 lmkd_kills >= 2 过滤后没有任何点（当前子网格共 2 个点）` 与双条件 `lmkd_kills >= 2 且 lmkd_blocked_steps >= 2` 版；优先级：`criteria={MIN_ADJ:999}` 先报取值越界（含 `999` 与 `不在本网格里`）、`criteria={}` → `subset 至少需要一个轴条件`、`criteria=[MIN_ADJ]` → `ValueError`、`criteria={MIN_ADJ:800}` 才报 `指标条件 'bogus' 不支持（...）` |
| FG | `None` / `bool` 指标与未知指标：`first_under_min_step` 大小比较、`lmkd=None` 1 点基线、`protect_low` 两档、未知指标与明细字段 | CP 网格 `first_under_min_step >= 1` 报 `指标 'first_under_min_step' 在该点为 None，只支持 == / !=，不能用 '>='`；`== None` → `(800,0)`、`!= None` → 3 点；`_run({PROTECT:[True]}, link=GlobalLinkConfig(min_kb=0, low_kb=0))` 1 点：`first_under_min_step [None]` / `lmkd_kills [0]` / `blocked_steps [0]` / `protect_low [True]`，`first_under_min_step == None` 保留、`!= None` 空（`按指标条件 first_under_min_step != None 过滤后没有任何点（当前子网格共 1 个点）`）、`kills == 0` 保留、`== 1` / `!= 0` 空；`_run({PROTECT:[True, False]})` `values("protect_low") == [True, False]`：`== True` 1 点 `axis_values {PROTECT:(True,)}`、`!= True` → False 点 `{PROTECT:(False,)}`；`protect_low == 1` 报 `指标 'protect_low' 的取值 True 是 bool，不能与 1 比较`、`lmkd_kills == True` 报 `指标 'lmkd_kills' 的阈值 True 是 bool，但取值 2 不是 bool`、`MetricWhere("protect_low", ">=", True)` 构造报 `bool 阈值 True 只支持 == / !=（指标 'protect_low' 用了 '>='）`；未知指标报 `未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）`，明细字段 `lmkd_killed_pids / lmkd_blocked_reason_counts / lmkd_kill_records` 当指标也报未知指标 |
| FH | pure 层：`MetricWhere` / `normalize_where` / `describe_where` / `metric_matches` / `filter_by_metrics` / `narrow_axis_values` | frozen 改字段抛 `FrozenInstanceError`；构造期：空名 / bytes / int、未知 op、`None` 配 `>=`、`NaN`（`==` 与 `>=` 都拒）、`inf` 合法；`normalize_where`：`None` / `[]` / `()` / 空迭代器 → `()`，单条件 / 映射 / 三元组 / list 三元组 / 三个条件元组 / 混合 list（条件 + 三元组 + 映射）/ 三元组 list / 生成器 / 单元素 list / 幂等；报错：字符串 / bytes / int / 映射缺键 / 多键 / 短元组 / 首元素非 str / `[1]` / `[cond, 5]` / 生成器坏元素；`describe_where` 空 `（空）`、单条、两条 ` 且 ` 连接、字符串 / `None` / `True` repr；`metric_matches`：6 运算符（int / float / str / 相等 / `3.0 >= 3`）、`None` 六种、`bool` 六种（含 `None == True` → False）、int 与 str 双向不可比较文案、`NaN` 六种、`inf`；`filter_by_metrics`：保序复用、调用序列 `[(1,k),(2,k),(3,k)]`、短路 `[(1,k),(1,n),(2,k),(3,k),(3,n)]`、空条件不求值、生成器入参、空点集、getter 抛 `KeyError`；`narrow_axis_values`：按原 `axis_values` 顺序（`(1,3)` 而非出现序 `(3,1)`）、键序不变、单点 / 空点集（各轴 `()`）、不改入参 |
| FI | 代价-收益报告 DI 3 行 `low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000]`（`grid.values`：`lmkd_kills [2, 2, 1]` / `lmkd_blocked_steps [0, 2, 3]` / `under_min_steps [0, 2, 3]`，行 `lmkd_blocked_kill_timeout [0, 2, 3]` / `lmkd_blocked_no_victim [0, 0, 0]`）及 `lmkd=None` 1 行基线 | `kills >= 2` → 2 行（timeout 0 / 1000，行对象复用 `rows[0]/rows[1]`、`grid` 新对象且点复用 `points[0]/points[1]`、`lmkd_kill_timeout_ms == (0, 1000)`、`low_kb (500,)` / `protect_low (True,)`、`grid.axis_values == {LOW:(500,), PROTECT:(True,), TIMEOUT:(0,1000)}`、`grid.values("lmkd_kills") == [2, 2]`、`blocked_steps [0, 2]`）；`("lmkd_blocked_kill_timeout", ">=", 3)` → 1 行 timeout 2000（复用 `rows[2]`、行属性 `[3]` / `no_victim [0]`、`axis_values {LOW:(500,), PROTECT:(True,), TIMEOUT:(2000,)}`、子报告 `kills_by_pid` 101 `{1, (0,)}`、`blocked_reasons() == {"kill_timeout": {steps 3, points 1, max 3, share 1.0}}`、`kill_timeline() == [{"ts_ms":0,"kills":1,"freed_kb_total":100,"pids":(101,),"points":1}]`、`export("kill_timeline")` pids `[101]`、`export_blocked_reason_pivot([TIMEOUT], fmt="csv") == "reason,link.lmkd.kill_timeout_ms,count\nkill_timeout,2000,3\n"`）；`under_min_steps >= 2` → 行 timeout 1000 / 2000、`lmkd_kill_timeout_ms == (1000, 2000)`、`grid.values("under_min_steps") == [2, 3]`；叠加 `slice_grid(lmkd_kill_timeout_ms=[0, 1000])` 再 `blocked_steps >= 2` → 仅 `rows[1]`；关键字 `lmkd_kill_timeout_ms=1000` / `criteria={...:[0, 2000]}` + `kills >= 1` → 2 行 `[0, 2000]`；只给行条件（`criteria` / `where=[]` / `where=None`）等价 `slice_grid([0, 2000])` 且新对象；链式 `kills >= 1` 再 `blocked_steps >= 2` == 一次性双条件 → 行 timeout 1000 / 2000（因为 3 行 kills 全 ≥ 1）；空结果 `按指标条件 lmkd_kills >= 9 过滤后没有任何行（当前子报告共 3 行）`、`kills >= 2` + `lmkd_kill_timeout_ms=2000` → `... 当前子报告共 1 行`；未知指标 `未知的 MemcgGlobalCostBenefitRow 指标 'bogus'`、`first_under_min_step` 不在行摘要报同名文案、双条件第二个 `nope` 报错；行条件先于指标条件（`lmkd_kill_timeout_ms=999` 先报越界、`criteria={"bogus_field":1}` 报 `未知的行字段 'bogus_field'（可用: ...`）；`lmkd=None` 1 行 `grid.values("lmkd_kills") == [0]`：`== 0` 保留、`>= 1` 空；原报告不变 |
| FJ | 校验与报错汇总：无任何条件、where 多种非法写法、不可比较阈值、报错不改原结果 | `filter_grid()` / `(None)` / `([])` / `(())` / `(iter([]))` / `criteria=None` 在 what-if 与报告两侧都报 `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；`"x"` 报不支持文案（两侧）；映射缺键 / 短元组 / 未知运算符 `'~='` / `("lmkd_kills", ">=", None)` 报构造期文案；`MetricWhere("lmkd_kills", ">=", "a")` 在两侧都报 `指标 'lmkd_kills' 的取值 2 与阈值 'a' 无法比较（>=）`；连续报错后 CP 网格仍是 4 点 `(800,0),(800,1000),(850,0),(850,1000)`、`axis_values {MIN_ADJ:(800,850), TIMEOUT:(0,1000)}`，DI 报告仍 3 行 `kills [2, 2, 1]`、timeout `(0, 1000, 2000)` |

**连带同步、测试与基准**

- 连带同步：新建 `code/python/sysperf/memcg_global_filter.py`（`FILTER_OPS`、`MetricWhere`、`normalize_where`、`describe_where`、`metric_matches`、`filter_by_metrics`、`narrow_axis_values`）；`memcg_global_whatif.py` 加 import 与 `MemcgGlobalWhatIfResult.filter_grid`（复用 `subset / metric_value`）；`memcg_global_cost_benefit.py` 加 import 与 `MemcgGlobalCostBenefitReport.filter_grid`（复用 `slice_grid / _row_view / _view_metric / REPORT_FIELD_AXES / group_compressibility_axis`）；`sysperf/__init__.py`、`code/README.md` 对照表与 bench 命令链、根 `README.md` 同步；`.github/workflows/ci.yml` 的 bench 清单追加 `python benchmarks/bench_memcg_global_metric_filter.py`（40 → 41 个脚本）；不改 7.33 ~ 7.40 既有测试。
- 测试：新建 `tests/test_memcg_global_metric_filter.py` 6 例（走查 FE ~ FJ；pytest 622 → 628）。
- 基准：新建 `benchmarks/bench_memcg_global_metric_filter.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MEMCG_GLOBAL_METRIC_FILTER ALL PASS`）：
  `memcg_global_metric_filter_whatif`（CP 4 点网格只构建一次，300 轮 × 每轮 4 次 `filter_grid`：`kills >= 1` 全保留 4 点 / `[kills == 2, blocked_steps >= 2]` 仅 `(800,1000)` 1 点 / `blocked_steps >= 2` + `**{min_adj: 850}` 2 点 / `first_under_min_step != None` 3 点，合计 1 200 次调用 / 每轮留 10 点；断言点对象按 id 复用保序、`axis_values` 与参照一致、每次新对象、原网格不变）；
  `memcg_global_metric_filter_scale`（25 点放大网格 `min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000]` 只构建一次，120 轮 × 每轮 4 次 `filter_grid`：`lmkd_kills >= 0` 25 点 / `lmkd_blocked_steps >= 0` 25 点 / 双条件（`no_victim >= 0` 三元组 + `kill_timeout >= 0` 映射）25 点 / `**{timeout: 1000}` + `blocked_steps >= 0` 5 点，合计 480 次调用 / 每轮留 80 点；断言点 id 序列、`axis_values` 收窄 `{MIN_ADJ:(800,825,850,875,900), TIMEOUT:(1000,)}`、原网格不变）；
  `memcg_global_metric_filter_report`（DI 3 行报告只构建一次，150 轮 × 每轮 4 次 `report.filter_grid`：`kills >= 2` → timeout (0,1000) 2 行 / `blocked_steps >= 2` → (1000,2000) 2 行 / `criteria={"lmkd_kill_timeout_ms":[0,1000]}` + `kills >= 2` → 2 行 / 链式 `kills >= 2` 再 `blocked_steps >= 1` → timeout (1000,) 1 行，合计 600 次调用 / 每轮留 7 行；断言行对象与网格点按 id 复用、`grid.axis_values`、轴元组属性收窄、原报告不变）。

### 4.27 派生指标过滤推广到其余四个 what-if / 代价-收益结果类（7.42）

7.41 的 `filter_grid` 只挂在整机联动两层（`MemcgGlobalWhatIfResult` / `MemcgGlobalCostBenefitReport`，见 4.26）；其余四个结果类——`lmkd_whatif.WhatIfResult`、`memcg_whatif.MemcgWhatIfResult`、`cost_benefit.CostBenefitReport`、`memcg_cost_benefit.MemcgCostBenefitReport`——没有 `subset` / `slice_grid`，想「只看真的杀了进程的点」「只看缺口 ≥ 1 步的网格点」「只看 `peak_some <= 26` 的报告行」仍只能拿 `values()` 自己翻。7.42 把同一套只读过滤层推广过去：四个类各加 `filter_grid(where=None)`，都复用 `memcg_global_filter` 的归一 / 判定 / 收窄纯函数；共享入口只多一个 `check_filter_where(where)`（闭合 7.41 报告 §6 遗留 5「`filter_grid` 只接在整机联动两层」）。

**4.27.1 口径**

- `FILTER_GRID_NO_CONDITIONS = "filter_grid 至少需要一个指标条件（where）"`（7.42，`memcg_global_filter`）：四个新 `filter_grid` 对空 `where`（`None` / `[]` / `()` / `set()` / 空迭代器）的统一报错文案（整机联动两层还有轴条件 `criteria` / 关键字参数，所以文案是「…或轴条件…」；这四个类只按指标过滤，故不带后半句）；
- `check_filter_where(where) -> Tuple[MetricWhere, ...]`（7.42）：`normalize_where(where)` 归一后为空即抛 `FILTER_GRID_NO_CONDITIONS`，否则返回归一元组；单条条件的格式 / 运算符 / 阈值校验仍由 `normalize_where` / `MetricWhere` 给出（`指标条件 ... 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或 {"metric", "op", "value"} 映射）`、`指标条件元组必须是 (metric, op, value) 三元组，得到 ...`、`指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]`）；
- 四个新方法共用的写法与语义：
  - `where`：`MetricWhere(metric, op, value)`（四模块各导出**同一个** `MetricWhere`，即 `memcg_global_filter.MetricWhere` 对象本身，`mod.MetricWhere is MetricWhere`）、映射 `{"metric","op","value"}`、三元组 / 等长 list、它们的任意可迭代序列；多条之间 AND、保序短路（前一条已失败不再求后续条件的值）；运算符 ∈ `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`；
  - 实现完全复用 `filter_by_metrics` + `narrow_axis_values`，返回**同类型的新对象**：`points` / `rows` 保持原顺序并逐 id 复用不可变点 / 行对象、`axis_names` 保留不删轴、`axis_values` 按原顺序只留保留点实际出现过的取值（未出现轴 `()`）；原结果（`axis_values` 字典、点 / 行、轴元组属性）不变；
  - 只读：不改 `summary` / `_row_summary` / `GLOBAL_SUMMARY_KEYS` / `PARETO_METRICS` / `OPTIONAL_AXES` / `COST_METRICS`；
  - 空结果：what-if 侧 `按指标条件 {describe_where} 过滤后没有任何点（当前网格共 {N} 个点）`，报告侧 `按指标条件 {describe_where} 过滤后没有任何行（当前报告共 {N} 行）`（N 取当前对象点数 / 行数，子网格 / 子报告上再过滤按子对象计数）；
  - 子网格 / 子报告上查询照常可用（what-if 侧 `find / values / best / marginal / pivot / pivot3 / pivot_n / pareto / score / rows`；报告侧另有 `rows_by_threshold / rows_by_zram_limit / grid`），支持链式再 `filter_grid`；
- 逐类口径：

| 类 | 方法 | 指标名口径（同 `values()` / `pareto`） | 收窄对象 |
| --- | --- | --- | --- |
| `lmkd_whatif.WhatIfResult` | `filter_grid(where=None)` | `metric_value`：`MemorySimulator.summary()` 字段（`kills` / `lmkd_kills` / `reclaimed_file_kb` / `backpressure_steps` / `psi_peak_some_avg10` ...）+ 派生 `first_kill_step` / `kill_steps`；未知 → `未知指标 '...'（可用 summary 字段、first_kill_step、kill_steps）` | `axis_values`（规范轴名，如 `backpressure.some_threshold`、`lmkd.thrashing_limit`） |
| `memcg_whatif.MemcgWhatIfResult` | `filter_grid(where=None)` | `metric_value`：扁平化 summary 字段（`group.<组>.<字段>` / `*_total` / `free_kb` / `free_floor_kb` ...）+ 派生 `first_oom_kill_step` / `oom_kill_steps`；未知 → `未知指标 '...'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`；`group.<组>.killed_pids` 是 list，可写 `== [302]` | `axis_values`（如 `group.bg.high_kb`、`memcg.zram_limit_kb`） |
| `cost_benefit.CostBenefitReport` | `filter_grid(where=None)` | `_row_metric`：`CostBenefitRow` 的数值字段 / 属性（`peak_some` / `swapped_kb` / `backpressure_compress_ms` / `kills` / `total_reclaimed_kb` / 轴快照 `some_threshold` / `zram_limit_kb` / `compress_ratio` ...）；未知 → `未知的 CostBenefitRow 指标 '...'`（拿规范轴名 `backpressure.some_threshold` 当指标名同样是未知）；字符串字段 `zram_compress_order` → `指标 'zram_compress_order' 不是数值: 'adj'` | `grid`（子网格 + `axis_values`）、`rows`、`REPORT_FIELD_AXES`（17 条，覆盖除 `grid / rows` 外全部轴元组字段，顺序 = 字段声明顺序） |
| `memcg_cost_benefit.MemcgCostBenefitReport` | `filter_grid(where=None)` | `_view_metric(_row_view(row), name)`：`_row_summary` 20 键（`high_kb` / `zram_limit_kb` / `compress_ms_per_mb` / `compress_ratio` / `group_peak_usage_kb` / `free_floor_kb` / `throttled_steps` / `high_events` / `reclaimed_file_kb` / `swapped_kb` / `total_reclaimed_kb` / `compress_ms` / `swap_cost_some` / `psi_peak_some_avg10` / `oom_kills` / `zram_peak_kb` / `swap_in_kb` / `swap_in_ms` / `swap_in_cost_some` / `total_swap_ms`）；未知（含 `first_oom_kill_step` 与规范轴名）→ `未知的 MemcgCostBenefitRow 指标 '...'` | `grid`、`rows`、`REPORT_FIELD_AXES`（6 条：`zram_limit_kb / compress_ms_per_mb / compress_ratio / swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`）+ 按 `HIGH_KB_AXIS_TEMPLATE.format(group=self.group)` 收窄 `high_kb`；`group` 不变 |

**4.27.2 走查 FK ~ FQ**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| FK | `lmkd_whatif.WhatIfResult.filter_grid`：走查 D 2×2 网格 4 点（`backpressure.some_threshold [40.0, 6.0] × ro.lmk.thrashing_limit [50.0, 300.0]`：`kills [1,0,0,0]`、`first_kill_step [2,None,None,None]`、`reclaimed_file_kb [600,600,800,800]`、`backpressure_steps [0,0,2,2]`、`backpressure_file_kb [0,0,400,400]`） | `kills >= 1` → 仅 P0，`axis_values {backpressure.some_threshold: (40.0,), lmkd.thrashing_limit: (50.0,)}`、`sub.points[0] is result.points[0]`；四种写法（`MetricWhere` / 映射 / list 三元组 / 单元素 list）逐点一致；子网格 `pivot(..., "kills") == {(40.0, 50.0): 1.0}`、`find({"backpressure.some_threshold": 40.0}) is points[0]`、`values("kills") == [1]`；`reclaimed_file_kb >= 800` → P2/P3（`some (6.0,)`、`thrash (50.0, 300.0)`、`backpressure_steps [2, 2]`）；两条 AND `[kills >= 1, backpressure_steps == 2]` → 仅 P0；`first_kill_step == None` → P1/P2/P3（轴值与原网格同）、`== 2` / `!= None` → P0；链式 `kills == 0`（P1/P2/P3）→ `reclaimed_file_kb >= 800`（P2/P3）→ `backpressure_steps <= 1` 报 `按指标条件 backpressure_steps <= 1 过滤后没有任何点（当前网格共 2 个点）`；空结果 `[kills >= 1, backpressure_steps >= 1]` 报 `...（当前网格共 4 个点）`；未知 `nope`、5 种空 `where`、`kills == True`（`指标 'kills' 的阈值 True 是 bool，但取值 1 不是 bool`）、`kills >= "a"`（`无法比较（>=）`）各文案；报错后原网格仍 4 点且坐标不变 |
| FL | `memcg_whatif.MemcgWhatIfResult.filter_grid`：走查 O 6 点（`group.bg.high_kb [0,1000,1600] × memcg.zram_limit_kb [0,1000]`：`group.bg.throttled_steps [0,0,3,1,2,0]`、`group.bg.swapped_kb [0,0,0,900,0,600]`、`free_kb [2700,2700,2900,3350,2900,3200]`、`first_oom_kill_step` 全 None、`oom_kill_steps` 全 0）与走查 P 6 点（`group.app.max_kb [0,1300,1600] × memcg.compress_ratio [2.0,4.0]`：`oom_kills_total [0,0,1,1,0,0]`、`first_oom_kill_step [None,None,3,3,None,None]`、`oom_kill_steps [0,0,1,1,0,0]`） | O：`throttled_steps == 0` → P0/P1/P5，high 收窄 `(0, 1600)`、`marginal("memcg.zram_limit_kb", "free_kb") == {0: 2700.0, 1000: 2950.0}`；`>= 1` → P2/P3/P4，high `(1000, 1600)`；AND `[throttled >= 1, swapped >= 1]` → 仅 P3（两轴单值、`free_kb [3350]`、`group.bg.peak_usage_kb [1500]`、`group.bg.oom_kills [0]`）；`first_oom_kill_step == None` 全 6 点、轴值不变但仍是新对象且点逐 id 复用；`oom_kills_total >= 1` 报 `按指标条件 oom_kills_total >= 1 过滤后没有任何点（当前网格共 6 个点）`、未知 `no_such` 报扁平化文案。P：`oom_kills_total >= 1` → P2/P3，`group.app.max_kb (1300,)`、`compress_ratio (2.0, 4.0)`、`group.app.killed_pids [[302], [302]]`；`oom_kill_steps == 0` → P0/P1/P4/P5（max `(0, 1600)`）；`first_oom_kill_step == 3` 与 `group.app.killed_pids == [302]` 都命中 P2/P3；AND `[oom_kills_total >= 1, free_kb >= 3475]` 仅 P3（ratio `(4.0,)`）；`first_oom_kill_step >= 1` 在 P0 报 `指标 'first_oom_kill_step' 在该点为 None，只支持 == / !=，不能用 '>='`；空 `()` 报统一文案；原网格 6 点与轴值不变 |
| FM | `cost_benefit.CostBenefitReport.filter_grid`：走查 G 4 行 A(6.0, 0.0) / B(6.0, 2.56) / C(20.0, 0.0) / D(20.0, 2.56)（`peak_some [23,26,30,33]`、`backpressure_steps [2,2,1,1]`、`backpressure_compress_ms [4,4,2,2]`、`kills` 全 0） | `peak_some <= 26.0` → A/B，`some_thresholds (6.0,)`、`swap_cost_some_per_mb (0.0, 2.56)`、`grid.points` 逐 id 复用 A/B 点、未扫的 15 个轴元组仍 `()`；子报告 `find(6.0, 2.56) is rows[1]`、`find(20.0, 0.0)` KeyError、`pareto()` 只留 A、`rows_by_threshold(6.0) == [A, B]`、`rows_by_threshold(20.0)` KeyError；AND `[backpressure_steps == 1, peak_some >= 30.0]` → C/D（some `(20.0,)`、`pareto()` 只留 C）；`backpressure_compress_ms >= 4.0` → A/B，链式 `swap_cost_some_per_mb >= 1.0` → 仅 B（some `(6.0,)`、cost `(2.56,)`、`grid.axis_values` 两轴收窄）；行字段 `some_threshold == 20.0` → C/D；`total_reclaimed_kb >= 1400` 全 4 行且轴值不变；`kills >= 1` 报 `... 过滤后没有任何行（当前报告共 4 行）`；未知 `nope` / 规范轴名 `backpressure.some_threshold` 报 `未知的 CostBenefitRow 指标`；`zram_compress_order == "adj"` 报 `指标 'zram_compress_order' 不是数值: 'adj'`；4 种空 `where` 统一文案（含已是子报告的 `sub4`）；报错后原报告与已有子报告不变 |
| FN | `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid`：走查 Q 12 行（`high [0,1000,1600] × zram [0,1000] × compress_ms_per_mb [0.0,5.12]`：`compress_ms` 行 7 = 4.5、行 11 = 3.0，其余 0.0；`free_floor_kb` 行 6/7 = 3350、行 10/11 = 3200） | `compress_ms >= 3.0` → 行 7/11：`group == "bg"`、`rows` 与 `grid.points` 逐 id 复用、`axis_names` 三轴不变、`high_kb (1000, 1600)`、`zram_limit_kb (1000,)`、`compress_ms_per_mb (5.12,)`、其余 4 轴 `()`、`grid.axis_values` 三轴收窄；`find(1000, 1000, compress_ms_per_mb=5.12) is rows[7]`、`find(1000, 1000, compress_ms_per_mb=0.0)` KeyError、`grid.values("group.bg.compress_ms") == [4.5, 3.0]`、`pareto()` 两行都在前沿、`score({"compress_ms": 1.0}) == [(rows[11], 0.0), (rows[7], 1.0)]`；`free_floor_kb >= 3200` → 行 6/7/10/11（high `(1000, 1600)`、zram `(1000,)`、cm `(0.0, 5.12)`、`compress_ms [0.0, 4.5, 0.0, 3.0]`），链式 `group_peak_usage_kb <= 1500` → 行 6/7（high `(1000,)`）；AND `[group_peak_usage_kb <= 1500, swapped_kb >= 600]` → 行 6/7；`total_reclaimed_kb >= 800` 同 4 行；`swapped_kb >= 1` → 4 行；`throttled_steps == 0` → 行 0..3 + 10/11（high `(0, 1600)`）；`compress_ms_per_mb >= 5.12` → 行 1/3/5/7/9/11（high `(0, 1000, 1600)`、cm `(5.12,)`）；`oom_kills >= 1` 报 `... 过滤后没有任何行（当前报告共 12 行）`；`first_oom_kill_step` 未知；3 种空 `where` 统一文案，子报告 `sub3` 再报空用「共 2 行」；原报告 12 行与轴元组不变 |
| FO | 假点语义（合成 3 点 `WhatIfPoint`，轴 `lmkd.lowmem_min_oom_score (0, 100, 200)`，`summary {kills, flag, ratio, score_tag}`，`kill_steps () / (2,) / (2, 3)`） | 6 运算符 `kills == 0 / != 0 / < 1 / <= 1 / > 1 / >= 2` 各命中预期点；`kills >= 1` 轴收窄 `(100, 200)`；字符串 `score_tag == "a"` 命中 P0、`== "z"` 报 `按指标条件 score_tag == 'z' 过滤后没有任何点（当前网格共 3 个点）`；NaN 取值 `ratio`（P1 为 NaN）：`>= 1.0` 只留 P2、`< 1.0` 只留 P0、`!= 1.5` 留 P0/P1、`== 0.0` 报空；`bool` / `None` 只认 `== / !=`：`flag == True` → P0、`!= True` → P1/P2、`== None` → P2、`first_kill_step == None` → P0；`flag > True` 报 `bool 阈值 True 只支持 == / !=（指标 'flag' 用了 '>'）`、`kills == True` 报阈值 bool 文案、`flag == 1` 报取值 bool 文案、`ratio == nan` 报 `指标条件 'ratio' 的阈值不能是 NaN`、`kills >= "a"` 报无法比较；短路：`[kills >= 1, first_kill_step >= 1]` 通过（P1/P2）而反序在 P0 报 `在该点为 None`；链式 `kills >= 1` → `kills != 1` 仅 P2（轴收窄 `(200,)`）再 `kills == 1` 用「共 1 个点」文案；未知 `no_such`；原网格 3 点与轴值不变 |
| FP | 合成 `CostBenefitReport`（4 轴 `some_thresholds [6.0, 20.0] × swap_cost_some_per_mb [0.0, 2.56] × zram_limit_kb [0, 1000] × compress_ratio [2.0, 4.0]` 16 行，`peak_some = some × 10`、`kills = 1 if cost > 0`、`compress_ms = backpressure_compress_ms = ratio`、`swapped_kb = zram`、`reclaimed_file_kb = 100`） | `REPORT_FIELD_AXES` 17 项恰好等于 `fields(CostBenefitReport) - {grid, rows}` 且前 4 项与字段声明顺序一致；`kills >= 1` → cost 2.56 的 8 行（4..7、12..15），只收窄 `swap_cost_some_per_mb (2.56,)`，其余 3 轴不变、未扫 13 轴 `()`、`grid.axis_names` 不变；`zram_limit_kb == 1000` → 8 行（2,3,6,7,10,11,14,15），只收窄 zram；再链式 `compress_ms >= 4.0` → ratio 4.0 的 4 行（3,7,11,15）；三条 AND `[compress_ratio == 4.0, kills == 0, zram_limit_kb >= 1]` → 仅 3 / 11（cost `(0.0,)`）；`peak_some >= 200.0` → some 20.0 的 8 行；`backpressure_steps == 1` → some 6.0 的 8 行；`total_reclaimed_kb >= 1100` → zram 1000 的 8 行；`kills >= 0` 全 16 行（新对象、轴值不变）；`kills >= 2` 报 `... 过滤后没有任何行（当前报告共 16 行）`、规范轴名未知、`zram_compress_order` 非数值、子报告空条件统一文案；原报告 16 行与轴值不变 |
| FQ | 合成 `MemcgCostBenefitReport`（`group="bg"`，3 轴 `group.bg.high_kb [0, 1000] × memcg.zram_limit_kb [0, 1000] × memcg.compress_ratio [2.0, 4.0]` 8 行，`throttled_steps = 1 if high else 0`、`free_floor_kb = 2700 + zram // 2`、`reclaimed_file_kb = 200 if high else 0`、`swapped_kb = zram // 4`）+ `check_filter_where` 直接校验 + 四模块导出同一 `MetricWhere` | `MEMCG_CB_REPORT_FIELD_AXES` 6 项恰好等于 `fields(MemcgCostBenefitReport) - {group, grid, rows, high_kb}`；`throttled_steps >= 1` → 行 4..7，仅 `high_kb (1000,)`、其余 3 轴 `()` 不变、`grid.points` 逐 id 复用；`free_floor_kb >= 3200` → zram 1000 的 4 行（2,3,6,7）；AND `[throttled >= 1, free_floor >= 3200]` → 6/7，再链式 `compress_ratio == 4.0` → 仅 7（该单行子报告 `find(1000, 1000, compress_ratio=4.0) is rows[7]`、`pareto() == [rows[7]]`、`score({"free_floor_kb": 1.0}) == [(rows[7], 0.0)]`）；`high_kb == 0` → 前 4 行（`high_kb (0,)`）；`total_reclaimed_kb >= 450` → 6/7；`zram_limit_kb >= 0` 全 8 行新对象、轴值不变；`oom_kills >= 1` 与 `high_kb == 999` 都报 `... 过滤后没有任何行（当前报告共 8 行）`；`first_oom_kill_step` 与 `group.bg.high_kb` 未知；`only.filter_grid(())` 统一文案；`check_filter_where`：单条件四种写法归一成同一 `MetricWhere` 元组、生成器可迭代、`[cond, 映射]` 混写保序、6 种空输入报 `FILTER_GRID_NO_CONDITIONS`、`"kills"` 报不支持、缺 `value` 报映射三键；四模块 `mod.MetricWhere is MetricWhere`，子报告用 `MetricWhere` 与三元组过滤逐 id 一致 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_filter.py`（加 `FILTER_GRID_NO_CONDITIONS`、`check_filter_where` 与 7.42 docstring）；`lmkd_whatif.py` / `memcg_whatif.py`（各加 `filter_grid(where=None)`，导入 `memcg_global_filter` 五名并导出同一 `MetricWhere`）；`cost_benefit.py`（加 `REPORT_FIELD_AXES` 17 项、`replace` import 与 `filter_grid(where=None)`）；`memcg_cost_benefit.py`（加 `REPORT_FIELD_AXES` 6 项 + 模板拼 `high_kb`、`replace` import 与 `filter_grid(where=None)`）；`sysperf/__init__.py`、`code/README.md`、根 `README.md` 同步说明；`ci.yml` Python bench 清单追加 `bench_whatif_filter_grid.py`。
- 测试：新建 `tests/test_whatif_filter_grid.py` 7 例（走查 FK ~ FQ；pytest 628 → 635）。
- 基准：新建 `benchmarks/bench_whatif_filter_grid.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH WHATIF_FILTER_GRID ALL PASS`）：
  - `whatif_filter_grid_lmkd`（走查 D 4 点网格只构建一次，200 轮 × 每轮 4 次 `filter_grid`：`MetricWhere("kills", ">=", 1)` 1 点 / `[reclaimed_file_kb >= 800, backpressure_steps == 2]` 2 点 / `MetricWhere("first_kill_step", "==", None)` 3 点 / `[MetricWhere("kills", "==", 0), {"metric": "backpressure_steps", "op": ">=", "value": 1}]` 2 点，每轮留 8 点，合计 800 次调用）；
  - `whatif_filter_grid_memcg`（走查 O 6 点网格只构建一次，150 轮 × 每轮 4 次：`throttled_steps >= 1` 3 点 / `== 0` 3 点 / `[throttled >= 1, swapped >= 1]` 1 点 / `oom_kills_total == 0` 6 点，每轮留 13 点，合计 600 次调用）；
  - `whatif_filter_grid_reports`（走查 G 4 行报告与走查 Q 12 行报告各只构建一次，120 轮 × 每轮 8 次：CB 4 次 `peak_some <= 26.0` 2 行 / `[backpressure_steps == 1, peak_some >= 30.0]` 2 行 / `backpressure_compress_ms >= 4.0` 2 行 / `compress_ms >= 6.0` 4 行；Memcg CB 4 次 `compress_ms >= 3.0` 2 行 / `free_floor_kb >= 3200` 4 行 / `[group_peak_usage_kb <= 1500, swapped_kb >= 600]` 2 行 / `total_reclaimed_kb >= 800` 4 行，每轮留 22 行，合计 960 次调用）；每项都断言点 / 行逐 id 复用、`axis_values` / 轴元组属性收窄、每次返回新对象、原网格 / 原报告不动

### 4.28 派生指标过滤的布尔组合嵌套表达式：all / any / not（7.43）

7.41 / 7.42 的 `filter_grid`（见 4.26 / 4.27）只能把多个指标条件做**平铺 AND**（序列 / 多条件之间一律「且」）：想表达「要么真的杀了进程（`kills >= 1`）、要么回压被触发过（`backpressure_steps >= 1`）」「只看**不满足** `kills >= 1` 的点」「`(A 且 非 B) 或 C`」这类 **布尔组合与嵌套**，要么拆成多次过滤人肉求并 / 差，要么自己写循环遍历 `points` / `rows`。7.43 把 `code/python/sysperf/memcg_global_filter.py` 从「条件元组 → AND」扩成**表达式树**（叶子 `MetricWhere` + 三个逻辑节点 `MetricNot / MetricAll / MetricAny`），六个结果类（`lmkd_whatif.WhatIfResult`、`memcg_whatif.MemcgWhatIfResult`、`cost_benefit.CostBenefitReport`、`memcg_cost_benefit.MemcgCostBenefitReport`、`memcg_global_whatif.MemcgGlobalWhatIfResult`、`memcg_global_cost_benefit.MemcgGlobalCostBenefitReport`）的 `filter_grid` 统一改走 `check_filter_expr` + 表达式短路求值 + `describe_filter`，从根上闭合 7.42 报告 §6 遗留 1「`filter_grid` 只支持 AND，不支持 OR / NOT 布尔组合」。

**4.28.1 口径**

- 常量（`memcg_global_filter`）：`FILTER_LOGIC_KEYS = ("all", "any", "not")`（映射写法的三个逻辑键）、`FILTER_MAX_DEPTH = 32`（原始写法允许的最大逻辑嵌套层数）；`FILTER_OPS` / `MetricWhere` / `normalize_where` / `describe_where` / `check_filter_where` / `metric_matches` / `narrow_axis_values` 全部**原样保留**（旧接口仍只认平铺条件，向后兼容）；
- 三个 frozen 节点（`memcg_global_filter` 定义，六个模块各导出**同一个对象**：`mod.MetricWhere is MetricWhere`、`mod.MetricAll is MetricAll`、`mod.MetricAny is MetricAny`、`mod.MetricNot is MetricNot`）：
  - `MetricNot(child)`：布尔取反 `非(child)`。构造期 `normalize_filter(child)` 归一孩子；归一为 `None` 报 `逻辑条件 not 需要一个子条件，得到 {child!r}`；**构造期不做双重取反消去**（`MetricNot(MetricNot(x)).child == MetricNot(x)`，保留嵌套结构）；
  - `MetricAll(children)` / `MetricAny(children)`：合取（全部为真）/ 析取（任一为真）。`children` 必须是非空子条件序列：`str` / `bytes` / 映射 / 非可迭代 → `逻辑条件 {kw} 需要子条件序列，得到 {raw!r}`；空序列 → `逻辑条件 {kw} 至少需要一个子条件`；单个孩子归一为 `None`（`None` / `[]` / `()`）→ `逻辑条件 {kw} 的子条件不能为空，得到 {item!r}`；**同类型嵌套展平**（`MetricAll((a, MetricAll((b, c)))).children == (a, b, c)`，`MetricAny` 同理），孩子保序；
- 归一化 `normalize_filter(where)`（幂等；空条件 → `None`；原始写法递归深度 > `FILTER_MAX_DEPTH`（32）报 `指标条件嵌套超过最大深度 32`）：
  - 空：`None` / `[]` / `()` / `set()` / 空迭代器（先物化 list）→ `None`；
  - 节点：`MetricWhere` / `MetricAll` / `MetricAny` 原样返回；`MetricNot` 经 `_normalize_not` **消去偶数层取反**：`normalize_filter(MetricNot(MetricNot(x))) == x`，奇数层折成一层 `MetricNot(内层)`（`MetricNot(MetricNot(MetricNot(x)))` → `MetricNot(x)`）；
  - 映射：键里**含逻辑键**（`all` / `any` / `not` 之一）时——键必须恰好只有这一个逻辑键，否则报 `逻辑条件映射需要且只包含 all / any / not 之一，得到 [...]`（排好序的键列表）；`{"not": raw}` 把 `raw` 递归归一，得到 `None` 报 `逻辑条件 not 需要一个子条件，得到 {raw!r}`，否则 `_normalize_not(MetricNot(node))`；`{"all": raw}` / `{"any": raw}` 复用与构造期相同的校验（非序列 / 空 / 孩子为空 / 展平），包成 `MetricAll` / `MetricAny`；键里**不含**逻辑键时走旧叶子映射 `{"metric","op","value"}`（键不对仍报 `指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]`）；
  - 三元组：长度 3 且首元素是 `str` → `_from_triple`（`MetricWhere`，阈值 / 运算符校验同 7.41）；
  - 序列（`tuple` / `list`，以及其他可迭代对象）= **隐式 AND**：先看是不是三元组，再看是不是「至少含一个条件项」（`MetricWhere` / 逻辑节点 / 映射 / 三元组 / 嵌套序列）——是则 `_sequence_node`：**单元素直接返回该节点本身**（`normalize_filter([leaf]) == leaf`），多元素包成 `MetricAll`；孩子归一为 `None` 报 `_unsupported_where(item)`；元素既非三元组又没有任何条件项（如 `[1, 2]`）→ `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`（与 `normalize_where` 同文案）；
  - 其他：字符串 / bytes / 非可迭代非节点 → `_unsupported_where`（`指标条件 {where!r} 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或 {"metric", "op", "value"} 映射）`）；
  - 平铺条件的全部报错文案与 `normalize_where` **逐字一致**；
- 入口校验 `check_filter_expr(where)`：`normalize_filter(where)` 归一后为 `None` → `ValueError(FILTER_GRID_NO_CONDITIONS)`（`filter_grid 至少需要一个指标条件（where）`），否则返回归一后的节点（`MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`）；`check_filter_where` 保留（仍返回 `MetricWhere` 元组、仍只平铺）；
- 报错文案格式化 `describe_filter(node)`：入参先 `normalize_filter`（映射 / 序列写法与节点写法输出一致；双重取反消去后再格式化）；`None` → `（空）`；叶子 `m op v`（阈值用 `repr`，如 `peak_some <= 23.0`、`first_kill_step == None`、`kills >= 1`）；`MetricAll` 孩子用 ` 且 ` 连接、`MetricAny` 用 ` 或 ` 连接，**孩子是复合节点（`MetricNot` / `MetricAll` / `MetricAny`）时加圆括号**；`MetricNot` → `非(...)`（如 `非(kills >= 1)`、`非(backpressure_steps == 0)`）；平铺条件（叶子或叶子组成的 `MetricAll`）输出与 `describe_where` 逐字符一致（`describe_filter(MetricAll((a, b))) == describe_where((a, b))`）；
- 求值 `filter_by_metrics(points, where, *, metric_getter)`（签名不变，内部改按表达式）：`expr = normalize_filter(where)`，为空直接返回 `tuple(points)`（**不求值**、不校验指标名）；否则逐点 `_eval_node`：叶子走 `metric_matches`（`None` / `bool` / 不可比较的报错文案不变）、`MetricNot` 取反、`MetricAll` 按孩子顺序**遇假短路**、`MetricAny` 按孩子顺序**遇真短路**（短路后不再取后面孩子的指标值，未知指标只在被求值到时才抛 `KeyError`）；保序、原样复用点对象（不去重）；
- 六个 `filter_grid` 统一改走 `check_filter_expr` + `filter_by_metrics(..., expr, ...)` + `describe_filter(expr)`：
  - `lmkd_whatif.WhatIfResult.filter_grid(where=None)`：空结果 `按指标条件 {describe_filter} 过滤后没有任何点（当前网格共 {N} 个点）`；
  - `memcg_whatif.MemcgWhatIfResult.filter_grid(where=None)`：同文案（`当前网格共 N 个点`）；
  - `memcg_cost_benefit.MemcgCostBenefitReport.filter_grid(where=None)`：同文案（`当前报告共 N 行`）；
  - `cost_benefit.CostBenefitReport.filter_grid(where=None)`：`当前报告共 N 行`；
  - `memcg_global_whatif.MemcgGlobalWhatIfResult.filter_grid(where=None, *, criteria=None, **kwargs)`：`criteria` / 关键字轴条件仍先走 `subset()`，再按表达式过滤，空结果 `按指标条件 ... 过滤后没有任何点（当前子网格共 N 个点）`；
  - `memcg_global_cost_benefit.MemcgGlobalCostBenefitReport.filter_grid(where=None, *, criteria=None, **kwargs)`：同理，空结果 `按指标条件 ... 过滤后没有任何行（当前子报告共 N 行）`；内部去掉手写循环改为 `filter_by_metrics(list(zip(base.rows, base.grid.points)), expr, metric_getter=lambda pair, name: _view_metric(_row_view(pair[0]), name))`，行与点仍 1:1 逐 id 复用；
  - 六个方法返回**同类型新对象**（`axis_names` 保留、`axis_values` / 轴元组属性按保留点收窄、点 / 行逐 id 复用保序、原对象不变）的语义不变；平铺条件（旧写法）的行为与报错文案零回归；
- 只读：不改 `summary` / `_row_summary` / `GLOBAL_SUMMARY_KEYS` / `PARETO_METRICS` / `OPTIONAL_AXES`，不新增任何查询方法。

**4.28.2 走查 FR ~ FW**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| FR | 纯层：frozen 节点 / 归一化 / 报错文案 / `describe_filter` / 合成 3 点（`k [3, 0, 1]`、`n [2, 5, 0]`、`s [x, y, z]`、`flag [True, False, True]`）的短路调用序 | `MetricAll((a,))` / `MetricAny((a,))` / `MetricNot(a)` 构造；`MetricAll((a, MetricAll((b, c)))).children == (a, b, c)`、`MetricAny` 同理；`MetricNot(MetricNot(a)).child == MetricNot(a)`、`normalize_filter(MetricNot(MetricNot(a))) == a`、三层 → `MetricNot(a)`；`MetricAll(())` / `MetricAny(())` → `逻辑条件 all 至少需要一个子条件` / `逻辑条件 any 至少需要一个子条件`、`MetricAll("abc")` → `逻辑条件 all 需要子条件序列，得到 'abc'`、`MetricAny(5)` → `逻辑条件 any 需要子条件序列，得到 5`、`MetricAll((None,))` → `逻辑条件 all 的子条件不能为空，得到 None`、`MetricAny(([],))` → `逻辑条件 any 的子条件不能为空，得到 []`、`MetricNot(None)` / `MetricNot([])` → `逻辑条件 not 需要一个子条件，得到 None` / `得到 []`；`normalize_filter([])` / `()` / `set()` / `iter([])` / `None` → `None`；`normalize_filter({"all": [a, b]})` 与 `normalize_filter([a, b])` 同为 `MetricAll((a, b))`、`normalize_filter([a]) == a`；`{"any": [{"all": [a, b]}, {"not": {"not": c}}]}` → `MetricAny((MetricAll((a, b)), c))`；`{"all": [a], "not": c}` / `{"all": [a], "metric": "k"}` → `逻辑条件映射需要且只包含 all / any / not 之一，得到 ['all', 'not']` / `['all', 'metric']`；`{"not": None}` / `{"not": []}` → `逻辑条件 not 需要一个子条件，得到 None` / `得到 []`；`{"all": []}` → `逻辑条件 all 至少需要一个子条件`、`{"any": [a, None]}` → `逻辑条件 any 的子条件不能为空，得到 None`、`{"any": "abc"}` → `逻辑条件 any 需要子条件序列，得到 'abc'`；`describe_filter(a) == "k >= 1"`、`describe_filter([a, b]) == "k >= 1 且 n > 0"`、`describe_filter({"any": [a, b]}) == "k >= 1 或 n > 0"`、`describe_filter({"not": a}) == "非(k >= 1)"`、`describe_filter({"all": [a, {"not": b}]}) == "k >= 1 且 (非(n > 0))"`、`describe_filter({"any": [{"all": [a, b]}, c]}) == "(k >= 1 且 n > 0) 或 s == 'x'"`、`describe_filter({"not": {"all": [a, b]}}) == "非(k >= 1 且 n > 0)"`、`describe_filter(MetricNot(MetricNot(a))) == "k >= 1"`、`describe_filter(None) == "（空）"`、`describe_filter([]) == "（空）"`；短路调用序：`{"any": [a, b]}` 命中 P0 / P1 后不再取后面的指标 `[(1,'k'),(2,'k'),(2,'n'),(3,'k')]`、`{"all": [a, b]}` 在 P0 / P2 / P3 上遇假短路 `[(1,'k'),(1,'n'),(2,'k'),(3,'k'),(3,'n')]`、嵌套 `all(any(k>=1, n>=5), not(s=='z'))` 留 P0 / P1 且调用序 `[(1,'k'),(1,'s'),(2,'k'),(2,'n'),(2,'s'),(3,'k'),(3,'s')]`、OR 里未知指标 `bogus` 只在 P2 被求值到时抛 `KeyError`（调用序 `[(1,'k'),(2,'k'),(2,'bogus')]`） |
| FS | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`，轴 `some_threshold (40.0, 6.0) × thrashing_limit (50.0, 300.0)`） | `{"any": [kills>=1, reclaimed_file_kb>=800]}` → P0 / P2 / P3（轴 `(40.0, 6.0) × (50.0, 300.0)`）；`{"not": kills>=1}` → P1 / P2 / P3；`MetricNot(MetricNot(kills>=1))` → 仅 P0，轴收窄 `(40.0,) / (50.0,)`；嵌套 `{"all": [{"any": [...]}, {"not": backpressure_steps>=2}]}` → 仅 P0；`{"any": [{"all": [kills>=1, backpressure_steps==0]}, first_kill_step==None]}` → 全 4 点；空结果 `按指标条件 kills >= 5 或 backpressure_steps >= 9 过滤后没有任何点（当前网格共 4 个点）` 与 `按指标条件 kills >= 1 且 (非(backpressure_steps == 0)) 过滤后没有任何点（当前网格共 4 个点）`；未知指标 `{"not": no_such_metric>=1}` 报 `未知指标 'no_such_metric'（可用 summary 字段、first_kill_step、kill_steps）`；不可比较 `{"any": [kills>=1, kills>='a']}`（P0 命中 OR 但 P1 仍需求值）报 `指标 'kills' 的取值 1 与阈值 'a' 无法比较（>=）` |
| FT | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2700, 2700, 2900, 3350, 2900, 3200]`，轴 `bg.high_kb (0, 1000, 1600) × zram_limit_kb (0, 1000)`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3250, 3375, 3450, 3475, 3250, 3375]`，轴 `app.max_kb (0, 1300, 1600) × compress_ratio (2.0, 4.0)`） | O：OR `throttled_steps>=2 或 swapped_kb>=600` → P2 / P3 / P4 / P5，轴收窄 `high (1000, 1600)`、`zram (0, 1000)`；NOT `throttled_steps==0` → P2 / P3 / P4，`free_kb [2900, 3350, 2900]`；嵌套 `any(all(throttled>=1, swapped==0), throttled==0)` → P0 / P1 / P2 / P4 / P5；空结果文案 `按指标条件 group.bg.throttled_steps >= 4 且 (非(group.bg.swapped_kb >= 0)) 过滤后没有任何点（当前网格共 6 个点）`；P：NOT `first_oom_kill_step==None` → P2 / P3，轴 `max_kb (1300,)`、`cr (2.0, 4.0)`，P2 / P3 `group.app.killed_pids [302]`；OR `oom_kills_total>=1 或 free_kb==3250` → P0 / P2 / P3 / P4；双重取反 == 平铺；空结果 `按指标条件 oom_kills_total == 0 且 free_kb > 3400 过滤后没有任何点（当前网格共 6 个点）` |
| FU | `cost_benefit`：走查 G 4 行 A(6.0, 0.0) / B(6.0, 2.56) / C(20.0, 0.0) / D(20.0, 2.56)（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0） | OR `peak_some<=23 或 >=33` → r0 / r3，轴 `some (6.0, 20.0) / swap (0.0, 2.56)`；NOT `backpressure_steps>=2` → r2 / r3，`some (20.0,)`；嵌套 `all(any(bp_cms>=4 或 peak_some>=30), swap==2.56)` → r1 / r3，`swap (2.56,)`、`peak [26.0, 33.0]`；`any(all(peak_some<=26, bp_steps>=2), peak_some>=33)` → r0 / r1 / r3；非数值 `{"any": [peak_some<=23, zram_compress_order=='adj']}` 报 `指标 'zram_compress_order' 不是数值: 'adj'`；未知指标报 `未知的 CostBenefitRow 指标 'bogus'`；空结果 `按指标条件 peak_some <= 23.0 且 backpressure_steps == 1 过滤后没有任何行（当前报告共 4 行）`、`按指标条件 非(peak_some <= 26.0 或 peak_some >= 30.0) 过滤后没有任何行（当前报告共 4 行）` |
| FV | `memcg_cost_benefit`：走查 Q 12 行（`high [0, 1000, 1600] × zram [0, 1000] × compress_ms_per_mb [0.0, 5.12]`：`compress_ms` 行 7 = 4.5、行 11 = 3.0，其余 0.0；`free_floor_kb` 行 6/7 = 3350、行 10/11 = 3200；`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1100, 1100, 200, 200, 800, 800]`） | OR `compress_ms>=3 或 total_reclaimed_kb>=800` → 行 6 / 7 / 10 / 11，轴 `high (1000, 1600) / zram (1000,) / cm (0.0, 5.12)`、`compress_ms [0.0, 4.5, 0.0, 3.0]`；NOT `high==0` → 行 4 ~ 11；`all(not(high==0), free_floor_kb>=3200)` → 行 6 / 7 / 10 / 11；嵌套 `any(all(zram==1000, cm==5.12), compress_ms>=3)` → 行 3 / 7 / 11，轴 `high (0, 1000, 1600) / zram (1000,) / cm (5.12,)`；空结果 `按指标条件 compress_ms >= 3.0 且 (非(compress_ms_per_mb == 5.12)) 过滤后没有任何行（当前报告共 12 行）`、`按指标条件 compress_ms >= 9.0 或 high_kb == 999 过滤后没有任何行（当前报告共 12 行）` |
| FW | `check_filter_expr` / 最大深度 / 旧接口 / 导出 | `check_filter_expr` 与 `normalize_filter` 等价；空 `(None, [], (), set(), iter([]))` → `FILTER_GRID_NO_CONDITIONS`；`_nest_not(n, inner)`：32 层归一为叶子、31 层为 `MetricNot(叶子)`、33 层报 `指标条件嵌套超过最大深度 32`（`filter_by_metrics` 路径同样报错）；`normalize_where({"any": [leaf]})` 仍报 `指标条件映射需要且只包含 metric / op / value 三个键，得到 ['any']`；`check_filter_where` 仍返回 `MetricWhere` 元组、空条件抛 `FILTER_GRID_NO_CONDITIONS`；六模块 `MetricWhere / MetricNot / MetricAll / MetricAny` 与 `describe_filter` 都是 `memcg_global_filter` 里的同一对象 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_filter.py`（整文件重写：加 `FILTER_LOGIC_KEYS` / `FILTER_MAX_DEPTH` / `_is_filter_item` / `MetricNot` / `_normalize_not` / `MetricAll` / `MetricAny` / `_normalize_children` / `_filter_from_mapping` / `_sequence_node` / `_normalize_filter` / `normalize_filter` / `check_filter_expr` / `_describe_operand` / `_describe_node` / `describe_filter` / `_eval_node`，`filter_by_metrics` 改按表达式求值，`normalize_where / describe_where / check_filter_where` 保留）；`lmkd_whatif.py` / `memcg_whatif.py` / `cost_benefit.py` / `memcg_cost_benefit.py` / `memcg_global_whatif.py` / `memcg_global_cost_benefit.py`（import 补 `MetricAll / MetricAny / MetricNot`、`check_filter_expr` / `normalize_filter`、`describe_filter`，`filter_grid` 改走表达式，docstring 标注 7.43；`memcg_global_cost_benefit.filter_grid` 去掉手写循环）；`code/python/sysperf/__init__.py`（7 个模块行补 7.43 摘要）；`code/README.md`（对照表 5 行 + 基准链追加 `bench_filter_logic.py`）；根 `README.md` 第 20 行；`.github/workflows/ci.yml`（bench 清单追加 `python benchmarks/bench_filter_logic.py`）。
- 测试：新建 `code/python/tests/test_filter_logic_expr.py` 6 例（走查 FR ~ FW；pytest 635 → 641）。
- 基准：新建 `code/python/benchmarks/bench_filter_logic.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH FILTER_LOGIC ALL PASS`）：
  - `filter_logic_lmkd`（走查 D 4 点网格只构建一次，200 轮 × 每轮 4 次 `filter_grid`：`{"any": [kills>=1, reclaimed_file_kb>=800]}` 3 点 / `{"not": kills>=1}` 3 点 / 嵌套 `{"all": [{"any": [...]}, {"not": backpressure_steps>=2}]}` 1 点 / 嵌套 `{"any": [{"all": [kills>=1, backpressure_steps==0]}, first_kill_step==None]}` 4 点，每轮留 11 点，合计 800 次调用）；
  - `filter_logic_memcg`（走查 O 6 点网格只构建一次，150 轮 × 每轮 4 次：OR `throttled_steps>=2 或 swapped_kb>=600` 4 点 / NOT `throttled_steps==0` 3 点 / 嵌套 `any(all(throttled>=1, swapped==0), throttled==0)` 5 点 / `all(not(throttled==0), free_kb>=2900)` 3 点，每轮留 15 点，合计 600 次调用）；
  - `filter_logic_reports`（走查 G 4 行报告与走查 Q 12 行报告各只构建一次，120 轮 × 每轮 8 次：CB 4 次 OR `peak_some<=23.0 或 >=33.0` 2 行 / NOT `backpressure_steps>=2` 2 行 / 嵌套 `all(any(bp_cms>=4.0, peak_some>=30.0), swap==2.56)` 2 行 / 嵌套 `any(all(peak_some<=26.0, bp_steps>=2), peak_some>=33.0)` 3 行；Memcg CB 4 次 OR `compress_ms>=3.0 或 total_reclaimed_kb>=800` 4 行 / NOT `high==0` 8 行 / `all(not(high==0), free_floor_kb>=3200)` 4 行 / 嵌套 `any(all(zram==1000, cm==5.12), compress_ms>=3.0)` 3 行；每轮留 28 行，合计 960 次调用）。

### 4.29 跨点网格按单个派生指标排序取前 N 名：top_grid（7.44）

7.41 ~ 7.43 的 `filter_grid`（见 4.26 ~ 4.28）解决了「按派生指标**筛选**」（含 `all / any / not` 布尔组合嵌套），但没有**排序**：想回答「换出代价最低的前 3 个点」「收益最大的前 5 行」还得自己 `values()` 取出指标列再 `sorted` 回去反查点。7.44 在公共查询层 `code/python/sysperf/whatif_query.py` 新增纯函数 `_check_rank_args` / `check_top_n` / `rank_points` / `top_points`，六个 what-if / 代价-收益结果类（`lmkd_whatif.WhatIfResult`、`memcg_whatif.MemcgWhatIfResult`、`cost_benefit.CostBenefitReport`、`memcg_cost_benefit.MemcgCostBenefitReport`、`memcg_global_whatif.MemcgGlobalWhatIfResult`、`memcg_global_cost_benefit.MemcgGlobalCostBenefitReport`）各加一个 `top_grid(metric, n, *, maximize=False)`，闭合 7.43 报告 §6 遗留 1 里「`filter_grid` 没有排序 Top-N」。

**4.29.1 口径**

- 公共层（`whatif_query`，六个模块各导出**同一对象**：`mod.top_points is top_points`、`mod.rank_points is rank_points`、`mod.check_top_n is check_top_n`）：
  - `_check_rank_args(metric, maximize)`：`metric` 必须是非空 `str`，否则 `metric 必须是非空字符串，得到 {metric!r}`；`maximize` 必须是 `bool`（`1 / 0 / 'yes' / None` 都拒），否则 `maximize 必须是 bool，得到 {maximize!r}`；
  - `check_top_n(n)`：`n` 必须是 `>= 1` 的 `int`（`bool` 先于 `int` 拒绝：`True / False` 都报错），否则 `n 必须是 >= 1 的整数，得到 {n!r}`；合法时原样返回 `n`；
  - `rank_points(points, metric, *, maximize=False, metric_value)`：校验顺序 `metric → maximize → points 非空`（`list(points)` 后为空 → `points 不能为空`；接受任意可迭代入参、不改入参）；逐点用 `metric_value(point, metric)` 取值——取到 `None` → `指标 {metric!r} 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best_point` 逐字一致）；非数值（`bool / str / list`）走 `numeric_metric` → `指标 {metric!r} 不是数值: {value!r}`；`math.isnan` → `指标 {metric!r} 在该点为 NaN，无法排序`；排序键 `(-值 if maximize else 值, 原点序)`（`list.sort` 稳定，**并列保原序**），返回 `[(point, float), ...]`（点对象原样复用、指标值统一 float）；
  - `top_points(points, metric, n, *, maximize=False, metric_value)`：校验顺序 `metric → maximize → n → points 非空`，即 `rank_points(...)[:n]`；`n` 超过点数时返回全排序结果、单点输入返回 `[(point, float)]`；
  - 未知指标不在这里拦：由调用方的 `metric_value` getter 抛自己的 `KeyError / ValueError` 文案原样上抛；
- 六个 `top_grid(metric, n, *, maximize=False)` 统一套路：先校验（`metric → maximize → n`，再在 `top_points` 内校 `points` 非空——空网格 / 空报告同样报 `points 不能为空`），按各自的指标取值口径构造 getter 调 `top_points`，返回**同类型新对象**（点 / `rows` 按**排名顺序**逐 id 复用；`axis_names` 保留；`axis_values` 与轴元组属性经 `narrow_axis_values` 按原 `axis_values` 顺序收窄；原对象不变）：
  - `lmkd_whatif.WhatIfResult.top_grid`：getter = `metric_value(point, name)`（`summary` 字段 + `first_kill_step` / `kill_steps`；未知指标 `未知指标 'x'（可用 summary 字段、first_kill_step、kill_steps）`）；
  - `memcg_whatif.MemcgWhatIfResult.top_grid`：getter = 扁平化 summary + `first_oom_kill_step` / `oom_kill_steps`（未知指标 `未知指标 'x'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`）；
  - `cost_benefit.CostBenefitReport.top_grid`：拿点与行配对 `top_points(list(zip(self.rows, self.grid.points)), ...)`，getter = `_row_metric(row, name)`（行数值字段 / 属性 / `total_reclaimed_kb`；字符串字段如 `zram_compress_order` 报 `指标 'zram_compress_order' 不是数值: 'adj'`，未知 `未知的 CostBenefitRow 指标 'x'`）；返回 `replace(self, grid=replace(self.grid, axis_values=narrowed, points=kept_points), rows=kept_rows, **updates)`，`updates` 遍历 `REPORT_FIELD_AXES`（只在收窄后的轴里取新元组）；
  - `memcg_cost_benefit.MemcgCostBenefitReport.top_grid`：同法，getter = `_view_metric(_row_view(row), name)`（`_row_summary` 20 键；未知 `未知的 MemcgCostBenefitRow 指标 'x'`），另 `high_kb = HIGH_KB_AXIS_TEMPLATE.format(group=self.group)` 对应的轴属性也一并收窄；
  - `memcg_global_whatif.MemcgGlobalWhatIfResult.top_grid`：getter = `values()` 同口径（`summary` 扁平化 + `first_under_min_step`，含 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 点号键；未知 `未知指标 'x'（可用扁平化 summary 字段、first_under_min_step）`），返回新 `MemcgGlobalWhatIfResult`（`axis_names` 保留、`axis_values` 收窄、点按排名顺序逐 id 复用）；
  - `memcg_global_cost_benefit.MemcgGlobalCostBenefitReport.top_grid`：getter = `_view_metric(_row_view(row), name)`（`_row_summary` 21 键；`first_under_min_step` 与明细字段报 `未知的 MemcgGlobalCostBenefitRow 指标 'x'`），`replace` 新报告：`grid = replace(self.grid, axis_values=..., points=...)`（只含保留行的子网格）、`rows` 按排名顺序、`REPORT_FIELD_AXES` 轴属性与 `group_compressibility` 的 `group_compressibility_axis(...)` 收窄；
- 只读：不改 `summary` / `_row_summary` / `GLOBAL_SUMMARY_KEYS` / `PARETO_METRICS` / `OPTIONAL_AXES` / `filter_grid` 与 7.41 ~ 7.43 任何输出；`top_grid` 与 `filter_grid` 可任意链式（先筛后排 / 先排后筛）。

**4.29.2 走查 FX ~ GC**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| FX | 纯层：`rank_points / top_points / check_top_n`，合成 5 点 `a(2) / b(1) / c(2) / d(3) / e(1)` 与 `f1(0.5) / f2(-1.25)` | 升序 `[(b,1.0),(e,1.0),(a,2.0),(c,2.0),(d,3.0)]`、降序 `[(d,3.0),(a,2.0),(c,2.0),(b,1.0),(e,1.0)]`（并列均保原序）；生成器 / 元组同结果、入参不变、值全 float；`top_points(..., 2)` → `[(b,1.0),(e,1.0)]`、`n=3 maximize` → `[(d,3.0),(a,2.0),(c,2.0)]`、`n=5 / 99` → 全排序、单点 `n=3` → `[(d,3.0)]`；`check_top_n(1)=1 / (10)=10`；`n` 非法 `0 / -1 / -10 / 1.5 / True / False / "2" / None` → `n 必须是 >= 1 的整数，得到 ...`；`metric` 非法 `"" / None / 5 / ["m"]` → `metric 必须是非空字符串，得到 ...`；`maximize` 非法 `"yes" / 1 / 0 / None / (True,)` → `maximize 必须是 bool，得到 ...`；校验顺序 `top_points([], "", 0, maximize="x")` → metric 错、`([], "m", 0, maximize="x")` → maximize 错、`([], "m", 0)` → n 错、`rank_points([], "m")` 与 `top_points([], "m", 2)` → `points 不能为空`；未知指标 `zzz` 抛 `KeyError`；`None` → `指标 'm' 在该点为 None（如无 kill 时 first_kill_step），无法比较`；`'x' / True / [1]` → `指标 'm' 不是数值: 'x' / True / [1]`；`NaN`（任意位置、升 / 降序）→ `指标 'm' 在该点为 NaN，无法排序`；六模块 `mod.top_points is top_points` |
| FY | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`，参数顺序 `(40.0, 50.0) / (40.0, 300.0) / (6.0, 50.0) / (6.0, 300.0)`） | `top_grid("kills", 2)` → P1 / P2（并列 0 取先出现），轴保持 `some (40.0, 6.0) / thrash (50.0, 300.0)`；`top_grid("reclaimed_file_kb", 2, maximize=True)` → P2 / P3，轴 `some (6.0,) / thrash (50.0, 300.0)`；`top_grid("reclaimed_file_kb", 4)` → P0 ~ P3；`n=99 maximize` → P2 / P3 / P0 / P1；`top_grid("backpressure_steps", 1, maximize=True)` → P2，轴 `some (6.0,) / thrash (50.0,)`，单点子网格上 `best("reclaimed_file_kb").params == {SOME: 6.0, THRASH: 50.0}`、`marginal(SOME, "reclaimed_file_kb") == {6.0: 800.0}`；`filter_grid({"not": ("kills", ">=", 1)})` → P1 / P2 / P3 再 `top_grid("reclaimed_file_kb", 1, maximize=True)` → P2，轴 `some (6.0,) / thrash (50.0,)`；`first_kill_step` 报 None 文案（`n=1` 与 `n=4 maximize`）；`bogus` 报 `未知指标 'bogus'（可用 summary 字段、first_kill_step、kill_steps）`；`n ∈ {0, True, 1.5}` / `maximize="yes"` / `metric=""` 报错；原结果不变 |
| FZ | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`free_kb` 升序前 2 → O0 / O1，轴 `high (0,) / zram (0, 1 000)`；`free_kb` 降序前 3 → O3 / O5 / O2，轴 `high (1 000, 1 600) / zram (0, 1 000)`、`throttled [1, 0, 3]`、`swapped [900, 600, 0]`；`throttled_steps` 降序前 2 → O2 / O4，轴 `high (1 000, 1 600) / zram (0,)`；`throttled_steps` 升序前 3 → O0 / O1 / O5（并列 0 保原序），轴 `high (0, 1 600) / zram (0, 1 000)`；`swapped_kb` 降序前 2 → O3 / O5，轴 `high (1 000, 1 600) / zram (1 000,)`；链式 `filter_grid({"not": ("group.bg.throttled_steps", "==", 0)})` → O2 / O3 / O4 → `top_grid("group.bg.throttled_steps", 1)` → O3，轴 `(1 000,) / (1 000,)`；报错 `bogus` 文案、`n ∈ {0, False, 2.0}`、`maximize=1`、`metric=""`；P：`free_kb` 升序前 2 → P0 / P4（并列 3 250），轴 `max_kb (0, 1 600) / cr (2.0,)`；`free_kb` 降序前 2 → P3 / P2，轴 `max_kb (1 300,) / cr (2.0, 4.0)`；`oom_kills_total` 升序 1 → P0 轴 `(0,) / (2.0,)`、降序 2 → P2 / P3 轴 `(1 300,) / (2.0, 4.0)`；`free_kb` 升序全量 6 → P0 / P4 / P1 / P5 / P2 / P3，`free_kb [3 250, 3 250, 3 375, 3 375, 3 450, 3 475]`；链式 `filter_grid({"not": ("first_oom_kill_step", "==", None)})` → P2 / P3 → `top_grid("free_kb", 1, maximize=True)` → P3 轴 `(1 300,) / (4.0,)`；`first_oom_kill_step` 报 None 文案、`bogus` 文案、`n=0`、`maximize=0`；原结果不变 |
| GA | `cost_benefit`：走查 G 4 行 A(6.0, 0.0) / B(6.0, 2.56) / C(20.0, 0.0) / D(20.0, 2.56)（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0） | `peak_some` 升序前 2 → A / B，`some_thresholds (6.0,)`、`swap_cost_some_per_mb (0.0, 2.56)`、`grid.axis_values {SOME: (6.0,), SWAP_COST_CB: (0.0, 2.56)}`；`peak_some` 降序前 2 → D / C，`some_thresholds (20.0,)`；`compress_ms` 降序前 3（全并列 6.0）→ A / B / C 保原序、两轴全保留；`backpressure_steps` 降序前 2 → A / B 并列 2、`some_thresholds (6.0,)`；轴快照字段也可当排序键：`swap_cost_some_per_mb` 降序前 2 → B / D 并列 2.56，`swap_cost_some_per_mb (2.56,)`、`grid.axis_values {SOME: (6.0, 20.0), SWAP_COST_CB: (2.56,)}`；`peak_some` 升序 `n=99` → A / B / C / D 原序；链式 OR `peak_some <= 23.0 或 >= 33.0` → A / D → `top_grid("peak_some", 1, maximize=True)` → D，`some_thresholds (20.0,)`、`swap_cost_some_per_mb (2.56,)`，子报告 `rows_by_threshold(20.0) == [D]`、`pareto() == [D]`、`grid.values("backpressure_steps") == [1]`；报错 `bogus` → `未知的 CostBenefitRow 指标 'bogus'`、`zram_compress_order` → `指标 'zram_compress_order' 不是数值: 'adj'`、`n ∈ {0, True}`、`maximize="yes"`、`metric=""`；原报告不变 |
| GB | `memcg_cost_benefit`：走查 Q 12 行（`high [0, 1 000, 1 600] × zram [0, 1 000] × compress_ms_per_mb [0.0, 5.12]`：`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`free_floor_kb` 行 6/7 = 3 350、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`） | `compress_ms` 降序前 3 → 行 7 / 11 / 0（0.0 并列取先），三轴全保留；`free_floor_kb` 降序前 2 → 行 6 / 7，`high_kb (1 000,)`、`zram_limit_kb (1 000,)`、`compress_ms_per_mb (0.0, 5.12)`；`total_reclaimed_kb` 升序前 2 → 行 0 / 1，`high_kb (0,)`、`zram_limit_kb (0,)`；降序前 2 → 行 6 / 7（并列 1 100）；降序前 10 → `(6, 7, 10, 11, 4, 5, 8, 9, 0, 1)`，三轴全保留；轴快照 `compress_ms_per_mb` 降序前 2 → 行 1 / 3（5.12 并列），`high_kb (0,)`、`zram_limit_kb (0, 1 000)`、`compress_ms_per_mb (5.12,)`；`total_reclaimed_kb` 升序 `n=99` 全 12 行 → `(0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 6, 7)`；链式 OR `compress_ms >= 3.0 或 total_reclaimed_kb >= 800` → 行 6 / 7 / 10 / 11 → `top_grid("compress_ms", 2, maximize=True)` → 行 7 / 11，`high_kb (1 000, 1 600)`、`zram_limit_kb (1 000,)`、`compress_ms_per_mb (5.12,)`；报错 `bogus` / `group.bg.high_kb` → `未知的 MemcgCostBenefitRow 指标 '...'`、`n ∈ {0, True}`、`maximize=1`、`metric=""`；原报告不变 |
| GC | 整机联动两层：what-if CP 2×2（`min_adj [800, 850] × kill_timeout_ms [0, 1 000]`，`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）与代价-收益报告 DI 3 行（`low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1 000, 2 000)`，`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`） | CP：`lmkd_kills` 升序前 2 → `(850, 0) / (850, 1 000)`，`min_adj (850,)`、`timeout (0, 1 000)`；降序前 2 → `(800, 0) / (800, 1 000)`，`min_adj (800,)`；`lmkd_blocked_steps` 降序前 2 → `(850, 0) / (850, 1 000)` 并列 3 保原序；升序前 3 → `(800, 0) / (800, 1 000) / (850, 0)`、两轴全保留；`lmkd_kills` 升序 `n=99` → `(850, 0) / (850, 1 000) / (800, 0) / (800, 1 000)`；链式 `filter_grid({"not": ("first_under_min_step", "==", None)})` → `(800, 1 000) / (850, 0) / (850, 1 000)` → `top_grid("lmkd_blocked_steps", 1)` → `(800, 1 000)`，轴 `min_adj (800,) / timeout (1 000,)`；报错 `first_under_min_step` None 文案、`no_such_metric` 未知指标文案、`n ∈ {0, True}`、`maximize=0`、`metric=""`；DI：`lmkd_kills` 升序前 2 → 行 2（1）→ 行 0（并列 2 取先），`lmkd_kill_timeout_ms (0, 2 000)`、`low (500,)`、`protect (True,)`、`grid.axis_values {LOW: (500,), PROTECT: (True,), TIMEOUT: (0, 2 000)}`；`lmkd_blocked_steps` 降序前 2 → 行 2（3）→ 行 1（2），timeout `(1 000, 2 000)`；`lmkd_kills` 降序前 2 → 行 0 / 行 1 并列 2，timeout `(0, 1 000)`；`lmkd_blocked_kill_timeout` 降序前 2 → 行 2 / 行 1；`under_min_steps` 升序 `n=3` → 行 0 / 1 / 2 原序，timeout `(0, 1 000, 2 000)`；`lmkd_kills` 升序 `n=1` → 行 2 单行子报告，timeout `(2 000,)`，`kills_by_pid()` 只 101（`kills 1`、`ts_ms (0,)`）；链式 OR `lmkd_kills >= 2 或 lmkd_blocked_steps >= 3` → 全 3 行 → `top_grid("lmkd_blocked_steps", 2, maximize=True)` → 行 2 / 行 1，timeout `(1 000, 2 000)`；报错 `bogus` / `first_under_min_step` → `未知的 MemcgGlobalCostBenefitRow 指标 '...'`、`n=0`、`maximize="yes"`、`metric=""`；原网格 / 原报告不变 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/whatif_query.py`（`import math`、`_check_rank_args` / `check_top_n` / `rank_points` / `top_points`、docstring 补 7.44 条）；`lmkd_whatif.py` / `memcg_whatif.py` / `cost_benefit.py` / `memcg_cost_benefit.py` / `memcg_global_whatif.py` / `memcg_global_cost_benefit.py`（import `top_points`，各加 `top_grid(metric, n, *, maximize=False)`，docstring 标注 7.44）；`code/python/sysperf/__init__.py`（7 个模块行补 7.44 摘要）；`code/README.md`（对照表 7 行 + 基准链追加 `bench_top_n_rank.py`）；根 `README.md` 第 20 行；`.github/workflows/ci.yml`（bench 清单追加 `python benchmarks/bench_top_n_rank.py`）。
- 测试：新建 `code/python/tests/test_top_n_rank.py` 6 例（走查 FX ~ GC；pytest 641 → 647）。
- 基准：新建 `code/python/benchmarks/bench_top_n_rank.py` 三项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH TOP_N ALL PASS`）：
  - `top_n_lmkd`（走查 D 4 点网格只构建一次，300 轮 × 每轮 4 次 `top_grid`：`kills` 升序前 2 → P1 / P2 / `reclaimed_file_kb` 降序前 2 → P2 / P3 / `backpressure_steps` 降序取第 1 → P2 / `reclaimed_file_kb` 升序前 4 → P0 ~ P3，每轮留 `2 + 2 + 1 + 4 = 9` 点，合计 1 200 次调用）；
  - `top_n_memcg`（走查 O 6 点网格只构建一次，250 轮 × 每轮 4 次：`free_kb` 升序前 2 → O0 / O1 / `free_kb` 降序前 3 → O3 / O5 / O2 / `group.bg.throttled_steps` 降序前 2 → O2 / O4 / `group.bg.swapped_kb` 降序前 2 → O3 / O5，每轮留 `2 + 3 + 2 + 2 = 9` 点，合计 1 000 次调用）；
  - `top_n_reports`（走查 G 4 行报告与走查 Q 12 行报告各只构建一次，150 轮 × 每轮 6 次：CB 3 次 `peak_some` 升序前 2 → A / B / `peak_some` 降序前 2 → D / C / `compress_ms` 升序前 3（全并列 6.0）→ A / B / C；Memcg CB 3 次 `compress_ms` 降序前 3 → 行 7 / 11 / 0 / `free_floor_kb` 降序前 2 → 行 6 / 7 / `total_reclaimed_kb` 降序前 10 → 行 6 / 7 / 10 / 11 / 4 / 5 / 8 / 9 / 0 / 1；每轮留 `2 + 2 + 3 + 3 + 2 + 10 = 22` 行，合计 900 次调用）；每项都断言点 / 行逐 id 复用、按排名顺序、`axis_values` / 轴元组属性收窄、每次返回新对象、原网格 / 原报告不动

### 4.30 过滤表达式语法糖：区间 between / 文本 contains·startswith·endswith / 正则 regex（7.45）

7.41 ~ 7.44 的 `filter_grid` 支持「比较运算符 + `all / any / not` 布尔组合 + Top-N」（见 4.26 ~ 4.29），但字符串类条件
（`reason contains 'kill'`、`reason regex '^kill.*timeout$'`）和区间类条件（`kills between [1, 3]`、`free_kb between
[3250, None]`）仍要拆成多条比较或自己写闭包。7.45 在 `memcg_global_filter` 加 5 个语法糖运算符与 5 个 frozen 节点，
六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得语法糖（都经 `normalize_filter` / `check_filter_expr` +
`filter_by_metrics`），`FILTER_OPS` 6 个比较运算符、`MetricWhere` 校验、`normalize_where` 平铺契约与全部旧报错文案
保持原样。

**4.30.1 口径**

- 常量：`FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")`（`_SUGAR_OPS = frozenset(...)`）；
  `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")` 不变：`normalize_filter(("kills", "between", (1, 3)))` 走语法糖，
  `normalize_where(("kills", "between", (1, 3)))` / `check_filter_where(...)` 仍报旧文案
  `未知比较运算符 'between'（可选: '==', '!=', '<', '<=', '>', '>='）`；
- 五个 frozen 节点（六个模块 `lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` /
  `memcg_global_whatif` / `memcg_global_cost_benefit` 从 `memcg_global_filter` 导入同一对象并导出）：
  - `MetricBetween(metric, low, high)`：闭区间 `low <= x <= high`；`low` / `high` 为 `int | float | None`（`None` 表示该侧
    不设界），`bool` 不算数值；校验顺序：`metric` 非空 `str`（`指标名必须是非空字符串，得到 ...`）→ 逐个阈值
    `指标条件 'm' 的区间阈值必须是数值或 None，得到 ...` / `指标条件 'm' 的区间阈值不能是 NaN` → 两端都 `None` 报
    `区间条件至少需要下界或上界之一（指标 'm' 得到 (None, None)）` → `low > high` 报
    `区间条件 'm' 的下界 5 不能大于上界 3`（相等允许，退化为单点区间）；
  - `MetricContains(metric, text)` / `MetricStartswith(metric, text)` / `MetricEndswith(metric, text)`：`text` 必须是非空
    `str`（否则 `语法糖条件 'contains' 的文本必须是非空字符串，得到 ...`，`startswith` / `endswith` 同），区分大小写；
  - `MetricRegex(metric, pattern)`：`pattern` 必须是非空 `str`（`语法糖条件 'regex' 的模式必须是非空字符串，得到 ...`），
    构造期 `re.compile`（`[` 等非法模式报 `语法糖条件 'regex' 的模式 '[' 无法编译: ...`），编译结果缓存在非字段属性
    `_compiled`（`eq` / `hash` 只看 `metric` 与 `pattern`），求值 `re.search(pattern, actual)`（支持 `(?i)` 等内联标志）；
- 三种写法：节点；三元组 `(metric, op, value)`（`between` 的 value 必须是 `(下界, 上界)` 二元组 tuple / list、长度 2，
  否则 `区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 ...`）；映射
  `{"metric": ..., "op": <语法糖>, "value": ...}`。`_filter_from_triple`（三元组分流）与 `_filter_from_mapping`
  （映射 keys == `{metric, op, value}` 且 op ∈ `_SUGAR_OPS` → `_sugar_node`）构造节点；`_normalize_filter` 对语法糖节点
  原样返回（幂等），`_is_filter_item` 认识五个节点，可放进 `all` / `any` / `not` 与序列（隐式 AND）任意嵌套并展平；
- 求值 `sugar_matches(actual, node)`（`_eval_node` 新增分支）：`actual is None` 一律 `False` 不报错（`None` 不匹配、
  也不会像 `MetricWhere` 大小比较那样报错）；`MetricBetween`：`NaN` → `False`、`bool` 报
  `指标 'm' 的取值 True 是 bool，不能用于 between 区间比较`、非数值报 `指标 'm' 的取值 'x' 不是数值，不能用 between`；
  文本 / 正则节点：非字符串报 `指标 'm' 的取值 5 不是字符串，不能用 contains`（`startswith` / `endswith` / `regex` 同）；
  其它节点报 `不支持的语法糖节点 ...`；AND 遇假 / OR 遇真短路规则与 7.43 一致；
- 描述 `_describe_node` / `describe_filter`：`m between [lo, hi]`（`None` 边界输出 `None`）/ `m contains 'x'` /
  `m startswith 'x'` / `m endswith 'x'` / `m regex '^x'`；`_describe_operand` 把语法糖节点与 `MetricWhere` 一样视为叶子
  （`all` / `any` 里不加圆括号，`MetricNot` 仍包圆括号），空结果文案沿用 `按指标条件 <描述> 过滤后没有任何点 / 行`；
- 只读：不改 `MetricWhere` / `FILTER_OPS` / `normalize_where` / `describe_where` / `filter_by_metrics` 签名与 7.41 ~ 7.44
  任何输出；六个 `filter_grid` 方法体零改动（新增的只是 import 五个节点类）。

**4.30.2 走查 GD ~ GI**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| GD | 纯层：五个节点 + `sugar_matches` + `normalize_filter` + `describe_filter` + `filter_by_metrics`，合成 5 点 `a(kills 0, kill_timeout, nil None) / b(1, no_victim, None) / c(2, kill_timeout, 5) / d(3, lmkd_blocked, 1) / e(4, kill_no_victim, None)` | 构造 / eq / hash 与全部校验报错逐字；闭区间 `(1, 3)` 对 `0/1/2.5/3/4` → `F/T/T/T/F`，单边 `[None, 3]`：`-5 / 3` 真、`3.5` 假，`[2, None]`：`1.9` 假；`None` / `NaN` → `False`，`bool` / str / list 报错；`contains 'kill'`：`lmkd_kill` 真 / `lmkd_blocked` 假 / `KILL` 假（区分大小写）；`startswith / endswith`；`regex ^kill` / `timeout$` / `(?i)kill` / `kill.*(timeout\|victim)`；`normalize_filter` 五种写法等价且节点原样、`between` 值可为 list；`mixed = all(kills between [0, 0], not(reason contains 'kill'))` → `kills between [0, 0] 且 (非(reason contains 'kill'))`；`normalize_where` 仍报未知比较运算符；`filter_by_metrics`：between `[1,3]` → b/c/d、`[None,2]` → a/b/c、`[3,None]` → d/e；contains 'kill' → a/c/e、'no_victim' → b/e；startswith 'kill' → a/c/e；endswith 'timeout' → a/c、'victim' → b/e；regex `^kill.*timeout$` → a/c、`victim$` → b/e、`(?i)NO_VICTIM` → b/e；`nil`（None）between `[1,5]` → c/d，contains / regex → 空；`all(contains 'kill', not between [2,4])` → a；`any(victim$, between [0,0])` → a/b/e；NOT startswith → b/d；OR 首分支为真时短路不求值未知指标（首点过、全表报 `未知指标 'no_such_field'`） |
| GE | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`） | `kills between [0, 0]` → P1/P2/P3（两轴保留）；节点 / 映射 / 单元素序列 / 单子 `all` 四种写法等价且均为新对象；NOT → 仅 P0、轴 `{some (40.0,), thrash (50.0,)}`；`reclaimed between [601, 800]` → P2/P3、some 收窄 `(6.0,)`；`[None, 600]` → P0/P1、some `(40.0,)`；`[800, None]` → P2/P3；`all(kills between [0,0], not(reclaimed between [800,800]))` → P1、轴 `{some (40.0,), thrash (300.0,)}`；`any(kills between [1,1], backpressure between [2,2])` → P0/P2/P3；`first_kill_step between [1, 9]` / `[None, 2]` → P0（None 不匹配不报错）；空结果 `kills between [5, 9]` / `kills between [1, 1] 且 (非(reclaimed_file_kb between [600, 600]))` / `非(kills between [0, 4])`；四种文本 / 正则 op 对 `kills=1` 报 `不是字符串，不能用 <op>`；未知指标 / 非法正则 / 空 where / `(None, None)` / 下界大于上界各报错 |
| GF | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`free_kb between [2700,2700]` → O0/O1、`{bg.high (0,), zram (0, 1000)}`；`throttled between [2,3]` → O2/O4、zram `(0,)`；`swapped between [600,900]` → O3/O5、zram `(1000,)`；`free_kb [3250, None]` → O3（high/zram 都 `(1000,)`）、`[None, 2700]` → O0/O1；`any(throttled [3,3], swapped [600,600])` → O2/O5；NOT `throttled [1,2]` → O0/O1/O2/O5；空 `free_kb between [9000, 9999]`；P：`oom_kills_total between [1,1]` → P2/P3、app.max `(1300,)`；`first_oom_kill_step between [1,3]` → P2/P3（None 排除）；`free_kb between [3250, 3375]` → P0/P1/P4/P5；`all(oom [0,1], not(first_oom [1,3]))` → P0/P1/P4/P5；报错含 `不是字符串，不能用 ...` / 未知指标 / 空 `oom_kills_total between [5, 9]` |
| GG | `cost_benefit`：走查 G 4 行 A(6.0, 0.0) / B(6.0, 2.56) / C(20.0, 0.0) / D(20.0, 2.56)（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4, 4, 2, 2]`、`compress_ms` 全 6.0） | `peak_some between [23, 26]` → A/B、`some_thresholds (6.0,)`、`swap_cost_some_per_mb (0.0, 2.56)`；`MetricBetween("backpressure_steps", 2, None)` → A/B；`compress_ms between [6, 6]` → 全 4 行；`any(peak_some [23,23], [33,33])` → A/D；NOT `backpressure_steps [2,2]` → C/D、some `(20.0,)`、steps `[1, 1]`；轴快照字段 `some_threshold between [6, 20]` → 全 4 行、`[None, 6]` → A/B；文本 / 正则对数值指标报错；`bogus` → `未知的 CostBenefitRow 指标 'bogus'`；`zram_compress_order` → `指标 'zram_compress_order' 不是数值: 'adj'`；空结果 `按指标条件 peak_some between [90, 99] 过滤后没有任何行（当前报告共 4 行）` |
| GH | `memcg_cost_benefit`：走查 Q 12 行（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0、`free_floor_kb` 行 6/7 = 3 350、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`） | `free_floor_kb between [3350, 3350]` → 行 6/7、high/zram `(1000,)`、`compress_ms_per_mb (0.0, 5.12)`；映射 + list 值 `compress_ms between [3.0, 4.5]` → 行 7/11、high `(1000, 1600)`、zram `(1000,)`、cm `(5.12,)`；`total_reclaimed_kb between [0, 0]`（节点）→ 行 0 ~ 3、high `(0,)`；`[1100, None]` → 行 6/7；`[None, 200]` → 行 0 ~ 5、8、9（8 行，三轴都保留）；`all(compress_ms [3.0, 4.5], not([4.5, 4.5]))` → 行 11；文本 / 正则报错；未知指标（含 `group.bg.high_kb`）；空结果 `按指标条件 compress_ms between [9.0, 10.0] 过滤后没有任何行（当前报告共 12 行）` |
| GI | 整机联动：what-if CP 2×2（`min_adj [800, 850] × kill_timeout_ms [0, 1000]`，`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）与代价-收益报告 DI 3 行（`low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000)`，`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`） | CP：`lmkd_kills between [1, 1]` → 末两点 (850, 0) / (850, 1000)、min_adj `(850,)`；`blocked between [2, 3]` → 后三点；`first_under_min_step between [1, 1]` → 后三点（None 点不匹配）；NOT → 仅 (800, 0)、轴 `{min_adj (800,), timeout (0,)}`；`all(kills [1,2], not(blocked [3,3]))` → (800, 0) / (800, 1000)；`filter_grid(("lmkd_blocked_steps", "between", (2, 3)), criteria={MIN_ADJ: 850})` → (850, 0) / (850, 1000) 皆 blocked 3；空结果文案 `按指标条件 lmkd_kills between [5, 9] 过滤后没有任何点（当前子网格共 4 个点）`；DI：`lmkd_kills between [2, 2]` → 行 0/1、timeout `(0, 1000)`；`blocked between [2, 3]`（映射 + list）→ 行 1/2、timeout `(1000, 2000)`；`under_min_steps between [0, 0]`（节点）→ 行 0、timeout `(0,)`；在子报告上链式 `all(blocked [1, 3], not(blocked_kill_timeout [3, 3]))` → 行 1、timeout `(1000,)`；文本 / 正则报错；`bogus` / `first_under_min_step` → `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；空结果 `按指标条件 lmkd_kills between [5, 9] 过滤后没有任何行（当前子报告共 3 行）` |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_filter.py`（`import re`、`FILTER_SUGAR_OPS` / `_SUGAR_OPS`、五个节点、`_is_sugar_node` / `_sugar_node` / `sugar_matches` / `_filter_from_triple`、`_is_filter_item` / `_filter_from_mapping` / `_normalize_filter` / `_describe_operand` / `_describe_node` / `_eval_node` 分支与 docstring 补 7.45 条）；六个模块导入块各加 `MetricBetween, MetricContains, MetricEndswith, MetricRegex, MetricStartswith`（方法体零改动）；`code/README.md` 七行模块说明与基准命令链、根 `README.md` 第 20 行、`sysperf/__init__.py` 七行说明追加 7.45 摘要。
- 测试：新建 `code/python/tests/test_filter_sugar.py` 6 例（走查 GD ~ GI；pytest 647 → 653）。
- 基准：新建 `code/python/benchmarks/bench_filter_sugar.py` 四项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH FILTER_SUGAR ALL PASS`）：
  - `filter_sugar_lmkd`（走查 D 4 点网格只构建一次，300 轮 × 每轮 4 次 `filter_grid`：`kills between [0, 0]` 3 点 / `MetricBetween("reclaimed_file_kb", 601, 800)` 2 点 / `reclaimed between [None, 600]` 2 点 / 嵌套 `all + not` 1 点，每轮共留 8 点，合计 1 200 次调用）；
  - `filter_sugar_memcg`（走查 O / P 各 6 点只构建一次，250 轮 × 每轮 4 次：O `free_kb between [2700, 2700]` 2 点 / O `any(throttled [3, 3], swapped [600, 600])` 2 点 / P `oom_kills_total between [1, 1]` 2 点 / P `all(oom [0, 1], not(first_oom [1, 3]))` 4 点，每轮共留 10 点，合计 1 000 次调用）；
  - `filter_sugar_reports`（走查 G 4 行与走查 Q 12 行各只构建一次，150 轮 × 每轮 6 次：CB 3 次 `peak_some between [23.0, 26.0]` 2 行 / `not(backpressure_steps between [2, 2])` 2 行 / `compress_ms between [6.0, 6.0]` 4 行，Memcg CB 3 次 `free_floor_kb between [3350, 3350]` 2 行 / `compress_ms between [3.0, 4.5]` 2 行 / `total_reclaimed_kb between [None, 200]` 8 行，每轮共留 20 行，合计 900 次调用）；
  - `filter_sugar_pure`（合成 5 点表只构建一次，2 000 轮 × 每轮 6 次 `filter_by_metrics`：between 3 点 / contains 3 点 / startswith 3 点 / endswith 2 点 / regex 2 点 / 嵌套 `all + not` 2 点，每轮共留 15 点，另每轮 1 次 `describe_filter` 与 1 次 `normalize_filter`，合计 12 000 次过滤调用）。

### 4.31 多指标字典序 Top-N 与按轴分组每组 Top-N（7.46）

7.44 的 `top_grid(metric, n, *, maximize=False)` 只支持单个指标排序、也不分组（见 4.29）；想回答「先按 `kills` 升序、
并列再按 `reclaimed_file_kb` 升序取前 2」「每个 `some_threshold` 档位里各取 `kills` 最小的 1 个点」「每个
`group.bg.high_kb` 档各取 `total_reclaimed_kb` 最大的 2 行」还得自己 `values()` / 手分组再排。7.46 在公共查询层
`whatif_query` 新增 `check_rank_metrics / rank_points_multi / top_points_multi / top_points_by_group`，六个 what-if /
代价-收益结果类各加 `top_grid_multi(metrics, n, *, maximize=())`（多指标字典序 Top-N）与
`top_grid_by(group_by, metric, n, *, maximize=False)`（按轴分组每组 Top-N），`top_grid` / `filter_grid` / `rank_points` /
`top_points` / `check_top_n` 与 7.41 ~ 7.45 任何输出不变。

**4.31.1 口径**

- 公共层新函数（`code/python/sysperf/whatif_query.py`，纯标准库、只依赖 `itertools` 与既有的 `numeric_metric`）：
  - `_name_sequence(value, label, noun)`：把「指标名 / 轴名序列」归一成元组——`str` 单独传被拒（
    `<label> 必须是<noun>序列（如 ['<value>']），不能只传一个字符串 '<value>'`），`bytes` / `bytearray` / `Mapping` 报
    `<label> 必须是<noun>序列，得到 <value!r>`，非可迭代同文案；list / tuple / 生成器都接受；
  - `check_rank_metrics(metrics) -> Tuple[str, ...]`：`_name_sequence(metrics, "metrics", "指标名")` → 空报
    `metrics 不能为空` → 每项必须是非空 `str`（`metrics 里的每个指标名必须是非空字符串，得到 <item!r>`）→ 重复报
    `metrics 不能有重复指标 '<名字>'`（保留首次出现顺序）；
  - `_maximize_names(maximize, names)`：`maximize` 可以是单个指标名（`str` 视作单元素，所以 `maximize="kills"` 与
    `maximize=["kills"]` 等价）或指标名序列（缺省 `()` 全部升序）；`bytes` / `Mapping` / 非可迭代（含 `True` / `None` / 数字）报
    `maximize 必须是指标名序列或单个指标名，得到 <maximize!r>`；元素必须是非空 `str`（`maximize 里的每个指标名必须是非空字符串，得到 <item!r>`）；
    不在 `metrics` 里的指标按字母序取第一个报 `maximize 含有不在 metrics 中的指标: '<名字>'`；返回 `frozenset`；
  - `_metric_float(value, metric)`：`None` 报 `指标 '<metric>' 在该点为 None（如无 kill 时 first_kill_step），无法比较`；
    非数值走 7.44 的 `numeric_metric`（`指标 '<metric>' 不是数值: ...`）；`NaN` 报 `指标 '<metric>' 在该点为 NaN，无法排序`；返回 `float`；
  - `rank_points_multi(points, metrics, *, maximize=(), metric_value) -> List[Tuple[point, Tuple[float, ...]]]`：校验顺序
    `metrics` → `maximize` → `points 不能为空`；逐点按 `metrics` 顺序取值成元组 `vals`，排序键
    `tuple(-v if m in max_set else v for m, v in zip(names, vals)) + (原点序,)`（`list.sort` 稳定，整条键并列才保原序），返回的
    `vals` 按 `metrics` 顺序、**不取负号**（取负只发生在排序键里）；接受生成器 / 元组，不改入参，点对象原样复用；未知指标不拦，getter 的
    `KeyError / ValueError` 原样上抛；
  - `top_points_multi(points, metrics, n, *, maximize=(), metric_value)`：校验顺序 `metrics` → `maximize` → `check_top_n(n)`
    （7.44：`n 必须是 >= 1 的整数，得到 ...`）→ 委托 `rank_points_multi(points, names, maximize=tuple(sorted(max_set)), ...)[:n]`
    （`points 不能为空` 由 `rank_points_multi` 在 `n` 之后才抛，与 `top_points` 的「metric → maximize → n → 空点表」一致）；`n`
    超过点数返回全排序、单点返回 1 条；
  - `top_points_by_group(points, metric, n, group_by, *, axis_names, axis_values, canonicalize, maximize=False, metric_value) -> List[Tuple[point, float]]`：
    单指标、按轴分组、**每组**各取 Top-N 后按组序展平。校验顺序：`_check_rank_args(metric, maximize)`（7.44：
    `metric 必须是非空字符串，得到 ...` / `maximize 必须是 bool，得到 ...`）→ `check_top_n(n)` →
    `_name_sequence(group_by, "group_by", "轴名")` → 空 `group_by 不能为空` → 每项必须是非空 `str`
    （`group_by 里的每个轴名必须是非空字符串，得到 <raw!r>`，报原文）→ 逐轴 `canonicalize(raw)` 归一（未知轴沿用各模块自己的
    `无法识别的轴名 ...` 报错，且用原始写法 `<raw>`）→ 重复轴报 `group_by 需要 K 个不同的轴（'<raw>' 重复）` → `points 不能为空`；
    分桶键 = 该点 `point.params[c]` 在 `group_by` 各规范轴上的取值元组（要求点是带 `.params` 映射的 what-if 点；报告类先按 `id(point)`
    把网格点映射回行）；组序 = `itertools.product(*(axis_values[c] for c in 规范轴序))`（`group_by` 的书写顺序决定外层 / 内层，
    如 `["gb", "ga"]` 外层 `gb` 内层 `ga`），空组跳过；组内复用 7.44 的 `rank_points(group, metric, maximize=maximize, metric_value=...)[:n]`；
    返回 `[(point, float)]` 展平列表（组内按排名、组间按组序），点原样复用；
- 六个结果类各新增两个方法（全部返回同类型**新对象**，点 / 行按排名顺序逐 id 复用，原对象不变，可与 `filter_grid` / `slice_grid` /
  `subset` / `top_grid` / `top_grid_multi` / `top_grid_by` 任意链式）：
  - `top_grid_multi(metrics, n, *, maximize=())`：`metrics` 为指标名序列（字符串会被 `check_rank_metrics` 拒绝），`maximize` 可为单个指标名字符串或序列；
    返回的子网格 / 子报告 `axis_names` 保留、`axis_values` 经 `narrow_axis_values` 按原轴序收窄（未扫轴仍 `()`）、报告类同步收窄
    `REPORT_FIELD_AXES` 的轴元组属性（`memcg_cost_benefit` 的带组名 `high_kb`、`memcg_global_cost_benefit` 的 `group_compressibility` 也一并收窄）；
  - `top_grid_by(group_by, metric, n, *, maximize=False)`：`group_by` 是轴名序列（规范名与别名皆可，如 `lmkd.thrashing_limit` /
    `ro.lmk.thrashing_limit`）；返回**所有组各前 n 名并起来**的子网格 / 子报告（点数 = 各非空组 min(n, 组大小) 之和）；
  - 指标口径与 `top_grid` 完全一致：`lmkd_whatif` / `memcg_whatif` / `memcg_global_whatif` 走各自 `metric_value`（`values()` 口径，
    含 `lmkd_blocked_reason_counts.kill_timeout / .no_victim`、`first_under_min_step`、`first_oom_kill_step` 等派生指标）；
    `cost_benefit` / `memcg_cost_benefit` / `memcg_global_cost_benefit` 把 `(row, point)` 按索引配对后走 `_row_metric` /
    `_view_metric(_row_view(row), name)`（未知指标 `未知的 ...Row 指标 '...'`、字符串字段 `不是数值`、`None` 报 `在该点为 None ...`）；
    `top_grid_by` 在报告类上先建 `{id(point): row}` 映射，再按点分组排序，最后按保留点序重建 `rows` 与 `grid.points`；
  - 报告类内部新增 `_subreport(kept_pairs: Sequence[Tuple[Row, WhatIfPoint]])`（`top_grid_multi` 与 `top_grid_by` 共用）：
    `narrow_axis_values(axis_values, kept_points)` 收窄 `grid.axis_values`，`replace(self.grid, axis_values=narrowed, points=kept_points)`，
    再按 `REPORT_FIELD_AXES`（以及带组名 `high_kb` / `group_compressibility`）更新轴元组属性并 `replace(self, grid=grid_sub, rows=kept_rows, **updates)`；
- 只读：`_check_rank_args` / `check_top_n` / `rank_points` / `top_points` / `numeric_metric` 与六个 `top_grid` / `filter_grid` 方法体零改动，
  新增的只是 6 个公共层对象与每个结果类的 2 个方法 + 报告类的 1 个私有辅助方法。

**4.31.2 走查 GJ ~ GO**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| GJ | 纯层：`check_rank_metrics` / `_maximize_names` / `rank_points_multi` / `top_points_multi` / `top_points_by_group`。合成 5 点 `a(m 2, k 10) / b(1, 30) / c(2, 20) / d(3, 30) / e(1, 30)`；合成分组网格 `ga ∈ {1, 2} × gb ∈ {x, y, z}`：`g1x m 5 / g1y 3 / g1z 4 / g2x 2 / g2y 2 / g2z 7`（轴别名 `A / B` 经 `canonicalize` 归一） | 校验文案逐字：`check_rank_metrics` 对 `'m'`（单字符串）、`b'm'`、`bytearray(b'm')`、映射、`5`、`None`、`True`、空序列、含空串 / 非 str、重复 → 各报错；`rank_points_multi(..., ("m", "k"))` 升序 → `b / e / a / c / d`（`m` 并列按 `k`，`b / e` 与 `c / a` 整条键并列保原序）；`maximize="k"` → `b / e / c / a / d`；`("k", "m")` 升序 → `a / c / b / e / d`；双 `maximize` → `d / c / a / b / e`；`vals` 按 `metrics` 顺序且不取负号；单指标与 `rank_points` 同序；接受生成器 / 元组、不改入参；`top_points_multi(..., 2)` 截断、`99` 全量、单点 1 条；校验顺序 `metrics → maximize → n → points 不能为空`；`_maximize_names` 对 `True / False / 5 / 1.5 / None / b'm' / bytearray / {'m': 1}` 报「必须是指标名序列或单个指标名」，`[5] / [""]` 报「每个指标名必须是非空字符串」，`["zz"]` / `["k", "zz"]` 报 `maximize 含有不在 metrics 中的指标: 'zz'` / `'k'`（字母序取第一个），`["z", "a"]` 报 `'a'`；取值 `None` / `NaN` / `'x'` / `True` / `[1]` 各报错且按 `metrics` 顺序先报第一个；未知指标 getter `KeyError` 上抛；合成分组：`by ["ga"], "m", 2` 升 → `(g1y 3, g1z 4)` + `(g2x 2, g2y 2)`；`by ["gb"], "m", 1, maximize=True` → `g1x / g1y / g2z`；`by ["B", "A"], "m", 1` → `g1x / g2x / g1y / g2y / g1z / g2z`（外层 `gb`、内层 `ga`）；`by ["A", "B"], "m", 1` → 原序 `g1x / g1y / g1z / g2x / g2y / g2z`；`by ["ga"], "m", 10` → 6 点全留、组内升序 `g1y / g1z / g1x / g2x / g2y / g2z`；`by ["ga"], "m", 2, maximize=True` → `g1x / g1z / g2z / g2x`；子网格去掉 `g2y` 后 `by ["ga", "gb"], "m", 1` → `g1x / g1y / g1z / g2x / g2z`；`group_by` 校验顺序（`n` 在 `group_by` 之前）：非序列 `5` / `True`、空序列、含空串或数字 `[5]`、未知轴（用原文）、重复（`["ga", "ga"]` 与 `["ga", "A"]` 都报 `'ga'` 重复）各报错；空点表报 `points 不能为空` |
| GK | `lmkd_whatif`：走查 D 2×2 4 点 `P0(some 40.0, thrash 50.0) / P1(6.0, 50.0) / P2(40.0, 300.0) / P3(6.0, 300.0)`（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`） | `top_grid_multi(("kills", "reclaimed_file_kb"), 2)` → `P1 / P2`（两轴全保留）；`maximize="reclaimed_file_kb"` → `P2 / P3`、`some (6.0,)` / `thrash (50.0, 300.0)`；`("reclaimed_file_kb", "kills"), 4` → `P1 / P0 / P2 / P3`；`("kills", "backpressure_steps"), 1` → `P1`（单点，`kills (0,)`）；`("kills", "reclaimed_file_kb"), 2, maximize="kills"` → `P0 / P1`；`top_grid_by([SOME], "kills", 1)` → `P1 / P2`（轴全）；`top_grid_by(["lmkd.thrashing_limit"], "reclaimed_file_kb", 1, maximize=True)` 与别名 `["ro.lmk.thrashing_limit"]` 同 → `P2 / P3`、`some (6.0,)`；`top_grid_by(["ro.lmk.thrashing_limit"], "kills", 1)` → `P2 / P1`（轴全）；`top_grid_by([SOME, THRASH], "kills", 1)` → 原序 `P0 ~ P3`；`top_grid_by([SOME], "kills", 5)` → `P1 / P0 / P2 / P3`（`first_kill_step` 不参与排序，无 None 报错）；`top_grid_by([SOME], "backpressure_steps", 1, maximize=True)` → `P0 / P2`、`thrash (50.0,)`；未知轴 / `sim.zram_limit_kb`（合法但不是本网格轴）/ 重复轴 / `n` / `maximize` / `metrics` 单字符串各报错；原网格 4 点与轴不动 |
| GL | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`by [BG_HIGH], "free_kb", 1, maximize=True` → `O0 / O3 / O5`（轴全）；`by [ZRAM], "group.bg.throttled_steps", 1` → `O0 / O1`、`bg.high (0,)`；`by [BG_HIGH, ZRAM], "free_kb", 1, maximize=True` → 原序 6 点全留；`by [BG_HIGH], "free_kb", 2, maximize=True` → `O0 / O1 / O3 / O2 / O5 / O4`；`multi(("group.bg.throttled_steps", "free_kb"), 2, maximize=("free_kb",))` → `O5 / O0`、`bg.high (0, 1 600)` / `zram (0, 1 000)`；`multi(("group.bg.throttled_steps",), 3)` 与 `top_grid` 同序 → `O0 / O1 / O5`；P：`by [APP_MAX], "free_kb", 1, maximize=True` → `P1 / P3 / P5`、`cr (4.0,)`；`by [CR], "free_kb", 2` → `P0 / P4 / P1 / P5`、`app.max (0, 1 600)`；`by [APP_MAX], "oom_kills_total", 1` → `P0 / P2 / P4`、`cr (2.0,)`；`multi(("oom_kills_total", "free_kb"), 3)` → `P0 / P4 / P1`、`app.max (0, 1 600)` / `cr (2.0, 4.0)`；`..., 2, maximize="free_kb"` → `P1 / P5`、`app.max (0, 1 600)` / `cr (4.0,)`；`..., 6, maximize="free_kb"` → `P1 / P5 / P0 / P4 / P3 / P2`；`first_oom_kill_step` 在 `maximize` 口径下含 None 点报 `在该点为 None`；原网格不动 |
| GM | `cost_benefit`：走查 G 4 行 `r0(A 6.0, 0.0) / r1(B 6.0, 2.56) / r2(C 20.0, 0.0) / r3(D 20.0, 2.56)`（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4, 4, 2, 2]`、`compress_ms` 全 6.0） | `by [SOME], "peak_some", 1` → `r0 / r2`、`some (6.0, 20.0)` / `swap (0.0,)`；`by ["swap_cost.swap_cost_some_per_mb"], "backpressure_compress_ms", 1, maximize=True` → `r0 / r1`、`some (6.0,)` / `swap (0.0, 2.56)`；`by [SOME, SWAP_COST_CB], "peak_some", 1` → `r0 ~ r3`（原序）；`by [SOME], "peak_some", 2, maximize=True` → `r1 / r0 / r3 / r2`；`multi(("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",))` → `r0 / r1`、`some (6.0,)` / `swap (0.0, 2.56)`；同取 3、`maximize` 传单个字符串 → `r0 / r1 / r2`、`some (6.0, 20.0)`；`multi(("compress_ms", "peak_some"), 3)` → `r0 / r1 / r2`（`compress_ms` 全并列，按 `peak_some` 升序）且两轴属性全保留；`multi(("peak_some", "backpressure_steps"), 99)` → 原序 4 行；单指标 `multi("compress_ms", …)` 与 `top_grid` 同序；`rows` 与 `grid.points` 逐 id 复用、原报告不动 |
| GN | `memcg_cost_benefit`：走查 Q 12 行 `R0 ~ R11`（`compress_ms` 仅 R7 = 4.5 / R11 = 3.0 其余 0.0，`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`，`free_floor_kb [2 700 × 4, 2 900, 2 900, 3 350, 3 350, 2 900, 2 900, 3 200, 3 200]`） | `by [BG_HIGH], "total_reclaimed_kb", 2, maximize=True` → `R0 / R1 / R6 / R7 / R10 / R11`、`high (0, 1 000, 1 600)` / `zram (0, 1 000)` / `cm (0.0, 5.12)`；`by [memcg.compress_ms_per_mb], "compress_ms", 1, maximize=True` → `R0 / R7`、`high (0, 1 000)`；`by [BG_HIGH, cm], "free_floor_kb", 1, maximize=True` → `R0 / R1 / R6 / R7 / R10 / R11`；`by [ZRAM], "compress_ms", 2, maximize=True` → `R0 / R1 / R7 / R11`、`high` 全保留；`multi(("compress_ms", "total_reclaimed_kb"), 2, maximize=("compress_ms", "total_reclaimed_kb"))` → `R7 / R11`、`high (1 000, 1 600)` / `zram (1 000,)` / `cm (5.12,)`；同取 3 → `R7 / R11 / R6`、`cm (0.0, 5.12)`；`multi(("total_reclaimed_kb", "compress_ms"), 2)` → `R0 / R1`、`high (0,)` / `zram (0,)`；单指标 `multi("compress_ms", 3)` 与 `top_grid(..., maximize=True)` 同 → `R7 / R11 / R0`；`high_kb` 带组名轴属性同步收窄、原报告不动 |
| GO | 整机联动：what-if `CP` 2×2（`min_adj [800, 850] × kill_timeout_ms [0, 1 000]`，`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）与代价-收益报告 `DI` 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`、`low (500,)` / `protect (True,)` / `timeout (0, 1 000, 2 000)`） | CP：`by ["link.lmkd.min_adj"], "lmkd_kills", 1` → `(800, 0) / (850, 0)`、`timeout (0,)`；`by ["link.lmkd.kill_timeout_ms"], "lmkd_blocked_steps", 1, maximize=True` → `(850, 0) / (850, 1 000)`、`min_adj (850,)`；`by [MIN_ADJ, TIMEOUT], "lmkd_kills", 1` → 原序 4 点；`multi(("lmkd_kills", "lmkd_blocked_steps"), 3)` → `(850, 0) / (850, 1 000) / (800, 0)`、轴全；同 `maximize=("lmkd_blocked_steps",)` → `(850, 0) / (850, 1 000) / (800, 1 000)`；`..., 99` → `(850, 0) / (850, 1 000) / (800, 0) / (800, 1 000)`；单指标 `multi("lmkd_kills", 2)` 与 `top_grid` 同 → `(850, 0) / (850, 1 000)`；DI：`by ["link.low_kb"], "lmkd_kills", 2` → `R2 / R0`、`timeout (0, 2 000)`；`by ["link.lmkd.kill_timeout_ms"], "lmkd_blocked_steps", 1, maximize=True` → 原 3 行全留且轴属性不变（`timeout (0, 1 000, 2 000)`）；同取 2 仍 3 行；`multi(("lmkd_kills", "lmkd_blocked_steps"), 3)` → `R2 / R0 / R1`、`timeout` 全保留；`multi(("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",))` → `R2 / R1`、`timeout (1 000, 2 000)`；单指标 `multi` 与 `top_grid` 同 → `R2`；单行子报告 `kills_by_pid()` → `{101: {kills 1, ts_ms (0,)}}`；`low_kb / protect_low / lmkd_kill_timeout_ms / group_compressibility` 等轴属性同步收窄 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/whatif_query.py`（+6 个公共对象：`_name_sequence` / `check_rank_metrics` / `_maximize_names` /
  `_metric_float` / `rank_points_multi` / `top_points_multi` / `top_points_by_group`，438 → 631 行）；六个结果类各加
  `top_grid_multi` / `top_grid_by`（报告类另有 `_subreport`）与对应 import；`code/README.md` 模块说明与基准命令链、根 `README.md` 第 20 行、
  `sysperf/__init__.py` 对应行追加 7.46 摘要。
- 测试：新建 `code/python/tests/test_top_n_multi_group.py` 7 例（走查 GJ ~ GO；pytest 653 → 660）。
- 基准：新建 `code/python/benchmarks/bench_top_n_multi_group.py` 五项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH MULTI_GROUP ALL PASS`）：
  - `multi_group_lmkd`（走查 D 4 点网格只构建一次，200 轮 × 每轮 4 次：`top_grid_multi(("kills", "reclaimed_file_kb"), 2)` 2 点 /
    `maximize="reclaimed_file_kb"` 2 点 / `top_grid_by([SOME], "kills", 1)` 2 点 / `top_grid_by(["ro.lmk.thrashing_limit"],
    "reclaimed_file_kb", 1, maximize=True)` 2 点，每轮留 8 点，合计 800 次调用）；
  - `multi_group_memcg`（走查 O 与走查 P 各 6 点只构建一次，150 轮 × 每轮 4 次：O `by [BG_HIGH], "free_kb", 1, maximize=True` 3 点 /
    O `multi(("group.bg.throttled_steps", "free_kb"), 2, maximize="free_kb")` 2 点 / P `by [APP_MAX], "free_kb", 1, maximize=True` 3 点 /
    P `multi(("oom_kills_total", "free_kb"), 3)` 3 点，每轮留 11 点，合计 600 次调用）；
  - `multi_group_reports`（走查 G 4 行与走查 Q 12 行各只构建一次，120 轮 × 每轮 4 次：CB `by [SOME], "peak_some", 1` 2 行 /
    CB `multi(("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",))` 2 行 / Memcg CB `by [BG_HIGH],
    "total_reclaimed_kb", 2, maximize=True` 6 行 / Memcg CB `multi(("compress_ms", "total_reclaimed_kb"), 3,
    maximize=("compress_ms", "total_reclaimed_kb"))` 3 行，每轮留 13 行，合计 480 次调用）；
  - `multi_group_global`（CP 2×2 与 DI 3 行只构建一次，120 轮 × 每轮 4 次：CP `by [MIN_ADJ], "lmkd_kills", 1` 2 点 /
    CP `multi(("lmkd_kills", "lmkd_blocked_steps"), 3)` 3 点 / DI `by [LOW], "lmkd_kills", 2` 2 行 /
    DI `multi(("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",))` 2 行，每轮留 9 点（行），合计 480 次调用）；
  - `multi_group_scale`（合成 4 arm × 2 tier = 8 组网格：1 000 点 30 轮 + 4 000 点 12 轮，每轮 1 次
    `top_points_multi(..., ("tier", "cost", "gain"), 10, maximize="gain")` + 1 次 `top_points_by_group(..., "cost", 5, ["arm", "tier"])`；
    结果与全排序参照逐 id 一致（分组留 8 × 5 = 40 点互不重复、并列按原索引保序），4 000 点单轮平均耗时 / 1 000 点单轮平均耗时 ≤ 8.0
    （4× 数据线性约 4×，拦 O(N²) 退化的 ~16×）且 4 000 点单轮预算 3 000 ms）。

### 4.32 过滤表达式的算术子表达式与跨指标比较：MetricBinary / MetricCompare（7.47）

7.41 ~ 7.46 的 `filter_grid` 每条比较一侧只能是单个指标、另一侧只能是字面量（`kills >= 1`、`kills between [1, 3]`，
见 4.27 ~ 4.31）；想表达「`(kills + backpressure_steps) >= 2`」「`backpressure_steps >= kills * 2`」
「`reclaimed_file_kb / (kills + 1) >= 600`」「`oom_kills_total >= free_kb / 4000`」
「`total_reclaimed_kb / free_floor_kb >= 0.3`」这类跨指标 / 带算术的比较还得自己 `values()` 后手算。7.47 在
`memcg_global_filter` 新增 `FILTER_ARITH_OPS = ("+", "-", "*", "/")` 与两个 frozen 节点 `MetricBinary(op, left, right)`
（算术子表达式）与 `MetricCompare(left, op, right)`（跨指标 / 表达式比较，`op` ∈ `FILTER_OPS`），求值拆成
`_arith_value(operand, point, metric_getter)` 与 `_compare_matches(node, point, metric_getter)`，描述用
`_describe_arith(node)`；六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得算术子表达式与跨指标比较
（都走 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），六个模块同样导出 `MetricBinary` /
`MetricCompare` 同一对象；`MetricWhere` / 五类语法糖 / `FILTER_OPS` / `normalize_where` 平铺契约与全部旧输出不变。

**4.32.1 口径**

- 常量与两个 frozen 节点（`code/python/sysperf/memcg_global_filter.py`，纯标准库）：
  - `FILTER_ARITH_OPS = ("+", "-", "*", "/")`（算术运算符，与 `FILTER_OPS` 的 6 个比较运算符互不相交）；
  - `MetricBinary(op, left, right)`：`op` ∈ `FILTER_ARITH_OPS`，`left` / `right` 是**算术操作数**（非空字符串 = 指标名、
    有限数值 `int` / `float`、或另一个 `MetricBinary`）；构造期校验（`_check_arith_operand`）报错逐字：
    未知运算符 `未知算术运算符 '%'（可选: '+', '-', '*', '/'）`；空指标名 `算术表达式里的指标名必须是非空字符串，得到 ''`；
    `bool` `算术表达式操作数不能是 bool，得到 True`；`NaN` / `inf` `算术表达式操作数必须是有限数值，得到 nan`；
    其它类型（`None` / list / `MetricCompare` ...）`算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`；
  - `MetricCompare(left, op, right)`：`op` ∈ `FILTER_OPS`（未知报 `未知比较运算符 '~'（可选: '==', '!=', '<', '<=', '>', '>='）`，
    `between` 等语法糖运算符也走这条）；`left` / `right` 同样按算术操作数校验（`_check_arith_operand` 同一套文案）；
    字符串一律视作指标名（字符串常量比较仍用 `MetricWhere`）；
  - `MetricBinary` 只是**数值操作数**，不能直接当过滤条件：`normalize_filter` / `check_filter_expr` / 嵌进 `MetricAll` 的
    `all` 写法都报 `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`（嵌套算术自描述，如
    `((kills + 1) * 2)` / `(free / (steps - 1))`）；
- 求值（`_eval_node` 在 `MetricWhere` / 语法糖之后、`MetricNot` 之前加 `MetricCompare` 分支）：
  - `_arith_value(operand, point, metric_getter) -> float`：`MetricBinary` 先求左再求右（左操作数报错优先），`+ - *` 直接算，
    `/` 且右侧 == 0 报 `算术表达式除数不能为 0`；`str` 走 `metric_getter(point, name)` 取实际值并校验：`None` →
    `指标 '...' 在该点为 None，不能用于算术表达式`、`bool` → `指标 '...' 的取值 True 是 bool，不能用算术表达式`、
    非数值 → `指标 '...' 的取值 'x' 不是数值，不能用算术表达式`、`NaN` → `指标 '...' 在该点为 NaN，不能用于算术表达式`；
    数值常量 → `float(operand)`；
  - `_compare_matches(node, point, metric_getter) -> bool`：两侧各求成 `float` 后按 `== != < <= > >=` 比较；
  - 短路不变：`MetricAll` 遇假、`MetricAny` 遇真后都不再求值后续分支（`any(kills == 1, nope >= 1)` 在 `kills == 1` 的
    单点上不报错，全表求值才报 `未知指标 'nope'`）；
- 归一 / 描述（只读旧契约，不动 `MetricWhere` / 语法糖 / `normalize_where`）：
  - `_normalize_filter`：`MetricCompare` 原样返回（幂等，可放进 `all / any / not` 映射与序列任意嵌套、同类型展平、
    双重 `MetricNot` 消去）；`MetricBinary` 报上面的「算术节点 ... 不能直接作为过滤条件」；
  - `_is_filter_item` 认识 `MetricCompare`（`[cmp1, cmp2]` 隐式 AND → `MetricAll`，单元素序列 → 该节点本身）；
  - `normalize_where` / `check_filter_where` **仍只接受平铺** `MetricWhere`：`MetricCompare` 走 `_unsupported_where`
    报 `指标条件 MetricCompare(left='kills', op='>=', right=2) 不支持（支持 MetricWhere(metric, op, value)、三元组
    (metric, op, value) 或 {"metric", "op", "value"} 映射）`；
  - `_describe_arith(node)`：指标名原样（带点号也原样）、数值 `repr`、`MetricBinary` → `(左 op 右)`；`_describe_node`
    追加 `MetricCompare` → `_describe_arith(左) op _describe_arith(右)`（如 `(kills + backpressure_steps) > 9`、
    `kills >= (free / 2)`、`((kills * 2) + steps) > 8`、`(lmkd_blocked_steps / lmkd_kills) > 5`）；
    `_describe_operand` 把 `MetricCompare` 当叶子（在 `all / any` 里不加圆括号，如 `kills >= 1 且 (kills + steps) >= 5`，
    `kills >= 1 且 steps < 3`），`MetricNot` → `非(kills >= 1)`；
- 六个结果类（`lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` / `memcg_global_whatif` /
  `memcg_global_cost_benefit`）：`filter_grid` 方法体**零改动**（都走 `normalize_filter` / `check_filter_expr` +
  `filter_by_metrics`），只在 `from .memcg_global_filter import (...)` 块按字母序追加 `MetricBinary,` 与 `MetricCompare,`
  （`MetricBetween` 之后、`MetricContains` 之前）；空结果文案沿用各族：`按指标条件 <describe_filter(expr)> 过滤后没有任何点
  （当前网格共 N 个点）` / `... 当前子网格共 N 个点` / `... 过滤后没有任何行（当前报告共 N 行）` / `... 当前子报告共 N 行`，
  其中 `<...>` 可能是算术描述（`(kills + backpressure_steps) > 9`）。

**4.32.2 走查 GP ~ GT**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| GP | 纯层：`MetricBinary` / `MetricCompare` 构造、`_arith_value` / `_compare_matches`、`normalize_filter`、`describe_filter`、`filter_by_metrics`；合成 3 点 `a(kills 4, steps 2, free 10, zero 0, flag True, text 'x', nil None, nan NaN)` / `b(0, 5, 3, 0, False, 'y', None, NaN)` / `c(2.5, 2, 5, 0, False, 'z', None, NaN)` | `FILTER_ARITH_OPS == ("+", "-", "*", "/")` 与 `FILTER_OPS` 不相交；六个模块与 `memcg_global_filter` 导出同一 `MetricBinary` / `MetricCompare` / `MetricWhere`；构造字段、`==`、`hash`、可入集合（`MetricBinary` 的 `(op, left, right)` / `MetricCompare` 的 `(left, op, right)`，嵌套与常量左右值）；构造报错逐字：`%` / `''`（左或右）/ `True` / `False` / `nan` / `inf` / `None` / `[]` / `MetricCompare(...)` 当操作数 / 比较符 `~` 与 `between` / `MetricCompare("kills", ">=", None / True)`；`normalize_filter(cmp) is cmp`、`check_filter_expr(cmp) is cmp`、`[cmp, cmp2]` → `MetricAll`、`{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` / 双重取反 / 嵌套序列展平；`MetricBinary` 直接 / 走 `check_filter_expr` / 嵌 `MetricAll` / 嵌套 `((kills + 1) * 2)` 与 `(free / (steps - 1))` 被拒；旧平铺 `("kills", ">=", 2)` / 映射仍是 `MetricWhere`，`normalize_where(cmp)` / `check_filter_where(cmp)` 报旧不支持文案，`check_filter_expr([])` 报 `FILTER_GRID_NO_CONDITIONS`，`normalize_filter(None / [])` 为 `None`，`describe_filter(None) == "（空）"`；`describe_filter`：`(kills + 1) >= 2`、`kills >= (free / 2)`、`((kills * 2) + steps) > 8`、`kills == 2.5`、`1 < 2`、`(1 / 2) == 0.5`、`kills >= 1 且 (kills + steps) >= 5`、`非(kills >= 1)`、`kills >= 4 或 steps < 3`、`kills >= 1 且 (非(steps >= 3))`、`kills >= 1 且 steps < 3`、`kills >= 1 且 steps == 2`；`filter_by_metrics`：`kills >= 2` → a / c；`kills + steps >= 5` → a / b；`kills - steps < 0` → b；`steps * 2 == 4` → a / c；`kills / steps >= 1.0` → a / c；`(kills * 2) + steps > 8` → a；`kills >= free / 2` → c；`1 < 2` → 全部；`kills != 0` → a / c；`(1 / 2) == 0.5` → 全部；`steps <= steps + 0` → 全部；`kills <= steps - free` → b；`keep(None)` → 全表且对象复用；求值报错：`flag` bool、`text` 非数值、`nil` None、`nan` NaN、`kills / zero` 与常量 `1 / 0`、`1.5 / 0.0` 除零、左操作数优先（`nil + flag` 报 nil）、`bogus` 未知指标；短路：`points[:1]` 上 `any(kills == 1, nope >= 1)` 保留 a，全表报 `未知指标 'nope'`；`all(kills >= 1, nope >= 1)` 报 `未知指标 'nope'`；原表 3 点与 `kills [4, 0, 2.5]` 不变 |
| GQ | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`） | `(kills + backpressure_steps) >= 2` → P2 / P3、`some (6.0,)` / `thrash (50.0, 300.0)`；`backpressure_steps >= kills * 2` → P1 / P2 / P3（两轴全留）；`reclaimed_file_kb / (kills + 1) >= 600` → P1 / P2 / P3；`any(kills == 1, backpressure_steps == 0)` → P0 / P1、`some (40.0,)`；`all((kills + bp) >= 2, not(kills >= 1))` → P2 / P3；序列 `[kills >= 1, bp == 0]` → P0（`{SOME: (40.0,), THRASH: (50.0,)}`）；直接节点 / `{"all": [node]}` / `[node]` / `MetricNot(MetricNot(node))` 四种写法等价；`(kills + backpressure_steps) > 9` → `按指标条件 (kills + backpressure_steps) > 9 过滤后没有任何点（当前网格共 4 个点）`；`first_kill_step <= 1` → `指标 'first_kill_step' 在该点为 None，不能用于算术表达式`；`nope >= 1` → `未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）`；旧写法 `("kills", ">=", 1)` 仍 → P0；`[]` → `filter_grid 至少需要一个指标条件（where）`；原网格 4 点与轴不动 |
| GR | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`(group.bg.throttled_steps + group.bg.swapped_kb / 300) >= 3` → O2 / O3、`bg.high (1 000,)` / `zram (0, 1 000)`；`throttled / (throttled + 1) >= 0.5` → O2 / O3 / O4、`bg.high (1 000, 1 600)` / `zram (0, 1 000)`；`all(throttled >= 1, not(swapped >= 900))` → O2 / O4、`zram (0,)`；`(free_kb + group.bg.swapped_kb) > 99999` → `按指标条件 (free_kb + group.bg.swapped_kb) > 99999 过滤后没有任何点（当前网格共 6 个点）`；`bogus >= 1` → `未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`；P：`oom_kills_total >= free_kb / 4000` → P2 / P3、`app.max (1 300,)` / `cr (2.0, 4.0)`；`[oom_kills_total >= 1, free_kb + 0 < 3470]` → P2（`cr (2.0,)`）；`first_oom_kill_step >= 2` → `指标 'first_oom_kill_step' 在该点为 None，不能用于算术表达式`；`oom_kills_total > 9` → `按指标条件 oom_kills_total > 9 过滤后没有任何点（当前网格共 6 个点）`；原网格不动 |
| GS | `cost_benefit`：走查 G 4 行（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4, 4, 2, 2]`、`compress_ms` 全 6.0）；`memcg_cost_benefit`：走查 Q 12 行（`compress_ms` 仅 R7 = 4.5 / R11 = 3.0 其余 0.0，`free_floor_kb` 行 6/7 = 3 350，`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`） | G：`(peak_some + backpressure_steps) >= 30` → C / D、`some (20.0,)` / `swap (0.0, 2.56)`；`peak_some / compress_ms >= 5.1` → 仅 D（`some (20.0,)` / `swap (2.56,)`）；`all(backpressure_steps >= 1, not(peak_some >= 30))` → A / B；`(backpressure_steps * backpressure_compress_ms) >= peak_some` → `按指标条件 (backpressure_steps * backpressure_compress_ms) >= peak_some 过滤后没有任何行（当前报告共 4 行）`；`zram_compress_order >= 1` → `指标 'zram_compress_order' 不是数值: 'adj'`；`some_threshold <= 6.0` → A / B；旧写法 `("compress_ms", "==", 6.0)` → 4 行；Q：`total_reclaimed_kb / free_floor_kb >= 0.3` → R6 / R7、`high (1 000,)` / `zram (1 000,)` / `cm (0.0, 5.12)`；`compress_ms * 2 > compress_ms` → R7 / R11、`high (1 000, 1 600)` / `zram (1 000,)` / `cm (5.12,)`；`any(compress_ms >= 3, total_reclaimed_kb >= 1100)` → R6 / R7 / R11、`high (1 000, 1 600)` / `zram (1 000,)` / `cm (0.0, 5.12)`；`compress_ms > 9` → `按指标条件 compress_ms > 9 过滤后没有任何行（当前报告共 12 行）`；`group.bg.high_kb >= 1` → `未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'`；两份报告原样不动 |
| GT | 整机联动：what-if `CP` 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）；代价-收益报告 `DI` 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`） | CP：`lmkd_kills * 2 >= lmkd_blocked_steps + 3` → 仅 (800, 0)、`min_adj (800,)` / `timeout (0,)`；`lmkd_blocked_steps / (lmkd_kills + 1) >= 0.5` → (800, 1 000) / (850, 0) / (850, 1 000)、`min_adj (800, 850)` / `timeout (0, 1 000)`；`MetricCompare("lmkd_kills", "==", 1)` + `criteria={MIN_ADJ: 850}` → (850, 0) / (850, 1 000)；`filter_grid(None, criteria={MIN_ADJ: 850})` → 同 2 点；`filter_grid([])`（无轴条件）→ `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；`(lmkd_kills * 2) > 99` → `按指标条件 (lmkd_kills * 2) > 99 过滤后没有任何点（当前子网格共 4 个点）`；`first_under_min_step >= 1` → `指标 'first_under_min_step' 在该点为 None，不能用于算术表达式`；`no_such_metric >= 1` → `未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）`；DI：`(lmkd_kills + lmkd_blocked_steps) >= 4` → R1 / R2、`timeout (1 000, 2 000)`；子报告上 `MetricNot(MetricCompare("lmkd_kills", ">=", 2))` → 仅 R2（`timeout (2 000,)`）；`(lmkd_blocked_steps / lmkd_kills) > 5` → `按指标条件 (lmkd_blocked_steps / lmkd_kills) > 5 过滤后没有任何行（当前子报告共 3 行）`；子报告 `lmkd_kills > 9` → `按指标条件 lmkd_kills > 9 过滤后没有任何行（当前子报告共 1 行）`；`bogus >= 1` 与 `first_under_min_step >= 1` → `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；`rep.filter_grid([])` → `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；原网格 / 原报告不动 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_filter.py`（+`FILTER_ARITH_OPS` / `_check_arith_operand` / `MetricBinary` /
  `MetricCompare` / `_arith_value` / `_compare_matches` / `_describe_arith`，+5 处旧函数分支：`_is_filter_item` /
  `_normalize_filter` / `_describe_operand` / `_describe_node` / `_eval_node`，823 → 1 002 行）；六个结果类只在
  `from .memcg_global_filter import (...)` 块插 `MetricBinary` / `MetricCompare` 两行（`filter_grid` 零改动）；
  `code/README.md` 模块说明与基准命令链、根 `README.md` 第 20 行、`sysperf/__init__.py` 对应行追加 7.47 摘要。
- 测试：新建 `code/python/tests/test_filter_arith.py` 5 例（走查 GP ~ GT，1 295 行；pytest 660 → 665）。
- 基准：新建 `code/python/benchmarks/bench_filter_arith.py` 四项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH FILTER_ARITH ALL PASS`）：
  - `filter_arith_lmkd`（走查 D 4 点网格只构建一次，300 轮 × 每轮 4 次 `filter_grid`：`(kills + backpressure_steps) >= 2`
    2 点 / `backpressure_steps >= kills * 2` 3 点 / `any(kills == 1, backpressure_steps == 0)` 2 点 /
    `all((kills + backpressure_steps) >= 2, not(kills >= 1))` 2 点，每轮留 9 点，合计 1 200 次调用）；
  - `filter_arith_memcg`（走查 O / P 各 6 点只构建一次，250 轮 × 每轮 4 次：O `(throttled + swapped / 300) >= 3` 2 点 /
    O `all(throttled >= 1, not(swapped >= 900))` 2 点 / P `oom_kills_total >= free_kb / 4000` 2 点 /
    P `[oom_kills_total >= 1, free_kb + 0 < 3470]` 1 点，每轮留 7 点，合计 1 000 次调用）；
  - `filter_arith_reports`（走查 G 4 行与走查 Q 12 行各只构建一次，150 轮 × 每轮 4 次：CB `(peak_some + backpressure_steps) >= 30`
    2 行 / CB `peak_some / compress_ms >= 5.1` 1 行 / Memcg CB `total_reclaimed_kb / free_floor_kb >= 0.3` 2 行 /
    Memcg CB `compress_ms * 2 > compress_ms` 2 行，每轮留 7 行，合计 600 次调用）；
  - `filter_arith_pure`（合成 3 点表只构建一次，2 000 轮 × 每轮 6 次 `filter_by_metrics`：`+` 2 点 / `-` 1 点 / `*` 2 点 /
    `/` 2 点 / 嵌套 `(kills * 2) + steps > 8` 1 点 / 跨指标 `kills >= free / 2` 1 点，每轮留 9 点，合计 12 000 次调用，
    另每轮 1 次 `describe_filter`（`kills >= 1 且 (kills + steps) >= 5`）与 1 次 `normalize_filter`）。

### 4.33 过滤表达式的标量函数子表达式：MetricCall（7.48）

7.47 的算术子表达式（`MetricBinary` 的 `+ - * /`）操作数只能是「指标名 / 数值 / 二元子式」（见 4.32）；想表达
「`min(free_kb, 700) >= 700`」「`max(reclaimed_file_kb, 700) == 700`」「`clamp(backpressure_steps, 0, 1) == 1`」
「`ceil(reclaimed_file_kb / 700) == 2`」「`sqrt(total_reclaimed_kb) >= 30`」「`abs(kills - backpressure_steps) >= 1`」
「`round(peak_some / 10) == 3`」这类「取小 / 取大 / 夹取 / 取整 / 开方 / 绝对值」的标量函数还得自己 `values()` 后手算。
7.48 在 `memcg_global_filter` 新增 `FILTER_FUNC_ARITY` / `FILTER_FUNC_NAMES` 与 frozen 节点 `MetricCall(name, *args)`
（8 个函数：`abs / round / floor / ceil / sqrt / min / max / clamp`，可任意嵌套并嵌进 `MetricBinary` / `MetricCompare`），
求值 `_call_value`，描述 `_describe_arith` 的函数分支；六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得
标量函数（都走 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），六个模块同样导出 `MetricCall` 同一对象；
`MetricWhere` / 五类语法糖 / `FILTER_OPS` / `FILTER_ARITH_OPS` / `normalize_where` 平铺契约与 7.47 的全部报错文案保持原样。

**4.33.1 口径**

- 常量与节点（`code/python/sysperf/memcg_global_filter.py`，纯标准库）：
  - `FILTER_FUNC_ARITY = {"abs": 1, "round": 1, "floor": 1, "ceil": 1, "sqrt": 1, "min": 2, "max": 2, "clamp": 3}`；
    `FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)`（按定义顺序，报错可选列表用）；
  - `MetricCall(name, *args)`（`@dataclass(frozen=True, init=False)`，字段 `name: str` / `args: Tuple[Any, ...]`，`==` / `hash` /
    `repr` 可用，如 `MetricCall(name='abs', args=('kills',))`）；构造期校验顺序 **函数名 → 参数个数 → 实参**：
    - 未知函数名（含非 `str`、大小写敏感）`未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'）`；
    - 参数个数不对 `算术函数 'min' 需要 2 个参数，得到 1 个`；
    - 实参沿用 7.47 的 `_check_arith_operand`（现在认 `MetricCall`）：空指标名 `算术表达式里的指标名必须是非空字符串，得到 ''`；
      `bool` `算术表达式操作数不能是 bool，得到 True`；`NaN` / `inf` `算术表达式操作数必须是有限数值，得到 nan`；
      其它类型 `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`（文案原样不改，不列出 `MetricCall`）；
  - 语义（`_call_value(call, point, metric_getter)`：实参先左后右递归 `_arith_value` 求成 `float`，**左侧报错优先**）：
    - `abs(x)` → `abs(x)`；`round(x)` → `float(round(x))`（Python 内置 round 的银行家舍入：`round(2.5) == 2.0`、`round(3.5) == 4.0`、
      `round(0.5) == 0.0`、`round(-2.5) == -2.0`）；`floor(x)` → `float(math.floor(x))`；`ceil(x)` → `float(math.ceil(x))`；
    - `sqrt(x)` → `math.sqrt(x)`，`x < 0` 报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`；
    - `min(a, b)` / `max(a, b)` 取两实参；`clamp(x, lo, hi)` → `min(max(x, lo), hi)`，`lo > hi` 报
      `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`；
  - `MetricCall` 只是**数值操作数**，不能直接当过滤条件：`normalize_filter` / `check_filter_expr` / 嵌进 `MetricAll` 的 `all`
    写法 / `MetricBinary` 里拿它当条件（如 `(abs(kills) + 1)`）都报 `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`
    （`_normalize_filter` 的分支从 `MetricBinary` 扩成 `(MetricBinary, MetricCall)`，描述走 `_describe_arith`：
    `abs(kills)`、`abs((kills + 1))`、`clamp(kills, 0, 10)`、`(abs(kills) + 1)`、`max(min(a, b), abs(c))`）；
- 可嵌套：`MetricCall` 实参可为另一个 `MetricCall` / `MetricBinary`，`MetricBinary` 的 `left / right` 与 `MetricCompare` 的
  `left / right` 也可为 `MetricCall`（`_check_arith_operand` 放行）；`describe_filter` 输出 `名(参1, 参2, ...)`（实参里的算术子式
  保留自己的括号：`abs((kills - 1))`、`clamp((kills + steps), 0, 10)`、`min(free_kb, 100)`、`max(min(a, b), abs(c))`），在
  `all / any` 里按叶子不加括号（`kills >= 1 且 round(kills) == 4`）；
- 归一 / 求值 / 短路 / 旧契约不变：`MetricCompare(…, MetricCall(…), …)` 原样返回、可嵌 `all / any / not` 映射与序列、同类型展平、
  双重取反消去；`normalize_where` / `check_filter_where` 仍只接受平铺 `MetricWhere`（`MetricCompare` 走旧不支持文案）；求值报错
  沿用 7.47（`None` / `bool` / 非数值 / `NaN` / 除零 / 未知指标），AND 遇假、OR 遇真仍短路（`any(kills == 4, abs("nope") >= 0)`
  在单点上不求值右侧）；
- 六个结果类（`lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` / `memcg_global_whatif` /
  `memcg_global_cost_benefit`）：`filter_grid` 方法体**零改动**，只在 `from .memcg_global_filter import (...)` 块按字母序
  （`MetricBinary,` 之后、`MetricCompare,` 之前）插一行 `MetricCall,`；空结果文案沿用各族（`按指标条件 <describe_filter(expr)>
  过滤后没有任何点（当前网格共 N 个点）` / `... 当前子网格共 N 个点` / `... 过滤后没有任何行（当前报告共 N 行）` / `... 当前子报告共 N 行`，
  其中 `<...>` 可能是函数描述如 `min(reclaimed_file_kb, 700) > 999`、`abs((compress_ms - total_reclaimed_kb)) > 99999`）。

**4.33.2 走查 GU ~ GY**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| GU | 纯层：`MetricCall` 构造 / 嵌套 / 归一 / 描述 / `filter_by_metrics`；合成 3 点 `a(kills 4, steps 2, free 10, zero 0, flag True, text 'x', nil None, nan NaN)` / `b(0, 5, 3, 0, False, 'y', None, NaN)` / `c(2.5, 2, 5, 0, False, 'z', None, NaN)` | `FILTER_FUNC_NAMES == ("abs", "round", "floor", "ceil", "sqrt", "min", "max", "clamp")`、`FILTER_FUNC_ARITY` 8 键、`FILTER_ARITH_OPS` / `FILTER_OPS` 不变；六个模块与 `memcg_global_filter` 导出同一 `MetricCall`；构造 `.name` / `.args`、`==` / `hash` / 集合去重、`repr == "MetricCall(name='abs', args=('kills',))"`、嵌套 `max(min(a, b), abs(c))`、`MetricBinary("+", MetricCall("abs", "delta"), 1)`、`MetricCompare(…, MetricCall(…), …)`；构造报错逐字：`log` / `log` 无参 / `ABS` / `None` / `['abs']` 报 `未知算术函数 …（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'）`，`abs` 0 / 2 个、`sqrt` 0 个、`round` 2 个、`floor` 0 个、`ceil` 0 个、`min` 1 个、`max` 3 个、`clamp` 2 / 4 个报 `算术函数 '…' 需要 N 个参数，得到 M 个`，`min(None)`（1 个实参）先报个数；实参 `''` / `True` / `False` / `nan` / `inf` / `None` / `['kills']` 与 `MetricBinary` / `MetricCompare` 内实参沿用 7.47 文案；`normalize_filter(node) is node`、`check_filter_expr(node) is node`、`[node, node]` → `MetricAll`、`all / any / not` 映射与双重取反 / 嵌套序列展平；`MetricCall` 直接 / `check_filter_expr` / 嵌 `MetricAll` / 嵌 `all` / 嵌 `not` 报 `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`，`abs((kills + 1))` / `clamp(kills, 0, 10)` / `round(kills)` / `sqrt(steps)` / `(abs(kills) + 1)` / `max(min(a, b), abs(c))` 各带自描述；旧 `MetricBinary` 文案与 `normalize_where / check_filter_where` 拒绝 `MetricCompare` 不变；`describe_filter`：`abs(delta) <= 2`、`min(free_kb, 100) >= 50`、`clamp((kills + steps), 0, 10) == 10`、`(sqrt(steps) / 2) >= 1`、`abs((kills - 1)) >= 2`、`round(kills) == 4`、`max(kills, 1.5) == 1.5`、`kills >= 1 且 round(kills) == 4`、`非(min(kills, steps) >= 3)`、`max(min(a, b), abs(c)) >= 1`；`filter_by_metrics`：`abs(kills - steps) >= 2` → a / b、`min(kills, free) >= 3` → a、`max(kills, 3) == 4` → a、`clamp(kills, 1, 3) == 3` → a（对象复用；4 夹到 3，2.5 在区间内保持 2.5）、`floor(free / steps) >= 2` → a / c、`ceil(free / steps) == 3` → c、`round(free / steps) == 1` → b、`round(steps / 4) == 0` → a / c、常量 `round(2.5) == 2` / `round(3.5) == 4` / `round(0.5) == 0` / `round(-2.5) == -2` / `sqrt(9) == 3` / `sqrt(zero) == 0` / `min(3, 5) == 3` → 全表、`sqrt(steps) >= 2` → b、`abs(kills - steps) < 1` → c、`keep(None)` 全表；求值报错：`abs(text)` / `max(kills, text)` 非数值、`min(flag, 1)` bool、`abs(nil)` / `min(nil, flag)` / `max(nil + flag, 1)` None、`abs(nan)` NaN、`sqrt(0 - kills)` 与 `sqrt(-4)` → `算术函数 'sqrt' 的参数不能为负，得到 -4.0`、`clamp(kills, 5, 2)` → `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`、`abs(kills / zero)` 除零、`abs(bogus)` / `clamp(kills, bogus, 2)` 未知指标；短路 `any(kills == 4, abs(nope) >= 0)` 单点保留 a、全表与 `all(abs(kills) >= 1, abs(nope) >= 0)` 报 `未知指标 'nope'`；原表 3 点不变 |
| GV | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`） | `min(reclaimed_file_kb, 700) >= 700` → P2 / P3、`some (6.0,)` / `thrash (50.0, 300.0)`；`max(reclaimed_file_kb, 700) == 700` → P0 / P1、`some (40.0,)`；`clamp(backpressure_steps, 0, 1) == 1` → P2 / P3；`ceil(reclaimed_file_kb / 700) == 2` → P2 / P3；`floor(reclaimed_file_kb / 700) == 0` → P0 / P1；`abs(kills - backpressure_steps) >= 1` → P0 / P2 / P3（两轴全留、`kills [1, 0, 0]`）；`sqrt(reclaimed_file_kb / 150) >= 2.3` → P2 / P3；`round(reclaimed_file_kb / 1000) == 1` → 全留；`all(min(backpressure_steps, 1) == 0, not(kills >= 1))` → P1（`some (40.0,)` / `thrash (300.0,)`）；序列 `[abs(kills - bp) >= 1, clamp(kills, 0, 1) == 1]` → P0（`thrash (50.0,)`、`first_kill_step [2]`）；直接节点 / `{"all": [node]}` / `[node]` / `MetricNot(MetricNot(node))` 四种写法等价；`min(reclaimed_file_kb, 700) > 999` → `按指标条件 min(reclaimed_file_kb, 700) > 999 过滤后没有任何点（当前网格共 4 个点）`；`abs(first_kill_step) >= 0` → `指标 'first_kill_step' 在该点为 None，不能用于算术表达式`；`abs(nope) >= 0` → `未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）`；`res.filter_grid(MetricCall("abs", "kills"))` → `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`；旧写法 `("kills", ">=", 1)` → P0、`[]` → `filter_grid 至少需要一个指标条件（where）`；原网格 4 点与轴不动 |
| GW | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`max(throttled, swapped) >= 600` → O3 / O5、`bg.high (1 000, 1 600)` / `zram (1 000,)`、`throttled [1, 0]`；`clamp(throttled, 0, 2) == 2` → O2 / O4、`zram (0,)`；`abs(throttled - 1) == 1` → O0 / O1 / O4 / O5、`bg.high (0, 1 600)`；`min(free_kb, 2800) == 2800` → O2 ~ O5；`ceil(swapped / 600) == 1` → O5（`{bg.high (1 600,), zram (1 000,)}`、`swapped [600]`）；`any(clamp(throttled, 0, 2) == 2, ceil(swapped / 600) == 1)` → O2 / O4 / O5、`throttled [3, 2, 0]`、`swapped [0, 0, 600]`；`clamp(group.bg.throttled_steps, 0, 1) > 5` → `按指标条件 clamp(group.bg.throttled_steps, 0, 1) > 5 过滤后没有任何点（当前网格共 6 个点）`；`abs(bogus) >= 1` → `未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`；`MetricCall("round", "free_kb")` 直接当条件报算术节点文案；P：`min(oom_kills_total, 1) == 1` → P2 / P3、`app.max (1 300,)` / `cr (2.0, 4.0)`；`sqrt(free_kb / 100) >= 5.8` → P1 / P2 / P3 / P5、`app.max (0, 1 300, 1 600)`、`free_kb [3 375, 3 450, 3 475, 3 375]`；`clamp(free_kb, 3300, 3400) == 3300` → P0 / P4、`{app.max (0, 1 600), cr (2.0,)}`；`round(free_kb / 1000) == 3` → 全留；`max(oom_kills_total, 1) < 0` → `按指标条件 max(oom_kills_total, 1) < 0 过滤后没有任何点（当前网格共 6 个点）`；`abs(first_oom_kill_step) >= 0` → None 文案；`MetricCall("sqrt", "free_kb")` 直接当条件报算术节点文案；原网格不动 |
| GX | `cost_benefit`：走查 G 4 行（`peak_some [23, 26, 30, 33]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4, 4, 2, 2]`、`compress_ms` 全 6.0）；`memcg_cost_benefit`：走查 Q 12 行（`compress_ms` 仅 R7 = 4.5 / R11 = 3.0 其余 0.0，`free_floor_kb` 行 6/7 = 3 350，`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`） | G：`abs(peak_some - backpressure_compress_ms) >= 27` → C / D、`some (20.0,)` / `swap (0.0, 2.56)`；`max(peak_some, backpressure_compress_ms) <= 26` → A / B、`some (6.0,)`；`round(peak_some / 10) == 3` → B / C / D；`all(round(peak_some / 10) >= 3, not(max(peak_some, 30) > 30))` → B / C、`backpressure_steps [2, 1]`；`floor(backpressure_compress_ms / 3) == 1` → A / B；`sqrt(peak_some) > 99` → `按指标条件 sqrt(peak_some) > 99 过滤后没有任何行（当前报告共 4 行）`；`sqrt(backpressure_steps - peak_some) >= 0` → `算术函数 'sqrt' 的参数不能为负，得到 -21.0`；`abs(zram_compress_order) >= 1` → `指标 'zram_compress_order' 不是数值: 'adj'`；`abs(bogus) >= 1` → `未知的 CostBenefitRow 指标 'bogus'`；`MetricCall("floor", "peak_some")` 直接当条件报算术节点文案；旧写法 `("compress_ms", "==", 6.0)` → 4 行、`[]` → `filter_grid 至少需要一个指标条件（where）`；Q：`sqrt(total_reclaimed_kb) >= 30` → R6 / R7、`high (1 000,)` / `zram (1 000,)` / `cm (0.0, 5.12)`、`compress_ms [0.0, 4.5]`；`max(compress_ms, 1) > 1` → R7 / R11、`cm (5.12,)`；`min(total_reclaimed_kb, 500) == 500` → R6 / R7 / R10 / R11、`high (1 000, 1 600)` / `zram (1 000,)`；`ceil(total_reclaimed_kb / free_floor_kb) == 1` → R4 ~ R11（8 行）；`all(ceil(total / free_floor) == 1, not(max(compress_ms, 3) > 3))` → R4 / R5 / R6 / R8 / R9 / R10 / R11（行 7 的 4.5 被排除、行 11 的 3.0 保留）、`high (1 000, 1 600)` / `zram (0, 1 000)` / `cm (0.0, 5.12)`；`abs(compress_ms - total_reclaimed_kb) > 99999` → `按指标条件 abs((compress_ms - total_reclaimed_kb)) > 99999 过滤后没有任何行（当前报告共 12 行）`；`abs(group.bg.high_kb) >= 1` → `未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'`；`MetricCall("sqrt", "total_reclaimed_kb")` 直接当条件报算术节点文案、`[]` 报空条件文案；两份报告原样不动 |
| GY | 整机联动：what-if `CP` 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）；代价-收益报告 `DI` 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`） | CP：`abs(lmkd_kills - lmkd_blocked_steps) >= 2` → (800, 0) / (850, 0) / (850, 1 000)、`min_adj (800, 850)` / `timeout (0, 1 000)`；`max(lmkd_kills, lmkd_blocked_steps) <= 2` → (800, 0) / (800, 1 000)、`min_adj (800,)`；`min(lmkd_blocked_steps, 2) == 2` → 后 3 点；`sqrt(lmkd_blocked_steps) >= 1.5` → (850, 0) / (850, 1 000)、`min_adj (850,)`；`all(max(lmkd_kills, blocked) <= 2, not(lmkd_blocked_steps >= 2))` → 仅 (800, 0)、`{min_adj (800,), timeout (0,)}`；`abs(lmkd_kills) == 1` + `criteria={MIN_ADJ: 850}` → (850, 0) / (850, 1 000)；`filter_grid(None, criteria={MIN_ADJ: 850})` 同 2 点；`sqrt(lmkd_blocked_steps) > 9` → `按指标条件 sqrt(lmkd_blocked_steps) > 9 过滤后没有任何点（当前子网格共 4 个点）`；`abs(first_under_min_step) >= 1` → `指标 'first_under_min_step' 在该点为 None，不能用于算术表达式`；`min(no_such_metric, 1) >= 0` → `未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）`；`MetricCall("clamp", "lmkd_kills", 0, 2)` 直接当条件报 `算术节点 clamp(lmkd_kills, 0, 2) ...`；`filter_grid([])` 报旧空条件文案；DI：`max(lmkd_kills, lmkd_blocked_steps) >= 3` → 仅 R2、`timeout (2 000,)`；`abs(lmkd_kills - lmkd_blocked_steps) >= 2` → R0 / R2、`timeout (0, 2 000)`；`round(lmkd_blocked_steps / lmkd_kills) == 1` → 仅 R1、`timeout (1 000,)`；`min(lmkd_blocked_steps, 2) == 0` → 仅 R0、`timeout (0,)`；链式子报告 `gap_rows.filter_grid(max(lmkd_blocked_steps, lmkd_kills) > 2)` → 仅 R2、`{low (500,), protect (True,), timeout (2 000,)}`；`sqrt(lmkd_blocked_steps) >= 2` → `按指标条件 sqrt(lmkd_blocked_steps) >= 2 过滤后没有任何行（当前子报告共 3 行）`，单行子报告 `abs(lmkd_kills) > 9` → `...（当前子报告共 1 行）`；`abs(bogus)` 与 `abs(first_under_min_step)` → `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；`MetricCall("abs", "lmkd_kills")` 直接当条件报算术节点文案、`[]` 报空条件文案；原网格 / 原报告不动 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_filter.py`（+`FILTER_FUNC_ARITY` / `FILTER_FUNC_NAMES` / `MetricCall` /
  `_call_value`，`_check_arith_operand` 认 `MetricCall`、`_arith_value` 加 `MetricCall` 分支、`_describe_arith` 加函数分支、
  `_normalize_filter` 分支扩成 `(MetricBinary, MetricCall)`，1 002 → 1 122 行）；六个结果类只在
  `from .memcg_global_filter import (...)` 块插一行 `MetricCall,`（`filter_grid` 零改动）；`code/README.md` 模块说明与基准
  命令链、根 `README.md` 第 20 行、`sysperf/__init__.py` 对应行追加 7.48 摘要。
- 测试：新建 `code/python/tests/test_filter_func.py` 5 例（走查 GU ~ GY；pytest 665 → 670）。
- 基准：新建 `code/python/benchmarks/bench_filter_func.py` 四项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH FILTER_FUNC ALL PASS`）：
  - `filter_func_lmkd`（走查 D 4 点网格只构建一次，300 轮 × 每轮 4 次 `filter_grid`：`min(reclaimed_file_kb, 700) >= 700`
    2 点 / `max(reclaimed_file_kb, 700) == 700` 2 点 / `abs(kills - backpressure_steps) >= 1` 3 点 /
    `all(clamp(backpressure_steps, 0, 1) == 1, not(kills >= 1))` 2 点，每轮留 9 点，合计 1 200 次调用）；
  - `filter_func_memcg`（走查 O / P 各 6 点只构建一次，250 轮 × 每轮 4 次：O `max(throttled, swapped) >= 600` 2 点 /
    O `any(clamp(throttled, 0, 2) == 2, ceil(swapped / 600) == 1)` 3 点 / P `sqrt(free_kb / 100) >= 5.8` 4 点 /
    P `all(min(oom_kills_total, 1) == 1, clamp(free_kb, 3300, 3400) >= 3400)` 2 点，每轮留 11 点，合计 1 000 次调用）；
  - `filter_func_reports`（走查 G 4 行与走查 Q 12 行各只构建一次，150 轮 × 每轮 4 次：CB `abs(peak_some - backpressure_compress_ms) >= 27`
    2 行 / CB `round(peak_some / 10) == 3` 3 行 / Memcg CB `sqrt(total_reclaimed_kb) >= 30` 2 行 / Memcg CB
    `all(ceil(total / free_floor) == 1, not(max(compress_ms, 3) > 3))` 7 行，每轮留 14 行，合计 600 次调用）；
  - `filter_func_pure`（合成 3 点表只构建一次，2 000 轮 × 每轮 6 次 `filter_by_metrics`：`abs(kills - steps) >= 2` 2 点 /
    `clamp(kills, 1, 3) == 3` 1 点 / `floor(free / steps) >= 2` 2 点 / `round(2.5) == 2` 全留 3 点 / `sqrt(steps) >= 2` 1 点 /
    `min(kills, free) >= 3` 1 点，每轮留 10 点，合计 12 000 次调用，另每轮 1 次 `describe_filter`
    （`kills >= 1 且 clamp((kills + steps), 0, 10) >= 5`）与 1 次 `normalize_filter`（`MetricCompare(…, MetricCall(…), …)` 原样返回））。
### 4.34 过滤表达式的跨点聚合子表达式：MetricAggregate（7.49）

7.47 的算术子表达式（`MetricBinary`）与 7.48 的标量函数（`MetricCall`）都只能在**单个点内**求值（见 4.32 / 4.33）；
想表达「只看 `kills` 高于平均的点（`kills > avg(kills)`）」「回收量达到全体最大值 9 成的点」「压缩耗时超过平均的行」
「`abs(kills - avg(kills)) >= 1`」「`steps <= min(steps)`」「`count(first_kill_step) == 1`」这类**跨点聚合**条件，
仍得自己先 `values()` 求出均值 / 最大值再填字面量。7.49 在 `memcg_global_filter` 新增 `FILTER_AGG_FUNCS` 与 frozen 节点
`MetricAggregate(name, metric)`（5 个聚合：`min / max / sum / avg / count`，可嵌进 `MetricBinary` / `MetricCall` /
`MetricCompare` 并可任意嵌套），新增 `_aggregate_value` / `compute_aggregates(expr, points, *, metric_getter)` 在
**调用时的候选点集**上把表达式里每个不同的聚合节点只求值一次（单趟、过滤前，不随过滤迭代收敛），`aggregates` 字典经
`filter_by_metrics` → `_eval_node` → `_compare_matches` → `_arith_value` / `_call_value` 逐层透传，描述走
`_describe_arith` 的聚合分支（`名(指标)`）；六个 what-if / 代价-收益结果类的 `filter_grid` 一行不改即获得跨点聚合
（都走 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），六个模块同样导出 `MetricAggregate` 同一对象；
`MetricWhere` / 五类语法糖 / `FILTER_OPS` / `FILTER_ARITH_OPS` / `FILTER_FUNC_ARITY` / `normalize_where` 平铺契约与
7.47 / 7.48 的全部报错文案保持原样。

**4.34.1 口径**

- 常量与节点（`code/python/sysperf/memcg_global_filter.py`，纯标准库）：
  - `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count")`（按定义顺序，报错可选列表用）；
  - `MetricAggregate(name, metric)`（`@dataclass(frozen=True)`，字段 `name: str` / `metric: str`，`==` / `hash` /
    `repr` 可用，如 `MetricAggregate(name='avg', metric='kills')`）；构造期校验顺序 **聚合函数名 → 指标名**：
    - 未知函数名（含非 `str`、大小写敏感）`未知聚合函数 'median'（可选: 'min', 'max', 'sum', 'avg', 'count'）`
      （`None` → `未知聚合函数 None（可选: ...）`、`["avg"]` → `未知聚合函数 ['avg']（可选: ...）`）；
    - 指标名非空字符串 `聚合函数的指标名必须是非空字符串，得到 ''`（`None` / `5` / `['kills']` 同理）；不校验指标是否存在
      （由 `metric_getter` 判定）；
  - 聚合求值（`_aggregate_value(node, points, metric_getter)`，由 `compute_aggregates` 调用）：
    - 聚合基准 = **候选点集**（`filter_by_metrics` 收到的全部点；what-if 侧 `criteria` 先经 `subset()` 收窄、代价-收益
      报告侧 `criteria` 先经 `slice_grid()` 收窄后的子集；链式 `子报告.filter_grid(...)` 在子报告的行上重算）；
    - `count`：统计 `metric_getter(point, metric) is not None` 的点数（不要求数值，`bool` / 字符串照数），空候选集 `0.0`；
    - `min / max / sum / avg`：跳过取值为 `None` 的点；`bool` / 非数值 / `NaN` 报与 `_arith_value` 相同的 7.47 文案
      （`指标 'flag' 的取值 True 是 bool，不能用算术表达式` / `指标 'text' 的取值 'x' 不是数值，不能用算术表达式` /
      `指标 'nan' 在该点为 NaN，不能用于算术表达式`）；一个数值都没有报
      `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（空候选集 `共 0 个点`）；`avg` = `sum / 个数`；
  - `compute_aggregates(expr, points, *, metric_getter) -> Dict[MetricAggregate, float]`：`expr` 先经 `normalize_filter`
    归一（`None` / 空 → `{}`），无聚合节点直接返回 `{}`（不遍历 `points`）；否则把 `points` 转成元组（只遍历一次）后按
    **表达式先左后右首次出现的顺序**逐个求值（先出现的聚合报错先抛），返回 `节点 → float` 字典；
  - 求值与透传（`_arith_value` / `_call_value` / `_compare_matches` / `_eval_node` 都多一个 `aggregates=None` 参数）：
    - `_arith_value` 的 `MetricAggregate` 分支：从 `aggregates` 取 float，不依赖 `point`；没有求值上下文（`aggregates is None`
      或不含该节点）报 `聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；
    - `_call_value` 实参、`MetricBinary` 两侧、`MetricCompare` 两侧、`MetricNot` / `MetricAll` / `MetricAny` 孩子都逐层透传
      `aggregates`；`_check_arith_operand` 放行 `MetricAggregate`（尾错文案仍
      `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 ...` 不变）；
    - **聚合先于逐点过滤**：`filter_by_metrics` 先 `expr = normalize_filter(where)`，`None` → `tuple(points)`；否则
      `points_tuple = tuple(points)` → `aggregates = compute_aggregates(expr, points_tuple, ...)` → 逐点 `_eval_node(...)`；
      表达式里的每个聚合节点都会先求值，**短路分支用不到也照求**（`any(kills == 4, kills >= avg(nil))` 照样先报
      `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`）；逐点阶段 AND 遇假、OR 遇真仍短路；
    - 空结果不在此抛（`filter_by_metrics` 返回 `()`），空结果报错仍是六个 `filter_grid` 各自的
      `按指标条件 <describe_filter(expr)> 过滤后没有任何点/行（当前网格/子网格/报告/子报告共 N 个点/行）`；
  - `MetricAggregate` 只是**数值操作数**，不能直接当过滤条件：`normalize_filter` / `check_filter_expr` / 嵌进 `MetricAll` 的
    `all` 写法 / 嵌 `not` / 放进序列都报 `聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`；
- 可嵌套：`MetricBinary` 的 `left / right`、`MetricCall` 的实参、`MetricCompare` 的 `left / right` 都可以是 `MetricAggregate`，
  `MetricAggregate` 自身不可再嵌（只包指标名）；`describe_filter` 里 `_describe_arith` 把聚合写成 `名(指标)`
  （`kills >= avg(kills)`、`max(free) >= round(kills)`、`(kills - avg(kills)) >= 1`、`(avg(kills) * 2) >= 3`、
  `clamp(kills, 0, avg(steps)) == 2`、`ceil((free / max(steps))) >= 1`、`count(kills) == 4`、`sum(kills) > avg(kills)`，
  `all / any` 里按叶子不加括号：`kills >= 1 且 kills >= avg(kills)`，`not` 写 `非(kills < avg(kills))`）；
- 归一 / 旧契约不变：`MetricCompare(…, MetricAggregate, …)` 原样返回、可嵌 `all / any / not` 映射与序列、同类型展平、
  双重取反消去；`normalize_where` / `check_filter_where` 仍只接受平铺 `MetricWhere`（`MetricCompare` 走旧不支持文案）；
  求值报错沿用 7.47（`None` / `bool` / 非数值 / `NaN` / 除零 / 未知指标）；
- 六个结果类（`lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` / `memcg_global_whatif` /
  `memcg_global_cost_benefit`）：`filter_grid` 方法体**零改动**，只在 `from .memcg_global_filter import (...)` 块按字母序
  （`MetricAll,` 之前）插一行 `MetricAggregate,`；空结果文案沿用各族（`<...>` 可能是聚合描述如
  `kills > max(kills)`、`total_reclaimed_kb >= (avg(total_reclaimed_kb) * 3)`）。

**4.34.2 走查 GZ ~ HD**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| GZ | 纯层：`MetricAggregate` 构造 / 嵌套 / 归一 / 描述 / `compute_aggregates` / `filter_by_metrics`；合成 3 点 `a(kills 4, steps 2, free 10, zero 0, flag True, text 'x', nil None, nan NaN)` / `b(0, 5, 3, 0, False, 'y', None, NaN)` / `c(2.5, 2, 5, 0, False, 'z', None, NaN)` | `FILTER_AGG_FUNCS == ("min", "max", "sum", "avg", "count")`；六个模块与 `memcg_global_filter` 导出同一 `MetricAggregate`；构造 `.name` / `.metric`、`==` / `hash` / 集合去重、`repr == "MetricAggregate(name='avg', metric='kills')"`、嵌进 `MetricBinary` / `MetricCall` / `MetricCompare`；构造报错逐字：`median` / `AVG` / `None` / `['avg']` 报 `未知聚合函数 …（可选: 'min', 'max', 'sum', 'avg', 'count'）`，`avg` + `''` / `None` / `5` / `['kills']` 报 `聚合函数的指标名必须是非空字符串，得到 …`，`median` 先于空 metric；实参位置沿用 7.47 文案；`normalize_filter(node) is node`、`check_filter_expr(node) is node`、`[node, node]` → `MetricAll`、`all / any / not` 映射与双重取反 / 嵌套序列展平；`MetricAggregate` 直接 / `check_filter_expr` / 嵌 `MetricAll` / 嵌 `all` / 嵌 `not` / 嵌序列报 `聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`（`count(nil)`、`sum(total_reclaimed_kb)` 各带自描述）；旧 `MetricCall` / `MetricBinary` 文案与 `normalize_where` 拒绝 `MetricCompare` 不变；`describe_filter` 十条（见 4.34.1）；`compute_aggregates`：`avg(kills) == 6.5 / 3`、`sum(kills) 6.5` / `min 0.0` / `max 4.0` / `count 3.0`、`avg(steps) 3.0`、`avg(free) 6.0`、`zero` 全 0、`count(text) == count(flag) == 3.0`、`count(nil) == 0.0`、顺序 = 先左后右首次出现、去重、`None` 跳过（`x [None, 4, None, 2]` → sum 6 / avg 3 / min 2 / max 4 / count 2）、无聚合 / `None` / `[]` / 旧写法 → `{}`、迭代器入参、空候选集 `count → 0.0` 与 `聚合函数 'avg' 的指标 'kills' 在候选点集里没有任何数值（共 0 个点）`；聚合报错：`min / max / sum / avg` + `nil` 报 `聚合函数 '…' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`、`flag` bool、`text` 非数值、`nan` NaN、`bogus` 未知指标（`count(bogus)` 也报）；无上下文 `_arith_value` / `_compare_matches` / 缺节点 `aggregates={}` 报 `聚合函数 … 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`，带上下文直接取值；`filter_by_metrics`：`kills > avg(kills)` → a / c、`kills >= avg(kills)` → a / c、`kills < avg(kills)` → b、`kills == max(kills)` → a、`kills == min(kills)` → b、`kills - avg(kills) >= 1` → a、`kills * 2 >= sum(kills)` → a、`steps > avg(steps)` / `steps >= avg(steps)` → b、`steps <= min(steps)` → a / c、`round(avg(steps)) == 3` → 全表、`free >= avg(free)` → a、`free < avg(free)` → b / c、`free > min(free)` → a / c、`abs(kills - avg(kills)) >= 1` → a / b、`clamp(kills, 0, floor(avg(kills))) == 2` → a / c、`sum(kills) > avg(kills)` → 全表、`count(text) == 3` / `count(flag) == 3` / `count(nil) == 0` / `count(steps) == 3` → 全表、`all(kills >= avg(kills), free >= avg(free))` → a、`any(kills > avg(kills), steps > avg(steps))` → 全表、`all(kills >= avg(kills), not(free < avg(free)))` → a、`kills > max(kills)` → `()`、旧写法 `kills >= 1` 与三元组 → a / c、`keep(None)` 全表；聚合先于逐点：`nil >= avg(nil)` 报没有任何数值，逐点侧未知指标 `bogus >= avg(kills)` 报 `未知指标 'bogus'`；`any(kills == 4, kills >= avg(nil))` 也先报聚合错，单点 `[a]` 上 `any(kills == 4, abs(nope) >= 0)` 仍短路保留 a；原表 3 点不变 |
| HA | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`） | `reclaimed_file_kb >= avg(reclaimed_file_kb)`（avg 700）→ P2 / P3、`some (6.0,)` / `thrash (50.0, 300.0)`，`< avg` → P0 / P1（两集合起来 = 4 点）；`kills > avg(kills)`（0.25）→ 仅 P0、`some (40.0,)` / `thrash (50.0,)`、`first_kill_step [2]`；`kills == max(kills)` → P0，`kills == min(kills)` → P1 / P2 / P3、`some (40.0, 6.0)` / `thrash (50.0, 300.0)`、`kills [0, 0, 0]`；`backpressure_steps <= avg(backpressure_steps)`（1.0）→ P0 / P1；`abs(kills - bp) >= avg(bp)` → P0 / P2 / P3、`kills [1, 0, 0]`、`bp [0, 2, 2]`；`all(kills >= avg(kills), bp <= avg(bp))` → P0；`any(kills == max(kills), reclaimed_file_kb >= max(reclaimed_file_kb))` → P0 / P2 / P3；`kills >= avg(kills) * 2`（0.5）→ P0；`count(kills) == 4` / `count(first_kill_step) == 1` / `avg(first_kill_step) == 2`（跳过 None）→ 全留 4 点；`sqrt(avg(kills)) >= 0.5`、`round(avg(reclaimed_file_kb) / 100) == 7` → 全留；直接 / `{"all": […]}` / 单元素序列 / 双重取反四种写法等价；`kills > max(kills)` 与 `reclaimed_file_kb > max(reclaimed_file_kb)` 报 `按指标条件 … 过滤后没有任何点（当前网格共 4 个点）`；`first_kill_step >= avg(first_kill_step)` → `指标 'first_kill_step' 在该点为 None，不能用于算术表达式`；未知指标（聚合侧 / 逐点侧）`未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）`；`res.filter_grid(MetricAggregate("avg", "kills"))` 与 `{"not": avg(max kills)}` 报聚合节点文案；旧写法 → P0、`[]` → `filter_grid 至少需要一个指标条件（where）`；原网格 4 点与轴不动 |
| HB | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`throttled > avg`（1.0）→ O2 / O4、`bg.high (1 000, 1 600)` / `zram (0,)`；`throttled <= avg` → O0 / O1 / O3 / O5、`bg.high (0, 1 000, 1 600)` / `zram (0, 1 000)`；`swapped >= avg`（250）→ O3 / O5、`zram (1 000,)`、`swapped [900, 600]`；`swapped == max` → O3；`swapped < avg` → O0 / O1 / O2 / O4；`free_kb > avg`（2 958.33…）→ O3 / O5、`free_kb [3 350, 3 200]`；`free_kb <= avg` → O0 / O1 / O2 / O4；`free_kb <= min` → O0 / O1、`bg.high (0,)`；`all(free_kb >= avg(free_kb), throttled <= max(throttled))` → O3 / O5；`any(swapped == max(swapped), free_kb == max(free_kb))` → O3；`throttled < min(throttled) + 1` → O0 / O1 / O5；`round(avg(free_kb) / 100) == 30`、`count(swapped) == 6` → 全留；`throttled > max(throttled)` → `按指标条件 group.bg.throttled_steps > max(group.bg.throttled_steps) 过滤后没有任何点（当前网格共 6 个点）`；`avg(bogus)` → `未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`；直接当条件报聚合节点文案；P：`oom_kills_total > avg`（0.3333…）→ P2 / P3、`app.max (1 300,)` / `cr (2.0, 4.0)`；`free_kb > avg`（3 362.5）→ P1 / P2 / P3 / P5、`app.max (0, 1 300, 1 600)` / `cr (2.0, 4.0)`；`free_kb >= max(free_kb) - 25` → P2 / P3、`app.max (1 300,)`；`free_kb < min(free_kb) + 100` → P0 / P4、`app.max (0, 1 600)` / `cr (2.0,)`；`oom_kills_total >= max` → P2 / P3；`count(first_oom_kill_step) == 2` / `avg(first_oom_kill_step) == 3` → 全留；`round(avg(free_kb)) == 3362` → 全留（银行家舍入 3 362.5 → 3 362），`== 3363` → `按指标条件 round(avg(free_kb)) == 3363 过滤后没有任何点（当前网格共 6 个点）`；`first_oom_kill_step >= avg(first_oom_kill_step)` → None 文案；`free_kb > max(free_kb)` 空结果、直接当条件报聚合节点文案、`[]` 报空条件；原网格不动 |
| HC | `cost_benefit`：走查 G 4 行（`peak_some [23.0, 26.0, 30.0, 33.0]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0）；`memcg_cost_benefit`：走查 Q 12 行（`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`、`compress_ms` 仅 R7 = 4.5 / R11 = 3.0 其余 0.0） | G：`peak_some > avg`（28.0）→ C / D、`some_thresholds (20.0,)` / `swap (0.0, 2.56)`、`peak_some [30.0, 33.0]`；`peak_some <= avg` → A / B、`some (6.0,)`；`backpressure_steps >= avg`（1.5）→ A / B；`backpressure_steps <= min`（1）→ C / D、`some (20.0,)`；`compress_ms == avg(compress_ms)`（6.0）→ 全 4 行；`compress_ms > avg(compress_ms)` → `按指标条件 compress_ms > avg(compress_ms) 过滤后没有任何行（当前报告共 4 行）`；`abs(peak_some - avg(peak_some)) >= 5` → A / D、`some (6.0, 20.0)`、`peak_some [23.0, 33.0]`；`round(avg(peak_some)) == 28` / `count(peak_some) == 4` / `min(peak_some) >= 23` → 全 4 行；`avg(bogus)` → `未知的 CostBenefitRow 指标 'bogus'`；直接当条件报 `聚合节点 avg(peak_some) …`；旧写法 `("compress_ms", "==", 6.0)` → 4 行、`[]` 报空条件；Q：`total_reclaimed_kb > avg`（383.33…）→ R6 / R7 / R10 / R11、`high (1 000, 1 600)` / `zram (1 000,)` / `cm (0.0, 5.12)`、`total [1 100, 1 100, 800, 800]`；`total == min`（0）→ R0 ~ R3、`high (0,)`；`compress_ms > avg`（0.625）→ R7 / R11、`cm (5.12,)`、`compress_ms [4.5, 3.0]`；`compress_ms == max`（4.5）→ R7；`total >= max(total) - 100` → R6 / R7、`high (1 000,)`；`any(total == max(total), compress_ms == max(compress_ms))` → R6 / R7；`abs(compress_ms - avg(compress_ms)) >= 2` → R7 / R11；`round(avg(total_reclaimed_kb)) == 383` → 全 12 行；`count(compress_ms) == 12` → 全 12 行；`compress_ms > max(compress_ms)` → `按指标条件 compress_ms > max(compress_ms) 过滤后没有任何行（当前报告共 12 行）`；`total >= avg(total) * 3` → `按指标条件 total_reclaimed_kb >= (avg(total_reclaimed_kb) * 3) 过滤后没有任何行（当前报告共 12 行）`；`avg(group.bg.high_kb)` → `未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'`；直接当条件报 `聚合节点 sum(total_reclaimed_kb) …`；`[]` 报空条件；两份报告原样不动 |
| HD | 整机联动：what-if `CP` 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`）；代价-收益报告 `DI` 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`） | CP：`lmkd_kills > avg`（1.5）→ (800, 0) / (800, 1 000)、`min_adj (800,)` / `timeout (0, 1 000)`；`<= avg` → (850, 0) / (850, 1 000)；`lmkd_blocked_steps > avg`（2.0）→ (850, 0) / (850, 1 000)；`>= avg` → (800, 1 000) / (850, 0) / (850, 1 000)、`min_adj (800, 850)`、`blocked [2, 3, 3]`；`lmkd_kills >= max` → (800, 0) / (800, 1 000)；`all(kills >= avg(kills), blocked <= avg(blocked))` → (800, 0) / (800, 1 000)、`blocked [0, 2]`；`count(first_under_min_step) == 3` / `avg(first_under_min_step) == 1` → 4 点全留，`first_under_min_step >= avg(first_under_min_step)` → None 文案；`criteria={TIMEOUT: 1000}` 子集（blocked 2 / 3，avg 2.5）上 `>= avg` 与 `> avg` 均只剩 (850, 1 000)，`criteria={TIMEOUT: 0}` 子集（blocked 0 / 3，avg 1.5）上 `>= avg` 只剩 (850, 0)；`filter_grid(None, criteria={MIN_ADJ: 850})` 同 subset 2 点；空结果 `lmkd_kills > max(lmkd_kills)` 报 `（当前子网格共 4 个点）`，`criteria={MIN_ADJ: 850}` 下 `blocked > max(blocked)` 报 `（当前子网格共 2 个点）`；`avg(no_such_metric)` → `未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）`；`filter_grid(MetricAggregate("avg", "lmkd_kills"))` 报聚合节点文案、`[]` 报旧空条件文案；DI：`lmkd_kills > avg`（5 / 3 ≈ 1.6667）→ R0 / R1、`timeout (0, 1 000)`；`blocked > avg` 与 `blocked >= avg`（avg = 5 / 3 ≈ 1.6667，2 与 3 都满足）→ 均 R1 / R2（`timeout (1 000, 2 000)`）；`lmkd_blocked_kill_timeout >= max`（3）→ R2；`lmkd_kills == min`（1）→ R2；`all(kills >= avg(kills), blocked <= avg(blocked))` → 仅 R0、`timeout (0,)`、`blocked [0]`；`count(blocked) == 3` → 全 3 行；链式：`gap_rows = rep.filter_grid(("lmkd_blocked_steps", ">=", 2))`（行 1 / 行 2）上 `blocked >= avg(blocked)`（重算 avg = 2.5）→ 仅行 2、`timeout (2 000,)`；`lmkd_kills > max(lmkd_kills)` → `（当前子报告共 3 行）`，单行子报告上 `blocked > avg(blocked)`（avg 3.0，3 > 3 假）→ `（当前子报告共 1 行）`；`avg(bogus)` / `avg(first_under_min_step)` → `未知的 MemcgGlobalCostBenefitRow 指标 '…'`；直接当条件报聚合节点文案、`[]` 报空条件；原网格 / 原报告不动 |

**连带同步、测试与基准**

- 连带同步：`code/python/sysperf/memcg_global_filter.py`（+`FILTER_AGG_FUNCS` / `MetricAggregate` /
  `_aggregate_value` / `_collect_arith_aggregates` / `_collect_aggregates` / `compute_aggregates`，`_arith_value` /
  `_call_value` / `_compare_matches` / `_eval_node` 加 `aggregates` 透传，`_check_arith_operand` 认 `MetricAggregate`、
  `_describe_arith` 加聚合分支、`_normalize_filter` 加 `MetricAggregate` 分支，1 122 → 1 329 行）；六个结果类只在
  `from .memcg_global_filter import (...)` 块插一行 `MetricAggregate,`（`filter_grid` 零改动）；`code/README.md` 模块说明与
  基准命令链、根 `README.md` 第 20 行、`sysperf/__init__.py` 对应行追加 7.49 摘要。
- 测试：新建 `code/python/tests/test_filter_agg.py` 5 例（走查 GZ ~ HD；pytest 670 → 675）。
- 基准：新建 `code/python/benchmarks/bench_filter_agg.py` 四项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH FILTER_AGG ALL PASS`）：
  - `agg_lmkd`（走查 D 4 点网格只构建一次，300 轮 × 每轮 4 次 `filter_grid`：`reclaimed_file_kb >= avg(reclaimed_file_kb)`
    2 点 / `kills > avg(kills)` 1 点 / `backpressure_steps <= avg(backpressure_steps)` 2 点 /
    `all(kills >= avg(kills), backpressure_steps <= avg(backpressure_steps))` 1 点，每轮留 2+1+2+1 = 6 点，合计 1 200 次调用）；
  - `agg_memcg`（走查 O / P 各 6 点只构建一次，250 轮 × 每轮 4 次：O `throttled > avg(throttled)` 2 点 /
    O `swapped >= avg(swapped)` 2 点 / P `free_kb > avg(free_kb)` 4 点 / P `free_kb >= max(free_kb) - 25` 2 点，每轮留
    2+2+4+2 = 10 点，合计 1 000 次调用）；
  - `agg_reports`（走查 G 4 行与走查 Q 12 行各只构建一次，150 轮 × 每轮 4 次：CB `peak_some > avg(peak_some)` 2 行 /
    CB `abs(peak_some - avg(peak_some)) >= 5` 2 行 / Memcg CB `total_reclaimed_kb > avg(total_reclaimed_kb)` 4 行 /
    Memcg CB `compress_ms > avg(compress_ms)` 2 行，每轮留 2+2+4+2 = 10 行，合计 600 次调用）；
  - `agg_pure`（合成 3 点表只构建一次，2 000 轮 × 每轮 6 次 `filter_by_metrics`：`kills > avg(kills)` 2 点 /
    `kills - avg(kills) >= 1` 1 点 / `free >= avg(free)` 1 点 / `all(kills >= avg(kills), free >= avg(free))` 1 点 /
    `abs(kills - avg(kills)) >= 1` 2 点 / `count(text) == 3` 全留 3 点，每轮留 2+1+1+1+2+3 = 10 点，合计 12 000 次过滤调用，
    另每轮 1 次 `compute_aggregates`（`{avg(kills): 6.5 / 3}`）与 1 次 `describe_filter`（`kills >= avg(kills)`），
    共 16 000 次调用）。

### 4.35 过滤表达式的取模 / 幂 / 一元负号：`%` / `**` / `MetricNeg`（7.50）

7.47 ~ 7.49 把过滤表达式扩成「算术子表达式（`+ - * /`）+ 跨指标比较 + 八个标量函数 + 五个跨点聚合函数」（见 4.32 ~ 4.34），
但 7.47 / 7.48 / 7.49 三份报告 §6 遗留都还挂着「算术表达式缺取模 `%` / 幂 `**` / 一元负号」：想表达「偶数击杀点
（`kills % 2 == 0`）」「`kills ** 2 >= 9`」「击杀至少 2（`-kills <= -2`）」「`-(reclaimed - 800) >= 200`」这类写法依旧写不出。
7.50 在 `memcg_global_filter` 补齐三项：`FILTER_ARITH_OPS` 扩成六元组 `("+", "-", "*", "/", "%", "**")`（`_power_value`
拦截 0 的负数次幂 / 复数结果 / 溢出），新增 frozen 节点 `MetricNeg(operand)`（一元负号，`_check_arith_operand` /
`_arith_value` / `_collect_arith_aggregates` / `_describe_arith` / `_normalize_filter` 各加一个分支）；六个 what-if /
代价-收益结果类的 `filter_grid` 一行不改即支持，六个模块同样导出 `MetricNeg` 同一对象；`FILTER_OPS` / 五类语法糖 /
`MetricWhere` / `normalize_where` 平铺契约与 7.47 ~ 7.49 其余报错文案保持原样。

**4.35.1 口径**

- 运算符与语义（`code/python/sysperf/memcg_global_filter.py`，纯标准库）：
  - `FILTER_ARITH_OPS = ("+", "-", "*", "/", "%", "**")`（按定义顺序，报错可选列表用；与 `FILTER_OPS` 仍不相交）；
  - `%` 取模：右侧数值 == 0 报 `算术表达式取模的除数不能为 0`；结果按 Python 浮点语义（符号跟随除数：
    `-4.0 % 2 == 0.0`、`-2.5 % 2 == 1.5`、`2.5 % -2 == -1.5`、`4.5 % 2 == 0.5`、`3.0 % 2 == 1.0`、`4.5 % 1.5 == 0.0`）；
  - `**` 幂：交给 `_power_value(base, exp)`（`_arith_value` 的 `**` 分支调用）——
    - 底数 0 取负数次幂（Python 抛 `ZeroDivisionError`）→ `算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）`；
    - 负底数配非整数指数（Python 得 `complex`）→ `算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）`；
    - 溢出（`OverflowError` 或 float 结果非有限）→ `算术表达式幂运算溢出（底数 4.0，指数 1000.0）`；
    - 其余返回 `float(base ** exp)`（`0.0 ** 0 == 1.0`、`2.0 ** -5.0 == 0.03125`、`4.0 ** 0.5 == 2.0`、`(-1.0) ** 3 == -1.0`）；
  - 旧契约：未知算术运算符文案的可选列表现进化为六个 → `未知算术运算符 '//'（可选: '+', '-', '*', '/', '%', '**'）`
    （`^` 不是幂，同样报未知；7.47 旧测试里拿 `%` 当未知示例的断言同步改成 `//`）；
- frozen 节点 `MetricNeg(operand)`（`@dataclass(frozen=True)`）：
  - `operand` 是算术操作数：非空指标名 / 有限数值（`bool` 不算）/ `MetricBinary` / `MetricCall` / `MetricAggregate` /
    另一个 `MetricNeg`，构造期走 `_check_arith_operand`（报错文案沿用 7.47：`算术表达式里的指标名必须是非空字符串，得到 ''` /
    `算术表达式操作数不能是 bool，得到 True` / `算术表达式操作数必须是有限数值，得到 nan` /
    `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`）；`repr` 如 `MetricNeg(operand='kills')`；
    `MetricAggregate("avg", MetricNeg("kills"))` 仍报 `聚合函数的指标名必须是非空字符串，得到 MetricNeg(operand='kills')`；
  - 求值：`_arith_value` 的 `MetricNeg` 分支 `-_arith_value(operand, point, metric_getter, aggregates)`（`aggregates` 逐层透传，
    `-avg(kills)` 先在候选点集上求 `avg(kills)` 再取负；`-0.0 == 0.0` 按 Python 浮点语义：`MetricNeg("kills") != -0.0` 在
    `kills == 0` 的点为 False）；
  - 聚合收集：`_collect_arith_aggregates` 递归进 `MetricNeg.operand`（`-avg(kills)`、`-max(kills) <= -avg(kills)` 按先左后右
    首次出现顺序去重求值）；
  - 描述：`_describe_arith` 输出 `-` + 内层描述；内层是 `MetricNeg` 或负数值（`repr` 以 `-` 开头）时加圆括号
    （`MetricNeg(MetricNeg("kills"))` → `-(-kills)`、`MetricNeg(-2.5)` → `-(-2.5)`、`MetricNeg(-0.0)` → `-(-0.0)`），
    其余直接拼接（`-kills`、`-(kills + 1)`、`-abs(kills)`、`-avg(kills)`、`-2.5`、`-0`）；`%` / `**` 仍按 `MetricBinary`
    写成 `(kills % 2)`、`(steps ** 2)`；`(-kills ** 2)` 之类嵌套按节点自描述拼接，描述只是展示用、不保证可回读优先级；
  - `MetricNeg` 只是**数值操作数**，不能直接当过滤条件：`normalize_filter` / `check_filter_expr` / 嵌进 `MetricAll` /
    嵌 `all` / 嵌 `not` / 放进序列都报 `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`
    （`-(kills + 1)`、`-(-kills)`、`-abs(kills)`、`-avg(kills)`、`-2.5`、`-(-2.5)` 各带自描述）；
- 归一 / 旧契约不变：`MetricCompare` 两侧带 `MetricNeg` / `%` / `**` 原样返回、可嵌 `all / any / not` 映射与序列、
  同类型展平、双重取反消去；`normalize_where` / `check_filter_where` 仍只接受平铺 `MetricWhere`（`MetricNeg` 走旧不支持文案
  `指标条件 MetricNeg(operand='kills') 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或 {"metric", "op", "value"} 映射）`）；
  求值报错沿用 7.47（`None` / `bool` / 非数值 / `NaN` / 除零 / 未知指标），`%` 与 `**` 新增取模除零与三条幂运算文案；
- 六个结果类（`lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` / `memcg_global_whatif` /
  `memcg_global_cost_benefit`）：`filter_grid` 方法体**零改动**，只在 `from .memcg_global_filter import (...)` 块按字母序
  （`MetricEndswith,` 之后、`MetricNot,` 之前）插一行 `MetricNeg,`；空结果文案沿用各族
  （`<...>` 可能是 `(kills ** 2)`、`-kills`、`(reclaimed_file_kb % 400)` 等描述）。

**4.35.2 走查 HE ~ HI**

| 走查 | 场景 | 期望（由确定性规则给出） |
| --- | --- | --- |
| HE | 纯层：`MetricNeg` / `%` / `**` 构造 / 嵌套 / 归一 / 描述 / `compute_aggregates` / `filter_by_metrics`；合成 3 点 `a(kills 4, steps 2, free 10, zero 0, flag True, text 'x', nil None, nan NaN)` / `b(0, 5, 3, 0, False, 'y', None, NaN)` / `c(2.5, 2, 5, 0, False, 'z', None, NaN)` | `FILTER_ARITH_OPS == ("+", "-", "*", "/", "%", "**")`、`FILTER_OPS` 六比较符与它不相交；六个结果类模块与 `memcg_global_filter` 导出同一 `MetricNeg` / `MetricBinary` / `MetricAggregate`；`MetricNeg("kills")` 的 `.operand` / `==` / `hash` / 集合去重 / `MetricNeg(MetricNeg("kills")) != MetricNeg("kills")`、可套 `MetricBinary` / `MetricCall` / `MetricAggregate` / 数值 / 自身；`MetricNeg` 作操作数嵌进 `MetricBinary` / `MetricCall` / `MetricCompare`；构造报错逐字：空指标名、`bool`（True / False）、`nan` / `inf` / `-inf`、`None`、`MetricCompare`、`['kills']`、`MetricNeg(True)`，`MetricAggregate("avg", MetricNeg("kills"))` 报 `得到 MetricNeg(operand='kills')`；`%` / `**` 构造、未知 `//` / `^` 报 `未知算术运算符 '//'（可选: '+', '-', '*', '/', '%', '**'）`，`%` + `True` / `**` + `nan` / `**` + `MetricWhere` 各沿用 7.47 文案；`normalize_filter` / `check_filter_expr` 对 `MetricNeg` 直接、嵌 `MetricAll` 及 `-(kills + 1)` / `-(-kills)` / `-abs(kills)` / `-avg(kills)` / `-2.5` / `-(-2.5)` 报 `算术节点 … 不能直接作为过滤条件，请用 MetricCompare 比较`；`MetricCompare(MetricNeg("kills"), "<=", -2)` / `%` / `**` 原样放行、双重取反与 `{"not": …}` 归一、序列 `[mod, neg]` → `MetricAll`、单元素序列返回自身；`normalize_where(MetricNeg("kills"))` / `check_filter_where` 仍报旧不支持文案；`describe_filter`：`-kills <= -2`、`-(kills + 1) >= 0`、`-(-kills) == 2`、`-abs(kills) >= 0`、`-avg(kills) < 0`、`-2.5 < 0`、`-(-2.5) > 0`、`-0 == 0`、`-(-0.0) == 0`、`(kills % 2) == 0`、`(steps ** 2) >= 9`、`(-kills ** 2) >= 4`、`-kills == -(-steps)`、`kills >= (-min(free) * 2)`、`(-avg(kills) + avg(kills)) == 0`、`(kills % 2) == 0 且 -kills <= -2`、`非(-kills <= -2)`、`(steps ** 2) >= 9 或 -free >= -5`；`filter_by_metrics`：`%` → `kills % 2 == 0` a / b、`== 0.5` c、`steps % 2 == 1` b、`-kills % 2 == 0` a / b、`== 1.5` c、`kills % -2 == -1.5` c、`(kills + steps) % 3 == 0` a；`**` → `steps ** 2 >= 9` b、`steps ** 0 == 1` 与 `zero ** 0 == 1` 全表、`kills ** 0.5 >= 2` a、`steps ** -1 == 0.5` a / c、`2 ** -steps >= 0.25` a / c、`(-kills) ** 3 <= -64` a、`(steps - 3) ** 2 == 4` b；`MetricNeg` → `-kills <= -2` a / c、`-(kills - steps) >= 2` b、`-(-kills) == 2.5` c、`-free >= -5` b / c、`-abs(kills - 2.5) >= -1.5` a / c、`-kills != -0.0` a / c、`(-kills) ** 3 == 0` b；聚合组合 `-kills <= -avg(kills)` a / c、`kills >= (-min(free) * 2)` 全表、`-kills >= -steps` 仅 b、`keep(None)` 全表；`compute_aggregates(agg_cmp, points)` == `{MetricAggregate("avg", "kills"): 6.5 / 3}`、`-max(kills) <= -avg(kills)` 收集序 [max, avg] 值 4.0 / 6.5/3、去重 `(-avg + avg) == 0` 只剩一个 avg；`%` / `**` 无双侧聚合 → `{}`；求值报错：`%` 除零（指标 / 常量 0 / 0.0 / `-kills` 在 b 为 0）报 `算术表达式取模的除数不能为 0`，`zero ** -1` / `0 ** -2` 报 0 不能取负数次幂，`(-kills) ** 0.5` 报结果不是实数（底数 -4.0，指数 0.5），`kills ** 1000` 报溢出（底数 4.0，指数 1000.0），`MetricNeg` 包 `nil` / `flag` / `text` / `nan` 各沿用 7.47 文案、`bogus` 报 `未知指标 'bogus'`、`2 ** nil` 与 `nil % flag` 先报 `指标 'nil' 在该点为 None，不能用于算术表达式`；短路：单点 `[a]` 上 `any(kills == 4, MetricNeg("nope") >= 1)` 保留 a，三点全表必报 `未知指标 'nope'`（OR 首支真 / 第二支 `kills % 2 == 0.5` 假 / AND 首支真 / AND 首支 `-kills <= 0` 真各触发一次）；原表 3 点不变 |
| HF | `lmkd_whatif`：走查 D 2×2 4 点（`kills [1, 0, 0, 0]`、`reclaimed_file_kb [600, 600, 800, 800]`、`backpressure_steps [0, 0, 2, 2]`、`first_kill_step [2, None, None, None]`） | `-kills <= -1` → 仅 P0、`axis_values {some (40.0,), thrash (50.0,)}`、`first_kill_step [2]`；`kills ** 2 == 1` → 仅 P0；`reclaimed_file_kb % 400 == 0` → P2 / P3（`some (6.0,)` / `thrash (50.0, 300.0)`、`reclaimed [800, 800]`）；`backpressure_steps % 2 == 0` → 全 4 点（两轴保留）；`-(reclaimed_file_kb - 800) >= 200` → P0 / P1（`some (40.0,)`、`reclaimed [600, 600]`、`kills [1, 0]`）；`all(kills >= 1, -backpressure_steps <= 0)` → P0；`any(kills ** 2 == 1, reclaimed_file_kb % 400 == 0)` → P0 / P2 / P3（两轴全留）；直接节点 / `{"all": [node]}` / `[node]` / 双重取反四种写法等价（各返回新对象）；空结果 `(kills ** 2) > 9` / `-kills > 0` / `(reclaimed_file_kb % 400) == 1` 报 `按指标条件 … 过滤后没有任何点（当前网格共 4 个点）`；`MetricNeg("first_kill_step") <= 0` → `指标 'first_kill_step' 在该点为 None，不能用于算术表达式`；`% nope` 报 `未知指标 'nope'（可用 summary 字段、first_kill_step、kill_steps）`；旧写法 `("kills", ">=", 1)` → P0；`[]` → `filter_grid 至少需要一个指标条件（where）`；原网格 4 点与轴不动 |
| HG | `memcg_whatif`：走查 O 6 点（`group.bg.throttled_steps [0, 0, 3, 1, 2, 0]`、`group.bg.swapped_kb [0, 0, 0, 900, 0, 600]`、`free_kb [2 700, 2 700, 2 900, 3 350, 2 900, 3 200]`）与走查 P 6 点（`oom_kills_total [0, 0, 1, 1, 0, 0]`、`first_oom_kill_step [None, None, 3, 3, None, None]`、`free_kb [3 250, 3 375, 3 450, 3 475, 3 250, 3 375]`） | O：`group.bg.throttled_steps % 2 == 0` → O0 / O1 / O4 / O5、`bg.high (0, 1 600)` / `zram (0, 1 000)`、`throttled [0, 0, 2, 0]`；`-group.bg.throttled_steps <= -2` → O2 / O4、`bg.high (1 000, 1 600)` / `zram (0,)`、`throttled [3, 2]`、`swapped [0, 0]`；`group.bg.throttled_steps ** 2 >= 4` → O2 / O4；`group.bg.swapped_kb ** 0.5 >= 30` → 仅 O3（`bg.high (1 000,)` / `zram (1 000,)`）；`-(free_kb - 3 000) >= 300` → O0 / O1（`bg.high (0,)` / `zram (0, 1 000)`、`free [2 700, 2 700]`）；空结果 `(group.bg.throttled_steps ** 2) > 99` 报 `… 没有任何点（当前网格共 6 个点）`；`% bogus` 报 `未知指标 'bogus'（可用扁平化 summary 字段、first_oom_kill_step、oom_kill_steps）`、`[]` 旧文案、原网格不变；P：`free_kb % 2 == 0` → P0 / P2 / P4（`app.max (0, 1 300, 1 600)` / `cr (2.0,)`、`free [3 250, 3 450, 3 250]`）；`-free_kb >= -3 300` → P0 / P4（`app.max (0, 1 600)` / `cr (2.0,)`、`oom [0, 0]`）；`oom_kills_total ** 2 == 1` 与 `oom_kills_total % 2 == 1` 都 → P2 / P3（`app.max (1 300,)` / `cr (2.0, 4.0)`）；序列 `[oom_kills_total >= 1, free_kb % 50 == 0]` → 仅 P2（`free [3 450]`）；`MetricNeg("first_oom_kill_step") >= -3` 报 None 文案；空结果 `oom_kills_total > 9` 与 `(oom_kills_total ** 2) > 9` 报 `… 没有任何点（当前网格共 6 个点）`；原网格不变 |
| HH | `cost_benefit.CostBenefitReport`：走查 G 4 行（`peak_some [23.0, 26.0, 30.0, 33.0]`、`backpressure_steps [2, 2, 1, 1]`、`backpressure_compress_ms [4.0, 4.0, 2.0, 2.0]`、`compress_ms` 全 6.0）；`memcg_cost_benefit.MemcgCostBenefitReport`：走查 Q 12 行（`compress_ms` 行 7 = 4.5 / 行 11 = 3.0 其余 0.0、`total_reclaimed_kb [0, 0, 0, 0, 200, 200, 1 100, 1 100, 200, 200, 800, 800]`） | CB：`peak_some % 3 == 0` → C / D（`rows` 与 `grid.points` 逐 id 复用、`some (20.0,)` / `swap (0.0, 2.56)`、`peak [30.0, 33.0]`）；`-(peak_some - 20) >= -11` → A / B / C（`some (6.0, 20.0)`、`peak [23.0, 26.0, 30.0]`）；`backpressure_steps ** 2 == 4` → A / B（`some (6.0,)`、`bp_compress [4.0, 4.0]`）；`any(backpressure_steps <= 1, -peak_some == -30)` → C / D 与 `not(backpressure_steps ** 2 == 4)` → C / D；空结果 `-peak_some > -1` 报 `按指标条件 -peak_some > -1 过滤后没有任何行（当前报告共 4 行）`；`MetricNeg("zram_compress_order") >= 1` 报 `指标 'zram_compress_order' 不是数值: 'adj'`；`% bogus` 报 `未知的 CostBenefitRow 指标 'bogus'`；旧写法 `("compress_ms", "==", 6.0)` → 全留；`[]` 旧文案；原报告不变；Q：`compress_ms % 2 == 1` → 仅行 11（`high (1 600,)` / `zram (1 000,)` / `cm (5.12,)`、`compress [3.0]`）；`compress_ms ** 2 >= 9` → 行 7 / 11（`high (1 000, 1 600)`、`compress [4.5, 3.0]`）；`-(compress_ms - 6) <= 1.5` → 仅行 7（`high (1 000,)`）；`-total_reclaimed_kb <= -800` → 行 6 / 7 / 10 / 11（`high (1 000, 1 600)` / `zram (1 000,)` / `cm (0.0, 5.12)`）；`compress_ms % 1.5 == 0` → 全 12 行；空结果 `(compress_ms ** 2) > 99` 报 `… 没有任何行（当前报告共 12 行）`；`group.bg.high_kb` 报 `未知的 MemcgCostBenefitRow 指标 'group.bg.high_kb'`；`[]` 旧文案；原报告 12 行与三轴不动 |
| HI | 整机联动两层：what-if 走查 CP 2×2（`lmkd_kills [2, 2, 1, 1]`、`lmkd_blocked_steps [0, 2, 3, 3]`、`first_under_min_step [None, 1, 1, 1]`、参数序 (800, 0) / (800, 1 000) / (850, 0) / (850, 1 000)）；代价-收益报告走查 DI 3 行（`lmkd_kills [2, 2, 1]`、`lmkd_blocked_steps [0, 2, 3]`、`lmkd_blocked_kill_timeout [0, 2, 3]`、`lmkd_kill_timeout_ms (0, 1 000, 2 000)`、`low (500,)`、`protect (True,)`） | CP：`lmkd_kills % 2 == 0` → 前两点（`min_adj (800,)` / `timeout (0, 1 000)`、`blocked [0, 2]`）；`-lmkd_blocked_steps <= -3` → 后两点（`min_adj (850,)`）；`lmkd_kills ** 2 >= 4` → 前两点；`% 2 == 0` + `criteria={timeout: 1000}` 叠加 → 仅 (800, 1 000)；`-(lmkd_kills * 2) >= -3` → 后两点；`-lmkd_kills == -1` + `criteria={min_adj: 850}` → 后两点、只给轴条件 `filter_grid(None, criteria=…)` → 后两点；两者都没给报 `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；空结果 `(lmkd_kills ** 2) > 99` 报 `按指标条件 (lmkd_kills ** 2) > 99 过滤后没有任何点（当前子网格共 4 个点）`；`MetricNeg("first_under_min_step") <= -1` 报 None 文案；`% no_such_metric` 报 `未知指标 'no_such_metric'（可用扁平化 summary 字段、first_under_min_step）`；原网格不变；DI：`lmkd_kills % 2 == 0` → 行 0 / 1（`timeout (0, 1 000)`、`low (500,)` / `protect (True,)`、子网格 3 轴）；`-lmkd_blocked_steps <= -3` → 仅行 2（`timeout (2 000,)`）；`lmkd_blocked_steps ** 2 >= 4` → 行 1 / 2（`timeout (1 000, 2 000)`），再链式 `not(lmkd_kills >= 2)` → 仅行 2；空结果 `-lmkd_kills > -0.5` 报原报告 `…（当前子报告共 3 行）` / 子报告 `…（当前子报告共 1 行）`，子报告 `lmkd_kills > 9` 报 `… 当前子报告共 1 行`；`% bogus` 报 `未知的 MemcgGlobalCostBenefitRow 指标 'bogus'`、`MetricNeg("first_under_min_step") >= 0` 报 `未知的 MemcgGlobalCostBenefitRow 指标 'first_under_min_step'`、`[]` 旧文案；原报告 3 行与子网格点逐 id 不变 |

**4.35.3 连带同步、测试与基准**

- 连带同步：旧测试 4 处随契约同步——`tests/test_filter_arith.py` 的 `FILTER_ARITH_OPS` 精确元组断言改六元组、未知运算符示例
  `%` → `//`（同文件两处文案），`tests/test_filter_agg.py` 与 `tests/test_filter_func.py` 的 `FILTER_ARITH_OPS` 断言改六元组；
  六个结果类 `from .memcg_global_filter import (...)` 块插一行 `MetricNeg,`（`filter_grid` 零改动）；`code/README.md` 模块说明与
  基准命令链、根 `README.md` 第 20 行、`sysperf/__init__.py` 对应行追加 7.50 摘要。
- 测试：新建 `code/python/tests/test_filter_modpow.py` 5 例（走查 HE ~ HI；pytest 675 → 680）。
- 基准：新建 `code/python/benchmarks/bench_filter_modpow.py` 四项（预算各 3 000 ms，由 GitHub Actions 运行；`BENCH FILTER_MODPOW ALL PASS`）：
  - `modpow_lmkd`（走查 D 4 点网格只构建一次，300 轮 × 每轮 4 次 `filter_grid`：`-kills <= -1` 1 点 / `kills ** 2 == 1` 1 点 /
    `reclaimed_file_kb % 400 == 0` 2 点 / `-(reclaimed_file_kb - 800) >= 200` 2 点，每轮留 1+1+2+2 = 6 点，合计 1 200 次调用）；
  - `modpow_memcg`（走查 O / P 各 6 点只构建一次，250 轮 × 每轮 4 次：O `group.bg.throttled_steps % 2 == 0` 4 点 /
    O `-group.bg.throttled_steps <= -2` 2 点 / P `-free_kb >= -3 300` 2 点 / P `oom_kills_total ** 2 == 1` 2 点，每轮留
    4+2+2+2 = 10 点，合计 1 000 次调用）；
  - `modpow_reports`（走查 G 4 行与走查 Q 12 行各只构建一次，150 轮 × 每轮 4 次：CB `backpressure_steps ** 2 == 4` 2 行 /
    CB `-peak_some <= -30` 2 行 / Memcg CB `compress_ms % 2 == 1` 1 行 / Memcg CB `-(compress_ms - 6) <= 1.5` 1 行，
    每轮留 2+2+1+1 = 6 行，合计 600 次调用）；
  - `modpow_pure`（合成 3 点表 `kills [4, 0, 2.5]` 只构建一次，2 000 轮 × 每轮 6 次 `filter_by_metrics`：`kills % 2 == 0` 2 点 /
    `-kills <= -2` 2 点 / `steps ** 2 >= 9` 1 点 / `-(kills - steps) >= 2` 1 点 / `(-kills) ** 3 <= -64` 1 点 /
    `-kills <= -avg(kills)` 2 点，每轮留 2+2+1+1+1+2 = 8 点，合计 12 000 次过滤调用，另每轮 1 次 `describe_filter`
    （`-(kills + 1) >= 0`），共 14 000 次调用）。
### 4.36 过滤表达式跨点聚合的分位口径：`median` / `p90` / `std`（7.51）

7.49 给 `filter_grid` 的过滤表达式加了跨点聚合子表达式 `MetricAggregate(name, metric)`，但 `FILTER_AGG_FUNCS` 只有
`("min", "max", "sum", "avg", "count")` 五个整表口径，想表达「只看 `reclaimed_file_kb` 高于中位数的点」「`total_reclaimed_kb`
进入前 10% 的行」「`free_kb >= avg(free_kb) + std(free_kb)`」还得自己先 `values()` 算完再填字面量。7.51 在 `memcg_global_filter`
追加三个口径（闭合 7.49 / 7.50 报告 §6 遗留「聚合只有 5 个整表口径（无分位 / 中位数 / 标准差）」）：

- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std")`（顺序即报错可选列表；「未知聚合函数」文案的
  可选列表演进为八个，示例从 `'median'` 换成 `'mode'`）；
- `median`（中位数）：把候选点里的数值升序排序（`sorted(numbers)`，不改 `numbers` 原序），奇数个取正中 `ordered[n // 2]`，
  偶数个取中间两数平均 `(ordered[n // 2 - 1] + ordered[n // 2]) / 2.0`，恒返回 `float`（`[2, 4, 4, 4, 5, 5, 7, 9] → 4.5`、
  `[1, 2, 3] → 2.0`、`[-5, 1] → -2.0`、`[7] → 7.0`）；
- `p90`（90 分位，最近秩 nearest-rank）：`rank = (90 * n + 99) // 100`（整数运算 = `ceil(90 * n / 100)`，避开 `0.9 * n`
  的浮点误差）、取 `ordered[rank - 1]`（1 起计）；`n <= 10` 时 `rank == n` 即等于最大值（4 点网格 `p90 == max`、10 点取第 9 小、
  12 点取第 11 小：`1..12 → 11.0`）；
- `std`（总体标准差）：`mean = total / n`、`math.sqrt(sum((x - mean) ** 2 for x in numbers) / n)`，按候选点顺序两趟累加；
  单点 / 全等为 `0.0`（`[2, 4, 4, 4, 5, 5, 7, 9] → 2.0`、`[1, 2, 3, 4] → sqrt(1.25)`）；
- 三者沿用 `min / max / sum / avg` 的取值口径：跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、一个数值都没有报
  `聚合函数 'median' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（函数名用节点自身 `name`；空候选集报 `共 0 个点`）；
  `count` 仍只数非 `None` 点数（空集 `0.0`）；
- 其余一行不改：`MetricAggregate` 构造校验顺序（聚合函数名 → 指标名）、字段 / `==` / `hash` / `repr`、`_describe_arith` 写
  `名(指标)`（`median(kills)`、`p90(total_reclaimed_kb)`、`std(free_kb)`）、`normalize_filter` 拒直接当条件（`聚合节点 median(kills)
  不能直接作为过滤条件，请用 MetricCompare 比较`）、`compute_aggregates` 单趟去重预求值（无上下文仍报 `聚合函数 median(kills)
  需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`）、六个 what-if / 代价-收益结果类的 `filter_grid`
  一行不改；旧测试里拿 `'median'` 当未知聚合示例的断言同步改成 `'mode'`（`FILTER_AGG_FUNCS` 元组断言同步为八元组）。

常用写法（`describe_filter` 输出即表达式原文）：

| 表达 | 含义 | 走查 D 4 点结果 |
| --- | --- | --- |
| `reclaimed_file_kb > median(reclaimed_file_kb)` | 高于中位数（700.0） | P2 / P3（800） |
| `reclaimed_file_kb >= p90(reclaimed_file_kb)` | 进入 90 分位（n=4 → 800.0） | P2 / P3 |
| `reclaimed_file_kb <= (avg(reclaimed_file_kb) - std(reclaimed_file_kb))` | 低于均值 1 个标准差（700 − 100 = 600） | P0 / P1 |
| `kills > median(kills)` | 击杀数高于中位数（0.0） | 仅 P0 |

#### 4.36.1 走查与基准（7.51）

- 测试 `code/python/tests/test_filter_agg_quantile.py` 五例（HJ ~ HN）：
  - HJ 纯层：`FILTER_AGG_FUNCS` 八元组与六模块同对象；三函数构造 / 嵌套；未知函数名（`'mode'` / `'P90'` / `'Median'` / `'p95'` /
    `'median '` / `None` / `['p90']`）新文案；直接当条件被拒；10 条描述；8 点统计表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` →
    `avg 5.0 / median 4.5 / p90 9.0 / std 2.0`；中位数奇偶 / 负值 / 单点 / 重复 / 跳过 `None`；`p90` 最近秩 `n = 1 ~ 12` 期望
    `[1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11]` 与逆序一致；`std` 单点 0.0 / 全等 0.0 / `[1, 2, 3, 4] == sqrt(1.25)`；
    `compute_aggregates` 顺序 / 去重 / 无聚合不遍历 `points` / 空候选集 `count → 0.0` 与 `median` 报 `共 0 个点`；`nil` / `flag` /
    `text` / `nan` / `bogus` / 无上下文报错；合成 3 点表 `a(kills 4, steps 2, free 10)` / `b(0, 5, 3)` / `c(2.5, 2, 5)` 上 7 条过滤
    （`kills > median(kills)` → a、`kills >= p90(kills)` → a、`free >= median(free)` → a / c、`abs(kills - median(kills)) >= 2.5` → b、
    `steps > median(steps)` → b、`kills <= avg - std` → b、`count(text) == 3` → 全留）与 `MetricAll` 组合（`kills > median(kills)` 且 `free >= median(free)` → 仅 a，c 的 kills 2.5 不满足 `> 2.5`）；
  - HK 走查 D 2×2 `lmkd_whatif`：`reclaimed_file_kb > median` → P2 / P3、`>= p90` → P2 / P3、`<= avg - std` → P0 / P1、
    `kills > median(kills)` → 仅 P0（`first_kill_step [2]`）、`backpressure_steps >= p90` → P2 / P3、`avg + std` 与 `std == 1` 全留、
    四种写法等价、空结果 `p90(kills) > 9`、`first_kill_step` 的 `None` 报错、未知指标 / `[]` / 原网格不变；
  - HL 走查 O / P `memcg_whatif`：O `throttled > median`（0.5）→ O2 / O3 / O4、`>= p90`（3.0）→ O2、`free_kb >= median`（2900.0）→
    O2 ~ O5、`swapped > median`（0.0）→ O3 / O5、`free_kb >= median + std`（≈ 3142.24）→ O3 / O5；P `oom_kills_total >= median`（0.0）→
    全 6 点、`> median` → P2 / P3、`free_kb >= p90`（3475.0）→ P3、`free_kb <= median - 100`（3275）→ P0 / P4、`first_oom_kill_step` 的
    `None` 报错、空结果 `std(oom_kills_total) > 1`；
  - HM 走查 G 4 行 / Q 12 行报告：CB `peak_some > median`（28.0）→ C / D、`>= avg + std`（≈ 31.808）→ 仅 D、`>= p90` → D、
    `backpressure_steps >= median`（1.5）→ A / B、`compress_ms == median`（6.0）全留、空结果 `median(peak_some) > 99`、
    `zram_compress_order` 非数值；Q `total_reclaimed_kb > median`（200.0）→ 行 6 / 7 / 10 / 11、`>= p90`（1100.0）→ 行 6 / 7、
    `free_floor_kb <= median - 100`（2800）→ 行 0 ~ 3、`compress_ms >= median`（0.0）全 12 行、`> median` → 行 7 / 11、
    `compress_ms >= avg + 2.5 * std`（≈ 4.2017）→ 仅行 7、空结果、未知指标；
  - HN 整机联动：CP 2×2 what-if `lmkd_kills > median`（1.5）→ 前两点、`lmkd_blocked_steps >= p90`（3.0）→ 后两点、
    `lmkd_kills <= avg - std`（1.0）→ 后两点、`std(lmkd_blocked_steps) >= 1.2` 全 4 点、criteria 子集重算 median（1.5）→ 仅 (800, 1000)、
    空结果 `p90(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错；DI 3 行报告 `lmkd_kills >= median`（2.0）→ 行 0 / 1、
    `lmkd_blocked_steps > median`（2.0）→ 仅行 2、链式 `lmkd_kills >= median`（1.0）→ 行 2 仍在、`lmkd_blocked_steps >= p90`（3.0）→ 行 2、
    `lmkd_kills >= avg - std`（≈ 1.1953）→ 行 0 / 1、空结果原报告 `共 3 行` / 子报告 `共 1 行`。
- 微基准 `code/python/benchmarks/bench_filter_agg_quantile.py` 四项（各 3 000 ms 预算，结尾 `BENCH FILTER_AGG_QUANTILE ALL PASS`）：
  `quantile_lmkd` 300 轮 × 4 次（留 `2+2+2+1=7` 点，1 200 次）、`quantile_memcg` 250 轮 × 4 次（留 `3+4+2+1=10` 点，1 000 次）、
  `quantile_reports` 150 轮 × 4 次（留 `2+1+4+1=8` 行，600 次）、`quantile_pure` 2 000 轮 ×（6 次 `filter_by_metrics` + 1 次 12 点表
  `median/p90/std` 的 `compute_aggregates` + 1 次 `describe_filter`，留 `1+1+2+1+1+1=7` 点，16 000 次调用）。

### 4.37 过滤表达式跨点聚合的补充口径：`p50` / `p95`（最近秩整数分位）与样本标准差 `std_s`（7.52）

7.51 给 `filter_grid` 的过滤表达式跨点聚合子表达式（`MetricAggregate(name, metric)`）追加了 `median` / `p90` / `std`，但报告 §6 遗留仍挂着
「聚合仍缺 `p50` / `p95` 与样本标准差（除以 n − 1），通用分位只有 `p90` 一个最近秩特例」。7.52 在 `memcg_global_filter` 补齐这一族
（闭合 7.51 报告 §6 遗留第 1、3 条的一半；不改任何模拟器 / 账本 / 结果类）：

- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")`（顺序即报错可选列表；「未知聚合函数」
  文案的可选列表演进为十一个，示例仍 `'mode'`）；
- 新增公开纯函数 `nearest_rank_percentile(numbers: Iterable[Any], q: int) -> float`（通用 `quantile(x, q)` 的最近秩版）：
  `q` 必须是 1 ~ 100 的整数（`bool` 不算），否则报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`；`numbers` 可以是任意可迭代数值序列
  （`bool` / 非数值 / `NaN` 报 `分位序列里的取值 ... 不是数值`，空序列报 `分位序列不能为空`；先校验 `q` 再遍历序列、不改入参、恒返回 `float`）；
  算法 `rank = (q * n + 99) // 100`（整数运算 = `ceil(q * n / 100)`，1 起计，避开 `q / 100 * n` 的浮点误差）、返回升序第 `rank - 1` 个；
- `_AGG_PERCENTILES: Dict[str, int] = {"p50": 50, "p90": 90, "p95": 95}`：`p50` / `p90` / `p95` 统一由 `_aggregate_value` 调
  `nearest_rank_percentile(numbers, q)`（7.51 的 `p90` 特例分支被取代，输出逐字段不变）：
  - `p50` = 最近秩下中位数：偶数个取较小的中间数（8 点表 `[2, 4, 4, 4, 5, 5, 7, 9] → 4.0`，同表 `median → 4.5`）；`n = 1 ~ 12` →
    `[1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]`；
  - `p95`：`n <= 19` 时等于最大值（`n == 20` 取第 19 小、`n == 21` 取第 20 小）；`n = 1 ~ 12` 恒为最大值；
- `std_s`（样本标准差，贝塞尔校正）：`sqrt(Σ(x − mean)² / (n − 1))`（`[1, 2, 3, 4] → sqrt(5 / 3)`、`[5, 5, 5] → 0.0`、`[1, 3] → sqrt(2)`），
  数值个数只有 1 个时报 `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；
- 三者沿用 7.49 ~ 7.51 取值口径：跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 逐字文案、无任何数值报
  `聚合函数 'p50' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（节点自身函数名、空候选集 `共 0 个点`）、`count` 仍只数非 `None` 点数；
- 其余一行不改：`MetricAggregate` 构造校验（函数名 → 指标名）、字段 / `==` / `hash` / `repr`、`_describe_arith` 写 `名(指标)`、`normalize_filter` 拒直接作条件
  （`聚合节点 p50(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）、`compute_aggregates` 单趟去重预求（无上下文报 `聚合函数 p50(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`）、
  六个结果类的 `filter_grid`；旧契约唯一变更仍是 `FILTER_AGG_FUNCS` 元组与未知函数名可选列表（旧测试拿 `'p95'` 当未知聚合示例的断言改成 `'p99'`）。

常用写法（`describe_filter` 输出即表达式原文）：

| 表达 | 含义 | 走查结果 |
| --- | --- | --- |
| `reclaimed_file_kb > p50(reclaimed_file_kb)` | 高于下中位数（600.0） | 走查 D → P2 / P3 |
| `reclaimed_file_kb >= p95(reclaimed_file_kb)` | 进入 95 分位（n = 4 → 800.0） | 走查 D → P2 / P3 |
| `std_s(backpressure_steps) >= 1.15` | 样本标准差 ≥ 1.15（sqrt(4 / 3) ≈ 1.1547；总体 std 仅 1.0） | 走查 D → 全 4 点 |
| `peak_some >= p50(peak_some)` | 高于下中位数（26.0；`median` 是 28.0） | 走查 G → B / C / D |
| `lmkd_kills <= (avg(lmkd_kills) - std_s(lmkd_kills))` | 低于均值 1 个样本标准差（5/3 − sqrt(1/3) ≈ 1.0893） | 走查 DI → 仅行 2 |

#### 4.37.1 走查与基准（7.52）

- 测试 `code/python/tests/test_filter_agg_p50_p95_stds.py` 五例（HO ~ HS）：
  - HO 纯层：`FILTER_AGG_FUNCS` 十一元组与六模块同对象；`_AGG_PERCENTILES` 与 `nearest_rank_percentile` 公开导出；三函数构造 / 嵌套 / `==` / `hash` / `repr` /
    去重；未知函数名（`'mode'` / `'P50'` / `'P95'` / `'Std_s'` / `'STD_S'` / `'p99'` / `'p50 '` / `'std '` / `None` / `['p50']`）十一项可选列表新文案；
    指标名 `''` / `None` / `5` / `['kills']` 旧文案且函数名先于指标名；直接当条件被拒（直接 / `{"all": [...]}` / `MetricNot` / 序列）；9 条 `describe_filter`；
    `nearest_rank_percentile` 任意 `q`（1 / 25 / 50 / 75 / 100）、生成器 / 元组入参、不改入参、`q` 报错（0 / 101 / -1 / True / False / 90.0 / 1.0 / `'90'` / None）与先校验 `q`、
    空序列、`bool` / 非数值 / `None` / `NaN` 元素；8 点统计表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` → `avg 5.0 / median 4.5 / p50 4.0 / p90 9.0 / p95 9.0 / std 2.0 / std_s sqrt(32 / 7)`；
    最近秩序列 `p50` `n = 1 ~ 12` → `[1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]`、`p90` 旧序列不变、`p95` `n = 1 ~ 12` 恒为最大值、`p95` 边界 `n = 19 / 20 / 21` → `19.0 / 19.0 / 20.0`、
    `p50` 边界 `n = 20 / 21` → `10.0 / 11.0`；`std_s` 小例 `[1, 2, 3, 4] == sqrt(5 / 3)`、`[5, 5, 5] == 0.0`、`[1, 3] == sqrt(2)`、`[0, 0, 6] == sqrt(12)`、`[None, 5, None, 9] == sqrt(8)`；
    单数值 `std_s` 报错 / 空候选集 / `bool` / 非数值 / `NaN` / 未知指标；`compute_aggregates` 顺序 `[p50, p95, std_s]` 与去重（3 节点 × 3 点 = 9 次取值）、无聚合不遍历 `points`、
    `None` / `[]` → `{}`；无上下文与有上下文 `_arith_value`；合成 3 点表 `a(kills 4, steps 2, free 10)` / `b(0, 5, 3)` / `c(2.5, 2, 5)` 上 9 条过滤与 `std` vs `std_s` 区分；
  - HP 走查 D 2×2 `lmkd_whatif`：`reclaimed_file_kb > p50`（600.0）→ P2 / P3、`<= p50` → P0 / P1、`>= p95`（800.0）→ P2 / P3、`kills > p50`（0.0）→ 仅 P0、
    `kills >= p50` 全留 / `>= p95` → 仅 P0、`backpressure_steps >= p95` → P2 / P3、`std_s(backpressure_steps) >= 1.15` 全留而 `std(...) >= 1.15` 空（`std` 只有 1.0）、
    `avg - std_s` 空结果文案、四种写法等价、空结果 `p95(kills) > 9`、`std_s(first_kill_step)` 只剩 1 个数值报错、`first_kill_step` 的 `None` 报错、未知指标 / `[]` / 原网格不变；
  - HQ 走查 O 6 点与走查 P 6 点 `memcg_whatif`：O `throttled_steps > p50`（0.0）→ O2 / O3 / O4、`>= p95`（3.0）→ O2、`free_kb >= p50`（2900.0）→ O2 ~ O5、`>= p95`（3350.0）→ O3、
    `swapped_kb >= p95`（900.0）→ O3、`>= avg`（250）→ O3 / O5、`std_s(throttled) >= 1.26`（≈ 1.2649）全留而 `std(...) >= 1.26`（≈ 1.1547）空、空结果 `p95(throttled) > 9`；
    P `oom_kills_total >= p50`（0.0）全留 / `> p50` → P2 / P3、`>= p95`（1.0）→ P2 / P3、`free_kb >= p50`（3375.0）→ P1 / P2 / P3 / P5、`>= p95`（3475.0）→ P3、
    `<= p50 - 100`（3275）→ P0 / P4、`>= avg + std_s`（≈ 3458.35）→ P3、`std_s(oom_kills_total) >= 0.5` 全留 / `> 1` 空、`first_oom_kill_step` 的 `None` 报错；
  - HR 走查 G 4 行 / 走查 Q 12 行报告：CB `peak_some >= p50`（26.0）→ B / C / D 而 `>= median`（28.0）→ C / D、`> p50` → C / D、`<= p50` → A / B、`>= p95`（33.0）→ D、
    `avg ± std_s`（≈ 32.397 / 23.603）、`backpressure_steps <= p50`（1.0）→ C / D、`>= p95`（2.0）→ A / B、`std_s >= 0.55` 全留而 `std >= 0.55`（0.5）空、
    `std_s(compress_ms) == 0` 全留、空结果 `p95(peak_some) > 99`、`zram_compress_order` 非数值、`std_s(bogus)` 未知指标、旧写法、`[]`、原报告不变；
    Q `total_reclaimed_kb > p50`（200.0）→ 行 6 / 7 / 10 / 11、`== p50` → 行 4 / 5 / 8 / 9、`>= p95`（1100.0）→ 行 6 / 7、`free_floor_kb <= p50 - 100` → 行 0 ~ 3、`>= p95` → 行 6 / 7、
    `compress_ms > p50`（0.0）→ 行 7 / 11、`>= p95`（4.5）→ 仅行 7、`>= avg + 2.5 * std_s`（≈ 4.3608）→ 仅行 7、`std_s(compress_ms) >= 1.49` 全 12 行、空结果 / 未知指标 / 原报告不变；
  - HS 整机联动两层：CP 2×2 what-if `lmkd_kills > p50`（1.0）→ 前两点、`>= p50` 全留、`>= p95`（2.0）→ 前两点、`lmkd_blocked_steps >= p95`（3.0）→ 后两点、`> p50`（2.0）→ 后两点、
    `>= p50` → 点 1 / 2 / 3、`std_s(lmkd_blocked_steps) >= 1.4`（sqrt(2) ≈ 1.4142）全留而 `std(...) >= 1.4`（sqrt(1.5) ≈ 1.2247）空、`avg - std_s`（≈ 0.92265）空结果文案而 `avg - std`（1.0）→ 后两点、
    criteria 子集 `{TIMEOUT: 1000}` 重算 `p50`（1.0）全 2 点 / `p95`（2.0）→ 仅 (800, 1000)、空结果 `p95(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错、未知指标、`[]`、原网格不变；
    DI 3 行报告 `lmkd_kills >= p50`（2.0）→ 行 0 / 1、`> p50` 空（「当前子报告共 3 行」）、`lmkd_blocked_steps >= p95` → 仅行 2、`>= p50` → 行 1 / 2、链式 `lmkd_kills >= p50`（1.0）→ 行 2 仍在、
    链式 `>= p95` → 行 2、链式 `std_s` 单数值报错、`lmkd_kills <= avg - std_s`（≈ 1.0893）→ 仅行 2、`std_s(lmkd_kills) >= 0.5`（≈ 0.5774）全 3 行而 `std(...) >= 0.5`（≈ 0.4714）空、
    空结果（原报告 3 行 / 子报告 1 行）、未知指标 / `first_under_min_step` / `[]`、原报告不变。
- 微基准 `code/python/benchmarks/bench_filter_agg_p50_p95_stds.py` 四项（各 3 000 ms 预算，结尾 `BENCH FILTER_AGG_P50_P95_STDS ALL PASS`）：
  `stds_lmkd` 300 轮 × 4 次（留 `2+2+1+4=9` 点，1 200 次）、`stds_memcg` 250 轮 × 4 次（留 `3+1+2+1=7` 点，1 000 次）、
  `stds_reports` 150 轮 × 4 次（留 `3+1+4+1=9` 行，600 次）、`stds_pure` 2 000 轮 ×（5 次 `filter_by_metrics` + 1 次 12 点表 `p50(v) / p95(v) / std_s(v)` 的
  `compute_aggregates` + 1 次 `describe_filter` + 4 次 `nearest_rank_percentile`（q = 25 / 60 / 75 / 100 → 3.0 / 8.0 / 9.0 / 12.0），留 `2+1+2+1+2=8` 点，22 000 次调用）。

### 4.38 过滤表达式跨点聚合的任意整数分位节点 `MetricQuantile(metric, q)`（7.53）

7.52 给 `MetricAggregate` 补齐了 `p50` / `p95` / `std_s` 并抽出公开纯函数 `nearest_rank_percentile(numbers, q)`，但 7.52 报告 §6 遗留仍挂着
「表达式侧仍只有 `p50` / `p90` / `p95` 三个固定分位特例，没有任意 `q` 的 `quantile(x, q)` 节点」。7.53 在 `memcg_global_filter` 新增 frozen 节点
`MetricQuantile(metric, q)`（不改任何模拟器 / 账本 / 结果类；`FILTER_AGG_FUNCS` / `MetricAggregate` / `nearest_rank_percentile` / 六个 `filter_grid` 一行不改）：

- 字段：`metric: str`（非空字符串，**先校验**，报 `聚合函数的指标名必须是非空字符串，得到 ...`，与 `MetricAggregate` 同文案）、`q: int`（1 ~ 100 的整数，`bool` 不算，**后校验**，报
  `分位 q 必须是 1 ~ 100 的整数，得到 ...`，与 `nearest_rank_percentile` 同文案）；`==` / `hash` / `repr` 由 frozen dataclass 提供（`MetricQuantile(metric='kills', q=90)`）；
  `MetricQuantile("kills", 90) != MetricAggregate("p90", "kills")`（节点不同、数值相同）；
- 是算术操作数（`_check_arith_operand` 放行元组扩成 `(MetricBinary, MetricCall, MetricAggregate, MetricNeg, MetricQuantile)`，可嵌进 `MetricBinary` / `MetricCall` / `MetricNeg` / `MetricCompare` 两侧），
  **不能直接当过滤条件**：`normalize_filter` 报 `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`（与 `MetricAggregate` 同口径；嵌进 `MetricNeg` 报
  `算术节点 -quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`；裸放进 `[node]` 沿用 7.43 起的三元组形状旧文案）；
- 求值：`_quantile_value(node, points, metric_getter)` 与 `_aggregate_value` 共用新增的 `_collect_numbers(metric, points, metric_getter)`（跳过 `None`，`bool` 报 `指标 ... 是 bool，不能用算术表达式`，
  非数值报 `... 不是数值，不能用算术表达式`，`NaN` 报 `... 在该点为 NaN，不能用于算术表达式`），空数值集报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（空候选集 `共 0 个点`），
  否则 `nearest_rank_percentile(numbers, node.q)`（最近秩 `rank = (q * n + 99) // 100` 取升序第 `rank - 1` 个 `float`）；
- `compute_aggregates` 返回 `Dict[Any, float]`，单趟按先左后右首次出现顺序去重、`MetricAggregate` 与 `MetricQuantile` 可任意混用、过滤前一次求值（无聚合表达式不遍历 `points`）；
  `_arith_value` / `_call_value` / `_compare_matches` / `_eval_node` 的 `aggregates` 参数类型放宽为 `Optional[Mapping[Any, float]]`，无上下文报
  `聚合函数 quantile(kills, 90) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；
- 描述：`_describe_arith` 写 `quantile(指标, q)`（`quantile(kills, 90)`），`describe_filter` 形如 `reclaimed_file_kb > quantile(reclaimed_file_kb, 50)`、`kills >= (quantile(kills, 50) + quantile(kills, 75))`；
- 六个结果类（`lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` / `memcg_global_whatif` / `memcg_global_cost_benefit`）与 `memcg_global_filter` 同对象导出 `MetricQuantile`，`filter_grid` 零改动。

常用写法（`describe_filter` 输出即表达式原文）：

| 表达 | 含义 | 走查结果 |
| --- | --- | --- |
| `reclaimed_file_kb > quantile(reclaimed_file_kb, 50)` | 高于下中位数（600.0；与 `p50` 等价） | 走查 D → P2 / P3 |
| `kills >= quantile(kills, 90)` | 进入 90 分位（n = 4 → 1.0） | 走查 D → 仅 P0 |
| `total_reclaimed_kb > quantile(total_reclaimed_kb, 50)` | 高于中位数（200.0） | 走查 Q → 行 6 / 7 / 10 / 11 |
| `compress_ms >= quantile(compress_ms, 95)` | 进入 95 分位（n = 12 → 4.5） | 走查 Q → 仅行 7 |
| `lmkd_kills >= quantile(lmkd_kills, 25) + 1` | 不低于 25 分位再 +1（1.0 + 1 = 2） | 整机 CP → 前两点（800, *） |

#### 4.38.1 走查与基准（7.53）

- 测试 `code/python/tests/test_filter_quantile_node.py` 五例（HT ~ HS）：
  - HT 纯层：六模块同导出、构造 / 字段 / `==` / `hash` / `repr` / 与 `MetricAggregate` 不相等、`q` 与指标名全部报错文案与顺序（metric 先于 q）、直接当条件被拒（直接 / `MetricNot` / `MetricNeg` / 列表包裹）、
    描述（含嵌套 `all` / `not` / `MetricCall`）、`nearest_rank_percentile` 等价；8 点表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` → `q50 4.0 / q90 9.0 / q95 9.0 / q75 5.0 / q25 4.0 / q1 2.0 / q13 4.0 / q100 9.0`；
    `n = 1 ~ 12` 的 `q25 [1,1,1,1,2,2,2,2,3,3,3,3]` / `q50 [1,1,2,2,3,3,4,4,5,5,6,6]` / `q75 [1,2,3,3,4,5,6,6,7,8,9,9]` / `q95` 恒最大；`n = 19 / 20 / 21` 的 p95 / p50 边界；
    与 `MetricAggregate` `p50 / p90 / p95` 逐点一致；乱序 / 重复 / 负数 / 单点 / 跳过 `None`；空候选集 / 全 `None` / `bool` / 非数值 / `NaN` / 未知指标报错；`compute_aggregates` 顺序 / 去重 / 单趟调用计数 /
    无聚合不遍历 / 无上下文报错；合成 3 点表（kills `[4, 0, 2.5]` → `q50 2.5 / q75 4.0 / q90 4.0 / q25 0.0`、steps `[2, 5, 2]` → `q25 2.0 / q95 5.0`、free `[10, 3, 5]` → `q25 3.0 / q50 5.0 / q75 10.0`）上的过滤、
    `MetricAll` / `MetricNot` / `MetricBinary` / `MetricCall` 组合、四种写法等价；
  - HP 走查 D 2×2 `lmkd_whatif`：`reclaimed_file_kb > quantile(..., 50)` → P2 / P3、`<= q50` → P0 / P1、`> q25` → P2 / P3、`<= q75` 全留、`>= q100` → P2 / P3、`kills > q50` → 仅 P0、`>= q10` / `>= q75` 全留、
    `>= q90` → 仅 P0、`backpressure_steps >= q50` 全留、`> q50` / `>= q75` → P2 / P3、`<= q25` → P0 / P1、与 `p50 / p90 / p95` 等价、常量聚合过滤 `quantile(first_kill_step, 50) >= 2` 全留、
    `quantile(kills, 50) >= 1` 空结果文案、四种写法等价、`first_kill_step >= quantile(...)` 的 `None` 报错、空结果 `quantile(kills, 50) > 9`、未知指标 / `[]` / 原网格不变；
  - HQ 走查 O 6 点与走查 P 6 点 `memcg_whatif`：O `throttled_steps > q50` → O2 / O3 / O4、`>= q75` → O2 / O4、`>= q90` → O2、`<= q25` → O0 / O1 / O5、`swapped_kb > q50` / `>= q75` → O3 / O5、`>= q90` → O3、
    `free_kb >= q75` → O3 / O5、`> q25` → O2 ~ O5、`>= q90` → O3、空结果 / 未知指标 / 原网格不变；P `oom_kills_total >= q50` 全留 / `> q50` → P2 / P3、`>= q75` / `>= q90` → P2 / P3、
    `quantile(oom_kills_total, 75) >= 1` 全留、`free_kb >= q50` → P1 / P2 / P3 / P5、`>= q75` → P2 / P3、`> q75` → P3、`>= q90` → P3、`<= q25` → P0 / P4、`free_kb - quantile(free_kb, 50) >= 75` → P2 / P3、
    `first_oom_kill_step` 的 `None` 报错、原网格不变；
  - HR 走查 G 4 行 / 走查 Q 12 行报告：CB `peak_some >= q50` → B / C / D、`>= q75` → C / D、`> q50` → C / D、`<= q50` → A / B、`>= q90` → D、`<= q25` → A、`backpressure_steps <= q50` → C / D、`>= q75` → A / B、
    `compress_ms >= q90` 全留、四种写法等价、空结果 / `zram_compress_order` 非数值 / 未知指标 / 旧写法 / 原报告不变；Q `total_reclaimed_kb > q50` → 行 6 / 7 / 10 / 11、`== q50` → 行 4 / 5 / 8 / 9、
    `>= q75` → 行 6 / 7 / 10 / 11、`<= q25` → 行 0 ~ 3、`>= q90` → 行 6 / 7、`free_floor_kb <= q25` → 行 0 ~ 3、`>= q75` → 行 6 / 7 / 10 / 11、`>= q90` → 行 6 / 7、`compress_ms > q50` → 行 7 / 11、
    `>= q90` → 行 7 / 11、`>= q95` → 仅行 7、`== q80` → 除行 7 / 11 外 10 行、空结果 / 未知指标 / 原报告不变；
  - HS 整机联动两层：CP 2×2 `lmkd_kills > q50` → 前两点、`>= q50` 全留、`>= q75` → 前两点、`<= q25` → 后两点、`lmkd_blocked_steps >= q90` → 后两点、`> q50` → 后两点、`>= q50` → 点 1 / 2 / 3、
    `<= q25` → 仅 (800, 0)、`lmkd_kills >= quantile(lmkd_kills, 25) + 1` → 前两点、criteria 子集 `kills >= q75`（2.0）→ 仅 (800, 1000)、`>= q25`（1.0）→ 全 2 点、空结果 / `first_under_min_step` 的 `None` 报错 / 未知指标 / `[]` / 原网格不变；
    DI 3 行报告 `lmkd_kills >= q50` → 行 0 / 1、`> q50` 空、`<= q25` → 行 2、`lmkd_blocked_steps >= q75` → 行 2、`>= q50` → 行 1 / 2、`<= q25` → 行 0、链式 `>= q50` → 仅行 1、链式单行 `>= q75` → 行 1 仍在、
    链式空结果文案、原报告空结果 / 未知指标 / `first_under_min_step` / `[]`、原报告不变。
- 微基准 `code/python/benchmarks/bench_filter_agg_quantile_node.py` 四项（各 3 000 ms 预算，结尾 `BENCH FILTER_QUANTILE_NODE ALL PASS`）：
  `quant_lmkd` 300 轮 × 4 次（留 `2+2+1+2=7` 点，1 200 次）、`quant_memcg` 250 轮 × 4 次（留 `3+1+2+2=8` 点，1 000 次）、
  `quant_reports` 150 轮 × 4 次（留 `3+1+4+1=9` 行，600 次）、`quant_pure` 2 000 轮 ×（5 次 `filter_by_metrics` + 1 次 12 点表 `quantile(v, 25) / quantile(v, 75) / quantile(v, 95)` 的
  `compute_aggregates` + 1 次 `describe_filter` + 4 次 `nearest_rank_percentile`（q = 25 / 60 / 75 / 100 → 3.0 / 8.0 / 9.0 / 12.0），留 `2+1+2+1+2=8` 点，22 000 次调用）。
## 5. 实操

```bash
adb shell cat /proc/<pid>/cgroup
adb shell ls /sys/fs/cgroup/                       # v2
adb shell cat /sys/fs/cgroup/memory.events         # 具体路径以机型为准
adb shell cat /sys/fs/cgroup/uid_10123/pid_5678/memory.events
adb shell cat /sys/fs/cgroup/uid_10123/pid_5678/memory.pressure
adb shell cat /proc/cgroups                       # 查看各控制器启用情况
```

## 6. 面试重点问题

1. cgroup v1 与 v2 在内存控制上的主要接口差异？
2. `memory.high` 和 `memory.max` 的区别？分别会带来什么现象？
3. `memory.events` 里 `high`/`max`/`oom_kill` 各在什么情况下增长？
4. Android 为什么要给 App 做 cgroup 分组？和 LMKD 是什么关系？
5. 你怎么验证一个 App 被 cgroup 限制了内存？
6. `memory.high` 节流和 `memory.max` OOM 杀进程在现象上怎么区分？`memory.events` 里看哪几个计数？（答：high 只节流不杀，现象是该组自己的 `memory.pressure` some 升高、`memory.events` 的 `high` 增长；max 触顶且组内回收不够才会 `oom` / `oom_kill` 增长，表现为只杀本组进程、其他组不受影响；结合 knowledge/04 4.2 的走查 M / N）
7. 为什么整机 `/proc/pressure/memory` 看不出问题、某个 App 却明显卡顿？per-cgroup PSI 怎么帮你定位？（答：一个组被 `memory.high` 节流时 stall 记在该组的 `memory.pressure`，全机 PSI 被其他空闲任务稀释；逐组读 `memory.pressure` 的 some 找贡献最大的组，再对照该组 `memory.events` 的 `high` / `max` 判断是节流还是触顶回收）
8. 给后台组设 `memory.high=1 000` 和 `1 600` 各自换来什么？共享 zram 上限加不加、`memory.max` 卡在 1 300 还是留到 1 600 怎么取舍？（答：见 knowledge/04 4.3 走查 O / P：high=1 000 只回收文件页时停在 2 200、节流 3 步，配 zram 1 000 后钉在 1 300、节流 1 步、宿主 free 3 350；high=1 600 零节流但要换出 600、入口峰值反而到 2 000；`max=1 300` 会在 high 稳不住的 1 500 上触发组内 OOM 杀 `app_cache`，把组内 PSI 峰值从 60/36 打到 45/24，`max=1 600` 与不设等价）
9. 做 cgroup 限额调参评估时，除了单点对比还会看哪三类汇总？（答：主效应 `marginal` 看每个参数平均把指标推向哪边；两轴 / 三轴交互 `pivot` / `pivot3` 看参数之间是否互相抵消（如 high=1 600 只在 zram 上限够用时才零节流）；多指标 `pareto` / `score` 把「宿主 free 越高越好」「节流 / OOM kill 越少越好」放在一起取舍，避免只盯单指标把另一个搞坏）
10. 把后台组 `memory.high` 压到 1 000 换来宿主 free 多 650、组峰值从 2 400 降到 1 500，代价是什么？怎么给代价定价？（答：见 knowledge/04 4.4 走查 Q / R：代价是节流步数（走查 O 中 high=1 000 无 zram 3 步、high=1 600 0 步）和换出量（900 vs 600 kB）带来的压缩 CPU 耗时 `compress_ms` 与叠加到该组 some 的 `swap_cost_some`；按 `round(kb × 系数 / 1024, 3)` 把换出量折成毫秒 / 百分点（5.12 ms/MB、2.56 点/MB 时走查 M 的 900 kB 换出 = 4.5 ms + 2.25 点，some 峰值 60.0 → 62.25、末态 30.0 → 31.125，有 kill 时 relieve 再 ×0.4）；用 `memcg_cost_benefit` 的 `pareto` / `score` 在「组峰值 / 节流 / 压缩耗时」之间取舍，例如走查 Q 默认前沿是 `(1 000, 1 000, 0.0)` 与 `(1 600, 1 000, 0.0)`，计代价的 5.12 档被同档 0.0 支配）
11. `memory.oom.group=1` 和默认单杀有什么区别？`memory.events` 的 `oom_kill` 与 `oom_group_kill` 各怎么计？（答：默认一次 OOM 触发只杀一个 victim（adj 最大、同分再比 rss / pid）；`oom_group=1` 时先杀触发者，再把同组其余 `oom_score_adj >= kill_adj` 的存活成员按 `(-adj, pid)` 一起杀（低于门槛的成员受保护），一步只做一次整组判定、`relieve()` 仍只一次；`oom_kill` 按被杀进程数计（单杀 +1、整组杀 N 个 +N，`oom_kills == len(killed_pids)`），`oom_group_kill` 按整组杀触发次数计（+1）。见 knowledge/04 4.5 走查 S / T：走查 S 整组杀把两次触顶压成一次（`max` / `oom` 2 → 1，`oom_kill` 仍 2、`oom_group_kill=1`，PSI 末态 4.2 → 1.5、`free_floor` 3 500 → 4 000）；走查 T 步 4 只剩 adj 300 的 `app_ui`，整组杀也不越过 `kill_adj`、只记 `oom`，PSI 末态反而更高 16.5 / 4.8 vs 6.6 / 1.92）
12. 为什么给一个组开了 `memory.high` 以后，被换出的匿名页「再访问」会让该组的 PSI 更高？换入预算（`swap_in_kb_per_group_per_step`）怎么权衡？（答：换入缺页也是 charge——解压 zram 页、分配物理页计入该组，usage 回升；若再次超过 `memory.high`，回收器只能把同一批页再换出（走查 U：预算 300 时步 2 / 3 每步「换入 100 → 又换出 100」，`high_events` 1 → 3、`swapped_kb` 100 → 300、some 3.75 → 45.0、full 0.0 → 24.0）；换入本身还记 `swap_in_ms`（解压 CPU，5.12 ms/MB 时走查 V 换入 1 100 kB = 5.5 ms）与 `swap_in_cost_some`（2.56 点/MB 时 2.75 点，some 峰值 1.5、末态 0.75）；预算 0 = 不换入，走查 U 的预算 0 点在 high 事件与 some 上都支配另外两点。真机上调优含义：`memory.high` 压得过低 + zram 里有大量该组匿名页 = 抖动风险，应抬高 high、留足 zram，或限制后台组匿名页规模；PSI 顺序为 `observe → add_some(换出代价) → add_some(换入代价) → relieve`，走查 kill 步是 `(15.0 + 0.5 + 0.5) × 0.4 = 6.4` 而非 7.0）
13. 做 cgroup 限额的代价-收益评估时，换了组内换入以后账本多了哪几个指标、多了哪几条轴？为什么「设了 high + 给换入预算」反而是纯代价？（答：`MemcgCostBenefitRow` 多了换入指标 `swap_in_kb / swap_in_ms / swap_in_cost_some` 与派生 `total_swap_ms = round(compress_ms + swap_in_ms, 3)`，多了 3 个换入轴快照与 3 条可选轴 `memcg.swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`（`run_memcg_cost_benefit_scan` 空序列报 `不能为空`、负值报 `参数组合 {...} 非法`，`report.find` 的 `OPTIONAL_AXES` 扩到 5 条，没给齐报「请补全其余轴」）。走查 Y 里不设 `high` 时 charge 后 1 100 不超限 → 零换出、zram 无页可换回，free 底 2 700；设 `high=1 000` 换出 100 → free 底 2 750（+50）；再加换入预算 300 只是每步「换入 100 → 又超 high → 又换出 100」的抖动，free 底仍是 2 750，high 事件 1 → 3、some 峰值 15.0 → 45.0、`swap_in_kb` 0 → 200 —— 收益在预算 0 处已经拿满。走查 X 则说明两个换入代价轴各管一段：解压系数只动 `swap_in_ms / total_swap_ms`（5.5），some 系数只动 `swap_in_cost_some`（2.75）与 `psi_peak_some_avg10`（1.5），四行内存账面完全一致）

14. 整机空闲跌破 low 水位触发 kswapd 全局回收时，`memory.low` 起什么作用？`memory.low` 能不能保护一个组不被它自己的 `memory.high` / `memory.max` 回收？（答：`memory.low` 是**组间相对保护**——整机回收时若某组 `usage <= memory.low` 就不再从它拿页，本模型的供体计划把这类组记进 `protected_groups` 并跳过，其余组最多被回收 `usage − low`；它**不能**保护一个组不被自己的 `high` / `max` 回收（那是组内限额触发的回收，与 low 无关），也不保护组不被自己的 OOM 杀。见 knowledge/04 4.8 走查 AH：bg `low_kb=600` 而 usage 600（`== low` 也算受保护）→ 保护开时 bg 一页不动、fg 换出 300 后 free 450 就停；`protect_low=False` 时 bg 再被拿走 99 原始页才把 free 补到 low 500。整机回收与组内回收共用同一份 zram 台账（走查 AM：组内 high 先换出 800，整机再从 fg 补 199）；整机 PSI 与组 `memory.pressure` 是两份独立的账——组内 OOM kill 不会推高整机 some（走查 AK：组 PSI 6.0 而整机 0.0），整机回收也不记组 PSI（走查 AM：fg 组 PSI 仍 0.0）；全局回收后仍低于整机 min 的缺口记 `under_min_kb`（走查 AL：共享 zram 只有 100 kB → 只能换出 200 → free 200 < min 300 → 缺口 100，连续两步 direct 把整机 full 推到 12.0））


15. 整机联动层做 what-if 扫描时，「整机保护开关 / 整机 low 水位 / 某组 low」三类轴各怎么读？为什么 `free_kb` 在整机联动里不能默认按「越小越好」？（答：见 knowledge/04 4.9 走查 AO ~ AV：`link.protect_low` 单轴读出保护开 300 / 450、保护关 399 / 500 与 `protected_steps_total` 1 vs 0；`group.bg.low_kb` 0 / 600 与 `protect_low` 关 / 开逐字段等价；`link.low_kb` 400 / 500 / 600 → 换出 199 / 300 / 300、free 400 / 450 / 450（被 fg_cached 300 上限卡住）；走查 AS 中 gamma low 0 → 400 换出量与 free 都不变、只有 `global_donor_steps.gamma` 1 → 0 与 `group.*.usage_kb` 变了；走查 AU 中 min 200 vs 300 → `under_min_steps` 0 vs 2、`first_under_min_step` None vs 1、some 17.0 vs 30.0 / full 0.0 vs 12.0；走查 AV 中 `free_kb` 默认越小越好会让保护开点 `(300, 450)` 支配保护关 `(399, 500)`，标 `maximize=["free_kb"]` 后两点都在前沿——整机联动要把 free_kb 标 maximize 或改用 `under_min_* / sys_psi_*` 压力指标）

16. 整机回收时「换出多少页」除了让宿主 free 回升，还带来哪两类代价？整机换出代价为什么只记整机账、不进组内账？做整机调参的代价-收益评估时，`compress_ms_per_mb` 与 `swap_cost_some_per_mb` 两条轴各能改什么？（答：见 knowledge/04 4.10：代价一是 CPU 压缩耗时 `compress_ms(swapped_kb) = round(swapped_kb × compress_ms_per_mb / 1024, 3)`，代价二是换出压力代价 `swap_cost_some(swapped_kb)` 经 `sys_psi.add_some` 叠加到**整机** some（`observe(action)` 之后），并刷新整机 `sys_psi_peak_some_avg10`。回收是整机水位（kswapd / direct）触发的跨组行为、供体是被动被拿页的组——它没收到 charge、也没被自己的 high / max 节流，所以代价记在整机 `global_compress_ms / global_swap_cost_some` 与 `sys_psi_*`，组内 `groups.<组>.compress_ms / psi_*` 保持 0.0（走查 AW：walkthrough AH 保护开 300 kB → 1.172 ms / 2.344 点 → 整机 some 2.0 → 4.344，保护关 399 kB → 1.559 / 3.117 → 5.117）。在 `memcg_global_cost_benefit` 的预设扫描里两条可选轴分工不同（走查 AZ）：`link.compress_ms_per_mb` 只改 CPU 耗时账本（`compress_ms` 0.0 → 1.172），回收量、zram 峰值与 PSI 全不动；`link.swap_cost_some_per_mb` 经 `add_some` 真正改写整机 some 与峰值（2.0 → 4.344）；默认 `pareto()` 用 `under_min_peak_kb / compress_ms / swap_cost_some / zram_peak_kb` 四指标把「缺口小、压缩省、压力代价低、zram 占得少」放在一起，`free_floor_kb` 这类收益指标要显式标 `maximize`（走查 BB）；走查 BA 则说明 `under_min_*` 行（zram 满、两步都没补满 min）为什么会被默认前沿只留先出现的 low 400（两行向量相同））

17. 为什么「整机回收」换了组级可压缩性以后，低可压缩性的后台组会让整机 some 反而升得更高？组内 `memory.high` 回收会看 `compressibility` 吗？怎么建模？（答：见 knowledge/04 4.11 / 走查 BN ~ BR：`MemcgGroupConfig.compressibility` c ∈ (0, 1] 是组匿名页里可压缩页的比例；启用 `GlobalLinkConfig.zram_compress` 后，整机回收阶梯二按有效压缩比 `r_eff = R / (R − c·(R − 1))` 申请原始页——c 越低，同样的 gap 要换出更多原始页且压缩块占比更高（走查 BO：beta c=0.5 补 166 gap 要换出 400 而不是 248），同时压缩耗时按 `compress_ms(kb, c) = round((c·kb·b + (1−c)·kb·h) / 1024, 3)` 计算（不可压缩页按更高的 `incompressible_ms_per_mb` 计），再按 `some_per_compress_ms` 经 `add_some` 叠加到整机 some（走查 BN：c=0.5 时换出 300 kB 压缩块 200、耗时 2.25 ms → 9.0 点 → some 2.0 + 9.0 = 11.0；c=1.0 时换出 299 kB、压缩块 99、1.495 ms → 5.98 → some 7.98）。组内 `memory.high` / `memory.max` 回收**不看** c、也不记非线性账本（走查 BR：high 200 / c=0.5 时组内仍按 `compress_ratio` 3.0 换出 300 → zram 100 而不是 200，组 PSI 15.0 而整机 some 0.0）；`zram_compress=None` 时 c 被忽略、非线性两键恒 0.0（向后兼容）；`ZramCompressConfig.order` 在整机层不生效；线性的 `compress_ms / swap_cost_some` 与非线性 `zram_compress_ms / zram_compress_cost_some` 两本账并列，且都只记整机 `global_*`、不进组内账）
18. 整机联动的 what-if 里怎么把「组可压缩性 c」和「非线性 zram 压缩配置」做成扫描轴？哪些字段扫了也不生效、为什么？默认帕累托指标多了哪两键、会不会把旧前沿结论改掉？（答：见 knowledge/04 4.12 / 走查 BU ~ CA：`link.zram_compress.<ZramCompressConfig 字段>` 6 字段（`compress_ms_per_mb / incompressible_ms_per_mb / decompress_ms_per_mb / copy_ms_per_mb / order / some_per_compress_ms`，`ZRAM_COMPRESS_FIELDS` 由 dataclass 字段自动推导）**要求基准 `link.zram_compress` 非 None**（否则 `link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）`，网格里包成 `参数组合 {...} 非法:`），`replace` 派生新 `ZramCompressConfig` 并在 `GlobalLinkConfig` 构造期走 `validate_zram_compress_config`；`group.<组名>.compressibility` 加进 `GLOBAL_GROUP_FIELDS`，c ∈ (0, 1] 非法报 `compressibility 必须在 (0, 1] 内`，`zram_compress=None` 时纯空转（走查 BZ 三点逐字段相同）。`compress_ms_per_mb / incompressible_ms_per_mb / some_per_compress_ms` 只改非线性耗时与 some 反馈（走查 BU：k 0 / 2 / 4 → 耗时恒 2.25 ms、some 2.0 / 6.5 / 11.0；走查 BW 2×2 → 1.5 / 3.0 / 2.25 / 3.75 ms → some 8.0 / 14.0 / 11.0 / 17.0，回收逐点不变）；`group.<组>.compressibility` 改有效压缩比与换出量（走查 BV：c 0.25 / 0.5 / 1.0 → free 350 / 400 / 500、zram 250 / 200 / 99、2.625 / 2.25 / 1.495 ms → some 12.5 / 11.0 / 7.98，c=0.25 时 `x_need 1195` 被成员 300 kB 截断）；`decompress_ms_per_mb / copy_ms_per_mb / order` 在整机层**惰性**（整机回收没有换入模型，压完即写回；供体顺序仍是 `(−excess, 组配置顺序)`、组内 `(−oom_score_adj, pid)`，`order="cost"` 只在 `reclaim_sim` 生效，走查 BY 两 / 四点逐字段相同）。`memcg_global_cost_benefit.PARETO_METRICS` 4 → 6 键（补 `zram_compress_ms / zram_compress_cost_some`）；未配 `zram_compress` 时两键恒 0.0 → 走查 AY / BA / BB 前沿逐字不变，配了时走查 CA 的 low 400 行（峰值 198 / 2.235 ms / 8.94 点）仍严格支配 low 500 行（200 / 2.25 / 9.0））

19. 整机联动代价-收益预设扫描（`memcg_global_cost_benefit`）怎么接上非线性 zram 轴？4 条新轴各改哪本账？为什么 `OPTIONAL_AXES` 扩到 6 条、`PARETO_METRICS` 仍是 6 键？（答：见 knowledge/04 4.13 / 走查 CB ~ CG：`run_memcg_global_cost_benefit_scan` 新增 `zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms` 三条映射到 `link.zram_compress.<字段>`（要求基准 `link.zram_compress` 非 None，否则网格报 `参数组合 {...} 非法: link.zram_compress.* 轴需要 base link 已配置 zram_compress（ZramCompressConfig）`）与 `compressibility_group` + `group_compressibility` 映射到 `group.<组名>.compressibility`（必须成对给，缺一报 `group_compressibility 轴需要同时指定 compressibility_group` / `compressibility_group 需要同时提供 group_compressibility`，未知组报 `未知的组: '<名>'（可用的组: bg, fg）`），轴序固定追加在 `link.compress_ms_per_mb / swap_cost_some_per_mb` 之后，解析与 `replace` 复用 4.12 的 `parse_global_axis / apply_global_axes`；b / h / k 三条只改 `zram_compress_ms / zram_compress_cost_some` 与 some 反馈（走查 CC：k 0 / 2 / 4 → 耗时恒 2.235 / 2.25 ms、low 400 行 some 2.0 / 6.47 / 10.94、low 500 行 2.0 / 6.5 / 11.0；走查 CD 2×2 → 1.5 / 3.0 / 2.25 / 3.75 ms、some 8.0 / 14.0 / 11.0 / 17.0），c 轴改有效压缩比与换出量（走查 CE：c 0.25 / 0.5 / 1.0 → free 350 / 400 / 500、zram 250 / 200 / 99、2.625 / 2.25 / 1.495 ms → some 12.5 / 11.0 / 7.98；走查 CF 混合 2×2 → some 2.0 / 2.0 / 11.0 / 7.98、前沿只留 (0.0, 1.0)）。行末尾加 4 个轴快照（`zram_compress_*` 未配 `link.zram_compress` → None、`group_compressibility` 未指定组 → None），报告末尾加 4 条轴上界 + `compressibility_group`，`find` 加同名关键字，`OPTIONAL_AXES` 2 → 6（`find` 缺轴能提示 `请补全其余轴: group_compressibility` 等）；`PARETO_METRICS` 仍是 6 键、`_row_summary` 仍 17 键——非线性两本账 7.27 就已在前沿里，新轴只是给它们换取值，不需再加指标；未配 `link.zram_compress` 时 c 轴纯空转、旧报告逐字段不变）

20. 整机回收（含换出代价 / 非线性 zram 压缩）之后仍补不满 min 水位，真机上谁来兜底？`MemcgGlobalLink` 的 LMKD 兜底怎么建模、冷却是怎么卡的、为什么 `memory.low` 保护组照样会被杀？（答：见 knowledge/04 4.14 / 走查 CH ~ CL：`GlobalLinkConfig.lmkd: Optional[LinkLmkdConfig] = None`（加在字段表末尾，默认不做整机杀进程、旧行为逐字段不变），`LinkLmkdConfig(min_adj=900, kill_timeout_ms=1000, kill_heaviest=True)` 校验 `min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`；`step()` 在 `sys_psi.observe(action)` → 线性换出代价 `add_some` → 非线性 zram 压缩 `add_some` 之后调 `_lmkd_fallback(ts_ms)`：`while sim.free_kb < min_kb` 先查冷却 `_lmkd_kill_allowed`（距上次击杀 `>= kill_timeout_ms`，首次不受限；默认 1000 ms 时同一步杀完一个后距 last 0 ms → 第二步必记 `blocked_reason="kill_timeout"`，只有 `kill_timeout_ms=0` 才能同步连杀），再 `_pick_lmkd_victim`（跨全部组、存活且 `oom_score_adj >= min_adj`，`lmkd.select_victim`：heaviest True 同分先比 rss 再比 pid 最大、False 取 pid 最小；没有候选记 `no_victim`），杀完 `sim._kill` 释放 anon + file + zram 压缩块（`free += freed`、`zram_used -= zram_kb`）并记 `GlobalLinkKill(..., reason="lmkd_under_min")`，每杀一次整机 PSI `relieve()`（×0.4、连续 direct 归零、峰值保留）；`under_min_kb` 是兜底之后的剩余缺口（走查 CI 步 1 杀 v1 后仍 100 < 200 → 冷却挡住 `under_min 100`、some 6.0；步 2 无 kill some 21.0 / full 0.0；步 3 ts 1000 冷却解除杀 v2 → free 200、observe 36.0 / 12.0 → 14.4 / 4.8；`summary()` 追加 `lmkd_kills 2 / lmkd_blocked_steps 2 / lmkd_blocked_reason_counts {"kill_timeout": 2} / lmkd_killed_pids [101, 102]`）。`memory.low` 只拦整机回收的供体计划（`protected_groups`），LMKD 是整机动作：走查 CJ(b) 中 bg usage 1000 ≤ low 1000、整机 `reclaimed_file 0 / swapped 0`，但 LMKD 仍杀掉 adj 900 的 `bg_worker` 释放 1000 → free 1100 / some 6.0。走查 CH（杀 adj 700 的 `app_bg` 释放 800 → free 900 / some 6.0）、CK（`kill_heaviest=True` 顺序 [403, 402, 401] / False [402, 403, 401]，`adj == min_adj` 可杀、adj 0 的 ACTIVE `fg_top` 不杀，3 次 relieve some 15.0 → 6.0 → 2.4 → 0.96）、CL（走查 BQ 底座：步 2 zram 满 → 杀 `app_cache` 释放 anon 850 + zram 块 100 = 950 → free 1000 / zram_used 0 / some 21.5 → 8.6）、CJ(a)（没有 `adj >= min_adj` 的成员 → `no_victim`、under_min 100）与 LMKD 击杀不进 `groups.<组>.killed_pids` / `memory.events.oom`、不动组 `memory.pressure`、`GLOBAL_SUMMARY_KEYS` 仍 19 键）

21. 整机联动层的 what-if 里怎么把 LMKD 兜底做成扫描轴？三条轴各改什么、为什么要基准 `link.lmkd` 非 None？`GLOBAL_SUMMARY_KEYS` 为什么加两键而不是四键、字典 / 列表键怎么进扁平化？（答：见 knowledge/04 4.15 / 走查 CM ~ CR：`link.lmkd.min_adj / kill_timeout_ms / kill_heaviest` 三字段（`LMKD_FIELDS` 由 dataclass 字段自动推导），`parse_global_axis` 在 `link.` 分支里先判 `zram_compress.` 再判 `lmkd.`（`link.lmkd.bogus` / `link.lmkd.` 报 `未知的 LinkLmkdConfig 轴字段`，`link.lmkd` 仍报 `未知的 GlobalLinkConfig 轴字段`，`lmkd.min_adj` 报 `无法识别的轴名`）；`apply_global_axes` 先按轴分桶，`lmkd_updates` 非空而基准 `link.lmkd is None` → `link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`（网格里包成 `参数组合 {...} 非法:` 带 `__cause__`），否则 `replace(link.lmkd, **lmkd_updates)` 走 `validate_link_lmkd_config`（`min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`）。`GLOBAL_SUMMARY_KEYS` 19 → 21 只加两个标量 `lmkd_kills / lmkd_blocked_steps`；`lmkd_blocked_reason_counts`（字典）由 `flatten_global_link_summary` 摊成固定两列 `lmkd_blocked_reason_counts.kill_timeout / .no_victim`（`LMKD_BLOCKED_REASONS`，缺省 0、未知原因也补列），`lmkd_killed_pids`（列表）不进扁平化（7.32 起点级明细字段 `lmkd_killed_pids / lmkd_blocked_reason_counts / lmkd_kill_records` 与 `detail_rows()` 承载，见 4.17）。走查：CM（`min_adj [750, 800, 850]`：750 与 800 等价 kills 2 / blocked 2 / some 14.4，850 → kills 1 / blocked 3（kill_timeout 2 + no_victim 1）/ free 100 / some 36.0 / usage 300）；CN（`kill_heaviest [True, False]`：同 adj 900 下 True 先杀最重的 h(303) 释放 400 → 1 杀补满 some 6.0 / usage 700，False 按 pid 升序 301 → 302 → 303 → 3 杀释放 600、relieve ×3 some 0.96 / usage 500）；CO（`kill_timeout_ms [0, 1000, 2000]`：0 步 1 连杀 v1 + v2 → 两步 kswapd、some 6.4 / full 0.0；1000 = CI 14.4 / 4.8；2000 三步全 kill_timeout、kills 1 / free 100 / some 36.0 / full 12.0）；CP（`min_adj × kill_timeout_ms` 2×2：kills `[2,2,1,1]`、blocked `[0,2,3,3]`、`(850,0)` 三步 no_victim、`(850,1000)` kill_timeout 2 + no_victim 1，`pareto` 只留 `(800,0)` 与 `(850,0)`，`score` 顺序 `[0.0, 1.0, 1.666667, 2.0]`）；CQ（`lmkd=None` 四列全 0、非 lmkd 轴也带基准 lmkd 口径、未知原因摊列）；CR（三种非法取值 + `min_adj [0, 1000]` 边界：0 与 800 同口径、1000 全 `no_victim`））

22. 整机联动代价-收益预设扫描（`memcg_global_cost_benefit`）怎么接上 LMKD 兜底轴 `link.lmkd.*`？行多了哪 7 个字段、为什么 `PARETO_METRICS` 仍 6 键、`OPTIONAL_AXES` 为什么扩到 9 条？（答：见 knowledge/04 4.16 / 走查 CS ~ CX：`run_memcg_global_cost_benefit_scan` 新增 `lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest` 三条映射到 `link.lmkd.min_adj / kill_timeout_ms / kill_heaviest`（常量 `LMKD_MIN_ADJ_AXIS / LMKD_KILL_TIMEOUT_AXIS / LMKD_KILL_HEAVIEST_AXIS` 与 4.15 同名，解析与 `replace` 复用 `parse_global_axis / apply_global_axes`，非法取值被 `validate_link_lmkd_config` 拦下并包成 `参数组合 {link.low_kb=500, link.protect_low=True, link.lmkd.min_adj=900} 非法: …`；基准 `link.lmkd=None` 的守卫不提前做，由网格首个点抛出并保留 `__cause__`；空序列报 `<名> 不能为空`），轴序固定追加在 `group.<组>.compressibility` 之后（`low_kb → protect_low → [代价轴] → [zram 三轴] → [group c] → [lmkd.min_adj] → [lmkd.kill_timeout_ms] → [lmkd.kill_heaviest]`）；`MemcgGlobalCostBenefitRow` 末尾追加 7 个默认字段：LMKD 账本 `lmkd_kills / lmkd_blocked_steps / lmkd_blocked_kill_timeout / lmkd_blocked_no_victim`（取自扁平化 summary 的 `lmkd_kills / lmkd_blocked_steps / lmkd_blocked_reason_counts.kill_timeout / .no_victim`，未配 lmkd 时全 0）与快照 `lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`（未配 lmkd → None、配了没扫 → 取 base 值）；`_row_summary` 加 4 个 LMKD 指标、`_row_view.params` 加 3 个快照、报告末尾加 3 条轴属性、`find` 加 3 个关键字、`OPTIONAL_AXES` 6 → 9（只给 `min_adj` 报 `请补全其余轴: lmkd_kill_timeout_ms`）；`PARETO_METRICS` 仍 6 键（不改 7.27 / 4.12 / 4.13 口径，旧测试 6 元组断言零改动），要用 LMKD 指标就显式 `metrics=` / `weights=`。走查：CS（默认扫描快照 `(800, 1000, True)`、kills 2 / blocked 2（kill_timeout 2）、some 14.4，`lmkd=None` 快照 None、四键 0、some 45.0 / full 24.0）、CT（`kill_timeout_ms [0, 1000, 2000]` → kills `[2, 2, 1]`、blocked `[0, 2, 3]`、some `[6.4, 14.4, 36.0]`、full `[0.0, 4.8, 12.0]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.0})` 顺序 `[0 行 1.0, 2000 行 1.0, 1000 行 1.666667]`）、CU（2×2：kills `[2, 2, 1, 1]`、blocked `[0, 2, 3, 3]`、kill_timeout `[0, 2, 0, 2]`、no_victim `[0, 0, 3, 1]`、`marginal("link.lmkd.min_adj", "lmkd_kills") = {800: 2.0, 850: 1.0}`、5 指标前沿 `[(800,0), (850,0)]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.5})` 顺序 `[1.0, 1.5, 1.5, 2.0]`）、CV（CN 底座 `kill_heaviest [True, False]` → kills `[1, 3]`、free_floor `[400, 600]`、some `[6.0, 0.96]`、默认前沿只留 True 行、`pareto(("lmkd_kills", "sys_psi_some_avg10"))` 两行都在）、CW（CN 底座 `min_adj [800, 900, 950]` → kills `[1, 1, 0]`、950 行 `no_victim 1 / under_min_peak 300 / free_floor 0 / some 15.0`，5 轴顺序 `min_adj → kill_timeout_ms → kill_heaviest`）、CX（空轴 / `lmkd=None` 扫 LMKD 轴 / 非法取值 / `max_points=6` 8 点 / `min_adj [0, 1000]` 边界：0 与 800 同口径、1000 全 `no_victim` some 45.0 / full 24.0））

23. 整机联动 what-if 的点级 / 代价-收益的行级怎么把 LMKD 击杀明细（杀了哪些 pid、每个阻断原因几次、每次击杀记录）带出来，又不破坏 `pareto / score` 的标量口径？（答：见 knowledge/04 4.17 / 走查 CY ~ DE：扁平化 `summary` 与 `_row_summary` 仍只放标量（`lmkd_kills / lmkd_blocked_steps / lmkd_blocked_reason_counts.kill_timeout / .no_victim`），`lmkd_killed_pids` / `lmkd_blocked_reason_counts`（原字典、只含出现过的原因不补 0）/ `lmkd_kill_records`（`GlobalLinkKill` 元组，按步序 + 击杀序）作为**带默认值的非标量明细字段**加在 `MemcgGlobalWhatIfPoint` 与 `MemcgGlobalCostBenefitRow` 末尾（`LMKD_DETAIL_KEYS`），`lmkd=None` 或没杀没被挡时恒 `()` / `{}` / `()`；查询走 `MemcgGlobalWhatIfResult.killed_pids / blocked_reason_counts（dict 副本）/ kill_records`（都委托 `find(params)`，报错同 `find`：未知轴 / 无匹配 `KeyError` / 多匹配提示补全其余轴）与两层的 `detail_rows()`（what-if 行 = 点参数 + `lmkd_kills` + 3 明细键 = 5 键；代价-收益行 = 11 个参数快照 + `lmkd_kills / lmkd_blocked_steps` + 3 明细键 = 16 键，全副本），`kill_record_dict` 固定键序 `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`；明细字段当指标会报错（`未知指标 'lmkd_killed_pids'…` / `未知的 MemcgGlobalCostBenefitRow 指标 'lmkd_killed_pids'`）。走查：CY（`min_adj [800, 850]` → pids `[(101, 102), (101,)]`、原字典 `[{"kill_timeout": 2}, {"kill_timeout": 2, "no_victim": 1}]`、记录 ts `[0, 1000]` / `[0]`）、CZ（CN 底座 heaviest True 1 条 h(303) 释放 400 / False 3 条 301 → 302 → 303 释放 100 / 100 / 400）、DA（`kill_timeout_ms [0, 1000, 2000]` → 记录 ts `[0, 0]` / `[0, 1000]` / `[0]`）、DB（`detail_rows()` 行键固定 / 与 `rows(metrics)` 互补 / 副本隔离）、DC（代价-收益 3 行镜像点级明细、`report.detail_rows()` 16 键、默认前沿 `[0 行]` / `score` `[1.0, 1.0, 1.666667]` 不变）、DD（`lmkd=None` 零值基线：pids `()` / `{}` / `()`、free_floor 0 / under_min_steps 3 / under_min_peak 200 / some 45.0 / full 24.0；旧 16 位置参数默认值、`default_factory` 互不共享）、DE（明细 `values` 报未知指标、`{}` 匹配到 2 个点、未知轴 / `KeyError`、`lmkd=None` 扫轴守卫、`kill_heaviest=1` 报 bool））

24. 整机联动 what-if 网格 / 代价-收益扫描跑完多个点以后，怎么回答「哪个 pid 几乎每个点都被杀」「每个 step 时间点一共杀了几刀、总共释放多少」而不用人肉累加 `detail_rows()`？两张跨点视图分别聚合什么、为什么 `pids` 要去重而 `kills` 不去重、为什么说 `kills` 等于「杀过它的网格点数」？（答：见 knowledge/04 4.18 / 走查 DF ~ DK：7.32 的明细是逐点 / 逐行展开的，7.33 新增两个模块级纯函数 `aggregate_kills_by_pid(point_kills)` / `aggregate_kill_timeline(point_kills)`（入参是「每点一个击杀序列」的任意可迭代对象）与两层对象的方法：`MemcgGlobalWhatIfResult.kills_by_pid / kill_timeline`、`MemcgGlobalCostBenefitReport.kills_by_pid / kill_timeline`（取自 `rows[*].lmkd_kill_records`，与 `grid` 同名视图逐字段一致）。按 pid 视图 `pid → {pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms}`（键序 `KILLS_BY_PID_KEYS`，外层按**首次被杀的先后**插入，不看 pid 升序——走查 DH 键序 `[303, 301, 302]`）；时间轴按 `ts_ms` 升序 `[{ts_ms, kills, freed_kb_total, pids, points}]`（键序 `KILL_TIMELINE_KEYS`），`kills` / `freed_kb_total` 是该 ts 上跨全部点的合计，`pids` 去重保序（走查 DF：ts 0 上 101 被 800 / 850 两个点各杀一次 → `kills 2`、`points 2`、`pids (101,)` 只列一次），`points` 是该 ts 上有击杀的网格点数（同一步连杀多刀只算 1 点——走查 DH False 点连杀 3 刀仍只贡献 1 个点）。因为 `MemcgMember.killed` 之后同一网格点内不会再被 `lmkd.select_victim` 选中，所以同一 pid 在每个点至多被杀一次 → 跨点 `kills` 就是「杀过它的网格点数」（走查 DG：102 `kills 2` 对应点 0 与点 1）；`ts_ms` 是长度 = `kills` 的时间戳元组、保留跨点重复（走查 DG：102 `(0, 1000)` 分别来自冷却 0 同步连杀与冷却 1000 跨步杀）。不变量：`Σ kills_by_pid[*].kills == Σ 点 lmkd_kills == Σ kill_timeline[*].kills`（走查 DF 3 / DG 5 / DH 4）、两边 `freed_kb_total` 合计相等；`lmkd=None` 或没有击杀 → `{}` / `[]`（走查 DJ）；返回结构每次都是全新对象（副本隔离，走查 DK）；不改 `summary` / `_row_summary` / `pareto / score` 的标量口径，也不进 `values`）

25. 整机联动 what-if 网格跑完多个点后，想「只看 `min_adj=800` 的那几个点」再聚合杀 pid，或者想知道「101 是在哪几档冷却下被杀的 / ts 0 的每一刀是哪个参数组合杀的」，7.33 的跨点视图缺什么、7.34 怎么补？（答：见 knowledge/04 4.19 / 走查 DL ~ DQ：7.33 的两张跨点视图只有整张网格的合计维度——没有按参数过滤的子网格视图、`kills_by_pid()` 不记哪些点被杀、`kill_timeline()` 跨点合并后 `pids` 去重丢掉「哪个点杀的」。7.34 新增 `MemcgGlobalWhatIfResult.subset(criteria=None, **kwargs)`（实现是模块级纯函数 `select_subgrid(points, axis_names, axis_values, criteria)`）：按轴取值过滤，返回**新的** `MemcgGlobalWhatIfResult`——`axis_names` 原样保留（不删轴）、`axis_values` 收窄为该轴在子网格里实际出现过的取值（仍按原顺序，被过滤的轴只剩选中的 1 个取值）、`points` 保持原顺序并复用不可变点对象；轴名先经 `canonical_global_axis_name` 归一，关键字形式写成 `subset(**{"link.lmkd.min_adj": 800})`（轴名带点号）；空条件 → `subset 至少需要一个轴条件`，轴不属于本网格 → `未知轴 ...（本网格的轴: ...）`，取值越界 → `轴 '...' 的取值 ... 不在本网格里（可选: [...])`，过滤后为空 → `按条件 {...} 过滤后没有任何点`。子网格上 `find / values / best / marginal / pivot / pivot_n / pareto / score / rows` 与 7.32 / 7.33 的点级 / 跨点视图全部照常可用（走查 DL：CP 2×2 网格 `min_adj=800` → 2 点、`values("lmkd_kills") == [2, 2]`、`marginal(min_adj, kills) == {800: 2.0}`、101 `{kills 2, freed 200, ts (0, 0)}`、102 `{kills 2, freed 200, ts (0, 1000)}`、时间轴 `[(0, 3, 300, (101, 102), 2), (1000, 1, 100, (102,), 1)]`；`subset(min_adj=850, kill_timeout_ms=1000)` → 1 点只杀 101；链式 `(800)` 再 `(0)` → 一步连杀 2 刀）。代价-收益报告同名 `MemcgGlobalCostBenefitReport.subset(*, low_kb=None, ... , lmkd_kill_heaviest=None)`：`None` = 不限制（`False` / `0` 算给了），11 个字段经 `REPORT_FIELD_AXES`（`group_compressibility` 按 `compressibility_group` 拼 `group.<组名>.compressibility`）映射成网格轴名后委托 `grid.subset()`，返回 `replace` 出的新报告（`rows` 同步过滤、`grid` = 子网格、轴元组属性收窄、未扫轴仍空元组）；没扫的轴 → `本次扫描没有扫轴 '...'（已扫轴: ...）`，没指定组却过滤 `group_compressibility` → `group_compressibility 过滤需要本次扫描指定了 compressibility_group`（走查 DO / DP）。按点归属用 `kill_attribution()`：两层各一份，按点 / 行顺序 + 击杀顺序摊平为 `{**点参数, **kill_record_dict(kill)}`（what-if 行键序 = 点轴参数 → `KILL_RECORD_KEYS = (ts_ms, group, pid, name, oom_score_adj, freed_kb, reason)`；报告行 = 11 个行参数快照 → 7 个击杀键），没有击杀 → `[]`（走查 DN / DQ：DF 3 行、CN 底座 4 行、DI 报告 5 行；101 在 `min_adj` 的 `[800, 850]` 都被杀、在 `kill_timeout_ms` 的 `[0, 1000, 2000]` 都被杀；报告归属与 `grid.kill_attribution()` 7 个击杀键逐行一致）。不改 `summary / _row_summary / GLOBAL_SUMMARY_KEYS / PARETO_METRICS / OPTIONAL_AXES / detail_rows()` 的既有口径，不加轴）

26. 整机联动 what-if 网格 / 代价-收益扫描跑完多个点以后，怎么回答「这张网格里 LMKD 兜底主要被哪种原因挡住（冷却 `kill_timeout` 还是没候选 `no_victim`）、各占几成、最多一个点被挡几步、哪些参数组合被它挡了」而不用人肉加总 `detail_rows()`？（答：见 knowledge/04 4.20 / 走查 DR ~ DW：7.32 的 `lmkd_blocked_reason_counts` 是逐点 / 逐行的原字典，7.33 / 7.34 的跨点视图只覆盖击杀。7.35 新增模块级纯函数 `aggregate_blocked_reasons(point_blocked)`（入参是「每点一个 原因 → 次数 映射」的任意可迭代对象；次数 <= 0 的条目忽略）与两层对象的方法：`MemcgGlobalWhatIfResult.blocked_reasons() / blocked_reason_attribution()` 取自 `points[*].lmkd_blocked_reason_counts`，`MemcgGlobalCostBenefitReport.blocked_reasons() / blocked_reason_attribution()` 取自 `rows[*].lmkd_blocked_reason_counts`（与 `grid` 同名视图逐字段一致，行 ↔ 点 1:1）。按原因汇总 `blocked_reasons()` 返回 `原因 → {reason, steps, points, max_per_point, share}`（键序 `BLOCKED_BY_REASON_KEYS`；外层按**首次出现**先后插入，不按字典序也不按 `LMKD_BLOCKED_REASONS` 固定顺序——走查 DW 的 `[{"no_victim": 1, "kill_timeout": 2}]` 键序是 `["no_victim", "kill_timeout"]`、走查 DL 风格的 scale 子网格 `subset(min_adj=850)` 外层键序是 `["no_victim", "kill_timeout"]`）；`steps` = 跨点累计被挡次数、`points` = 出现过该原因的网格点数、`max_per_point` = 单点最大次数、`share` = `round(steps / 全部原因 steps 之和, 6)`（走查 DS：`min_adj [750, 800, 850]` → kill_timeout 6 步 3 点 share 0.857143、no_victim 1 步 1 点 share 0.142857；走查 DR：CP 2×2 网格两种原因各 4 步、share 0.5 / 0.5）。按原因归属 `blocked_reason_attribution()` 逐条（点 / 行 × 原因）摊平为 `{**点参数, "reason", "blocked_steps"}`（键序 = 点轴参数 → `BLOCKED_REASON_ROW_KEYS`；顺序 = 点序 + 点内原因首次出现顺序，只出次数 > 0 的原因；报告行 = 11 个行参数快照 → 2 个归属键）；没有任何阻断 → `{}` / `[]`（走查 DT：CN 底座 heaviest 两档 1 杀 vs 3 连杀都补满 min → 零阻断；走查 DV：`lmkd=None` 报告同样空）。不变量：`Σ 条目 steps == Σ 点 lmkd_blocked_steps == Σ 扁平两列（kill_timeout + no_victim）`、`Σ 条目 points == 归属行数`；子网格 / 子报告上照常可用（走查 DS：`subset(min_adj=850)` → share 2/3、1/3；走查 DU：DI 3 行报告 `subset(lmkd_kill_timeout_ms=0)` → `{}` / `[]`、`subset(2000)` → 3 步 1 点 share 1.0）；不改 `summary / _row_summary / GLOBAL_SUMMARY_KEYS / PARETO_METRICS / OPTIONAL_AXES / detail_rows()` 的既有口径，不加轴）

27. 整机联动 what-if 网格 / 代价-收益扫描跑完多个点以后，想把 5 张跨点视图（击杀按 pid / 击杀时间轴 / 击杀归属 / 阻断原因 / 阻断归属）直接落盘给表格或 CI artifact 做复盘，JSON / CSV 里的 `tuple`（`ts_ms` / `pids`）、`bool`、`None`、`float` 怎么统一编码？7.36 怎么补？（答：见 knowledge/04 4.21 / 走查 DX ~ EC：新增独立只读导出层 `sysperf/memcg_global_export.py`（纯标准库 `json / csv / io`，不 import whatif），`VIEW_KINDS` 5 张视图 == 两层对象的同名方法名、`EXPORT_FORMATS = ("json", "csv")`、`LIST_JOIN = "|"`、5 组列常量与 whatif 的 `*_KEYS` 逐项相等。`view_records(kind, view)` 把视图规范成记录列表：映射类视图（`kills_by_pid / blocked_reasons`）按键序常量重建记录、`kill_timeline` 按列常量重建、两张归属明细保留行内原键序（点 / 行参数在前、归属键在后），`tuple → list`、`None / bool / int / float / str` 保留原生；`encode_cell` 决定 CSV 单元格：`None → ""`、`bool → true / false`（先于 int 判断）、`tuple / list` 逐元素编码后用 `|` 连接（`ts_ms (0, 0, 1000)` → `0|0|1000`、`pids (101, 102)` → `101|102`，空元组 `""`）、其余 `str()`（`1.0` → `"1.0"`）；`export_json` 默认 `indent=2`、`ensure_ascii=False`、末尾 `\n`、空视图 `"[]\n"`、`indent=None` 单行；`export_csv` 用 `csv.writer(io.StringIO(), lineterminator="\n")` 写首行表头 + 每记录一行（最少引号、无 `\r`、缺列补空），固定口径视图表头直接回常量列、归属明细按记录键首次出现顺序求并集、空明细回退归属尾键（7 / 2 列）；`view_columns` 推导表头。结果对象层：`result_view(result, kind)`（`getattr`，缺方法报 `<TypeName> 不支持视图 'kind'`）、`export_result_view`、`export_all_views`（键序 = `VIEW_KINDS`），`MemcgGlobalWhatIfResult.export(kind, *, fmt="json", indent=2)` 与 `MemcgGlobalCostBenefitReport.export(...)` 一行委托。走查 DX（DF 网格 5 视图 JSON：101 `ts_ms [0, 0]`、102 `[1000]`、时间轴 `pids [101]`、击杀归属 3 行、kill_timeout `{4, 2, 2, 0.8}` + no_victim `{1, 1, 1, 0.2}`）、DY（5 视图 CSV 精确文本：`101,v1,app,900,2,200,0|0`、归属表头 = 点参数 + 归属尾键）、DZ（CN 底座 bool 列 JSON 原生 / CSV 小写 `true/false`，无阻断 `"[]\n"` 与仅表头；`lmkd=None` 5 视图全空）、EA（DI 3 行报告：击杀归属 5 行 18 键、阻断归属 2 行 13 键、首条 CSV `500,true,0.0,0.0,,,,,800,0,true,0,app,101,v1,900,100,lmkd_under_min` 含 None → 空串与 `0.0` float）、EB（`view_records` 类型错 / 缺键 / `indent=True` / 未知格式 `未知导出格式 'yaml'（可选: 'json', 'csv'）` 报错、`view_columns` 并集 `("a", "reason", "blocked_steps", "b")`、含逗号单元格 `"a,b"` 由 `csv.writer` 加引号、生成器入参、只读快照）、EC（子网格 `subset(min_adj=850)` / 子报告 `subset(timeout=1000)` / `subset(timeout=0)` 阻断空视图 / `lmkd=None` 报告 `subset(low_kb=500)` 全空）。不改 5 张视图、`summary / _row_summary / GLOBAL_SUMMARY_KEYS / PARETO_METRICS / OPTIONAL_AXES / detail_rows()`，也不写文件）
28. 整机联动 what-if 网格 / 代价-收益扫描跑完以后，`subset()` 只能「轴 → 单个取值」等值过滤，想「只看 `min_adj` 取 800 或 900 的几档」「`kill_timeout_ms` 在 0 ~ 500 之间（含端点 / 不含端点）」「`min_adj >= 850`」「先切 `min_adj ∈ {800, 900}` 再在子网格里切 `timeout ∈ [0, 1000)`」怎么表达？多取值容器、`range`、区间与标量在 bool 轴上边界怎么划？7.37 怎么补？（答：见 knowledge/04 4.22 / 走查 ED ~ EJ：新增纯标准库只读层 `sysperf/memcg_global_slice.py`——`AxisWindow(lo=None, hi=None, lo_inclusive=True, hi_inclusive=True)` 显式区间（默认两端闭、`None` 不设界、只匹配非 bool 数值，构造期 7 类校验：flags 必须 bool / 至少给一端 / 边界数值或 None / `lo <= hi` / `lo == hi` 至少一端开区间报空区间）、`spec_matches(spec, value)` 单值谓词（`AxisWindow → contains`、`range` 与非 bool 数值成员、`list/tuple/set/frozenset` 成员、dict 等映射报不支持、其余标量 `==`）、`slice_points(points, axis_names, axis_values, criteria, *, canonicalize=None)`（轴名可选取归一、逐轴校验（标量越界 / 空多取值 / 成员越界 / range·区间无匹配 / dict 条件不支持）、多轴 AND、保留点保序复用、`narrowed_axis_values` 不删轴且按原 `axis_values` 顺序收窄、过滤后为空 / 空条件 / 非映射各有报错）；`MemcgGlobalWhatIfResult.slice_grid(criteria=None, **kwargs)` 与 `MemcgGlobalCostBenefitReport.slice_grid(criteria=None, **kwargs)`（11 个 `REPORT_SLICE_FIELDS` 行字段经 `REPORT_FIELD_AXES` / `group_compressibility_axis` 映射网格轴，`rows` 经 `spec_matches` 过滤复用行对象、`grid` = 子网格、轴元组收窄；`group_compressibility` 缺组报错、未扫轴报 `本次扫描没有扫轴`）把 4.19 的 `subset` 等值切片推广为 4 种写法：标量等值、多取值集合（条件顺序无关、收窄按原轴序）、`range` 半开区间（含负步长）、`AxisWindow` 区间（含单边 / 开界 / 空档 / 闭点 / 浮点边界 / 两轴 AND）；bool 轴（如 `link.lmkd.kill_heaviest`）只认标量等值与多取值，`AxisWindow` / `range` 因「只匹配非 bool 数值」报 `没有匹配任何取值`；单值标量条件与 `subset` 同语义（走查 ED `[900, 800]` 6 点收窄 `(800, 900)`、两轴 4 点、单值 == `subset`；EE 开界 / 空档 `(810, 860) → (850,)`；EF 负步长 `range(900, 799, -100) → (800, 900)`；EG 三层链式 C 2 点且 `export / kills_by_pid / kill_timeline / subset` 照常；EH 文案与 `AxisWindow` 7 类构造校验；EI 纯函数 `canonicalize=str.upper` 与非笛卡尔点集 `按条件 {a=2} 过滤后没有任何点`；EJ DI 3 行报告 `[0, 2000]` 2 行复用 `rows[0]/rows[2]`、单值 == `subset`、CN `kill_heaviest` `[False]` 1 点 == `subset`、`AxisWindow(0, 1)` / `range(0, 2)` 报错）。

29. 整机联动 what-if 网格 / 代价-收益扫描跑完以后，「冷却挡杀（`kill_timeout`）主要落在 `min_adj` 的哪一档、`kill_timeout_ms` 的哪一列？把 `min_adj` 从 850 降到 800 会不会把 `no_victim` 压到 0？」——想把阻断原因按「原因（行）× 参数轴取值（列）」排成一张透视表、每列没有阻断时补 0，而且两轴 / 子网格上还能对上 `blocked_reasons()` 和 `blocked_reason_attribution()`，7.38 怎么补？（答：见 knowledge/04 4.23 / 走查 EK ~ EP：新增纯标准库只读层 `sysperf/memcg_global_reason_pivot.py`（只 import `whatif_query.require_axis`，不 import whatif）——`pivot_blocked_reasons(points, axis_names, axis_values, axes, *, canonicalize, reason_counts=None)` 返回 `原因 → {轴取值元组 → 阻断次数合计}`：外层原因键只含出现过的原因、按首次出现先后（与 `blocked_reasons()` 键序一致），内层列按 `axes` 给定顺序做 `itertools.product`（第 1 个轴最外层、每轴按 `axis_values` 顺序），每个原因对每一列都有一格（无阻断补 0），单元格 = 该列所有点该原因次数合计（`int`），不在 `axis_values` 展开列里的点整点跳过，无阻断 `{}`，只读且每次新建嵌套字典；校验 `axes` 单个字符串 / bytes / 映射 / 空序列 / 未知轴（`require_axis` 的 `未知轴 '...'（本网格的轴: ...）`）/ 无法解析轴（`parse_global_axis` 自己抛）/ 归一后重复（`blocked_reason_pivot 需要 N 个不同的轴（'...' 重复）`）。两层方法：`MemcgGlobalWhatIfResult.blocked_reason_pivot(axes)`（`canonical_global_axis_name` 归一，子网格上列只含子网格 `axis_values`）与 `MemcgGlobalCostBenefitReport.blocked_reason_pivot(axes)`（委托 `self.grid.blocked_reason_pivot(axes)`，轴名用 `report.axis_names`，与 `report.blocked_reasons()` 对账：每原因各列之和 == `steps`）。走查 EK（CP 2×2：`[min_adj]` → kt `{800: 2, 850: 2}` / nv `{800: 0, 850: 4}`、两轴 4 列 `0/2/0/2` 与 `0/0/3/1`、轴序颠倒转置）、EL（CM 单轴 `750/800/850` → kt `2/2/2` / nv `0/0/1`；`subset(850)` / `slice_grid([750,850])` 列收窄；`[750]` 只出 kt）、EM（CN bool 轴 / `lmkd=None` → `{}`）、EN（DI 3 行报告：timeout `0/2/3`、low / protect 单列 `5`、两轴三轴、`subset(1000)` → 2、`slice_grid([0,2000])` → 0/3）、EO（报错文案）、EP（纯函数假点 / `canonicalize=str.upper` / 自定义 `reason_counts` / count<=0 / 稀疏补 0 / 不可展开点跳过）；测试 `tests/test_memcg_global_reason_pivot.py` 6 例（pytest 602 → 608），基准 `benchmarks/bench_memcg_global_reason_pivot.py` 三项（whatif 150 轮 × 4 次 / 24 列、scale 100 轮 × 4 次 / 50 列、report 120 轮 × 4 次 / 11 列，预算各 3 000 ms，`BENCH MEMCG_GLOBAL_REASON_PIVOT ALL PASS`）。）
30. 整机联动 what-if 网格 / 代价-收益扫描跑完以后，7.38 的 `blocked_reason_pivot(axes)` 返回的透视表（`原因 → {轴取值元组: 计数}`）键是元组、值是嵌套字典，直接 `json.dumps` 会报 `TypeError`；想把它和 5 张跨点视图一样交给表格 / CI artifact / 排障复盘，怎么导出成 JSON / CSV 又不改透视口径？（答：见 knowledge/04 4.24 / 走查 EQ ~ EV：`memcg_global_export.py` 的 `pivot_records(axes, pivot)` 把透视表按「原因插入序 × 行内插入序」摊平成 `{"reason": 原因, <轴名>: 取值, ..., "count": 计数}` 记录（键序 `reason → 轴... → count`、元组取值经 `_json_ready` → list、每原因每列一条含 0）；`pivot_columns(axes)` 给表头 `("reason", *axes, "count")`；`export_pivot_json` 输出记录数组（`ensure_ascii=False`、末尾 `\n`、空表 `"[]\n"`、`indent=None` 紧凑）、`export_pivot_csv` 输出表头 + 每记录一行（复用 `encode_cell`：`bool → true|false`、tuple → `|` 连接、`None → ""`、含逗号 / 引号加引号，空表只剩表头）、`export_pivot` 先校验 `fmt`（csv 忽略 `indent`）；结果对象 `export_blocked_reason_pivot(axes, *, fmt="json", indent=2)` 先调 `blocked_reason_pivot` 复用 7.38 的 axes 校验与文案、再按 `canonical_global_axis_name` 规范轴名做表头（报告委托 `self.grid`）；子网格 / 子报告只含子网格的列与阻断；`VIEW_KINDS` 与 5 视图 `export(kind)` 不变。）
31. 整机联动 what-if 网格 / 代价-收益扫描跑完以后，7.38 的 `blocked_reason_pivot(axes)` 透视只按阻断次数计数；想按「被挡点数」（同一列里出现过该原因的点数）或「列内占比」看，7.40 的 `metric` 三种口径（`steps` / `points` / `share`）分别怎么算、默认与校验顺序是什么？透视的 `share` 与 `blocked_reasons()[原因]["share"]` 有什么区别？导出占比浮点时为什么需要 `allow_float`，默认行为变了吗（`1.0` 在默认下报什么）？ （答：见 knowledge/04 4.25 / 走查 EW ~ FD：`memcg_global_reason_pivot.PIVOT_METRICS = ("steps", "points", "share")`，`pivot_blocked_reasons(..., metric="steps")` 三种口径外层原因键（首次出现顺序）与内层列键（`axes` 顺序的 product、每列补 0）一致：`steps` 该列该原因阻断次数合计（int，默认，与 7.38 逐字段一致）、`points` 该列出现过该原因（次数 > 0）的网格点数（int，同列每点最多计 1）、`share` 列内占比 `round(该原因该列阻断次数 / 该列全部原因阻断次数合计, 6)`（float，列合计 0 恒 0.0、非零列各原因和 ≈ 1.0）；透视的 `share` 是**列内**各列各自归一，区别于 `blocked_reasons()[原因]["share"]`（全网格占比 = 该原因 steps / 全网格被挡步数）。口径先于 `axes` 校验，未知口径报 `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`；两层 `blocked_reason_pivot(axes, *, metric="steps")` / `export_blocked_reason_pivot(axes, *, metric="steps", fmt="json", indent=2)` 透传口径（报告委托 `self.grid`）。导出占比浮点需要 `allow_float=True`：导出层 `pivot_records / export_pivot_json / export_pivot_csv / export_pivot` 新增关键字 `allow_float`（默认 `False`，非 bool 报 `allow_float 必须是 bool，得到 ...`），默认仍只收非负整数、`1.0` 报 `透视表计数必须是非负整数，得到 1.0`（旧行为逐字不变）；`metric="share"` 传 `allow_float=(metric == "share")` 放行非负 int / float（非法 `透视表占比必须是非负数值，得到 ...`），记录保留原类型、CSV 用 `str(float)` 输出 `0.666667 / 0.0 / 1.0`。走查 EW（CP 2×2：points `kt {0,1,0,1}` / `nv {0,0,1,1}`、share `kt {0.0,1.0,0.0,0.666667}` / `nv {0.0,0.0,1.0,0.333333}`）、EX（CM 单轴与子网格收窄）、EY（无阻断 `{}` / `"[]\n"` / 仅表头）、EZ（DI 报告 points `{0,1,1}` / share `{0.0,1.0,1.0}`）、FA ~ FC（导出文本 / 校验与 `allow_float`）、FD（纯函数三口径与列内占比）。测试 `tests/test_memcg_global_pivot_metrics.py` 8 例（pytest 614 → 622），基准 `benchmarks/bench_memcg_global_pivot_metrics.py` 三项 150 / 100 / 120 轮，预算各 3 000 ms，`BENCH MEMCG_GLOBAL_PIVOT_METRICS ALL PASS`。）
32. 整机联动 what-if 网格 / 代价-收益扫描跑完以后，想「只看 LMKD 兜底真的杀了进程的点（`lmkd_kills >= 1`）」「只看缺口 ≥ 2 步的点再看它们的阻断原因透视」「只看 `first_under_min_step` 为 `None`（全程没掉到 min 以下）的点」，7.34 ~ 7.40 的 `subset / slice_grid` 只支持轴 / 行字段取值，怎么按派生指标过滤又不改旧行为？`None` 与 `bool` 指标、类型不可比较的阈值、多条条件怎么算？7.41 怎么补？（答：见 knowledge/04 4.26 / 走查 FE ~ FJ：新增纯标准库只读层 `sysperf/memcg_global_filter.py`——`FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`（顺序即报错可选列表）、frozen `MetricWhere(metric, op, value)`（构造期校验：指标名非空 `str` → `op` 合法 → 阈值非 `NaN` → `None` 阈值只配 `== / !=` → `bool` 阈值只配 `== / !=`）、`normalize_where`（`None / [] / () / 空迭代器 → ()`、单 `MetricWhere`、映射 `{"metric","op","value"}` 键恰好 3 个、三元组 `(metric, op, value)` / 等长 list、任意可迭代序列逐项归一并保序幂等，其余报 `指标条件 ... 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或 {"metric","op","value"} 映射）` / `指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]` / `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`）、`describe_where`（`m op v 且 ...`，空 `（空）`）、`metric_matches`（`None` 只认 `== / !=`，大小比较报 `指标 '...' 在该点为 None，只支持 == / !=，不能用 '>='`；`bool` 只与 `bool` 比且只认 `== / !=`，一侧非 bool 报 `指标 '...' 的取值 True 是 bool，不能与 1 比较` / `指标 '...' 的阈值 True 是 bool，但取值 2 不是 bool`；其余按运算符比较，`TypeError` 包成 `指标 '...' 的取值 2 与阈值 'a' 无法比较（>=）`；`NaN` 按 Python 语义）、`filter_by_metrics(points, where, *, metric_getter)`（AND、保序复用对象、某条失败则不再对该点求后续条件的值——短路、返回元组、不改入参、空条件全部保留不求值）、`narrow_axis_values(axis_names, axis_values, points)`（不删轴、按原 `axis_values` 顺序只留出现过的取值、未出现轴 `()`、返回新字典）。两层方法：`MemcgGlobalWhatIfResult.filter_grid(where=None, *, criteria=None, **kwargs)`（`criteria` / 关键字轴条件先走 `subset()`——轴条件先于指标条件校验；只给轴条件等价 `subset()` 返回新对象；两者都没给报 `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；指标名同 `values()` 含 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 点号键与 `first_under_min_step`，未知指标报 `未知指标 '...'（可用扁平化 summary 字段、first_under_min_step）`；空结果报 `按指标条件 ... 过滤后没有任何点（当前子网格共 N 个点）`；返回新 `MemcgGlobalWhatIfResult`，`axis_names` 保留、`axis_values` 收窄、点复用保序）与 `MemcgGlobalCostBenefitReport.filter_grid(where=None, *, criteria=None, **kwargs)`（行字段条件先走 `slice_grid()`；指标名 = `_row_summary` 21 键，`first_under_min_step` 与明细字段报 `未知的 MemcgGlobalCostBenefitRow 指标 '...'`；逐行 `_row_view → _view_metric → metric_matches` 短路；空结果报 `按指标条件 ... 过滤后没有任何行（当前子报告共 N 行）`；`replace` 新报告：`rows` 复用保序、`grid` 子网格点与行 1:1 复用、轴元组属性收窄、`compressibility_group` 不变）。走查 FE（CP 2×2 六运算符 / 四种写法等价 / 点复用 / 多条件 AND / `first_under_min_step == None` 与 `!= None` / `no_victim >= 1`）、FF（`criteria` 与关键字 / 只给轴条件等价 `subset` / 子网格再过滤 / 过滤后 `find / pivot / export` 照常 / 链式 == 多条件 / 报错优先级）、FG（`None` / `bool` / 未知指标 / `lmkd=None` 基线）、FH（pure 层逐条文案）、FI（DI 3 行报告 `kills >= 2` → timeout 0 / 1000，`lmkd_blocked_kill_timeout >= 3` → 2000 行，子报告 `kills_by_pid / blocked_reasons / kill_timeline / export_blocked_reason_pivot` 照常）、FJ（双空 / 非法 where / 报错不改原结果）。测试 `tests/test_memcg_global_metric_filter.py` 6 例（pytest 622 → 628），基准 `benchmarks/bench_memcg_global_metric_filter.py` 三项（300 / 120 / 150 轮 × 每轮 4 次调用，预算各 3 000 ms，`BENCH MEMCG_GLOBAL_METRIC_FILTER ALL PASS`）。）

33. `filter_grid` 7.41 只挂在整机联动两层（`MemcgGlobalWhatIfResult` / `MemcgGlobalCostBenefitReport`），其余四个结果类（`lmkd_whatif.WhatIfResult`、`memcg_whatif.MemcgWhatIfResult`、`cost_benefit.CostBenefitReport`、`memcg_cost_benefit.MemcgCostBenefitReport`）怎么复用同一套派生指标过滤？它们没有 `subset / slice_grid`，空 `where` 的报错文案、指标名口径、返回对象与轴收窄各是什么？（答：见 knowledge/04 4.27 / 走查 FK ~ FQ：`memcg_global_filter` 新增 `FILTER_GRID_NO_CONDITIONS = "filter_grid 至少需要一个指标条件（where）"` 与 `check_filter_where(where)`（`normalize_where` 为空即抛、否则返回 `MetricWhere` 元组），四类各加 `filter_grid(where=None)` 并导出同一 `MetricWhere`；实现都是 `check_filter_where` → `filter_by_metrics`（AND、短路、保序）→ 空结果报「没有任何点 / 行（当前网格 / 报告共 N 个）」→ `narrow_axis_values` → 返回同类型新对象（点 / 行逐 id 复用、`axis_names` 不删轴、`axis_values` 收窄）；指标名：lmkd what-if 用 `metric_value`（summary 字段 + `first_kill_step / kill_steps`）、memcg what-if 用扁平化 summary + `first_oom_kill_step / oom_kill_steps`、`cost_benefit` 用 `_row_metric`（行数值字段 / 属性，字符串字段报 `不是数值`）、`memcg_cost_benefit` 用 `_row_summary` 20 键；报告侧另把 `REPORT_FIELD_AXES`（CB 17 条 / Memcg CB 6 条）轴元组与模板拼出的 `high_kb` 一起收窄，`group` 等其余属性不变）

34. 7.41 / 7.42 的 `filter_grid` 只能把多个指标条件做平铺 AND（「且」），想表达「要么真的杀了进程（`kills >= 1`）、要么回压被触发过（`backpressure_steps >= 1`）」「只看**不满足** `kills >= 1` 的点」「`(A 且 非 B) 或 C`」这类布尔组合与嵌套表达式怎么写？节点（`MetricNot / MetricAll / MetricAny`）、映射（`{"all": [...]}` / `{"any": [...]}` / `{"not": ...}`）与序列（隐式 AND）三种写法归一成什么树、哪些边界在构造期就报错、为什么构造 `MetricNot` 时不消双重取反而只在归一化时消、`describe_filter` 与 `describe_where` 的输出怎么对齐、`filter_by_metrics` 的短路顺序怎么保证？（答：见 knowledge/04 4.28 / 走查 FR ~ FW：`memcg_global_filter` 新增 `FILTER_LOGIC_KEYS = ("all", "any", "not")` 与 `FILTER_MAX_DEPTH = 32`，三个 frozen 节点 `MetricNot(child)` / `MetricAll(children)` / `MetricAny(children)` 构造期归一孩子并校验（空 / 非序列 / 孩子为空 / 多逻辑键各有报错），`MetricAll / MetricAny` 按同类型展平；`MetricNot.__post_init__` 只归一孩子、不做双重取反消去（保留嵌套结构，`MetricNot(MetricNot(x)).child == MetricNot(x)`），消去只发生在 `normalize_filter` / `_normalize_not`（偶数层 → 内层节点、奇数层 → 一层 `MetricNot`）；`normalize_filter(where)` 幂等、空 → `None`、节点原样、映射 `{all|any|not}`、三元组、序列 = 隐式 AND（单元素返回自身、多元素 `MetricAll`）、原始写法递归超过 32 层报 `指标条件嵌套超过最大深度 32`，平铺报错文案与 `normalize_where` 逐字一致；`check_filter_expr` 空 → `FILTER_GRID_NO_CONDITIONS`，`describe_filter` 先归一再格式化（` 且 ` / ` 或 ` / `非(...)`、复合孩子加括号、空 `（空）`，平铺输出与 `describe_where` 逐字符一致）；`filter_by_metrics` 改走 `_eval_node`：AND 遇假、OR 遇真按孩子顺序短路（FR 合成 3 点的嵌套调用序 `[(1,'k'),(1,'s'),(2,'k'),(2,'n'),(2,'s'),(3,'k'),(3,'s')]`），空条件直接返回 `tuple(points)` 不求值；六个 what-if / 代价-收益结果类 `filter_grid` 全部改走 `check_filter_expr` + `filter_by_metrics` + `describe_filter`，均导出同一组节点对象，走查 FS / FT / FU / FV / FW 覆盖走查 D / O / P / G / Q 上的 OR / NOT / 双重取反 / 嵌套组合与空结果文案）。

35. 7.41 ~ 7.43 的 `filter_grid` 只能按派生指标**筛选**，想回答「换出代价最低的前 3 个点」「收益最大的前 5 行」还得自己 `values()` 再手排，怎么在公共查询层补一个按单个指标排序取前 N 名的 `top_grid(metric, n, *, maximize=False)`？排序并列怎么保证稳定、`n` / `metric` / `maximize` 的校验顺序是什么、`None`（如无 kill 时 `first_kill_step`）/ `NaN` / 非数值 / 未知指标各报什么、六个结果类怎么各自接自己的指标口径与轴收窄？（答：见 knowledge/04 4.29 / 走查 FX ~ GC：`whatif_query` 新增 `_check_rank_args(metric, maximize)`（`metric` 非空 `str` → `metric 必须是非空字符串，得到 ...`；`maximize` 必须 `bool` → `maximize 必须是 bool，得到 ...`）、`check_top_n(n)`（`>= 1` 的 int，`bool` 拒绝 → `n 必须是 >= 1 的整数，得到 ...`）、`rank_points(points, metric, *, maximize=False, metric_value)`（校验顺序 metric → maximize → `points 不能为空`；逐点取值：`None` → `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`（与 `best_point` 同文案）、非数值走 `numeric_metric` → `指标 '...' 不是数值: ...`、`math.isnan` → `指标 '...' 在该点为 NaN，无法排序`；排序键 `(-值 if maximize else 值, 原点序)`，`list.sort` 稳定所以并列保原序；返回 `[(point, float)]`、点对象原样复用、接受生成器 / 元组、不改入参）、`top_points(points, metric, n, *, maximize=False, metric_value)`（校验顺序 metric → maximize → n → 空点表，即 `rank_points(...)[:n]`，`n` 超过点数返回全排序、单点返回 1 条；未知指标不拦，getter 的 `KeyError / ValueError` 原样上抛）；六个结果类各加 `top_grid(metric, n, *, maximize=False)` 并导出同一 `top_points`：`lmkd_whatif` / `memcg_whatif` / `memcg_global_whatif` getter 分别是 `metric_value`、扁平化 summary + `first_oom_kill_step / oom_kill_steps`、`values()` 口径含 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 与 `first_under_min_step`，`cost_benefit` / `memcg_cost_benefit` / `memcg_global_cost_benefit` 把点与行配对 `zip(self.rows, self.grid.points)` 走 `_row_metric` / `_view_metric(_row_view(row), name)`（字符串字段报 `不是数值`、未知指标 `未知的 ...Row 指标 '...'`、`first_under_min_step` 在整机行摘要里报未知）；返回同类型新对象：点 / `rows` 按排名顺序逐 id 复用、`axis_names` 保留、`axis_values` 经 `narrow_axis_values` 按原轴序收窄、`REPORT_FIELD_AXES` 轴元组属性与 `high_kb` / `group_compressibility_axis` 一并收窄、原对象不变；与 `filter_grid` 可任意链式；走查 FX ~ GC 覆盖纯层（合成 5 点升 / 降序、并列、截断、全部报错与校验顺序）、走查 D（`kills` 升序前 2 → P1 / P2、`reclaimed_file_kb` 降序前 2 → P2 / P3、`backpressure_steps` 降序第 1 → P2）、走查 O / P（`free_kb` 升 / 降序前 2 / 3、`throttled_steps` / `swapped_kb` / `oom_kills_total`、全量升序、`filter_grid` 链式）、走查 G 4 行与走查 Q 12 行（`peak_some` / `compress_ms` / `free_floor_kb` / `total_reclaimed_kb` 并列跨行稳定、轴快照字段排序、`high_kb` / `zram_limit_kb` / `compress_ms_per_mb` 收窄）、整机联动 CP 2×2 与 DI 3 行报告（`lmkd_kills` / `lmkd_blocked_steps` / `lmkd_blocked_kill_timeout` / `under_min_steps`、`kills_by_pid()` 子报告照常））

36. 7.41 ~ 7.44 的 `filter_grid` 只有 6 个比较运算符 + `all / any / not` + Top-N，想表达「`reason contains 'kill'`」「`kills between [1, 3]`」「`free_kb between [3250, None]` 单边区间」「`reason regex '^kill.*timeout$'`」还得拆多条或自己写闭包，怎么在 `memcg_global_filter` 补过滤表达式语法糖、又不动旧运算符契约？（答：见 knowledge/04 4.30 / 走查 GD ~ GI：`FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")` 与五个 frozen 节点 `MetricBetween(metric, low, high)`（闭区间，`low` / `high` 可为 `None` 单边开界但不能都为 `None`，`bool` / 非数值 / `NaN` 阈值或 `low > high` 报错）、`MetricContains / MetricStartswith / MetricEndswith(metric, text)`（非空 `str`、区分大小写）、`MetricRegex(metric, pattern)`（构造期 `re.compile`、`re.search`、支持 `(?i)`）；`_filter_from_triple` 与 `_filter_from_mapping` 把 `(metric, op, value)`（`between` 的 value 为 `(下界, 上界)` 二元组）与 `{"metric","op","value"}` 分流到 `_sugar_node`，`_is_filter_item` 认识五个节点、`_normalize_filter` 原样返回并可在 `all / any / not` 与序列里任意嵌套展平；`sugar_matches`：`None` 一律 `False` 不报错、`NaN` → `False`、`bool` / 非数值 / 非字符串各有报错，AND / OR 短路；`describe_filter` 输出 `m between [lo, hi]` / `m contains 'x'` / `m startswith 'x'` / `m endswith 'x'` / `m regex 'x'`（`all` / `any` 里按叶子不加括号）；`FILTER_OPS` / `MetricWhere` / `normalize_where` / `describe_where` 与全部旧报错文案不变，六个 `filter_grid` 方法体零改动，六个模块同样导出五个节点类。）

37. 7.44 的 `top_grid(metric, n, *, maximize=False)` 只支持单个指标排序、也不分组，想回答「先按 `kills` 升序、并列再按 `reclaimed_file_kb` 升序取前 2」「每个 `some_threshold` 档位里各取 `kills` 最小的 1 个点」「每个 `group.bg.high_kb` 档各取 `total_reclaimed_kb` 最大的 2 行」怎么在公共查询层补多指标字典序 Top-N（`top_grid_multi`）与按轴分组每组 Top-N（`top_grid_by`）、`metrics` / `maximize` / `group_by` / `n` 的校验顺序与报错文案、`maximize` 为什么允许单个字符串、`group_by` 的别名归一与组序怎么定、报告类的 `(row, point)` 配对与轴属性收窄怎么做？（答：见 knowledge/04 4.31 / 走查 GJ ~ GO：`whatif_query` 新增 `_name_sequence(value, label, noun)`（`str` 报 `<label> 必须是<noun>序列（如 [...]），不能只传一个字符串 ...`，`bytes / bytearray / Mapping` / 非可迭代报 `<label> 必须是<noun>序列，得到 ...`）、`check_rank_metrics(metrics)`（空 `metrics 不能为空`、每项非空 str `metrics 里的每个指标名必须是非空字符串，得到 ...`、重复 `metrics 不能有重复指标 '...'`）、`_maximize_names(maximize, names)`（单个 `str` 视作单元素；`bytes / Mapping` / 非可迭代（含 True / None / 数字）报 `maximize 必须是指标名序列或单个指标名，得到 ...`；元素非空 str；不在 metrics 按字母序取第一个报 `maximize 含有不在 metrics 中的指标: '...'`；返回 frozenset）、`_metric_float(value, metric)`（`None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`、非数值走 `numeric_metric`、`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`）、`rank_points_multi(points, metrics, *, maximize=(), metric_value)`（校验顺序 metrics → maximize → `points 不能为空`；排序键 `tuple(-v if m in max_set else v) + (原点序,)`；返回 `(point, vals)`，vals 按 metrics 顺序不取负号）、`top_points_multi(points, metrics, n, *, maximize=(), metric_value)`（顺序 metrics → maximize → `check_top_n(n)` → rank 抛 `points 不能为空`，即 `rank_points_multi(...)[:n]`）、`top_points_by_group(points, metric, n, group_by, *, axis_names, axis_values, canonicalize, maximize=False, metric_value)`（顺序 `_check_rank_args` → `check_top_n` → `_name_sequence(group_by)` → 空 `group_by 不能为空` → 每项非空 str `group_by 里的每个轴名必须是非空字符串，得到 ...` → 逐轴 `canonicalize`（未知轴沿用模块 `无法识别的轴名 ...` 并用原文）→ 重复 `group_by 需要 K 个不同的轴（'<raw>' 重复）` → `points 不能为空`；按 `point.params` 分桶（报告类先按 `id(point)` 反查行）、组序 `itertools.product(*(axis_values[c] for c in 规范轴序))`（`group_by` 书写顺序决定外层 / 内层）、空组跳过、组内 `rank_points(group, metric, ..., maximize=maximize)[:n]` 展平）；六个结果类各加 `top_grid_multi(metrics, n, *, maximize=())` / `top_grid_by(group_by, metric, n, *, maximize=False)` 返回同类型新对象（点 / 行逐 id 复用、`axis_names` 保留、`axis_values` 与 `REPORT_FIELD_AXES` / 带组名 `high_kb` / `group_compressibility` 经 `narrow_axis_values` 收窄、原对象不变、可链式），报告类经 `_subreport(kept_pairs)` 用 `replace` 重建 `grid` 与 `rows`；走查 GJ 纯层（5 点 `(m, k)` 升序 b / e / a / c / d、`maximize k` b / e / c / a / d、`(k, m)` a / c / b / e / d、双 maximize d / c / a / b / e、全部报错文案与校验顺序、合成分组网格 `["ga"]` / `["gb"]` / `["B", "A"]` / `["A", "B"]` / `n=10` / 降序 / 子网格 / 重复 `'ga'` 与 `'A'`）、GK 走查 D（`multi(("kills", "reclaimed_file_kb"), 2)` → P1 / P2、maximize 反向 → P2 / P3、`by [SOME]` → P1 / P2、别名 `ro.lmk.thrashing_limit` 同）、GL 走查 O / P（O `by [BG_HIGH], "free_kb", 1, maximize` → O0 / O3 / O5、`by [ZRAM], throttled` → O0 / O1、`multi` → O5 / O0；P `by [APP_MAX]` → P1 / P3 / P5、`by [CR], "free_kb", 2` → P0 / P4 / P1 / P5、`multi(("oom_kills_total", "free_kb"), 3)` → P0 / P4 / P1）、GM 走查 G 4 行（`by [SOME], "peak_some", 1` → r0 / r2、`by [swap_cost_some_per_mb], "backpressure_compress_ms", 1, maximize` → r0 / r1、`multi(("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",))` → r0 / r1、`("compress_ms", "peak_some"), 3` → r0 / r1 / r2）、GN 走查 Q 12 行（`by [BG_HIGH], "total_reclaimed_kb", 2, maximize` → 行 0 / 1 / 6 / 7 / 10 / 11、`by [cm], "compress_ms", 1, maximize` → 行 0 / 7、`multi(("compress_ms", "total_reclaimed_kb"), 2, maximize=...)` → 行 7 / 11、取 3 → 行 7 / 11 / 6）、GO 整机联动（CP `by [min_adj], "lmkd_kills", 1` → (800, 0) / (850, 0)、`multi(("lmkd_kills", "lmkd_blocked_steps"), 3)` → (850, 0) / (850, 1000) / (800, 0)；DI `by [low_kb], "lmkd_kills", 2` → R2 / R0 timeout `(0, 2000)`、`multi(("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",))` → R2 / R1 timeout `(1000, 2000)`、单行子报告 `kills_by_pid()` 照常）。）
38. 7.41 ~ 7.46 的 `filter_grid` 每条比较一侧只能是单个指标、另一侧只能是字面量，想表达「`(kills + backpressure_steps) >= 2`」「`backpressure_steps >= kills * 2`」「`reclaimed_file_kb / (kills + 1) >= 600`」「`total_reclaimed_kb / free_floor_kb >= 0.3`」这类跨指标 / 带算术的比较怎么在 `memcg_global_filter` 补算术子表达式（`MetricBinary`）与跨指标比较（`MetricCompare`）、操作数怎么校验、除零 / `None` / `bool` / 非数值 / `NaN` 报错文案是什么、为什么 `MetricBinary` 不能直接当过滤条件、怎么在 `all / any / not` 里嵌套与描述、`normalize_where` 为什么仍只平铺？（答：见 knowledge/04 4.32 / 走查 GP ~ GT：`FILTER_ARITH_OPS = ("+", "-", "*", "/")` 与 `FILTER_OPS` 不相交；frozen 节点 `MetricBinary(op, left, right)`（操作数为非空 str 指标名 / 有限数值 / 嵌套 `MetricBinary`，`_check_arith_operand` 文案：`未知算术运算符 '%'（可选: '+', '-', '*', '/'）` / `算术表达式里的指标名必须是非空字符串，得到 ''` / `算术表达式操作数不能是 bool，得到 True` / `算术表达式操作数必须是有限数值，得到 nan` / `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`）与 `MetricCompare(left, op, right)`（`op ∈ FILTER_OPS`，未知报 `未知比较运算符 '~'（可选: '==', '!=', '<', '<=', '>', '>='）`，字符串一律视作指标名）；`MetricBinary` 只是数值操作数，直接当条件 / 嵌 `all` 报 `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`（嵌套算术自描述如 `((kills + 1) * 2)`）；`_arith_value` 先左后右、`/` 右侧为 0 报 `算术表达式除数不能为 0`、指标 `None` / `bool` / 非数值 / `NaN` 分别报 `指标 'nil' 在该点为 None，不能用于算术表达式` / `指标 'flag' 的取值 True 是 bool，不能用算术表达式` / `指标 'text' 的取值 'x' 不是数值，不能用算术表达式` / `指标 'nan' 在该点为 NaN，不能用于算术表达式`，`_compare_matches` 两侧求成 float 后按六比较符比较，AND 遇假 / OR 遇真短路；`_normalize_filter` 原样返回 `MetricCompare`（可嵌 `all / any / not` 映射与序列、同类型展平、双重取反消去），`_is_filter_item` 认识它；`normalize_where` / `check_filter_where` 仍只接受平铺 `MetricWhere`（`MetricCompare` 走旧不支持文案）；`_describe_arith` 输出指标名原样 / 数值 repr / `(左 op 右)`，`describe_filter` 描述如 `(kills + 1) >= 2`、`kills >= (free / 2)`、`((kills * 2) + steps) > 8`、`kills >= 1 且 (kills + steps) >= 5`、`非(kills >= 1)`，`_describe_operand` 把 `MetricCompare` 当叶子；六个结果类 `filter_grid` 一行不改，六个模块同样导出 `MetricBinary` / `MetricCompare`；走查 GP 纯层（构造文案 / eq·hash / 四种归一写法 / 12 条描述 / 12 条 `filter_by_metrics` 断言 / 求值报错 / `nope` 短路）、GQ 走查 D（`(kills + bp) >= 2` → P2 / P3 `thrash (50.0, 300.0)`、`any(kills == 1, bp == 0)` → P0 / P1 `some (40.0,)`、`first_kill_step` 报 None 文案）、GR 走查 O / P（`(throttled + swapped / 300) >= 3` → O2 / O3、`oom_kills_total >= free_kb / 4000` → P2 / P3 `cr (2.0, 4.0)`）、GS 走查 G / Q（`peak_some / compress_ms >= 5.1` → 仅 D、`total_reclaimed_kb / free_floor_kb >= 0.3` → R6 / R7、`zram_compress_order` 非数值报错）、GT 整机联动（CP `lmkd_kills * 2 >= lmkd_blocked_steps + 3` → 仅 (800, 0)、DI `(lmkd_kills + lmkd_blocked_steps) >= 4` → R1 / R2 `timeout (1 000, 2 000)`、子报告 `not(lmkd_kills >= 2)` → R2）。）

39. 7.47 的算术子表达式操作数只能是「指标名 / 数值 / 二元子式」，想表达「`min(free_kb, 700) >= 700`」「`clamp(backpressure_steps, 0, 1) == 1`」「`ceil(reclaimed_file_kb / 700) == 2`」「`sqrt(total_reclaimed_kb) >= 30`」「`abs(kills - backpressure_steps) >= 1`」「`round(peak_some / 10) == 3`」这类标量函数怎么在 `memcg_global_filter` 补 `MetricCall(name, *args)`、构造期校验顺序与报错文案是什么、8 个函数的语义（尤其 `round` 的银行家舍入与 `sqrt` / `clamp` 的报错）、为什么 `MetricCall` 不能直接当过滤条件、怎么与 `MetricBinary` / `MetricCompare` 嵌套并描述？（答：见 knowledge/04 4.33 / 走查 GU ~ GY：`FILTER_FUNC_ARITY = {"abs": 1, "round": 1, "floor": 1, "ceil": 1, "sqrt": 1, "min": 2, "max": 2, "clamp": 3}` 与 `FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)`；frozen `MetricCall(name, *args)`（`init=False` 自定义构造，字段 `name` / `args`，`==` / `hash` / `repr` 可用）构造期顺序 **函数名 → 参数个数 → 实参**：未知函数名（含非 str、区分大小写）`未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'）`、个数不对 `算术函数 'min' 需要 2 个参数，得到 1 个`、实参走 7.47 `_check_arith_operand`（现在认 `MetricCall`，文案原样不改）；`_call_value` 实参先左后右递归 `_arith_value` 求成 float（左侧报错优先）：`abs(x)`；`round(x) = float(round(x))`（银行家舍入 `2.5 → 2.0`、`3.5 → 4.0`、`0.5 → 0.0`、`-2.5 → -2.0`）；`floor / ceil` → `float(math.floor / math.ceil)`；`sqrt(x)` 负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`；`min / max` 取两实参；`clamp(x, lo, hi) = min(max(x, lo), hi)`，`lo > hi` 报 `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`；`MetricCall` 只是数值操作数，直接当条件 / 嵌 `all` / 嵌 `not` 报 `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`（`_normalize_filter` 分支从 `MetricBinary` 扩成 `(MetricBinary, MetricCall)`，`_describe_arith` 输出 `abs(kills)` / `abs((kills + 1))` / `clamp(kills, 0, 10)` / `max(min(a, b), abs(c))`，`describe_filter` 如 `abs((kills - 1)) >= 2`、`kills >= 1 且 round(kills) == 4`）；`MetricCall` 可嵌进 `MetricBinary` 的 `left / right` 与 `MetricCompare` 两侧，`normalize_filter` / `check_filter_expr` 原样返回 `MetricCompare`、可嵌 `all / any / not` 与序列、双重取反消去，`normalize_where / check_filter_where` 仍只平铺 `MetricWhere`；求值报错（`None` / `bool` / 非数值 / `NaN` / 除零 / 未知指标）与 AND 遇假、OR 遇真短路沿用 7.47；六个 `filter_grid` 一行不改，六个模块同样导出 `MetricCall`；走查 GU 纯层（构造 / 嵌套 / 16 条 `filter_by_metrics` 断言 / 银行家舍入常量 / 求值报错 / `nope` 短路）、GV 走查 D（`min(reclaimed_file_kb, 700) >= 700` → P2 / P3、`abs(kills - bp) >= 1` → P0 / P2 / P3、`sqrt(reclaimed / 150) >= 2.3` → P2 / P3）、GW 走查 O / P（O `max(throttled, swapped) >= 600` → O3 / O5、`any(clamp(throttled, 0, 2) == 2, ceil(swapped / 600) == 1)` → O2 / O4 / O5；P `sqrt(free_kb / 100) >= 5.8` → P1 / P2 / P3 / P5、`clamp(free_kb, 3300, 3400) == 3300` → P0 / P4）、GX 走查 G / Q（G `abs(peak_some - backpressure_compress_ms) >= 27` → C / D、`round(peak_some / 10) == 3` → B / C / D；Q `sqrt(total_reclaimed_kb) >= 30` → R6 / R7、`all(ceil(total / free_floor) == 1, not(max(compress_ms, 3) > 3))` → 行 4 / 5 / 6 / 8 / 9 / 10 / 11）、GY 整机联动（CP `abs(lmkd_kills - blocked) >= 2` → 3 点、`sqrt(lmkd_blocked_steps) >= 1.5` → (850, 0) / (850, 1 000)、`criteria={MIN_ADJ: 850}` 叠加；DI `max(lmkd_kills, blocked) >= 3` → 仅 R2、`round(blocked / kills) == 1` → 仅 R1、子报告链式 → 仅 R2）。）

40. 7.48 的标量函数（`MetricCall`）与 7.47 的算术子表达式（`MetricBinary`）都只能在单个点内求值，想表达「只看 `kills` 高于平均的点（`kills > avg(kills)`）」「`free_kb >= max(free_kb) - 25`」「`abs(kills - avg(kills)) >= 1`」「`total_reclaimed_kb > avg(total_reclaimed_kb)`」「`compress_ms == max(compress_ms)`」「`count(first_oom_kill_step) == 2`」这类跨点聚合条件，还得自己先 `values()` 求均值 / 最大值再填字面量；7.49 怎么补？（答：见 knowledge/04 4.34 / 走查 GZ ~ HD：新增 `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count")` 与 frozen 节点 `MetricAggregate(name, metric)`（构造期先查聚合函数名 `未知聚合函数 'median'（可选: 'min', 'max', 'sum', 'avg', 'count'）` → 指标名非空 `聚合函数的指标名必须是非空字符串，得到 ''`，不校验指标是否存在），`_check_arith_operand` 放行，`_describe_arith` 写 `名(指标)`。聚合在**调用时的候选点集**上求：`filter_by_metrics` 先把 `points` 转元组、`compute_aggregates(expr, points, *, metric_getter)` 按表达式先左后右首次出现顺序把每个不同聚合节点只求值一次（单趟、过滤前、不随迭代收敛）→ `aggregates` 字典经 `_eval_node` → `_compare_matches` → `_arith_value` / `_call_value` 逐层透传；`_aggregate_value`：`min / max / sum / avg` 跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报 `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`，`count` 数非 `None` 点数（不要求数值，空集 `0.0`）；无求值上下文报 `聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；`normalize_filter` 拒直接把 `MetricAggregate` 当条件（`聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；**聚合先于逐点过滤**（`any(kills == 4, kills >= avg(nil))` 也先报聚合错），逐点阶段 AND / OR 仍短路；what-if 的 `criteria` 先 `subset()` / 报告先 `slice_grid()` 收窄，聚合基准是收窄后的子集，链式子报告在子报告行上重算。六个 `filter_grid` 一行不改即支持，六个模块同样导出 `MetricAggregate`；走查 GZ 纯层（`avg(kills) == 6.5 / 3`、`count(nil) == 0.0`、`kills > avg(kills)` → a / c、`abs(kills - avg(kills)) >= 1` → a / b）、HA 走查 D（`reclaimed_file_kb >= avg` → P2 / P3）、HB 走查 O / P（`throttled > avg` → O2 / O4、`free_kb >= max(free_kb) - 25` → P2 / P3）、HC 走查 G / Q（`peak_some > avg(peak_some)` → C / D、`total_reclaimed_kb > avg` → R6 / R7 / R10 / R11）、HD 整机联动（CP `blocked >= avg` → (800, 1 000) / (850, 0) / (850, 1 000)、criteria 子集 avg 2.5 只剩 (850, 1 000)、DI 链式重算 avg 2.5 → 仅行 2）。）
41. 7.47 ~ 7.49 的算术子表达式只有 `+ - * /` 四种、也没有一元负号：想表达「偶数击杀点（`kills % 2 == 0`）」「`kills ** 2 >= 9`」「击杀至少 2（`-kills <= -2`）」「`-(reclaimed - 800) >= 200`」怎么办？7.50 怎么补取模 / 幂 / 一元负号、`%` 与 `**` 的非法运算各报什么、`MetricNeg` 的描述何时加括号、归一与旧契约怎么保持？（答：见 knowledge/04 4.35 / 走查 HE ~ HI：`FILTER_ARITH_OPS = ("+", "-", "*", "/", "%", "**")`（与 `FILTER_OPS` 仍不相交；未知运算符文案可选列表演进为六个，`^` / `//` 报 `未知算术运算符 '//'（可选: '+', '-', '*', '/', '%', '**'）`）；`%` 右侧数值 == 0 报 `算术表达式取模的除数不能为 0`，结果按 Python 浮点语义（符号跟随除数：`-4.0 % 2 == 0.0`、`-2.5 % 2 == 1.5`、`2.5 % -2 == -1.5`）；`**` 交给 `_power_value(base, exp)`——底数 0 取负数次幂报 `算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）`、负底数配非整数指数得复数报 `算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）`、溢出（`OverflowError` 或结果 `inf`）报 `算术表达式幂运算溢出（底数 4.0，指数 1000.0）`，`0.0 ** 0 == 1.0`、`2.0 ** -5.0 == 0.03125`；frozen 节点 `MetricNeg(operand)` 套一个算术操作数（指标名 / 有限数值 / `MetricBinary` / `MetricCall` / `MetricAggregate` / 另一个 `MetricNeg`，构造期走 `_check_arith_operand`，报错文案沿用 7.47），`_arith_value` 分支 `-_arith_value(operand, ...)`（`aggregates` 透传，`-avg(kills)` 先聚合再取负，`-0.0 == 0.0`），`_collect_arith_aggregates` 递归进 `operand`，`_describe_arith` 输出 `-` + 内层（内层是 `MetricNeg` 或负数值时加括号：`-(-kills)`、`-(-2.5)`；其余 `-kills`、`-(kills + 1)`、`-abs(kills)`、`-avg(kills)`、`-2.5`、`-0`），`%` / `**` 仍写 `(kills % 2)`、`(steps ** 2)`；`MetricNeg` 只是数值操作数，`normalize_filter` / `check_filter_expr` / 嵌 `MetricAll` / `all` / `not` / 序列都报 `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`；`normalize_where / check_filter_where` 仍只平铺 `MetricWhere`（`MetricNeg` 走旧不支持文案）；六个结果类 `filter_grid` 一行不改、只在 import 块按字母序插一行 `MetricNeg,`；走查 HE 纯层（构造 / 12 条归一被拒 / 18 条描述 / `%` 正负被除数与除数 / `**` 0 次·分数·负指数·负底数 / `MetricNeg` 与 `-kills != -0.0` / `-kills <= -avg(kills)` → a / c / `compute_aggregates` 穿 `MetricNeg` 顺序与去重 / 求值报错逐字 / 短路）、HF 走查 D（`-kills <= -1` 与 `kills ** 2 == 1` → P0、`reclaimed_file_kb % 400 == 0` → P2 / P3、`backpressure_steps % 2 == 0` 全留、`-(reclaimed_file_kb - 800) >= 200` → P0 / P1）、HG 走查 O / P（`throttled % 2 == 0` → O0 / O1 / O4 / O5、`swapped ** 0.5 >= 30` → O3、P `free_kb % 2 == 0` → P0 / P2 / P4、`oom_kills_total ** 2 == 1` → P2 / P3）、HH 走查 G / Q（`peak_some % 3 == 0` → C / D、`compress_ms % 2 == 1` → 行 11、`compress_ms ** 2 >= 9` → 行 7 / 11）、HI 整机联动（CP `lmkd_kills % 2 == 0` → 前两点、DI `lmkd_kills % 2 == 0` → 行 0 / 1、链式 `not(lmkd_kills >= 2)` → 行 2）。）
42. 7.49 / 7.50 的跨点聚合 `MetricAggregate` 只有 `min / max / sum / avg / count` 五个整表口径，想表达「只看 `reclaimed_file_kb` 高于中位数的点（`reclaimed_file_kb > median(reclaimed_file_kb)`）」「`total_reclaimed_kb` 进入前 10%（`>= p90(total_reclaimed_kb)`）」「`free_kb >= avg(free_kb) + std(free_kb)`」还得自己先 `values()` 算完再填字面量；7.51 追加哪三个聚合口径、`median` / `p90` / `std` 的数学定义与边界是什么、旧契约怎么保持？（答：见 knowledge/04 4.36 / 走查 HJ ~ HN：`FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std")`（顺序即报错可选列表；未知聚合函数文案示例从 `'median'` 换成 `'mode'`，旧测试随契约同步）；`_aggregate_value` 沿用原有取值口径（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报 `聚合函数 'median' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`、`count` 仍只数非 `None` 点数）并追加：`median` 升序排序奇数取正中 / 偶数取 `(a + b) / 2.0`；`p90` 最近秩 `rank = (90 * n + 99) // 100`（整数 `ceil(90 * n / 100)`，取 `ordered[rank - 1]`，`n <= 10` 时等于最大值、`n = 12` 取第 11 小）；`std` 总体标准差 `sqrt(Σ(x − mean)² / n)`（`n == 1` 为 `0.0`）；构造校验 / 字段 / `==` / `hash` / `repr` / `_describe_arith` 的 `名(指标)` / 归一拒绝 / `compute_aggregates` 单趟去重预求值 / 无上下文报错 / 六个 `filter_grid` 全部一行不改；走查 HJ 纯层（`FILTER_AGG_FUNCS` 八元组、六模块同对象、构造与嵌套、`'mode'` / `'P90'` / `'Median'` / `'p95'` / `'median '` / `None` / `['p90']` 新文案、直接当条件被拒、10 条描述、8 点统计表 `[2, 4, 4, 4, 5, 5, 7, 9]` → avg 5.0 / median 4.5 / p90 9.0 / std 2.0、中位数奇偶 / 负值 / 单点 / 重复 / 跳过 `None`、`p90` 最近秩 `n = 1 ~ 12` → `[1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11]` 与逆序一致、`std` 单点 0.0 / 全等 0.0 / `[1, 2, 3, 4] == sqrt(1.25)`、`compute_aggregates` 顺序 / 去重 / 无聚合不遍历 `points` / 空候选集 `count → 0.0` 与 `median` 报 `共 0 个点`、`nil` / `flag` / `text` / `nan` / `bogus` / 无上下文报错、合成 3 点表 7 条过滤与 `MetricAll` 组合）、HK 走查 D（`reclaimed_file_kb > median` → P2 / P3、`>= p90` → P2 / P3、`<= avg - std` → P0 / P1、`kills > median(kills)` → 仅 P0、`backpressure_steps >= p90` → P2 / P3、`avg + std` 与 `std == 1` 全留、四种写法等价、空结果 `p90(kills) > 9`、`first_kill_step` 的 `None` 报错）、HL 走查 O / P（O `throttled > median` → O2 / O3 / O4、`>= p90` → O2、`free_kb >= median` → O2 ~ O5、`swapped > median` → O3 / O5、`free_kb >= median + std` → O3 / O5；P `oom_kills_total >= median` 全留、`> median` → P2 / P3、`free_kb >= p90` → P3、`free_kb <= median - 100` → P0 / P4、`first_oom_kill_step` 的 `None` 报错、空结果 `std(oom_kills_total) > 1`）、HM 走查 G / Q（CB `peak_some > median` → C / D、`>= avg + std` → 仅 D、`>= p90` → D、`backpressure_steps >= median` → A / B、`compress_ms == median` 全留、空结果 `median(peak_some) > 99`；Q `total_reclaimed_kb > median` → 行 6 / 7 / 10 / 11、`>= p90` → 行 6 / 7、`free_floor_kb <= median - 100` → 行 0 ~ 3、`compress_ms >= median` 全 12 行、`> median` → 行 7 / 11、`compress_ms >= avg + 2.5 * std` → 仅行 7）、HN 整机联动（CP `lmkd_kills > median` → 前两点、`lmkd_blocked_steps >= p90` → 后两点、`lmkd_kills <= avg - std` → 后两点、`std(lmkd_blocked_steps) >= 1.2` 全留、criteria 子集重算 median → 仅 (800, 1 000)、空结果 `p90(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错；DI `lmkd_kills >= median` → 行 0 / 1、`lmkd_blocked_steps > median` → 仅行 2、链式 `lmkd_kills >= median` → 行 2 仍在、`lmkd_blocked_steps >= p90` → 行 2、`lmkd_kills >= avg - std` → 行 0 / 1、空结果原报告 `共 3 行` / 子报告 `共 1 行`）。）

43. 7.51 的 `median / p90 / std` 补齐了中位数 / 90 分位 / 总体标准差，但 `p50` / `p95` 与样本标准差（除以 n − 1）仍缺、通用分位只有 `p90` 一个特例；7.52 追加哪三个口径、公开纯函数 `nearest_rank_percentile(numbers, q)` 的算法与校验顺序是什么、`p50` / `p95` 与 `median` / `p90` 的差异与边界在哪、旧契约怎么保持？（答：见 knowledge/04 4.37 / 走查 HO ~ HS：`FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")`（顺序即报错可选列表，未知聚合函数文案可选列表十一个、示例仍 `'mode'`，旧测试拿 `'p95'` 当未知示例的断言改成 `'p99'`）；新增公开纯函数 `nearest_rank_percentile(numbers, q)`：先校验 `q` 为 1 ~ 100 的整数（`bool` 不算，报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`）→ 再逐项校验元素（`bool` / 非数值 / `NaN` 报 `分位序列里的取值 ... 不是数值`）→ 空序列报 `分位序列不能为空`；`rank = (q * n + 99) // 100`（整数 `ceil(q * n / 100)`，1 起计）取升序 `ordered[rank - 1]` 返回 `float`，接受任意可迭代、不改入参；`_AGG_PERCENTILES = {"p50": 50, "p90": 90, "p95": 95}` 统一走该函数（`p90` 旧特例分支被取代、输出不变）：`p50` 是最近秩下中位数（偶数个取较小中间数，`[2, 4, 4, 4, 5, 5, 7, 9] → 4.0` 而 `median → 4.5`，`n = 1 ~ 12` → `[1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]`）、`p95` 在 `n <= 19` 时等于最大值（`n = 20` 取第 19 小、`n = 21` 取第 20 小）；`std_s` 样本标准差 `sqrt(Σ(x − mean)² / (n − 1))`（贝塞尔校正，`[1, 2, 3, 4] == sqrt(5 / 3)`、`[5, 5, 5] == 0.0`、`[1, 3] == sqrt(2)`），只有 1 个数值报 `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；三者沿用 7.49 ~ 7.51 取值口径（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报 `聚合函数 'p50' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`、空候选集 `共 0 个点`、`count` 只数非 `None` 点数）；构造校验 / 字段 / `==` / `hash` / `repr` / `_describe_arith` 的 `名(指标)` / 归一拒绝 / `compute_aggregates` 单趟去重 / 无上下文报错 / 六个 `filter_grid` 全部一行不改；走查 HO 纯层（十一元组、六模块同对象、`_AGG_PERCENTILES` 与 `nearest_rank_percentile` 公开导出、构造与嵌套、`'mode'` / `'P50'` / `'P95'` / `'Std_s'` / `'STD_S'` / `'p99'` / `'p50 '` / `'std '` / `None` / `['p50']` 新文案、直接当条件被拒、9 条描述、`nearest_rank_percentile` 任意 `q` / 生成器 / 不改入参 / `q` 报错 9 种 / 先校验 `q` / 空序列 / 坏元素、8 点统计表 avg 5.0 / median 4.5 / p50 4.0 / p90 9.0 / p95 9.0 / std 2.0 / std_s sqrt(32 / 7)、最近秩序列 `p50` `n = 1 ~ 12` → `[1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]` 与 `p90` 旧序列不变、`p95` `n = 1 ~ 12` 恒为最大值与 `n = 19 / 20 / 21` 边界、`p50` `n = 20 / 21` → `10.0 / 11.0`、`std_s` 小例 `[1, 2, 3, 4] == sqrt(5 / 3)` / `[5, 5, 5] == 0.0` / `[1, 3] == sqrt(2)` / `[0, 0, 6] == sqrt(12)` / `[None, 5, None, 9] == sqrt(8)`、单数值 `std_s` 报错、空候选集 / `bool` / 非数值 / `NaN` / 未知指标、`compute_aggregates` 顺序 `[p50, p95, std_s]` 与去重（3 节点 × 3 点 = 9 次取值）/ 无聚合不遍历 / `None` / `[]` → `{}`、无上下文与有上下文 `_arith_value`、合成 3 点表 9 条过滤与 `std` vs `std_s` 区分（`abs(kills - avg) >= std_s` → 仅 b 而 `>= std` → a / b））、HP 走查 D（`reclaimed_file_kb > p50` → P2 / P3、`<= p50` → P0 / P1、`>= p95` → P2 / P3、`kills > p50(kills)` → 仅 P0、`kills >= p50` 全留 / `>= p95` → 仅 P0、`backpressure_steps >= p95` → P2 / P3、`std_s >= 1.15` 全留而 `std >= 1.15` 空、`avg - std_s` 空结果文案、四种写法等价、空结果 `p95(kills) > 9`、`std_s(first_kill_step)` 单数值报错、`first_kill_step` 的 `None` 报错）、HQ 走查 O / P（O `throttled > p50` → O2 / O3 / O4、`>= p95` → O2、`free_kb >= p50` → O2 ~ O5、`>= p95` → O3、`swapped >= p95` → O3、`>= avg` → O3 / O5、`std_s(throttled) >= 1.26` 全留而 `std >= 1.26` 空、空结果 `p95(throttled) > 9`；P `oom_kills_total >= p50` 全留、`> p50` → P2 / P3、`>= p95` → P2 / P3、`free_kb >= p50` → P1 / P2 / P3 / P5、`>= p95` → P3、`<= p50 - 100` → P0 / P4、`>= avg + std_s` → P3、`std_s(oom_kills_total) >= 0.5` 全留 / `> 1` 空、`first_oom_kill_step` 的 `None` 报错）、HR 走查 G / Q（CB `peak_some >= p50` → B / C / D 而 `>= median` → C / D、`> p50` → C / D、`<= p50` → A / B、`>= p95` → D、`avg ± std_s`、`backpressure_steps <= p50` → C / D、`>= p95` → A / B、`std_s >= 0.55` 全留而 `std >= 0.55` 空、`std_s(compress_ms) == 0` 全留、空结果 `p95(peak_some) > 99`；Q `total_reclaimed_kb > p50` → 行 6 / 7 / 10 / 11、`== p50` → 行 4 / 5 / 8 / 9、`>= p95` → 行 6 / 7、`free_floor_kb <= p50 - 100` → 行 0 ~ 3、`>= p95` → 行 6 / 7、`compress_ms > p50` → 行 7 / 11、`>= p95` → 仅行 7、`compress_ms >= avg + 2.5 * std_s` → 仅行 7、`std_s(compress_ms) >= 1.49` 全 12 行）、HS 整机联动（CP `lmkd_kills > p50` → 前两点、`>= p50` 全留、`>= p95` → 前两点、`lmkd_blocked_steps >= p95` → 后两点、`> p50` → 后两点、`>= p50` → 点 1 / 2 / 3、`std_s(lmkd_blocked_steps) >= 1.4` 全留而 `std >= 1.4` 空、`avg - std_s` 空结果文案而 `avg - std` → 后两点、criteria 子集 `{TIMEOUT: 1000}` 重算 `p50` 全 2 点 / `p95` → 仅 (800, 1 000)、空结果 `p95(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错；DI `lmkd_kills >= p50` → 行 0 / 1、`> p50` 空、`lmkd_blocked_steps >= p95` → 行 2、`>= p50` → 行 1 / 2、链式 `lmkd_kills >= p50` → 行 2 仍在、链式 `>= p95` → 行 2、链式 `std_s` 单数值报错、`lmkd_kills <= avg - std_s` → 仅行 2、`std_s(lmkd_kills) >= 0.5` 全 3 行而 `std >= 0.5` 空、空结果原报告 `共 3 行` / 子报告 `共 1 行`）。）

44. 7.52 给 `MetricAggregate` 补了 `p50` / `p95` / `std_s` 并抽出公开纯函数 `nearest_rank_percentile(numbers, q)`，但表达式节点仍只有 `p50 / p90 / p95` 三个固定分位特例，想写「`compress_ms` 进入前 5%（`>= quantile(compress_ms, 95)`）」「`total_reclaimed_kb > quantile(total_reclaimed_kb, 50)`」怎么办？7.53 新增的 `MetricQuantile(metric, q)` 节点字段与构造校验顺序是什么、它与 `MetricAggregate("p90", ...)` 有何区别、为什么不能直接当过滤条件、求值口径与 `p90` 如何统一、旧契约怎么保持？（答：见 knowledge/04 4.38 / 走查 HT ~ HS：新增 frozen 节点 `MetricQuantile(metric, q)`——`metric` 非空字符串**先校验**（`聚合函数的指标名必须是非空字符串，得到 ...`）、`q` 为 1 ~ 100 的整数（`bool` 不算）**后校验**（`分位 q 必须是 1 ~ 100 的整数，得到 ...`）；`MetricQuantile("kills", 90) != MetricAggregate("p90", "kills")`（节点不同、数值相同），`==` / `hash` / `repr` 由 frozen dataclass 提供；`_check_arith_operand` 放行元组扩成 `(MetricBinary, MetricCall, MetricAggregate, MetricNeg, MetricQuantile)`，可嵌进 `MetricBinary / MetricCall / MetricNeg / MetricCompare`，但直接当条件 / 嵌 `MetricNeg` 报 `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较` / `算术节点 -quantile(kills, 90) ...`，裸放进 `[node]` 报旧三元组形状文案；求值走 `_quantile_value(node, points, metric_getter)`，与 `_aggregate_value` 共用新增 `_collect_numbers`（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 逐字文案），空数值集报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`，否则 `nearest_rank_percentile(numbers, node.q)`（最近秩 `rank = (q * n + 99) // 100` 取升序第 `rank - 1` 个 float）；`compute_aggregates` 返回 `Dict[Any, float]`、单趟按先左后右首次出现顺序去重、两类聚合节点可混用、过滤前一次求值；`aggregates` 类型放宽为 `Optional[Mapping[Any, float]]`，无上下文报 `聚合函数 quantile(kills, 90) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；`_describe_arith` 写 `quantile(指标, q)`（如 `kills >= (quantile(kills, 50) + quantile(kills, 75))`）；`FILTER_AGG_FUNCS / MetricAggregate / nearest_rank_percentile / FILTER_OPS / FILTER_ARITH_OPS / FILTER_FUNC_ARITY / 语法糖节点 / MetricWhere / MetricBinary / MetricCall / MetricNeg / MetricCompare / normalize_where / 六个 filter_grid` 一行不改，六个结果类仅 import 行 +1；走查 HT 纯层（六模块同导出、构造与嵌套、`bad_q` 十种报错文案与顺序、直接当条件被拒、描述、8 点表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` → `q50 4.0 / q90 9.0 / q95 9.0 / q75 5.0 / q25 4.0 / q1 2.0 / q13 4.0 / q100 9.0` 且与 `p50 / p90 / p95` 逐点一致、`n = 1 ~ 12` 序列、`n = 19 / 20 / 21` 边界、空候选集 / bool / 非数值 / NaN / 未知指标、`compute_aggregates` 顺序与去重、合成 3 点表过滤与 `MetricAll` / `MetricNot` / `MetricBinary` / `MetricCall` 组合、四种写法等价）、HP 走查 D（`reclaimed > q50` → P2 / P3、`<= q50` → P0 / P1、`kills > q50` → 仅 P0、`>= q90` → 仅 P0、`bp > q50` / `>= q75` → P2 / P3、`<= q25` → P0 / P1、与 `p50 / p90 / p95` 等价、四种写法等价、空结果 `quantile(kills, 50) > 9`、`first_kill_step` 的 None 报错）、HQ 走查 O / P（O `throttled > q50` → O2 / O3 / O4、`>= q75` → O2 / O4、`>= q90` → O2、`<= q25` → O0 / O1 / O5、`swapped > q50` / `>= q75` → O3 / O5、`free >= q75` → O3 / O5、`> q25` → O2 ~ O5；P `oom_kills_total >= q50` 全留 / `> q50` → P2 / P3、`>= q75` → P2 / P3、`free >= q50` → P1 / P2 / P3 / P5、`>= q75` → P2 / P3、`> q75` → P3、`>= q90` → P3、`<= q25` → P0 / P4、`free - quantile(free, 50) >= 75` → P2 / P3）、HR 走查 G / Q（G `peak_some >= q50` → B / C / D、`>= q75` → C / D、`<= q25` → A、`bp <= q50` → C / D、`>= q75` → A / B；Q `total_reclaimed > q50` → 行 6 / 7 / 10 / 11、`== q50` → 行 4 / 5 / 8 / 9、`>= q75` → 行 6 / 7 / 10 / 11、`<= q25` → 行 0 ~ 3、`>= q90` → 行 6 / 7、`free_floor <= q25` → 行 0 ~ 3、`compress_ms > q50` → 行 7 / 11、`>= q95` → 仅行 7、`== q80` → 除行 7 / 11 外 10 行）、HS 整机联动（CP `kills > q50` → 前两点、`>= q75` → 前两点、`<= q25` → 后两点、`blocked >= q90` → 后两点、`>= q50` → 点 1 / 2 / 3、`kills >= quantile(kills, 25) + 1` → 前两点、criteria 子集 `kills >= q75` → 仅 (800, 1 000)、`>= q25` → 全 2 点；DI `kills >= q50` → 行 0 / 1、`> q50` 空、`<= q25` → 行 2、`blocked >= q75` → 行 2、`>= q50` → 行 1 / 2、`<= q25` → 行 0、链式 `>= q50` → 仅行 1 仍在、链式单行 `>= q75` → 行 1 仍在、原报告 `共 3 行` / 子报告 `共 1 行`）。
## 7. 自查清单

- [ ] 能用 `/proc/<pid>/cgroup` 判断一个 App 进程落在哪个组
- [ ] 能读出 `memory.events` 各字段并解释
- [ ] 能说清 v1/v2 五个以上差异点
- [ ] 知道 cgroup freezer 在 Android 冻结机制里的角色
- [ ] 能说清 `memory.high`（节流：组内回收 + 该组 PSI some 升高，不杀）与 `memory.max`（回收不够则组内 OOM，只杀本组）的区别与观测口径
- [ ] 能用 `MemcgSimulator`（`code/python/sysperf/memcg.py`）复述走查 M / N：high 把组占用钉在限额、无限额基线多占多少、max 触顶时 victim 怎么选（`kill_adj` / `kill_heaviest`）
- [ ] 知道 per-cgroup `memory.pressure` 与全机 `/proc/pressure/memory` 的差别，以及本模型的台账不变量 `free + 常驻 + zram_used` 守恒
- [ ] 能用 `memcg_whatif.run_memcg_grid`（`code/python/sysperf/memcg_whatif.py`）复现走查 O / P：`group.bg.high_kb` × `memcg.zram_limit_kb` 6 点、`group.app.max_kb` × `memcg.compress_ratio` 6 点，并说出 `marginal` 主效应、`pivot` / `pivot3` 交互与 `pareto` / `score` 的用法
- [ ] 能说清 `apply_axes` 为什么用 frozen `replace` 不改基准对象、`members_factory` 为什么每个点都要新建成员账本
- [ ] 知道 `free_floor_kb`（全程宿主空闲最低点）与末态 `free_kb`、入口 `peak_usage_kb` 与回收后 usage 的区别，以及 what-if 的 `max_points` 护栏
- [ ] 能说清 `compress_ms_per_mb` / `swap_cost_some_per_mb` 在 `MemcgSimulator` 里的结算口径（每次 `_reclaim` 结算、`observe` → `add_some` → `relieve` 的顺序、不改 full 与内存台账），并复述走查 R（900 kB 换出 = 4.5 ms + 2.25 点，some 峰值 60.0 → 62.25）与走查 N + 代价（峰值 45.0 → 46.25、末态 16.5 → 16.75）
- [ ] 能用 `memcg_cost_benefit.run_memcg_cost_benefit_scan` 复现走查 Q 12 点：默认 `pareto` 前沿 `(1 000, 1 000, 0.0)` / `(1 600, 1 000, 0.0)`、体验-收益前沿三档、`score` 分数序列与 `grid.marginal("memcg.compress_ms_per_mb", "compress_ms_total") = {0.0: 0.0, 5.12: 1.25}`，并说出压缩比 4.0 只省 zram 占用 / free 底而不改变换出量与压缩耗时的原因
- [ ] 能说清 `memory.oom.group` 与默认单杀的差别、整组杀的成员范围（`oom_score_adj >= kill_adj`、其余成员按 `(-adj, pid)` 被杀）与 `oom_kill`（按进程数）/ `oom_group_kill`（按整组杀触发次数）两个计数器的口径，并复述走查 S / T（含步 4 只剩 adj 300 的 `app_ui` 时整组杀也不越权）
- [ ] 能用 what-if 的 `group.<组名>.oom_group` bool 轴扫出整组杀的收益与代价（走查 S：`max_events` 2 → 1、`oom_group_kills` 0 → 1、`free_floor_kb` 3 500 → 4 000、`psi_peak_some_avg10` 21.0 → 15.0、`kill_steps` `(1, 2)` → `(1,)`），并知道 `oom_group` 必须传 bool（0 / 1 报 `oom_group 必须是 bool`）
- [ ] 能说清组内换入（swap-in）的时机与账本（charge 之后、限额检查之前；每组每步预算 `swap_in_kb_per_group_per_step`；`orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`；`anon += x`、`swapped −= x`、`zram_kb −= c`、`zram_used −= c`、`free −= x − c`），以及「换入视同 charge」为什么会造出「换入 → 超 high → 又被换出」的组内抖动
- [ ] 能复述走查 U（预算 300：high 1 → 3、swapped 100 → 300、swap_in_kb 0 → 200、some 3.75 → 45.0 / full 0.0 → 24.0）与走查 V（`swap_in_kb=1 100 / swap_in_ms=5.5 / swap_in_cost_some=2.75`、成员顺序 `(-adj, pid)` 与预算截断），并说出 `observe → add_some(换出代价) → add_some(换入代价) → relieve` 的顺序（kill 步 6.4 vs 7.0），以及 `memcg.swap_in_*` 三轴的 what-if 读法
- [ ] 知道代价-收益账本里的换入指标（`swap_in_kb / swap_in_ms / swap_in_cost_some / total_swap_ms = round(compress_ms + swap_in_ms, 3)`）与 3 条可选换入轴 `memcg.swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`，能复述走查 W（预算 0 / 100 / 300：high 事件 1 / 3 / 3、some 峰值 15.0 / 45.0 / 45.0、`swap_in_kb` 0 / 200 / 200，默认三指标同向量只留预算 0 行；`pareto(..., maximize=("swapped_kb",))` 前沿为预算 0 与 100 两行）与走查 X（解压系数只动 `swap_in_ms / total_swap_ms = 5.5`、some 系数只动 `swap_in_cost_some = 2.75` 与 some 峰值 1.5，`score({"swap_in_ms": 1.0, "swap_in_cost_some": 1.0})` 为 `[0.0, 1.0, 1.0, 2.0]`）
- [ ] 能用走查 Y（`high_kb ∈ {0, 1 000}` × 换入预算 `{0, 300}`）说明「设 high 换出 100 → free 底 +50；再给预算 300 只是纯代价（free 底不变 2 750、high 事件 1 → 3、some 峰值 15.0 → 45.0、`swap_in_kb` 200）」，并说出 `pareto(("psi_peak_some_avg10", "free_floor_kb"), maximize=("free_floor_kb",))` 只剩 `(0, 0)` 与 `(1 000, 0)` 两行的原因，以及 `score(..., maximize=("free_floor_kb",))` 的归一化方向（越大越好的列取 `(max − x) / span`）
- [ ] 能说清 `memory.low`（`MemcgGroupConfig.low_kb`）的口径：组内 high / max 回收不看它、只被整机回收的供体计划读；`MemcgGlobalLink` 单步四段（组内结算 → `reclaim_action(free, {min, low})` → 全局回收（供体按 `(−excess, 组顺序)`、`usage <= low` 进 `protected_groups`、文件页阶梯一 → 匿名页换出阶梯二）→ 整机 PSI），且整机回收与组内回收共用同一份共享 zram / free 账本
- [ ] 能复述走查 AH（保护开：bg 一页不动、swapped 300 / free 450 / donors `(fg,)` / protected `(bg,)`；保护关：swapped 399 / free 500 / donors `(fg, bg)`）、AI（余量降序 gamma → beta → alpha；文件页 200 + 换出 199 → free 600）、AJ（5 步整机 PSI：some 2.0 → 17.0 → 32.0 / full 12.0 → 34.0 / 6.0 → 36.0 / 3.0，kswapd 3 / direct 2）、AK（组内 OOM 释放 500 → 整机 ok、组 PSI 6.0 而整机 0.0）、AL（zram 满 `under_min_kb=100` 连续 2 步 → some 30.0 / full 12.0）、AM（组内 high 先换出 800、整机再补 199 → free 600 / zram 499，`step.groups` 是整机回收前的快照）与 AN（压缩比 2.5：`x_need` 500 回退 499 → cost 199 / free 500）
- [ ] 知道 `x_need = ceil(gap × r / (r − 1))` 为什么只是连续近似、为什么要回退到满足 `x − int(x / r) >= gap` 的最小整数，以及 `_reclaim = _reclaim_files + _swap_out` 两个原语为什么拆出来（整机回收两段阶梯直接复用，且旧行为逐字段不变）
- [ ] 能用 `memcg_global_whatif.run_memcg_global_grid`（`code/python/sysperf/memcg_global_whatif.py`）扫整机联动层：说出 4 类轴写法（`link.min_kb / link.low_kb / link.protect_low` 与 `group.<组名>.low_kb`，组内 high / max / oom_group 归 `memcg_whatif`）、派生指标 `free_floor_kb / under_min_peak_kb / protected_steps_total / first_under_min_step`、`global_donor_steps.<组名>` / `global_donor_steps_total` 与 `*_total`（仍是组内口径）的区别，以及非法组合报 `参数组合 {...} 非法: ...` 带 `__cause__`
- [ ] 能复述走查 AO ~ AV：AO（`protect_low` True → 300 / 450 / 150 / protected 1，False → 399 / 500 / 199 / 0）、AP（`group.bg.low_kb` 0 / 600 与 `protect_low` 关 / 开逐字段等价）、AQ（`link.low_kb` 400 / 500 / 600 → 换出 199 / 300 / 300、free 400 / 450 / 450、`group.fg.usage_kb` 701 / 600 / 600）、AR（`marginal("link.protect_low", "global_swapped_kb") = {True: 249.5, False: 299.0}`；low 400 时保护开 / 关 swapped 都是 199、只有 `protected_steps_total` 区分）、AS（gamma low 0 → 400：换出 199 / free 600 / 文件页 200 全相同，但供体从 gamma 换成 beta，`global_donor_steps.gamma` 1 → 0）、AU（走查 AL 上 min 200 vs 300：`under_min_steps` 0 vs 2、`under_min_peak_kb` 0 vs 100、`first_under_min_step` None vs 1、some 17.0 vs 30.0 / full 0.0 vs 12.0）、AV（`free_kb` 必须标 `maximize=["free_kb"]`，否则 `pareto(["global_swapped_kb", "free_kb"])` 只剩 `group.bg.low_kb=600`）
- [ ] 能说清整机换出代价的折算口径（`GlobalLinkConfig.compress_ms_per_mb / swap_cost_some_per_mb` 默认 0.0，`round(swapped_kb × 系数 / 1024, 3)`；`observe(action)` 之后 `add_some(swap_cost_some)`，`compress_ms` 只记账不反推 PSI；只记整机 `global_compress_ms / global_swap_cost_some`，组内 `groups.*.compress_ms / psi_*` 保持 0.0），并复述走查 AW（保护开 300 kB → 1.172 ms / 2.344 → some 4.344；保护关 399 kB → 1.559 / 3.117 → some 5.117；系数 0 回 2.0）与走查 AX（走查 AJ 5 步累计 compress 8.984 ms / swap_cost_some 17.969 → some 53.969 / full 3.0、峰值 53.969 / 12.0）
- [ ] 能用 `memcg_global_cost_benefit.run_memcg_global_cost_benefit_scan`（`code/python/sysperf/memcg_global_cost_benefit.py`）做整机联动的代价-收益预设扫描：固定 `link.low_kb × link.protect_low` + 可选 `link.compress_ms_per_mb / link.swap_cost_some_per_mb` 两轴、`MemcgGlobalCostBenefitReport` 的 `find`（可选轴须给齐）/ `pareto`（默认 `under_min_peak_kb / compress_ms / swap_cost_some / zram_peak_kb`，可 `maximize`）/ `score` / `grid`，并复述走查 AY（4 行 swapped `[199, 199, 300, 399]`、compress `[0.777, 0.777, 1.172, 1.559]`、some `[3.555, 3.555, 4.344, 5.117]`）、AZ（compress 轴只动 `compress_ms [0.0, 0.0, 1.172, 1.172]`、swap_cost_some 轴改整机 some `[2.0, 4.344, 2.0, 4.344]`）、BA（走查 AL 场景两行同为 free_floor 200 / under_min 2 步峰值 100 / compress 0.781 / some 31.172 / full 12.0，默认 `pareto()` 只留 low 400）、BB（默认前沿 `[(400, True)]`、带 `maximize=("free_floor_kb",)` 3 行前沿、`score({"zram_peak_kb": 1.0, "protected_steps_total": 0.5})` = `[0.0, 0.5, 1.0, 1.01]`）与 BC（`find` 缺轴报 `匹配到 n 行，请补全其余轴: …`、无匹配 `KeyError`）
- [ ] 能说清整机联动层的组可压缩性口径：`MemcgGroupConfig.compressibility`（c ∈ (0, 1]、默认 1.0、加在字段表末尾、非法报 `compressibility 必须在 (0, 1] 内`，自动进 `memcg_whatif.GROUP_FIELDS` 的 `group.<组名>.compressibility` 轴但纯组内回放不改变任何指标）与 `GlobalLinkConfig.zram_compress: Optional[ZramCompressConfig] = None`（默认不启用；构造期调 `validate_zram_compress_config`：order 非法 / 系数为负或 NaN 即 `ValueError`），以及 `MemcgSimulator._swap_out(group, need_kb, ratio=None)` 的临时压缩比只影响 `orig_capacity` 与 `cost = int(x / ratio)`
- [ ] 能复述整机回收阶梯二的非线性口径与顺序：`r_eff = R / (R − c·(R − 1))`、`x_need` 回退到满足 `x − int(x / r_eff) >= gap` 的最小整数、`swapped_by_group` 按组取 c 求和 `zram_compress_ms`、`cost_some = round(ms × some_per_compress_ms, 3)` 在**线性** `swap_cost_some` 的 `add_some` 之后叠加（只在 > 0.0 时调用、封顶 some_max、不改 full 与连续 direct 计数），新字段 `GlobalLinkStep.zram_compress_ms / zram_compress_cost_some`、`summary()` 的 `global_zram_compress_ms / global_zram_compress_cost_some`、`GLOBAL_SUMMARY_KEYS` 17 → 19、`MemcgGlobalCostBenefitRow` 两新键
- [ ] 能复述走查 BN（c=0.5：r_eff 1.5、x_need 598、换出 300 / cost 200 → free 400 / zram 200、耗时 2.25 ms → some 11.0；c=1.0：299 / 500 / 99、1.495 ms → some 7.98；`zram_compress=None` 忽略 c、some 2.0）、BO（alpha 1.0 换 200 cost 66 → beta 0.5 gap 166 换 400 cost 266 → free 568 / zram 332 / swapped 600；耗时 1.0 + 3.0 = 4.0 ms → some 18.0；无 zram 对照 448 / 600 / 148）、BP（步 1 线性 1.49 ms / 0.582 → 2.582，非线性 2.235 ms / 8.94 → some 11.522；步 2 ok 衰减 5.761；线性-only 对照 149 / 600 / 49 / 0.745 / 0.291 → some 2.291）
- [ ] 能复述走查 BQ（zram 只有 100：步 1 `orig_capacity int(100×1.5)=150` → 换出 150 cost 100 → free 350、耗时 1.125 ms → some 6.5；步 2 free 50 < min 100 → direct、zram 满换出 0 → `under_min_kb=50`、some 21.5 / full 0.0、`under_min_steps=1`）、BR（组内 high 200 回收 300 仍按 ratio 3.0 → zram 100 而非 200，非线性两键 0.0、组 PSI 15.0、整机 some 0.0）、BS（`memcg_global_cost_benefit` 两行：low 400 → swapped 298 / ms 2.235 / cost_some 8.94 / some 10.94；low 500 → 300 / 2.25 / 9.0 / 11.0；`pareto(("zram_compress_ms", "under_min_peak_kb"))` 只留 low 400、`score({"zram_compress_cost_some": 1.0})` = `[0.0, 1.0]`）与 BT（low 500 + `protect_low=False`：fg 只能换 300 → 缺口递补给 bg（c=1.0）再换 149 → free 500 / zram 249 / swapped 449、一步内混合两种压缩比 `2.25 + 0.745 = 2.995 ms` → some 13.98；4 点扫描 swapped `[298, 298, 300, 449]`、donor_steps `[1, 1, 1, 2]`），以及 `bench_memcg_global_zram_compress.py` 三项基准的断言值
- [ ] 能用 `memcg_global_whatif` 扫 7.27 两条新轴：`link.zram_compress.<6 字段>`（`ZRAM_COMPRESS_FIELDS`，要求基准 `link.zram_compress` 非 None）与 `group.<组名>.compressibility`（`GLOBAL_GROUP_FIELDS == {"low_kb", "compressibility"}`），并说出 `LINK_AXIS_FIELDS` 仍 5 项、`link.zram_compress` 单独出现 / `link.zram_compress.bogus` / `group.bg.high_kb` 各报什么错
- [ ] 能复述走查 BU ~ BZ：BU（k 0 / 2 / 4 → ms 恒 2.25、cost_some 0.0 / 4.5 / 9.0、some 2.0 / 6.5 / 11.0）、BV（c 0.25 / 0.5 / 1.0 → r_eff 1.2 / 1.5 / 3.0、x_need 1 195 / 598 / 299、free 350 / 400 / 500、zram 250 / 200 / 99、2.625 / 2.25 / 1.495 ms → some 12.5 / 11.0 / 7.98）、BW（b × h 2×2 → 1.5 / 3.0 / 2.25 / 3.75 ms、some 8.0 / 14.0 / 11.0 / 17.0，swapped 全 300）、BX（k × c 2×2 → some 2.0 / 2.0 / 11.0 / 7.98，`score({"sys_psi_some_avg10": 1.0})` = `[0.0, 0.0, 0.664444, 1.0]`，`pareto((sys_psi_peak_some_avg10, zram_peak_kb))` 只留 (0.0, 1.0)）、BY（order / decompress / copy 三条惰性轴四点逐字段相同）与 BZ（非法 order / c=0.0 / 未配 zram 报 `参数组合 … 非法`，未配 zram 时 c 轴空转 299 / 500 / 99 / some 2.0）
- [ ] 知道主效应 `marginal` 是 `sum / len` 算术均值（9.49 那格末位差 1 ulp，断言前统一 `round(v, 6)`），以及 `pivot_n` 的键列顺序按 `axes` 给定顺序而不是网格轴顺序
- [ ] 知道 `memcg_global_cost_benefit.PARETO_METRICS` 7.27 起 6 键（补 `zram_compress_ms / zram_compress_cost_some`）、`OPTIONAL_AXES` 7.27 时仍 2 条（7.28 起 6 条，见 4.13；7.31 起 9 条，见 4.16），并能复述走查 CA（默认 `pareto()` 仍只留 low 400；未配 zram 的旧报告前沿不变）与 `bench_memcg_global_zram_whatif.py` 三项基准的断言值（200 / 150 / 2 000 轮，预算各 3 000 ms）
- [ ] 能用 `memcg_global_cost_benefit.run_memcg_global_cost_benefit_scan` 扫 7.28 的 4 条非线性轴：`zram_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_some_per_compress_ms` 与 `compressibility_group` + `group_compressibility`，说出轴序 `low_kb → protect_low → [compress_ms_per_mb] → [swap_cost_some_per_mb] → [zram 三轴] → [group.<组>.compressibility]`、`OPTIONAL_AXES` 6 条、行 4 个新快照与报告 5 个新属性 / `find` 4 个新关键字，以及 `group_compressibility 轴需要同时指定 compressibility_group` / `compressibility_group 需要同时提供 group_compressibility` / `未知的组: 'x'（可用的组: bg, fg）` / `<名> 不能为空` / `参数组合 … 非法` 各自的触发条件
- [ ] 能复述走查 CB ~ CG：CB（默认扫描新快照 5.12 / 10.24 / 4.0、group_compressibility None；未配 zram 三条快照 None 且 c 轴空转 299 / 500 / 99 / some 2.0）、CC（k 0 / 2 / 4 × low 400 / 500 → cost_some 0.0 / 4.47 / 8.94 与 0.0 / 4.5 / 9.0、some 2.0 / 6.47 / 10.94 与 2.0 / 6.5 / 11.0、score `[0.0, 0.0, 0.496667, 0.5, 0.993333, 1.0]`）、CD（b × h 2×2 → 1.5 / 3.0 / 2.25 / 3.75 ms、some 8.0 / 14.0 / 11.0 / 17.0）、CE（c 0.25 / 0.5 / 1.0 → free 350 / 400 / 500、zram 250 / 200 / 99、ms 2.625 / 2.25 / 1.495、some 12.5 / 11.0 / 7.98、`score({"free_floor_kb": 1.0}, maximize=("free_floor_kb",))` = `[0.0, 0.666667, 1.0]`）、CF（k × c 2×2 → some 2.0 / 2.0 / 11.0 / 7.98、marginal round 6 `{0.5: 6.5, 1.0: 4.99}` / `{0.0: 2.0, 4.0: 9.49}`、`score({"zram_compress_cost_some": 1.0})` = `[0.0, 0.0, 0.664444, 1.0]`）与 CG（空轴 / 组轴配对 / 未知组 / 非法系数与 c / 未配 zram 扫 zram 轴 / max_points 16 点 / 混排轴序）
- [ ] 知道 `bench_memcg_global_cost_benefit_zram_axes.py` 三项基准的断言值（CE 200 轮每轮合计 swapped 899 / free_floor 1 250 / zram_peak 549 / ms 6.37 / cost_some 25.48 / some 31.48；CF 150 轮每轮合计 swapped 1 198 / free_floor 1 800 / zram_peak 598 / ms 7.49 / cost_some 14.98 / some 22.98；查询 2 000 轮每轮 marginal 14.48 / pivot 7.98 / score(−1) 1.0 / 前沿 1 点 / cost_some 5.98；预算各 3 000 ms）
- [ ] 能说清整机联动层的 LMKD 兜底口径（7.29）：`GlobalLinkConfig.lmkd: Optional[LinkLmkdConfig] = None`（加在字段表末尾、默认不做整机杀进程）、`LinkLmkdConfig(min_adj=900, kill_timeout_ms=1000, kill_heaviest=True)` 的三条校验文案（`min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`）、`GlobalLinkKill(ts_ms, group, pid, name, oom_score_adj, freed_kb, reason="lmkd_under_min")`、`GlobalLinkStep.kills / blocked_reason` 与 `summary()` 追加的 `lmkd_kills / lmkd_blocked_steps / lmkd_blocked_reason_counts / lmkd_killed_pids` 四键
- [ ] 能复述 LMKD 兜底的单步顺序与循环（整机回收 → `observe` → 线性换出代价 `add_some` → 非线性 zram 压缩 `add_some` → `_lmkd_fallback` → 每杀一次 `sys_psi.relieve()` → `under_min = max(0, min_kb − free_kb)`），并说出冷却为什么默认让「同一步最多杀一个」（杀完距 last 0 ms < `kill_timeout_ms` → `blocked_reason="kill_timeout"`；`kill_timeout_ms=0` 才能同步连杀）、先查冷却再挑 victim 的顺序（`kill_timeout` 优先于 `no_victim`）、`lmkd_blocked_steps` 按步计数
- [ ] 能说清 LMKD victim 选择与 `memory.low` 的关系：跨全部组存活成员、`oom_score_adj >= min_adj`（`adj == min_adj` 可杀）、走 `lmkd.select_victim(kill_heaviest)`（True 同分比 rss 再比 pid 最大 / False 取 pid 最小）、释放量 = anon + file + zram 压缩块、`memory.low` 只拦整机回收不拦 LMKD、LMKD 击杀不进 `groups.<组>.killed_pids` / `memory.events.oom` / 组 `memory.pressure`
- [ ] 能复述走查 CH ~ CL：CH（单组 app、zram 上限 0、`min_adj 600`：杀 adj 700 的 `app_bg` 释放 800 → free 900 / some 15.0 → 6.0 / under_min 0）、CI（冷却 1000、ts 0 / 500 / 1000：步 1 杀 v1 后 `kill_timeout`、under_min 100、some 6.0；步 2 无 kill some 21.0 / full 0.0；步 3 杀 v2 → free 200、36.0 / 12.0 → 14.4 / 4.8；`lmkd_kills 2 / blocked_steps 2 / under_min_steps 2`）、CJ（`no_victim`：under_min 100 / some 15.0；保护组 bg usage 1000 ≤ low 1000 整机回收不动但 LMKD 杀 `bg_worker` 释放 1000 → free 1100 / some 6.0）、CK（`kill_heaviest=True` 顺序 [403, 402, 401] / False [402, 403, 401]、`fg_top` adj 0 不杀、3 连杀 relieve 15.0 → 6.0 → 2.4 → 0.96、fg usage 300 / bg usage 0）、CL（走查 BQ 底座：步 1 kswapd 换 150 → free 350 / zram 100 / ms 1.125 → some 6.5；步 2 direct 后杀 `app_cache` 释放 anon 850 + zram 块 100 = 950 → free 1000 / zram_used 0 / some 21.5 → 8.6）与 `lmkd=None` 旧口径对照
- [ ] 知道 `bench_memcg_global_lmkd.py` 三项基准的断言值（`memcg_global_lmkd_under_min_kill` 500 轮：每轮 free 900 / freed 800 / kills 1 / some 6.0 / 峰值 15.0；`memcg_global_lmkd_cooldown_chain` 100 轮：每轮 kills 2 / blocked 2 / under_min_steps 1 / free 200 / some 14.4 / full 4.8；`memcg_global_lmkd_victim_choice` 200 轮：两变体共 6 杀 / free 各 500 / some 各 0.96；预算各 3 000 ms）
- [ ] 能说清整机联动 what-if 的 LMKD 兜底轴口径（7.30）：`link.lmkd.min_adj / kill_timeout_ms / kill_heaviest` 接入 `memcg_global_whatif`（`LMKD_AXIS_PREFIX / LMKD_FIELDS / LMKD_BLOCKED_REASONS`，要求基准 `link.lmkd` 非 None，换出的 `LinkLmkdConfig` 走 `validate_link_lmkd_config`），`GLOBAL_SUMMARY_KEYS` 19 → 21（`lmkd_kills / lmkd_blocked_steps` 进扁平化），`flatten_global_link_summary` 把 `lmkd_blocked_reason_counts` 摊成固定两列 `.kill_timeout / .no_victim`（缺省 0、未知原因也补列），`lmkd_killed_pids` 不进扁平化（7.32 起点级明细字段 `lmkd_killed_pids / lmkd_blocked_reason_counts / lmkd_kill_records` 与 `detail_rows()` 承载，见 4.17）
- [ ] 能复述走查 CM ~ CR：CM（`min_adj [750, 800, 850]`：750 / 800 等价 kills 2 / blocked 2 / under_min 2 / free 200 / some 14.4 / full 4.8 / usage 200 / pids [101, 102]；850 kills 1 / blocked 3（2 + 1）/ under_min 3 / free 100 / some 36.0 / full 12.0 / usage 300 / pids [101]）、CN（`kill_heaviest [True, False]`：True 杀 h(303) 释放 400 → 1 杀 / free 400 / some 6.0 / usage 700；False 杀 301 → 302 → 303 → 3 杀 / free 600 / some 0.96 / usage 500）、CO（`kill_timeout_ms [0, 1000, 2000]`：kills `[2, 2, 1]`、blocked `[0, 2, 3]`、under_min `[0, 2, 3]`、free `[200, 200, 100]`、some `[6.4, 14.4, 36.0]`、full `[0.0, 4.8, 12.0]`、direct `[1, 3, 3]` / kswapd `[2, 0, 0]`）、CP（2×2 + marginal / pivot / pivot_n / pareto / score / find / rows）、CQ（扁平化 / `lmkd=None` 零值基线 / 基准 lmkd 透传）、CR（`参数组合 {link.lmkd.min_adj=900} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`、`min_adj 必须在 [0, 1000] 之间`、`kill_timeout_ms 不能为负`、`kill_heaviest 必须是 bool`、`参数网格共 6 个点，超过 max_points=2`、`min_adj [0, 1000]` 边界合法值）
- [ ] 知道 `bench_memcg_global_lmkd_whatif.py` 三项基准的断言值（`memcg_global_lmkd_whatif_min_adj` 150 轮：每轮 kills 5 / blocked 7 / under_min 7 / free 500 / some 64.8；`memcg_global_lmkd_whatif_kill_heaviest` 200 轮：每轮 kills 4 / free 1 000 / some 6.96 / peak 30.0；`memcg_global_lmkd_whatif_mixed_queries` 100 轮：每轮 kills 6 / blocked 8 / under_min 8 / some 92.8 + 6 个查询；预算各 3 000 ms）
- [ ] 能说清整机联动代价-收益预设扫描的 LMKD 兜底轴口径（7.31）：`lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest` → `link.lmkd.min_adj / kill_timeout_ms / kill_heaviest`（复用 4.15 的 `parse_global_axis / apply_global_axes`，轴序追加在 `group.<组>.compressibility` 之后），行末尾 7 个新字段（LMKD 账本 `lmkd_kills / lmkd_blocked_steps / lmkd_blocked_kill_timeout / lmkd_blocked_no_victim` + 快照 `lmkd_min_adj / lmkd_kill_timeout_ms / lmkd_kill_heaviest`，未配 lmkd → 快照 None、四键 0），`_row_summary` 加 4 个 LMKD 指标，`OPTIONAL_AXES` 6 → 9、报告末尾 3 条轴属性、`find` 3 个新关键字，`PARETO_METRICS` 仍 6 键
- [ ] 能复述走查 CS ~ CX：CS（默认扫描快照 `(800, 1000, True)`、kills 2 / blocked 2（2 + 0）/ some 14.4 / full 4.8；`lmkd=None` 快照 None、四键 0、some 45.0 / full 24.0）、CT（`kill_timeout_ms [0, 1000, 2000]`：kills `[2, 2, 1]`、blocked `[0, 2, 3]`、under_min_steps `[0, 2, 3]`、some `[6.4, 14.4, 36.0]`、full `[0.0, 4.8, 12.0]`、峰值 some `[15.0, 36.0, 36.0]`、默认前沿 `[0 行]`、3 指标前沿 `[0 行, 2000 行]`、`score` 顺序 `[1.0, 1.0, 1.666667]`）、CU（2×2：kills `[2, 2, 1, 1]`、blocked `[0, 2, 3, 3]`、kill_timeout `[0, 2, 0, 2]`、no_victim `[0, 0, 3, 1]`、some `[6.4, 14.4, 36.0, 36.0]`、`score({"lmkd_kills": 1.0, "lmkd_blocked_steps": 1.5})` 顺序 `[1.0, 1.5, 1.5, 2.0]`、`score({"lmkd_blocked_kill_timeout": 1.0})` 顺序 `[0.0, 0.0, 1.0, 1.0]`、`find` 缺轴报 `请补全其余轴: lmkd_kill_timeout_ms`、`marginal("link.lmkd.min_adj", "lmkd_kills") = {800: 2.0, 850: 1.0}`）、CV（CN 底座 `kill_heaviest [True, False]`：kills `[1, 3]`、free_floor `[400, 600]`、some `[6.0, 0.96]`、默认前沿只留 True 行、`pareto(("lmkd_kills", "sys_psi_some_avg10"))` 两行都在）、CW（CN 底座 `min_adj [800, 900, 950]`：kills `[1, 1, 0]`、blocked `[0, 0, 1]`、950 行 `under_min_peak 300` / `free_floor 0` / some 15.0，5 轴顺序 `min_adj → kill_timeout_ms → kill_heaviest`）与 CX（`<名> 不能为空`、`lmkd=None` 扫 LMKD 轴报 `参数组合 {link.low_kb=500, link.protect_low=True, link.lmkd.min_adj=900} 非法: link.lmkd.* 轴需要 base link 已配置 lmkd（LinkLmkdConfig）`、`min_adj 必须在 [0, 1000] 之间` / `kill_timeout_ms 不能为负` / `kill_heaviest 必须是 bool`、`参数网格共 8 个点，超过 max_points=6`、`min_adj [0, 1000]` 边界）
- [ ] 知道 `bench_memcg_global_cost_benefit_lmkd_axes.py` 三项基准的断言值（`memcg_global_cost_benefit_lmkd_timeout` 100 轮：每轮 kills 5 / blocked 5 / under_min_steps 5 / under_min_peak 200 / free_floor 400 / some 56.8 / full 16.8 / 峰值 some 87.0 / 峰值 full 24.0；`memcg_global_cost_benefit_lmkd_mixed` 80 轮：每轮 kills 6 / blocked 8 / kill_timeout 4 / no_victim 4 / under_min_steps 8 / some 92.8 / 峰值 some 123.0 / free_floor 500 / score(-1) 2.0；`memcg_global_cost_benefit_lmkd_heaviest` 60 轮：每轮 kills 8 / blocked 2 / no_victim 2 / under_min_steps 2 / under_min_peak 600 / free_floor 2 000 / some 43.92 / 峰值 some 90.0；预算各 3 000 ms）
- [ ] 能说清整机联动层的 LMKD 击杀明细口径（7.32）：`LMKD_DETAIL_KEYS = ("lmkd_killed_pids", "lmkd_blocked_reason_counts", "lmkd_kill_records")`，点是末尾 3 个默认字段（`()` / `{}` / `()`，`lmkd=None` 或没杀没被挡恒空），`kill_record_dict` 键序 `ts_ms / group / pid / name / oom_score_adj / freed_kb / reason`；`killed_pids / blocked_reason_counts（dict 副本）/ kill_records` 都委托 `find(params)`；明细字段仍不进 `summary` / `_row_summary` / `pareto / score`（当指标报 `未知指标 …`）
- [ ] 能复述走查 CY ~ DE：CY（`min_adj [800, 850]` → pids `[(101, 102), (101,)]`、`{"kill_timeout": 2}` 与 `{"kill_timeout": 2, "no_victim": 1}`、记录 ts `[0, 1000]` / `[0]`）、CZ（CN 底座 heaviest True 1 条 h(303) 释放 400 / False 3 条 301 → 302 → 303 释放 600）、DA（`kill_timeout_ms [0, 1000, 2000]` → 记录 ts `[0, 0]` / `[0, 1000]` / `[0]`）、DB（what-if `detail_rows()` 5 键、与 `rows(metrics)` 互补、副本隔离）、DC（代价-收益 3 行明细 + `report.detail_rows()` 16 键 + 默认前沿 `[0 行]` / `score` `[1.0, 1.0, 1.666667]` 不变）、DD（`lmkd=None` 零值基线：pids `()` / `{}` / `()`、free_floor 0 / under_min_steps 3 / some 45.0 / full 24.0；旧 16 位置参数默认值）、DE（`values("lmkd_killed_pids")` 报未知指标、`{}` 匹配到 2 个点、未知轴 / `KeyError`、`lmkd=None` 扫轴守卫、`kill_heaviest=1` 报 bool）
- [ ] 知道 `bench_memcg_global_lmkd_detail.py` 三项基准的断言值（`memcg_global_lmkd_detail_whatif` 120 轮：每轮 kills 3 / blocked 5 / pids 3 / records 3 / 原因原字典键 3 / 释放 300 / detail 行 2；`memcg_global_lmkd_detail_cost_benefit` 100 轮：每轮 kills 5 / blocked 5 / pids 5 / records 5 / 原因键 2 / 释放 500 / detail 行 3；`memcg_global_lmkd_detail_scale` 80 轮：每轮 kills 6 / blocked 14 / kill_timeout 4 / no_victim 10 / pids 6 / records 6 / 原因键 6 / 释放 600；预算各 3 000 ms）
- [ ] 能说清整机联动 LMKD 击杀跨点汇总视图的口径（7.33）：键序常量 `KILLS_BY_PID_KEYS = ("pid", "name", "group", "oom_score_adj", "kills", "freed_kb_total", "ts_ms")` 与 `KILL_TIMELINE_KEYS = ("ts_ms", "kills", "freed_kb_total", "pids", "points")`；模块级纯函数 `aggregate_kills_by_pid / aggregate_kill_timeline(point_kills)`（入参是「每点一个击杀序列」的任意可迭代对象）；`MemcgGlobalWhatIfResult.kills_by_pid / kill_timeline` 与 `MemcgGlobalCostBenefitReport.kills_by_pid / kill_timeline`（取自 `rows[*].lmkd_kill_records`，与 `grid` 同名视图逐字段一致）；外层键序 = 首次被杀的先后、`pids` 去重保序、`points` 同一步连杀只算 1 点、`kills` == 杀过它的网格点数、`ts_ms` 保留跨点重复且长度 == `kills`；没有击杀 → `{}` / `[]`；不改 `summary / _row_summary / pareto / score / detail_rows / OPTIONAL_AXES`（仍 9 条）
- [ ] 能复述走查 DF ~ DK：DF（`min_adj [800, 850]` → 101 `{kills 2, freed 200, ts (0, 0)}`、102 `{kills 1, freed 100, ts (1000,)}`；时间轴 `ts 0: kills 2 / freed 200 / pids (101,) / points 2`、`ts 1000: kills 1 / freed 100 / pids (102,) / points 1`）、DG（`kill_timeout_ms [0, 1000, 2000]` → 101 `{kills 3, ts (0, 0, 0)}`、102 `{kills 2, ts (0, 1000)}`；时间轴 `ts 0: kills 4 / pids (101, 102) / points 3`、`ts 1000: kills 1 / points 1`）、DH（CN 底座 heaviest `[True, False]` → 键序 `[303, 301, 302]`、303 `{kills 2, freed 800}`、时间轴只 1 条 `kills 4 / freed 1000 / pids (303, 301, 302) / points 2`）、DI（报告两个视图 == `grid` 同名视图；`pareto() == [rows[0]]`、`score` 顺序 `[0 行, 2000 行, 1000 行]` 不变）、DJ（`lmkd=None` → `{}` / `[]`，some 45.0 / full 24.0）、DK（多组混合：键序 `[101, 201, 102]`、201 group `bg`、时间轴 `ts 0: kills 3 / freed 500 / pids (101, 201) / points 2`；副本隔离；list / generator 入参）
- [ ] 知道 `bench_memcg_global_lmkd_summary.py` 三项基准的断言值（`memcg_global_lmkd_summary_whatif` 120 轮：每轮 pid 条目 2 / kills 3 / freed 300 / ts 戳 3 / 时间轴 2 条 / 时间轴 kills 3 / pids 2 / points 3；`memcg_global_lmkd_summary_cost_benefit` 100 轮：每轮 pid 条目 2 / kills 5 / freed 500 / ts 戳 5 / 时间轴 2 条 / kills 5 / pids 3 / points 4；`memcg_global_lmkd_summary_scale` 80 轮：每轮 pid 条目 2 / kills 6 / freed 600 / ts 戳 6 / 时间轴 2 条 / kills 6 / pids 3 / points 5；预算各 3 000 ms）
- [ ] 能说清整机联动跨点视图的子网格过滤与按点归属口径（7.34）：`select_subgrid(points, axis_names, axis_values, criteria)`（轴名经 `canonical_global_axis_name` 归一；`axis_names` 不删轴、`axis_values` 收窄为子网格实际出现过的取值且保持原顺序、点对象复用）；`MemcgGlobalWhatIfResult.subset(criteria=None, **kwargs)`（映射 + 关键字两用、同名轴关键字优先）与 `MemcgGlobalCostBenefitReport.subset(*, low_kb=None, …, lmkd_kill_heaviest=None)`（`None` = 不限制、`False / 0` 算给了；经 `REPORT_FIELD_AXES` 10 条映射 + `group_compressibility` 拼组轴，委托 `grid.subset()` + `replace`）；报错文案 `subset 至少需要一个轴条件` / `未知轴 ...（本网格的轴: ...）` / `无法识别的轴名 ...` / `轴 '...' 的取值 ... 不在本网格里（可选: [...]）` / `按条件 {...} 过滤后没有任何点` / `本次扫描没有扫轴 '...'（已扫轴: ...）` / `group_compressibility 过滤需要本次扫描指定了 compressibility_group`；`KILL_RECORD_KEYS = ("ts_ms", "group", "pid", "name", "oom_score_adj", "freed_kb", "reason")` 与两层 `kill_attribution()`（点 / 行顺序 + 击杀顺序，键序 = 点参数 → 7 个击杀键，报告行 = 11 个行参数快照 → 7 个击杀键，无击杀 `[]`，副本隔离）；不改 `summary / _row_summary / GLOBAL_SUMMARY_KEYS / PARETO_METRICS / OPTIONAL_AXES / detail_rows()`
- [ ] 能复述走查 DL ~ DQ：DL（CP 2×2 `min_adj [800, 850] × kill_timeout_ms [0, 1000]`：`subset(min_adj=800)` → 2 点 `values("lmkd_kills") [2, 2]`、`kills_by_pid()` 101 `{2, 200, (0, 0)}` / 102 `{2, 200, (0, 1000)}`、`kill_timeline()` `[(0, 3, 300, (101, 102), 2), (1000, 1, 100, (102,), 1)]`、`kill_attribution()` 4 行；`subset(min_adj=850, kill_timeout_ms=1000)` → 1 点只杀 101；链式 `(800)`→`(0)` 一步连杀 2 刀）、DM（空条件 / 未知轴 / 无法解析轴 / 取值越界 / `select_subgrid` 空点集 `按条件 {link.lmkd.min_adj=800} 过滤后没有任何点` / 子网格 `find` 多匹配报 `请补全其余轴: link.lmkd.kill_timeout_ms`）、DN（DF 3 行 pids `[101, 102, 101]` / 101 的点 `[800, 850]`；CN 底座 heaviest `[True, False]` 4 行 pids `[303, 301, 302, 303]`；`lmkd=None` → `[]`）、DO（DI 3 行报告 `subset(lmkd_kill_timeout_ms=1000)` → 1 行复用 `rows[1]`、属性收窄 / `grid.axis_values` 三轴 1 元组 / `kills_by_pid()` 101 `{1, 100, (0,)}` + 102 `{1, 100, (1000,)}` / `score == [(rows[0], 0.0)]`；`subset(low_kb=500, protect_low=True)` 3 行全留；链式 `timeout=0` 再 `low_kb=500`）、DP（未扫轴 / 缺组 / 非法取值报错；`lmkd=None` 报告 `subset(low_kb=500)` 空视图）、DQ（DI 报告 5 行 timeout `[0, 0, 1000, 1000, 2000]`、pids `[101, 102, 101, 102, 101]`，101 三档全杀 / 102 `[0, 1000]`；与 `grid.kill_attribution()` 7 个击杀键逐行一致）
- [ ] 知道 `bench_memcg_global_subset_attribution.py` 三项基准的断言值（`memcg_global_subset_attribution_whatif` 120 轮：每轮 2 次 subset / 留 3 点 / 5 条归属行 / 3 个 pid 条目 / 3 条时间轴；`memcg_global_subset_attribution_cost_benefit` 100 轮：每轮 2 次 subset / 留 4 行 / 7 条归属行 / 2 个 sub pid 条目；`memcg_global_subset_attribution_scale` 80 轮：每轮 2 次 subset / 留 5 点 / 13 条归属行 / 3 条时间轴；预算各 3 000 ms）
- [ ] 能说清整机联动跨点视图的 LMKD 阻断原因分布与归属口径（7.35）：常量 `BLOCKED_BY_REASON_KEYS = ("reason", "steps", "points", "max_per_point", "share")` 与 `BLOCKED_REASON_ROW_KEYS = ("reason", "blocked_steps")`；模块级纯函数 `aggregate_blocked_reasons(point_blocked)`（入参是「每点一个 原因 → 次数 映射」的任意可迭代对象；次数 <= 0 的条目忽略；外层键序 = 首次出现先后；`steps / points / max_per_point / share = round(steps / total, 6)`；空 → `{}`）；`MemcgGlobalWhatIfResult.blocked_reasons / blocked_reason_attribution` 与 `MemcgGlobalCostBenefitReport.blocked_reasons / blocked_reason_attribution`（取自 `rows[*].lmkd_blocked_reason_counts`，与 `grid` 同名视图逐字段一致；归属行 = 点参数 → 2 个归属键，报告行 = 11 个行参数快照 → 2 个归属键，只出次数 > 0 的原因，无阻断 → `[]`，副本隔离）；不改 `summary / _row_summary / PARETO_METRICS / OPTIONAL_AXES / detail_rows()`
- [ ] 能复述走查 DR ~ DW：DR（CP 2×2 网格 `values("lmkd_blocked_steps") == [0, 2, 3, 3]`、kill_timeout `{steps 4, points 2, max 2, share 0.5}`、no_victim `{steps 4, points 2, max 3, share 0.5}`、归属 4 行 `(800,1000,kt,2)/(850,0,nv,3)/(850,1000,kt,2)/(850,1000,nv,1)`；Σ steps 8、Σ points 4）、DS（`min_adj [750, 800, 850]` → kill_timeout 6 步 3 点 0.857143 / no_victim 1 步 1 点 0.142857；`subset(min_adj=850)` → 0.666667 / 0.333333，`subset(min_adj=750)` → 1.0）、DT（CN 底座 heaviest 两档与 `lmkd=None` 都 → `{}` / `[]`）、DU（DI 3 行报告 kill_timeout `{steps 5, points 2, max 3, share 1.0}`、归属 2 行 timeout `[1000, 2000]` / blocked_steps `[2, 3]`，与 `grid` 同名视图对照、`subset(0)` 空 / `subset(1000)` 2 步 / `subset(2000)` 3 步、`pareto() == [rows[0]]` 与 `score` 顺序 `[0, 2000, 1000]` 不变）、DV（`lmkd=None` 报告 `{}` / `[]`）、DW（纯函数：键序 `[kill_timeout, no_victim, unknown_reason]`、share 0.428571 / 0.428571 / 0.142857，0 / 负数忽略，单原因 share 1.0，`[{"no_victim": 1, "kill_timeout": 2}]` 键序 `[no_victim, kill_timeout]`，入参不被改写）
- [ ] 知道 `bench_memcg_global_blocked_reasons.py` 三项基准的断言值（`memcg_global_blocked_reasons_whatif` 120 轮：每轮 2 次聚合 / 4 个原因条目 / 7 条归属行 / 13 步被挡；`memcg_global_blocked_reasons_cost_benefit` 100 轮：每轮 2 次 subset / 2 个原因条目 / 3 条归属行 / 8 步被挡；`memcg_global_blocked_reasons_scale` 80 轮：每轮 2 次聚合 / 4 个原因条目 / 9 条归属行 / 20 步被挡；预算各 3 000 ms）
- [ ] 能说清整机联动跨点视图的 JSON / CSV 导出层口径（7.36）：`sysperf/memcg_global_export.py`（不 import whatif）的 `VIEW_KINDS / EXPORT_FORMATS / LIST_JOIN / 5 组列常量`、`view_records`（映射类按列常量重建、时间轴按列常量重建、归属明细保留原键序、`tuple → list`）、`view_columns`（固定口径回常量列、归属明细按首次出现求并集、空明细回退尾键 7 / 2 列）、`encode_cell`（`None → ""`、`bool → true / false`、tuple / list 用 `|` 连接、其余 `str()`）、`export_json`（默认 `indent=2`、`ensure_ascii=False`、末尾 `\n`、空视图 `"[]\n"`、非法 indent 报 `indent 必须是非负整数或 None，得到 …`）、`export_csv`（首行表头 + 行、`\n`、最少引号、缺列补空）、`export_view / result_view / export_result_view / export_all_views`，以及 `MemcgGlobalWhatIfResult.export` / `MemcgGlobalCostBenefitReport.export` 的委托关系；报错文案 `未知视图 'x'（可选: kills_by_pid, kill_timeline, kill_attribution, blocked_reasons, blocked_reason_attribution）` / `未知导出格式 'yaml'（可选: 'json', 'csv'）` / `<kind> 视图必须是映射（键 → 条目）` / `<kind> 视图必须是条目序列` / `<kind> 条目必须是映射，得到 <type>` / `<kind> 条目缺少键 'x'（需要: …）` / `<TypeName> 不支持视图 'kind'`；不改 5 张视图与 `summary / _row_summary / GLOBAL_SUMMARY_KEYS / PARETO_METRICS / OPTIONAL_AXES / detail_rows()`
- [ ] 能复述走查 DX ~ EC：DX（DF 网格 `min_adj [800, 850]` 5 视图 JSON：101 `{2, 200, [0, 0]}` / 102 `{1, 100, [1000]}`、时间轴 `ts 0 {2, 200, [101], 2}` + `ts 1000 {1, 100, [102], 1}`、击杀归属 3 行、kill_timeout `{4, 2, 2, 0.8}` + no_victim `{1, 1, 1, 0.2}`、阻断归属 3 行，`indent=None` 单行）、DY（5 视图 CSV 精确文本：`101,v1,app,900,2,200,0|0`、`0,2,200,101,2`、`800,0,app,101,v1,900,100,lmkd_under_min`、`kill_timeout,4,2,2,0.8`、`800,kill_timeout,2`）、DZ（CN 底座 bool 列 CSV `true / false`、无阻断 `"[]\n"` 与仅表头、`lmkd=None` 5 视图全空且表头回退尾键）、EA（DI 3 行报告：101 `{3, 300, [0, 0, 0]}` / 102 `{2, 200, [0, 1000]}`、击杀归属 5 行 18 键、阻断归属 2 行 13 键、首条 CSV `500,true,0.0,0.0,,,,,800,0,true,0,app,101,v1,900,100,lmkd_under_min`、无 `None / True / False`）、EB（`encode_cell` 全细项、`indent=True` 非法、缺键 / 类型错 / 未知格式报错、列并集 `("a", "reason", "blocked_steps", "b")`、`"a,b"` 加引号 `reason,blocked_steps,extra\n"a,b",1,x\n`、生成器入参、只读快照）与 EC（子网格 `subset(min_adj=850)` 阻断 0.666667 / 0.333333、子报告 `subset(timeout=1000)` 2 行击杀 + 1 行阻断、`subset(timeout=0)` 阻断空视图但击杀照常、`lmkd=None` 报告 `subset(low_kb=500)` 全空）
- [ ] 知道 `bench_memcg_global_export.py` 三项基准的断言值（`memcg_global_export_whatif` 120 轮：每轮 10 次导出 / 12 条记录 / CSV 行 17（3+3+4+3+4），合计 1 200 次导出 / 1 440 条记录；`memcg_global_export_cost_benefit` 100 轮：每轮 10 次导出 / 12 条记录 / CSV 行 17（3+3+6+2+3），合计 1 000 次导出 / 1 200 条记录；`memcg_global_export_scale` 80 轮：6 点网格每轮 10 次导出 / 18 条记录 / CSV 行 23（3+3+7+3+7），合计 800 次导出 / 1 440 条记录；预算各 3 000 ms，输出 `BENCH MEMCG_GLOBAL_EXPORT ALL PASS`）
- [ ] 能说清整机联动跨点网格的区间 / 多取值切片口径（7.37）：`sysperf/memcg_global_slice.py`（不 import whatif，只 import `whatif_query.format_params`）的 `AxisWindow(lo=None, hi=None, lo_inclusive=True, hi_inclusive=True)`（默认两端闭、`None` 不设界、只匹配非 bool 数值、`contains / matches`、构造期 7 类校验：flags 非 bool / 两端 None / 边界 bool 或非数值 / `lo > hi`（含 NaN）/ `lo == hi` 至少一端开区间报空区间）、`spec_matches(spec, value)`（`AxisWindow → contains`、`range` 非 bool 数值 `in`、`list/tuple/set/frozenset` 成员、dict 等映射报 `切片条件 ... 不支持（支持标量等值、list/tuple/set/frozenset 多取值、range 或 AxisWindow 区间）`、其余标量 `==`）、`slice_points(points, axis_names, axis_values, criteria, *, canonicalize=None)`（轴名归一回调；空条件 `slice_grid 至少需要一个轴条件` / 非映射 `切片条件必须是 轴名 → 取值 映射` / 未知轴 `未知轴 '...'（本网格的轴: ...）`；逐轴校验：区间切片 / range 切片无匹配 `没有匹配任何取值（可选: [...]）`、空多取值 `多取值切片不能为空`、成员或标量越界 `的取值 ... 不在本网格里（可选: [...]）`、映射条件 `的切片条件 {...} 不支持（...）`；多轴 AND、单轴 OR、保留点保序复用、收窄 `narrowed_axis_values` 不删轴且按原 `axis_values` 顺序、过滤后为空 `按条件 {轴=值} 过滤后没有任何点`）；`MemcgGlobalWhatIfResult.slice_grid(criteria=None, **kwargs)`（`criteria` 映射 + 关键字两用、关键字覆盖同名轴、委托 `slice_points(..., canonicalize=canonical_global_axis_name)`、返回新结果）与 `MemcgGlobalCostBenefitReport.slice_grid(criteria=None, **kwargs)`（`REPORT_SLICE_FIELDS` 11 个行字段经 `REPORT_FIELD_AXES` / `group_compressibility_axis(group)` 映射轴、`_row_view(row).params` 经 `spec_matches` 过滤复用行对象、`grid` = 子网格、轴元组收窄、报错 `未知的行字段 '...'（可用: ...）` / `group_compressibility 切片需要本次扫描指定了 compressibility_group` / `本次扫描没有扫轴 '...'（已扫轴: ...）`）；`subset / select_subgrid / aggregate_* / export` 与旧常量零改动、原网格与原报告不变
- [ ] 能复述走查 ED ~ EJ：ED（G3 9 点 `min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]`：`[900, 800]` 6 点收窄 `(800, 900)`、set / frozenset / tuple 同效、重复去重、两轴 4 点、kwargs 覆盖 3 点、单值 == `subset`）、EE（`AxisWindow(800, 850)` 6 点 / `lo=850` `(850, 900)` / `hi=800` `(800,)` / 开界 `(800,)` 与 `(900,)` / `(810, 860)` `(850,)` / 闭点 `(850, 850)` / 浮点 `(849.5, 900.5)` `(850, 900)` / 两轴 4 点）、EF（`range(800, 901, 50)` 9 点、`range(800, 900)` `(800, 850)`、`range(801, 899)` `(850,)`、负步长 `range(900, 799, -100)` `(800, 900)`、`timeout range(0, 501, 500)` `(0, 500)`）、EG（三层链式 `A 6 → B 4 → C 2` 点 `(800, 500)(900, 500)`，`B.find(...) is G.points[0]`、幂等、`export / blocked_reason_attribution / kills_by_pid / kill_timeline / subset` 照常、原网格不变）、EH（12 类报错文案 + `AxisWindow` 7 类构造校验）、EI（`slice_points` 假点 + `canonicalize=str.upper` + 非笛卡尔点集防御路径；`spec_matches` 细项）、EJ（DI 3 行报告 `[0, 2000]` 2 行复用 `rows[0]/rows[2]`、`AxisWindow(lo=1000)` `(rows[1], rows[2])`、`range(0, 1001, 1000)` `(rows[0], rows[1])`、单值 == `subset`、三字段 AND、6 类报错；`_plain_report` 1 行；CN 底座 `kill_heaviest [True, False]`：`[False]` 1 点 == `subset`、`{True, False}` 2 点、`AxisWindow(0, 1)` 与 `range(0, 2)` 无匹配）
- [ ] 知道 `bench_memcg_global_slice.py` 三项基准的断言值（`memcg_global_slice_whatif_multi` 200 轮：每轮 12 次 `slice_grid` / 保留 49 个点（6+6+4+6+3+6+3+3+2+4+4+2），合计 2 400 次切片 / 9 800 个保留点；`memcg_global_slice_window_scale` 100 轮：25 点网格每轮 14 次 `slice_grid` / 保留 165 个点（15+10+10+5+15+20+20+9+10+5+20+12+9+5）+ 1 次 `subset` 等价核对，合计 1 400 次切片 / 16 500 个保留点；`memcg_global_slice_cost_benefit` 150 轮：DI 3 行报告每轮 12 次 `report.slice_grid` / 保留 22 行（2+2+2+2+1+3+2+2+2+1+1+2），合计 1 800 次报告切片 / 3 300 行；预算各 3 000 ms，输出 `BENCH MEMCG_GLOBAL_SLICE ALL PASS`）
- [ ] 能说清整机联动跨点视图的阻断原因 × 参数轴透视口径（7.38）：`sysperf/memcg_global_reason_pivot.py`（纯标准库，只 import `whatif_query.require_axis`）的 `pivot_blocked_reasons(points, axis_names, axis_values, axes, *, canonicalize, reason_counts=None)`——`axes` 非空轴名序列、逐轴 `require_axis` 归一且不重复；返回 `原因 → {轴取值元组 → 阻断次数合计}`（原因只含出现过、按首次出现先后与 `blocked_reasons()` 键序一致；列按 axes 顺序 `itertools.product`、第 1 个轴最外层、每轴按 `axis_values` 顺序、每原因对每列都有一格且无阻断补 0；单元格 = 该列所有点该原因次数合计 int；不在 `axis_values` 展开列里的点整点跳过；无阻断 `{}`；只读、每次新建嵌套字典）；报错文案 `axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 '...'` / `...不能传映射 {...}` / `blocked_reason_pivot 至少需要一个轴` / `未知轴 '...'（本网格的轴: ...）` / `blocked_reason_pivot 需要 N 个不同的轴（'...' 重复）`；`MemcgGlobalWhatIfResult.blocked_reason_pivot(axes)` 与 `MemcgGlobalCostBenefitReport.blocked_reason_pivot(axes)`（委托 `self.grid`，轴名用 `report.axis_names`）的委托关系
- [ ] 能复述走查 EK ~ EP：EK（CP 2×2 `[min_adj]` → `kill_timeout {(800,): 2, (850,): 2}` / `no_victim {(800,): 0, (850,): 4}`；`[min_adj, timeout]` 4 列 `0/2/0/2` 与 `0/0/3/1`；`[timeout, min_adj]` 转置 `0/0/2/2` 与 `0/3/0/1`；`[timeout]` → kt `{0: 0, 1000: 4}` / nv `{0: 3, 1000: 1}`；列合计 kt 4 / nv 4 == 被挡 8；800 列 2 / 850 列 6）、EL（CM 单轴 `750/800/850` → kt `2/2/2` / nv `0/0/1`；`subset(850)` 列 `(850,)` → kt 2 / nv 1；`slice_grid([750, 850])` → kt `2/2` / nv `0/1`；`slice_grid([750])` 只出 kt `(750,): 2`）、EM（CN 底座 heaviest 两档 / `subset(true)` / `lmkd=None` 都 → `{}` 且 `is not`）、EN（DI 3 行报告 timeout `0/2/3`、low `{(500,): 5}`、protect `{(True,): 5}`、两轴 `0/2/3`、三轴 `0/2/3`、`subset(1000)` → 2、`subset(0)` → `{}`、`slice_grid([0, 2000])` → `0/3`、`lmkd=None` 基线 → `{}`）、EO（12 次非法调用报错文案）、EP（假点 / `canonicalize=str.upper` / 自定义 `reason_counts` / `count <= 0` 忽略 / 稀疏补 0 / 不可展开点整点跳过 / 空生成器 → `{}` / 生成器一致 / 副本隔离）
- [ ] 知道 `bench_memcg_global_reason_pivot.py` 三项基准的断言值（`memcg_global_reason_pivot_whatif` 150 轮：每轮 4 次 `blocked_reason_pivot` / 24 列（3+9+9+3），合计 600 次透视 / 3 600 列；`memcg_global_reason_pivot_scale` 100 轮：25 点网格每轮 4 次 / 50 列（5+5+25+15），合计 400 次透视 / 5 000 列；`memcg_global_reason_pivot_report` 120 轮：DI 3 行报告每轮 4 次 `report.blocked_reason_pivot` / 11 列（3+3+3+2），合计 480 次透视 / 1 320 列；预算各 3 000 ms，输出 `BENCH MEMCG_GLOBAL_REASON_PIVOT ALL PASS`）
- [ ] 能说清整机联动阻断原因透视表导出层口径（7.39）：`sysperf/memcg_global_export.py` 追加的常量 `PIVOT_REASON_COLUMN / PIVOT_COUNT_COLUMN` 与 `pivot_columns / pivot_records / export_pivot_json / export_pivot_csv / export_pivot`（摊平口径「原因插入序 × 行内插入序」、键序 `reason → 轴... → count`、`_json_ready` 元组 → list、空表 `[]` / `"[]\n"` / 只剩表头、CSV 复用 `encode_cell` 与 `\n` 换行最少引号、`export_pivot` 先校验 `fmt`、`export_pivot_json` 先校验 `indent`、`export_pivot_csv` 忽略 `indent`），以及 15 类校验（axes 字符串 / bytes / 映射 / 不可迭代 / 空 / 非字符串 / 保留列名 reason·count / 重复轴名；透视表非映射 / 行非映射 / 列键非元组 / 列键长度不符 / 非负整数计数；未知格式 / 非法 indent）；两层 `export_blocked_reason_pivot(axes, *, fmt="json", indent=2)` 的委托关系（what-if 先 `blocked_reason_pivot` 再用 `canonical_global_axis_name` 归一表头、报告委托 `self.grid`；`VIEW_KINDS` / `export_all_views` / `export(kind)` 不变）。
- [ ] 能复述走查 EQ ~ EV：EQ（CP 2×2：两轴 JSON 8 条（kill_timeout `(800,0):0 / (800,1000):2 / (850,0):0 / (850,1000):2`、no_victim `(800,0):0 / (800,1000):0 / (850,0):3 / (850,1000):1`）、键序 `reason → min_adj → timeout → count`、文本 == `json.dumps(records, indent=2) + "\n"`、CSV 表头 `reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count` + 8 行、单轴 `[min_adj]` `kill_timeout 800:2 / 850:2` 与 `no_victim 800:0 / 850:4`、轴序颠倒键序 `reason → timeout → min_adj → count` 且 `rev_counts == two_counts`；每原因 count 之和 == `steps` == 4）、ER（CM `min_adj [750, 800, 850]` 6 条 + `subset(850)` 2 条 + `slice_grid([750, 850])` 4 条 + `slice_grid([750])` 只剩 kill_timeout 1 条）、ES（CN 底座 / subset / `lmkd=None` → `"[]\n"` 与表头）、ET（DI 报告：timeout 3 条 `0:0 / 1000:2 / 2000:3`、`protect` JSON `true` is True 与 CSV `true`、三轴键序 `reason → low → protect → timeout → count`、`kill_timeout,500,true,0,0`、`subset(1000)` 1 条、`subset(0)` 空、`slice_grid([0, 2000])` `0:0 / 2000:3`、与 `grid` 逐字符一致）、EU（方法侧沿用 `blocked_reason_pivot` 8 类 axes 文案 + `未知导出格式 'xml'（可选: 'json', 'csv'）` + `indent 必须是非负整数或 None，得到 ...` + CSV 忽略 `indent=-1` + 报告侧 `未知轴 'link.lmkd.min_adj'（本网格的轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）` + 纯函数 15 类）、EV（`pivot_columns(["m","t"]) == ("reason","m","t","count")`、稀疏表不重排、CSV 引号 `"r,with""quote","a,b",1`、列键元组长度 1 且元素为元组 → JSON list / CSV `x|y`、`None` → `""`、`bool` / `float` 编码、indent 2 / 0 / None 精确 JSON）。
- [ ] 知道 `bench_memcg_global_pivot_export.py` 三项基准的断言值（`memcg_global_pivot_export_whatif` 150 轮：每轮 4 次导出 / 48 条记录（18+6+6+18），合计 600 次导出 / 7 200 条记录、原因分块、count 之和 == 被挡步数 21；`memcg_global_pivot_export_scale` 100 轮：每轮 4 次导出 / 160 条记录（50+50+30+30），合计 400 次 / 16 000 条，全网格 25 列与子网格 15 列 == product 顺序；`memcg_global_pivot_export_report` 120 轮：每轮 4 次导出 / 11 条记录（3+3+3+2），合计 480 次 / 1 320 条，JSON bool `is True`、CSV `kill_timeout,500,true,0,0`、count 之和 == 5；预算各 3 000 ms）。
- [ ] 能说清整机联动阻断原因透视的多口径（7.40）：`sysperf/memcg_global_reason_pivot.py` 的 `PIVOT_METRICS = ("steps", "points", "share")` 与 `pivot_blocked_reasons(..., metric="steps")`——`steps` 该列该原因阻断次数合计（int，默认，与 7.38 逐字段一致）、`points` 该列出现过该原因的网格点数（int，同列每点最多计 1）、`share` 列内占比 `round(该原因该列阻断次数 / 该列全部原因阻断次数合计, 6)`（float，列合计 0 恒 0.0、非零列和 ≈ 1.0），与 `blocked_reasons()[原因]["share"]`（全网格占比）区分；三种口径原因键序（首次出现）/ 列键序（`axes` 顺序的 product、每列补 0）一致；口径先于 `axes` 校验（未知口径 `未知透视口径 'bogus'（可选: 'steps', 'points', 'share'）`）；两层 `blocked_reason_pivot(axes, *, metric)` / `export_blocked_reason_pivot(axes, *, metric, fmt, indent)`（`metric="share"` 走 `allow_float=True`）；导出层 `allow_float` 默认 `False` 旧文案不变（`透视表计数必须是非负整数，得到 ...`）、`True` 放行非负 int / float（非法 `透视表占比必须是非负数值，得到 ...`）、非 bool 报 `allow_float 必须是 bool，得到 ...`、校验顺序 `pivot_records`（allow_float → axes → 结构）/ `export_pivot_json`（indent 先）/ `export_pivot_csv`（axes 先、忽略 indent）/ `export_pivot`（fmt 先）
- [ ] 能复述走查 EW ~ FD：EW（CP 2×2：steps `kt {(800,0):0,(800,1000):2,(850,0):0,(850,1000):2}` / `nv {0,0,3,1}`、points `kt {0,1,0,1}` / `nv {0,0,1,1}`、share `kt {0.0,1.0,0.0,0.666667}` / `nv {0.0,0.0,1.0,0.333333}`；单轴 `[min_adj]` share `kt {1.0,0.333333}` / `nv {0.0,0.666667}`；单轴 `[timeout]` share `kt {0.0,0.8}` / `nv {1.0,0.2}`；轴序颠倒 share 列序随 axes；`share == round(steps/列合计, 6)`、零阻断列 `(800,0)` 全 0.0、非零列和 ≈ 1.0；steps 合计 4 / points 合计 2 == `blocked_reasons()`）、EX（CM 单轴：points `kt {1,1,1}` / `nv {0,0,1}`、share `kt {1.0,1.0,0.666667}` / `nv {0.0,0.0,0.333333}`；`subset(850)` / `slice_grid([750,850])` / `slice_grid([750])` 列随子网格收窄）、EY（CN bool 轴底座 / `subset(kill_heaviest=True)` / `lmkd=None` 三种口径都 `{}`、`"[]\n"`、只剩表头）、EZ（DI 报告：steps `{(0,):0,(1000,):2,(2000,):3}`、points `{0,1,1}`、share `{0.0,1.0,1.0}`，与 `report.grid` 同口径；`[low]` / `[protect]` points 2 / share 1.0；两轴 / 三轴 `{0,1,1}` 与 `{0.0,1.0,1.0}`；`subset(1000)` `{1}` / `{1.0}`、`subset(0)` `{}`、`slice_grid([0,2000])` `{0,1}` / `{0.0,1.0}`）、FA（points 两轴 JSON 8 条 int、share 两轴 JSON 浮点 `0.0/1.0/0.0/0.666667/0.0/0.0/1.0/0.333333`、indent=None/0 逐字一致、CSV `kill_timeout,800,1.0 / 850,0.333333 / no_victim,800,0.0 / 850,0.666667`、三轴 share CSV `kill_timeout,500,true,0,0.0` 等）、FB（8 类非法口径 `未知透视口径 ...`、口径先于 axes、`未知导出格式 'xml'`、`indent 必须是非负整数或 None`、口径错先于 fmt、报错不改原结果）、FC（默认拒 `-1 / True / 1.0 / "3" / None / nan` 报 `透视表计数必须是非负整数，得到 ...`；`True` 放行 `0.5 / 0.0 / 1.0 / 2` 且类型原样；非法值报 `透视表占比必须是非负数值，得到 ...`；非法开关报 `allow_float 必须是 bool，得到 ...`；校验顺序）、FD（`PIVOT_METRICS` 常量；假点 4 点三口径；同列两点 `points` 计 2、`share` 列合计 12 → `0.583333 / 0.416667`；`count <= 0` 忽略；稀疏点整点跳过、列补 0 / 0.0；空点集 / 空生成器 / 全 0 → `{}`；生成器 == 列表；副本隔离）
- [ ] 知道 `bench_memcg_global_pivot_metrics.py` 三项基准的断言值（`memcg_global_pivot_metrics_whatif` 150 轮 × 每轮 4 次调用（两轴 points / 两轴 share / 单轴 min_adj share / 两轴 share CSV），合计 600 次调用；断言逐字段 == 参照表、points 列合计 == `blocked_reasons().points`、`share == round(steps/列合计, 6)` 且非零列和 ≈ 1.0、CSV `1 + 原因数 × 9` 行；`memcg_global_pivot_metrics_scale` 25 点网格 + 15 点子网格 100 轮 × 4 次（全网格 share / 全网格 points / 子网格 share / 子网格 share CSV），合计 400 次，25 / 15 列键序、子网格 CSV `1 + 子原因数 × 15` 行；`memcg_global_pivot_metrics_report` DI 3 行报告 + `slice_grid([0, 2000])` 2 行子报告 120 轮 × 4 次（报告 points / 报告 share / 报告 share CSV / 子报告 share CSV），合计 480 次，points `{0,1,1}`、share `{0.0,1.0,1.0}`、CSV `kill_timeout,0,0.0 / 1000,1.0 / 2000,1.0`、子报告 CSV `0,0.0 / 2000,1.0`；预算各 3 000 ms）。

- [ ] 能说清整机联动跨点网格派生指标过滤的口径（7.41）：`sysperf/memcg_global_filter.py`（纯标准库只读层，不 import whatif / slice，`metric_getter` 由调用方注入）的 `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`、frozen `MetricWhere(metric, op, value)`（构造期顺序：非空 str 名 → 合法 op → 非 NaN → `None` 阈值只配 `== / !=` → `bool` 阈值只配 `== / !=`）、`normalize_where`（`None` / 空序列 → `()`、单 `MetricWhere`、映射键恰好 `metric / op / value`、三元组 / 等长 list、任意可迭代序列保序幂等）、`describe_where`（`m op v 且 ...` / 空 `（空）`）、`metric_matches`（`None` 只认 `== / !=`、`bool` 只与 `bool` 比且只认 `== / !=`、`TypeError` 包成无法比较、`NaN` 按 Python 语义）、`filter_by_metrics`（AND、保序复用、短路、空条件不求值）、`narrow_axis_values`（不删轴、按原 `axis_values` 顺序收窄、未出现轴 `()`）；两层 `filter_grid(where=None, *, criteria=None, **kwargs)`（what-if 先 `subset()`，指标名 = `values()` 口径含 `lmkd_blocked_reason_counts.kill_timeout / .no_victim` 与 `first_under_min_step`、空结果 `按指标条件 ... 过滤后没有任何点（当前子网格共 N 个点）`；报告先 `slice_grid()`，指标名 = `_row_summary` 21 键、`first_under_min_step` 报 `未知的 MemcgGlobalCostBenefitRow 指标 '...'`、空结果 `... 没有任何行（当前子报告共 N 行）`；双空报 `filter_grid 至少需要一个指标条件（where）或轴条件（criteria / 关键字参数）`；只给轴 / 行条件等价 `subset / slice_grid` 返回新对象）；不改 `summary / _row_summary / GLOBAL_SUMMARY_KEYS / PARETO_METRICS / OPTIONAL_AXES` 与 7.34 ~ 7.40 任何输出
- [ ] 能复述走查 FE ~ FJ：FE（CP 2×2：`kills [2,2,1,1]` `== 1 / < 2 / <= 1` → `(850,0),(850,1000)`，`!= 1 / > 1 / >= 2` → `(800,0),(800,1000)`；四种写法等价且新对象；`blocked_steps >= 2` 的 `axis_values` 收窄；多条件 AND 混写仅 `(800,1000)`；`first_under_min_step == None` → `(800,0)`、`!= None` → 3 点；`no_victim >= 1` → `(850,0),(850,1000)`）、FF（`criteria` / 关键字轴条件 + where、同名轴关键字优先、只给轴条件等价 `subset`、子网格再过滤只 `(800,1000)`、过滤后 `blocked_reason_pivot` / `export("kills_by_pid")` / 透视 CSV 照常、链式 == 多条件、轴条件先于指标条件校验）、FG（`first_under_min_step >= 1` 在 None 点报错、`lmkd=None` 1 点基线 `== None` 保留 / `!= None` 空、`protect_low` 两档 `== True` / `!= True`、bool 与 1 / int 与 True 互比报错、未知指标与明细字段报错）、FH（pure 层逐条文案 / `NaN` / `inf` / 短路调用序列 / 生成器 / 收窄按原序）、FI（DI 3 行报告：`kills >= 2` → timeout `(0, 1000)` 2 行、`lmkd_blocked_kill_timeout >= 3` → 2000 行且 `kills_by_pid 101 {1, (0,)}` / `blocked_reasons kill_timeout 3 步 1 点 share 1.0` / `kill_timeline` 1 条 / CSV `kill_timeout,2000,3`、`under_min_steps >= 2` → `(1000, 2000)`、叠加 `slice_grid` / 关键字 / `criteria`、链式 == 多条件、空结果 / 未知指标 / 行条件先于指标条件、`lmkd=None` 1 行基线）、FJ（双空 / 多种非法 where / 两侧 `lmkd_kills >= "a"` 无法比较、报错不改原结果）
- [ ] 知道 `bench_memcg_global_metric_filter.py` 三项基准的断言值（`memcg_global_metric_filter_whatif` 300 轮 × 每轮 4 次 `filter_grid`（`kills >= 1` 4 点 / `[kills == 2, blocked_steps >= 2]` 1 点 / `blocked_steps >= 2` + `**{min_adj: 850}` 2 点 / `first_under_min_step != None` 3 点），合计 1 200 次调用 / 每轮留 10 点，点对象按 id 复用；`memcg_global_metric_filter_scale` 25 点网格 120 轮 × 4 次（`kills >= 0` 25 / `blocked_steps >= 0` 25 / 双条件 25 / `**{timeout: 1000}` + `blocked_steps >= 0` 5），合计 480 次 / 每轮留 80 点，轴条件子网格 `axis_values {MIN_ADJ:(800,825,850,875,900), TIMEOUT:(1000,)}`；`memcg_global_metric_filter_report` DI 3 行报告 150 轮 × 4 次（`kills >= 2` 2 行 / `blocked_steps >= 2` 2 行 / `criteria [0,1000]` + `kills >= 2` 2 行 / 链式 1 行），合计 600 次 / 每轮留 7 行，行与点按 id 复用；预算各 3 000 ms，输出 `BENCH MEMCG_GLOBAL_METRIC_FILTER ALL PASS`）

- [ ] 能说清派生指标过滤推广到其余四个 what-if / 代价-收益结果类的口径（7.42，闭合 7.41 遗留「`filter_grid` 只接在整机联动两层」）：`sysperf/memcg_global_filter.py` 新增 `FILTER_GRID_NO_CONDITIONS = "filter_grid 至少需要一个指标条件（where）"` 与 `check_filter_where(where)`（`normalize_where` 归一后为空即抛该文案，否则返回 `MetricWhere` 元组）；`lmkd_whatif.WhatIfResult` / `memcg_whatif.MemcgWhatIfResult` / `cost_benefit.CostBenefitReport` / `memcg_cost_benefit.MemcgCostBenefitReport` 各加 `filter_grid(where=None)`（四模块导出同一 `MetricWhere`），只按指标条件过滤（无 `subset / slice_grid`），复用 `filter_by_metrics` + `narrow_axis_values` 返回同类型新对象（点 / 行逐 id 复用、`axis_names` 保留、`axis_values` 收窄、未扫轴仍 `()`）；空结果 what-if 侧 `按指标条件 ... 过滤后没有任何点（当前网格共 N 个点）`、报告侧 `... 过滤后没有任何行（当前报告共 N 行）`
- [ ] 能复述走查 FK ~ FQ：FK（走查 D 4 点：`kills >= 1` 仅 P0、`axis_values {some (40.0,), thrash (50.0,)}`、四种写法等价、`reclaimed_file_kb >= 800` → P2/P3、`first_kill_step == None` → P1/P2/P3、链式 `kills == 0` → `>= 800` → `backpressure_steps <= 1` 报空「共 2 个点」）、FL（走查 O 6 点 / 走查 P 6 点：`throttled_steps == 0` → P0/P1/P5 high `(0, 1600)`、`>= 1` → P2/P3/P4、AND 仅 P3、`oom_kills_total >= 1` 报空；P 上 `oom_kills_total >= 1` → P2/P3 `group.app.killed_pids [[302], [302]]`、`first_oom_kill_step >= 1` 在 P0 报 `在该点为 None`）、FM（走查 G 4 行：`peak_some <= 26.0` → A/B some `(6.0,)`、未扫 15 轴 `()`、`pareto()` 只留 A、链式 `swap_cost_some_per_mb >= 1.0` → 仅 B、规范轴名按未知指标报 `未知的 CostBenefitRow 指标`、`zram_compress_order` 报 `不是数值`）、FN（走查 Q 12 行：`compress_ms >= 3.0` → 行 7/11 high `(1000, 1600)` zram `(1000,)` cm `(5.12,)`、`score({"compress_ms": 1.0}) == [(rows[11], 0.0), (rows[7], 1.0)]`、`free_floor_kb >= 3200` → 行 6/7/10/11、`compress_ms_per_mb >= 5.12` → 行 1/3/5/7/9/11）、FO（合成 3 点：6 运算符、字符串、NaN、`bool` / `None` 只认 `== / !=`、短路、链式）、FP（合成 4 轴 16 行：`REPORT_FIELD_AXES` 17 项、`kills >= 1` 8 行只收窄 cost、`zram_limit_kb == 1000` 8 行、链式 `compress_ms >= 4.0` 4 行）、FQ（合成 3 轴 8 行：`MEMCG_CB_REPORT_FIELD_AXES` 6 项、`throttled_steps >= 1` 4 行只收窄 `high_kb (1000,)`、`check_filter_where` 单条件四种写法与 6 种空输入、四模块 `MetricWhere is` 同一对象）
- [ ] 知道 `bench_whatif_filter_grid.py` 三项基准的断言值（`whatif_filter_grid_lmkd` 200 轮 × 每轮 4 次 `filter_grid` / 留 `1+2+3+2=8` 点，合计 800 次调用；`whatif_filter_grid_memcg` 150 轮 × 4 次 / 留 `3+3+1+6=13` 点，合计 600 次；`whatif_filter_grid_reports` 120 轮 × 8 次（CB 4 次留 `2+2+2+4=10` 行、Memcg CB 4 次留 `2+4+2+4=12` 行）/ 每轮留 22 行，合计 960 次；预算各 3 000 ms，`BENCH WHATIF_FILTER_GRID ALL PASS`；每项都断言点 / 行逐 id 复用、轴收窄、新对象、原网格 / 原报告不动）

- [ ] 能说清 `filter_grid` 布尔组合嵌套表达式的口径（7.43，闭合 7.42 遗留「`filter_grid` 只支持 AND」）：`sysperf/memcg_global_filter.py` 的 `FILTER_LOGIC_KEYS = ("all", "any", "not")` / `FILTER_MAX_DEPTH = 32`、frozen 节点 `MetricNot(child)` / `MetricAll(children)` / `MetricAny(children)`（构造期归一、同类型展平、`MetricNot` 不做双重取反消去）、`normalize_filter(where)`（空 → `None`、节点原样、映射 `{all|any|not}`、三元组、序列隐式 AND（单元素返回自身、多元素 `MetricAll`）、双重取反消去、超 32 层报错、幂等，平铺报错与 `normalize_where` 逐字一致）、`check_filter_expr(where)`（空 → `FILTER_GRID_NO_CONDITIONS`）、`describe_filter(node)`（` 且 ` / ` 或 ` / `非(...)`、复合孩子加括号、平铺输出与 `describe_where` 逐字符一致）、`filter_by_metrics` 改按表达式 `_eval_node` 求值（AND 遇假 / OR 遇真短路、空条件不求值）；旧 `normalize_where / describe_where / check_filter_where` 保留且仍只平铺；六个 what-if / 代价-收益结果类 `filter_grid` 统一走 `check_filter_expr` + `filter_by_metrics` + `describe_filter` 并导出同一组 `MetricWhere / MetricNot / MetricAll / MetricAny`。
- [ ] 能复述走查 FR ~ FW：FR（纯层节点 / 归一化 / 报错文案 / `describe_filter` / 合成 3 点调用序：OR `[(1,'k'),(2,'k'),(2,'n'),(3,'k')]`、AND `[(1,'k'),(1,'n'),(2,'k'),(3,'k'),(3,'n')]`、嵌套 `all(any(k>=1, n>=5), not(s=='z'))` 留 P0 / P1 且 `[(1,'k'),(1,'s'),(2,'k'),(2,'n'),(2,'s'),(3,'k'),(3,'s')]`）、FS（走查 D：OR → P0 / P2 / P3、NOT → P1 / P2 / P3、双重取反 → 仅 P0 轴 `(40.0,) / (50.0,)`、嵌套 → P0、`any(all(...), first_kill_step==None)` → 全 4 点，空结果 `kills >= 5 或 backpressure_steps >= 9` / `kills >= 1 且 (非(backpressure_steps == 0))`）、FT（走查 O / P：OR → P2 ~ P5、NOT → P2 / P3 / P4 `free_kb [2900, 3350, 2900]`、嵌套 → P0 / P1 / P2 / P4 / P5；P NOT `first_oom_kill_step==None` → P2 / P3 轴 `max_kb (1300,)` / `cr (2.0, 4.0)`）、FU（走查 G：OR `peak<=23 或 >=33` → r0 / r3、NOT `bp_steps>=2` → r2 / r3、嵌套 `all(any(bp_cms>=4 或 peak>=30), swap==2.56)` → r1 / r3）、FV（走查 Q：OR → 行 6 / 7 / 10 / 11、NOT `high==0` → 行 4 ~ 11、`all(not(high==0), free_floor>=3200)` → 行 6 / 7 / 10 / 11、嵌套 → 行 3 / 7 / 11）、FW（`check_filter_expr`、`_nest_not(32)` 归一为叶子 / `(31)` 为 `MetricNot(叶子)` / `(33)` 报 `指标条件嵌套超过最大深度 32`、`normalize_where({"any": [leaf]})` 报旧键错、`check_filter_where` 不变、六模块同一对象）。
- [ ] 知道 `bench_filter_logic.py` 三项基准的断言值（`filter_logic_lmkd` 200 轮 × 每轮 4 次 `filter_grid` / 留 `3+3+1+4=11` 点，合计 800 次调用；`filter_logic_memcg` 150 轮 × 每轮 4 次 / 留 `4+3+5+3=15` 点，合计 600 次调用；`filter_logic_reports` 120 轮 × 每轮 8 次 / 留 `9+19=28` 行（CB 2+2+2+3、Memcg CB 4+8+4+3），合计 960 次调用；预算各 3 000 ms，`BENCH FILTER_LOGIC ALL PASS`）。

- [ ] 能说清按单个派生指标排序取前 N 名 `top_grid` 的口径（7.44，闭合 7.43 报告遗留「`filter_grid` 没有排序 Top-N」）：`sysperf/whatif_query.py` 的 `_check_rank_args(metric, maximize)`（`metric 必须是非空字符串，得到 ...` / `maximize 必须是 bool，得到 ...`）/ `check_top_n(n)`（`>= 1` 的 int、bool 拒绝 → `n 必须是 >= 1 的整数，得到 ...`）/ `rank_points(points, metric, *, maximize=False, metric_value)`（校验顺序 metric → maximize → `points 不能为空`；`None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`、非数值走 `numeric_metric`、`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`；排序键 `(-值 if maximize else 值, 原点序)` 并列保原序；返回 `[(point, float)]`）/ `top_points(points, metric, n, *, maximize=False, metric_value)`（校验顺序 metric → maximize → n → 空点表，即 `rank_points(...)[:n]`，`n` 超点数返回全排序）；六个 what-if / 代价-收益结果类（`lmkd_whatif` / `memcg_whatif` / `cost_benefit` / `memcg_cost_benefit` / `memcg_global_whatif` / `memcg_global_cost_benefit`）各加 `top_grid(metric, n, *, maximize=False)` 并导出同一 `top_points`（`mod.top_points is top_points`），返回同类型新对象（点 / `rows` 按排名顺序逐 id 复用、`axis_names` 保留、`axis_values` 与 `REPORT_FIELD_AXES` / `high_kb` / `group_compressibility_axis` 等轴属性经 `narrow_axis_values` 收窄、原对象不变），与 `filter_grid` 可任意链式
- [ ] 能复述走查 FX ~ GC：FX（纯层：合成 5 点 `a(2) / b(1) / c(2) / d(3) / e(1)` 升序 `[(b,1.0),(e,1.0),(a,2.0),(c,2.0),(d,3.0)]`、降序 `[(d,3.0),(a,2.0),(c,2.0),(b,1.0),(e,1.0)]`、生成器 / 元组同结果、`top_points(..., 2)` → `[(b,1.0),(e,1.0)]`、单点 `n=3` → 1 条、`check_top_n(1)=1 / (10)=10`、全部报错文案与校验顺序 `metric → maximize → n → points 不能为空`、未知指标 `KeyError`、`NaN` 报 `指标 'm' 在该点为 NaN，无法排序`）、FY（走查 D 4 点：`kills` 升序前 2 → P1 / P2、`reclaimed_file_kb` 降序前 2 → P2 / P3 轴 `some (6.0,) / thrash (50.0, 300.0)`、升序前 4 → P0 ~ P3、`backpressure_steps` 降序取 1 → P2 轴 `(6.0,) / (50.0,)` 单点 `marginal == {6.0: 800.0}`、`filter_grid` 链式 → P2、`first_kill_step` None 文案 / 未知指标 / `n` / `maximize` / `metric` 报错）、FZ（走查 O：`free_kb` 升序前 2 → O0 / O1 轴 `high (0,) / zram (0, 1 000)`、降序前 3 → O3 / O5 / O2、`throttled_steps` 降序前 2 → O2 / O4、升序前 3 → O0 / O1 / O5、`swapped_kb` 降序前 2 → O3 / O5；走查 P：`free_kb` 升序前 2 → P0 / P4、降序前 2 → P3 / P2 轴 `max_kb (1 300,) / cr (2.0, 4.0)`、`oom_kills_total` 升序 1 → P0 / 降序 2 → P2 / P3、全量升序 → P0 / P4 / P1 / P5 / P2 / P3、链式 → P3）、GA（走查 G 4 行：`peak_some` 升序前 2 → A / B 轴 `some (6.0,)`、降序前 2 → D / C 轴 `some (20.0,)`、`compress_ms` 降序前 3 全并列 → A / B / C、`backpressure_steps` 降序前 2 → A / B、轴快照 `swap_cost_some_per_mb` 降序前 2 → B / D 轴 `(2.56,)`、`n=99` 原序、OR 链式 → D 且 `pareto() == [D]`、`zram_compress_order` 报 `不是数值`）、GB（走查 Q 12 行：`compress_ms` 降序前 3 → 行 7 / 11 / 0、`free_floor_kb` 降序前 2 → 行 6 / 7 轴 `high (1 000,) / zram (1 000,)`、`total_reclaimed_kb` 升序前 2 → 行 0 / 1、降序前 10 `(6,7,10,11,4,5,8,9,0,1)`、`compress_ms_per_mb` 降序前 2 → 行 1 / 3 轴 `cm (5.12,)`、升序全量 12 行 `(0,1,2,3,4,5,8,9,10,11,6,7)`、OR 链式 → 行 7 / 11）、GC（CP 2×2：`lmkd_kills` 升序前 2 → `(850,0)/(850,1000)`、降序前 2 → `(800,0)/(800,1000)`、`blocked_steps` 降序前 2 并列 3、升序前 3、全量升序、链式 → `(800,1000)`；DI 3 行：`lmkd_kills` 升序前 2 → 行 2 / 行 0 timeout `(0, 2 000)`、`blocked_steps` 降序前 2 → 行 2 / 行 1、`lmkd_blocked_kill_timeout` 降序前 2 → 行 2 / 行 1、`under_min_steps` 全量原序、单行子报告 `kills_by_pid()` 只 101、OR 链式 → 行 2 / 行 1；`first_under_min_step` 在整机行摘要报未知）
- [ ] 知道 `bench_top_n_rank.py` 三项基准的断言值（`top_n_lmkd` 300 轮 × 每轮 4 次 `top_grid` / 留 `2+2+1+4=9` 点，合计 1 200 次调用；`top_n_memcg` 250 轮 × 每轮 4 次 / 留 `2+3+2+2=9` 点，合计 1 000 次调用；`top_n_reports` 150 轮 × 每轮 6 次 / 留 `2+2+3+3+2+10=22` 行（CB 2+2+3、Memcg CB 3+2+10），合计 900 次调用；预算各 3 000 ms，`BENCH TOP_N ALL PASS`）。

- [ ] 能说清过滤表达式语法糖的口径（7.45，闭合 7.44 报告遗留「`filter_grid` 仍缺正则 / 包含 / 区间语法糖」）：`sysperf/memcg_global_filter.py` 的 `FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")` 与五个 frozen 节点 `MetricBetween(metric, low, high)`（闭区间、`None` 单边开界、`bool` / 非数值 / `NaN` / `(None, None)` / `low > high` 校验文案）、`MetricContains / MetricStartswith / MetricEndswith(metric, text)`（`语法糖条件 '<op>' 的文本必须是非空字符串，得到 ...`）、`MetricRegex(metric, pattern)`（构造期 `re.compile`，`语法糖条件 'regex' 的模式 '[' 无法编译: ...`，`_compiled` 非字段缓存）；`_sugar_node` / `_filter_from_triple` / `_filter_from_mapping` 分流、`_is_filter_item` 认识五个节点、`normalize_filter` 幂等、`sugar_matches`（`None` → `False`、`NaN` → `False`、type 报错）、`describe_filter` 五个新格式；`FILTER_OPS` / `MetricWhere` / `normalize_where` / `check_filter_where` 旧契约不变；六个 `filter_grid` 方法体零改动、六个模块导出同一组节点类。
- [ ] 能复述走查 GD ~ GI：GD 纯层（五个节点校验 / `sugar_matches` 闭区间与单边 / 文本区分大小写 / 正则 `(?i)` / `normalize_filter` 五种写法等价 / `describe_filter` `kills between [0, 0] 且 (非(reason contains 'kill'))` / `filter_by_metrics` 合成 5 点 a~e 上 between → b/c/d、contains → a/c/e、startswith → a/c/e、endswith 'timeout' → a/c、'victim' → b/e、regex `^kill.*timeout$` → a/c、`victim$` → b/e、`nil` None 不匹配、OR 短路）；GE 走查 D（`kills between [0,0]` → P1/P2/P3、`reclaimed [601, 800]` → P2/P3、`[None, 600]` → P0/P1、`all + not` → P1、`first_kill_step between [1, 9]` → P0）；GF 走查 O / P（`free_kb [2700, 2700]` → O0/O1、`any` → O2/O5、NOT → O0/O1/O2/O5、`oom_kills_total [1, 1]` → P2/P3、`first_oom [1, 3]` → P2/P3、`all + not` → P0/P1/P4/P5）；GG 走查 G（`peak_some [23, 26]` → A/B、`compress_ms [6, 6]` → 全 4 行、NOT steps → C/D、`some_threshold [None, 6]` → A/B）；GH 走查 Q（`free_floor_kb [3350, 3350]` → 行 6/7、`compress_ms [3.0, 4.5]` → 行 7/11、`total_reclaimed_kb [0, 0]` → 行 0~3、`[None, 200]` → 8 行、`all + not` → 行 11）；GI 整机联动（CP `lmkd_kills [1, 1]` → 末两点、`first_under_min_step between [1, 1]` → 后三点、NOT → (800, 0)、`criteria={MIN_ADJ: 850}` 叠加；DI `lmkd_kills [2, 2]` → 行 0/1、`blocked [2, 3]` → 行 1/2、`under_min [0, 0]` → 行 0、子报告链式 → 行 1）。
- [ ] 知道 `bench_filter_sugar.py` 四项基准的断言值（`filter_sugar_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 8 点，合计 1 200 次调用；`filter_sugar_memcg` 250 轮 × 每轮 4 次 / 留 10 点，合计 1 000 次；`filter_sugar_reports` 150 轮 × 每轮 6 次 / 留 20 行，合计 900 次；`filter_sugar_pure` 2 000 轮 × 每轮 6 次 `filter_by_metrics` / 留 15 点 + 1 次 `describe_filter` + 1 次 `normalize_filter`，合计 12 000 次过滤调用；预算各 3 000 ms，`BENCH FILTER_SUGAR ALL PASS`）。

- [ ] 能说清多指标字典序 Top-N 与按轴分组每组 Top-N 的口径（7.46，闭合 7.44 / 7.45 报告遗留「`top_grid` 只支持单指标、无分组」）：`sysperf/whatif_query.py` 的 `_name_sequence(value, label, noun)`（单字符串 / `bytes` / `bytearray` / `Mapping` / 非可迭代各报错）、`check_rank_metrics(metrics)`（空 `metrics 不能为空`、每项非空 str、重复 `metrics 不能有重复指标 '...'`）、`_maximize_names(maximize, names)`（单个 `str` 视作单元素；`bytes` / 映射 / 非可迭代（含 `True` / `None` / 数字）报 `maximize 必须是指标名序列或单个指标名，得到 ...`；元素非空 str；不在 metrics 按字母序取第一个报 `maximize 含有不在 metrics 中的指标: '...'`）、`_metric_float(value, metric)`（`None` 报 `指标 '...' 在该点为 None（如无 kill 时 first_kill_step），无法比较`、非数值走 `numeric_metric`、`NaN` 报 `指标 '...' 在该点为 NaN，无法排序`）、`rank_points_multi(points, metrics, *, maximize=(), metric_value)`（校验顺序 metrics → maximize → `points 不能为空`；排序键 `tuple(-v if m in max_set else v) + (原点序,)`，整条键并列保原序；返回 `(point, vals)`，vals 按 metrics 顺序不取负号）、`top_points_multi(points, metrics, n, *, maximize=(), metric_value)`（顺序 metrics → maximize → `check_top_n(n)` → rank 抛 `points 不能为空`，即 `rank_points_multi(...)[:n]`）、`top_points_by_group(points, metric, n, group_by, *, axis_names, axis_values, canonicalize, maximize=False, metric_value)`（顺序 `_check_rank_args` → `check_top_n` → `_name_sequence(group_by)` → 空 `group_by 不能为空` → 每项非空 str → 逐轴 `canonicalize`（未知轴沿用模块报错、用原文）→ 重复 `group_by 需要 K 个不同的轴（'<raw>' 重复）` → `points 不能为空`；按 `point.params` 分桶、组序 `itertools.product(*(axis_values[c] for c in 规范轴序))`（`group_by` 书写顺序决定外层 / 内层）、空组跳过、组内 `rank_points(...)[:n]` 展平）；六个 what-if / 代价-收益结果类各加 `top_grid_multi` / `top_grid_by` 并导出同一组公共函数，返回同类型新对象（点 / 行逐 id 复用、`axis_names` 保留、`axis_values` 与 `REPORT_FIELD_AXES` / 带组名 `high_kb` / `group_compressibility` 经 `narrow_axis_values` 收窄、原对象不变、可链式），报告类经 `_subreport(kept_pairs)` 用 `replace` 重建 `grid` 与 `rows`
- [ ] 能复述走查 GJ ~ GO：GJ 纯层（5 点 `(m, k)` 升序 b / e / a / c / d、`maximize k` b / e / c / a / d、`(k, m)` a / c / b / e / d、双 maximize d / c / a / b / e、`top_points_multi` 截断 / 全量 / 单点 / 校验顺序、全部报错文案；合成分组网格 `["ga"], m, 2` → g1y / g1z + g2x / g2y、`["gb"], m, 1, maximize` → g1x / g1y / g2z、`["B", "A"]` → g1x / g2x / g1y / g2y / g1z / g2z、`["A", "B"]` → 原序、`n=10` 6 点全留、降序 n2 → g1x / g1z / g2z / g2x、子网格去 g2y 后 5 点、重复 `'ga'` 与 `'A'`）；GK 走查 D（`multi(("kills", "reclaimed_file_kb"), 2)` → P1 / P2、`maximize="reclaimed_file_kb"` → P2 / P3 轴 `some (6.0,)` / `thrash (50.0, 300.0)`、`("reclaimed_file_kb", "kills"), 4` → P1 / P0 / P2 / P3、`("kills", "backpressure_steps"), 1` → P1、双 maximize → P0 / P1、`by [SOME], "kills", 1` → P1 / P2、`by ["lmkd.thrashing_limit"], "reclaimed_file_kb", 1, maximize` 与别名 `ro.lmk.thrashing_limit` 同 → P2 / P3、`by [SOME, THRASH], "kills", 1` → 原序、`by [SOME], "kills", 5` → P1 / P0 / P2 / P3、`by [SOME], "backpressure_steps", 1, maximize` → P0 / P2）；GL 走查 O / P（O `by [BG_HIGH], "free_kb", 1, maximize` → O0 / O3 / O5、`by [ZRAM], "group.bg.throttled_steps", 1` → O0 / O1 `bg.high (0,)`、`by [BG_HIGH, ZRAM]` → 原序、`by [BG_HIGH], "free_kb", 2, maximize` → O0 / O1 / O3 / O2 / O5 / O4、`multi(("group.bg.throttled_steps", "free_kb"), 2, maximize=("free_kb",))` → O5 / O0、单指标与 `top_grid` 同 → O0 / O1 / O5；P `by [APP_MAX], "free_kb", 1, maximize` → P1 / P3 / P5、`by [CR], "free_kb", 2` → P0 / P4 / P1 / P5、`by [APP_MAX], "oom_kills_total", 1` → P0 / P2 / P4、`multi(("oom_kills_total", "free_kb"), 3)` → P0 / P4 / P1、maximize `free_kb` 取 2 → P1 / P5、取 6 → P1 / P5 / P0 / P4 / P3 / P2）；GM 走查 G（`by [SOME], "peak_some", 1` → r0 / r2 `some (6.0, 20.0)` / `swap (0.0,)`、`by ["swap_cost.swap_cost_some_per_mb"], "backpressure_compress_ms", 1, maximize` → r0 / r1、`by [SOME, SWAP_COST]` → 原序、`by [SOME], "peak_some", 2, maximize` → r1 / r0 / r3 / r2、`multi(("backpressure_steps", "peak_some"), 2, maximize=("backpressure_steps",))` → r0 / r1、取 3 maximize 单字符串 → r0 / r1 / r2、`multi(("compress_ms", "peak_some"), 3)` → r0 / r1 / r2 轴全、`("peak_some", "backpressure_steps"), 99` → 原序、单指标与 `top_grid` 同序）；GN 走查 Q（`by [BG_HIGH], "total_reclaimed_kb", 2, maximize` → 行 0 / 1 / 6 / 7 / 10 / 11 轴 `high (0, 1000, 1600)` / `zram (0, 1000)` / `cm (0.0, 5.12)`、`by [cm], "compress_ms", 1, maximize` → 行 0 / 7、`by [BG_HIGH, cm], "free_floor_kb", 1, maximize` → 行 0 / 1 / 6 / 7 / 10 / 11、`by [ZRAM], "compress_ms", 2, maximize` → 行 0 / 1 / 7 / 11、`multi(("compress_ms", "total_reclaimed_kb"), 2, maximize=("compress_ms", "total_reclaimed_kb"))` → 行 7 / 11、取 3 → 行 7 / 11 / 6 `cm (0.0, 5.12)`、`multi(("total_reclaimed_kb", "compress_ms"), 2)` → 行 0 / 1 `high (0,)`；GO 整机联动（CP `by [min_adj], "lmkd_kills", 1` → (800, 0) / (850, 0) `timeout (0,)`、`by [kill_timeout_ms], "lmkd_blocked_steps", 1, maximize` → (850, 0) / (850, 1000) `min_adj (850,)`、`by [MIN_ADJ, TIMEOUT]` → 原序、`multi(("lmkd_kills", "lmkd_blocked_steps"), 3)` → (850, 0) / (850, 1000) / (800, 0)、maximize blocked → (850, 0) / (850, 1000) / (800, 1000)、99 → 全 4 点、单指标与 `top_grid` 同；DI `by [low_kb], "lmkd_kills", 2` → R2 / R0 `timeout (0, 2000)`、`by [kill_timeout_ms], "lmkd_blocked_steps", 1, maximize` → 原 3 行全留、取 2 仍 3 行、`multi(("lmkd_kills", "lmkd_blocked_steps"), 3)` → R2 / R0 / R1、`multi(("lmkd_blocked_steps", "lmkd_kills"), 2, maximize=("lmkd_blocked_steps",))` → R2 / R1 `timeout (1000, 2000)`、单指标同 `top_grid` → R2、单行子报告 `kills_by_pid()` → `{101: {kills 1, ts_ms (0,)}}`）。
- [ ] 知道 `bench_top_n_multi_group.py` 五项基准的断言值（`multi_group_lmkd` 200 轮 × 每轮 4 次（`top_grid_multi` 2 次 + `top_grid_by` 2 次）/ 留 `2+2+2+2=8` 点，合计 800 次调用；`multi_group_memcg` 150 轮 × 每轮 4 次（O 2 次 + P 2 次）/ 留 `3+2+3+3=11` 点，合计 600 次调用；`multi_group_reports` 120 轮 × 每轮 4 次（CB 2 次 + Memcg CB 2 次）/ 留 `2+2+6+3=13` 行，合计 480 次调用；`multi_group_global` 120 轮 × 每轮 4 次（CP 2 次 + DI 2 次）/ 留 `2+3+2+2=9` 点（行），合计 480 次调用；`multi_group_scale` 合成 4 arm × 2 tier 8 组网格 1 000 点 30 轮 + 4 000 点 12 轮，每轮 1 次 `top_points_multi(..., 10, maximize="gain")` + 1 次 `top_points_by_group(..., "cost", 5, ["arm", "tier"])`，留 10 + 40 点，4 000 点 / 1 000 点耗时比 ≤ 8.0；预算各 3 000 ms，`BENCH MULTI_GROUP ALL PASS`）。

- [ ] 能说清过滤表达式算术子表达式与跨指标比较的口径（7.47，闭合 7.46 报告遗留「`filter_grid` 每条比较一侧只能单指标、另一侧只能字面量」）：`sysperf/memcg_global_filter.py` 的 `FILTER_ARITH_OPS = ("+", "-", "*", "/")` 与两个 frozen 节点 `MetricBinary(op, left, right)`（算术子表达式：操作数为非空 str 指标名 / 有限数值 / 嵌套 MetricBinary，`_check_arith_operand` 报 `未知算术运算符 ...` / `算术表达式里的指标名必须是非空字符串 ...` / `算术表达式操作数不能是 bool ...` / `算术表达式操作数必须是有限数值 ...` / `算术表达式操作数必须是指标名、数值或 MetricBinary 节点 ...`）与 `MetricCompare(left, op, right)`（跨指标 / 表达式比较，`op ∈ FILTER_OPS`，未知报 `未知比较运算符 '~' ...`），`MetricBinary` 直接当条件报 `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`；`_arith_value` 先左后右、除零报 `算术表达式除数不能为 0`、指标 `None` / `bool` / 非数值 / `NaN` 各有专属文案，`_compare_matches` 比较两侧 float；`_normalize_filter` 原样返回 `MetricCompare`（可嵌 `all / any / not` 与序列、双重取反消去），`normalize_where / check_filter_where` 仍只平铺 `MetricWhere`；`_describe_arith` / `_describe_operand` / `_describe_node` 输出 `(左 op 右)` 且 `MetricCompare` 在 `all / any` 里按叶子不加括号；`_eval_node` 加 `MetricCompare` 分支，六个 `filter_grid` 一行不改、六个模块同样导出两节点类。
- [ ] 能复述走查 GP ~ GT：GP 纯层（构造文案逐字 / `==`·`hash` / 四种归一写法等价 / `(kills + 1) >= 2`、`kills >= (free / 2)`、`((kills * 2) + steps) > 8`、`kills >= 1 且 (kills + steps) >= 5`、`非(kills >= 1)` 等描述 / `kills >= 2` a·c、`kills + steps >= 5` a·b、`kills - steps < 0` b、`kills >= free / 2` c、`kills <= steps - free` b / `flag`·`text`·`nil`·`nan`·除零·左操作数优先·未知指标报错 / `any(kills == 1, nope >= 1)` 单点短路）、GQ 走查 D（`(kills + bp) >= 2` → P2 / P3 `{SOME:(6.0,), THRASH:(50.0,300.0)}`、`bp >= kills * 2` → P1 / P2 / P3、`reclaimed_file_kb / (kills + 1) >= 600` → P1 / P2 / P3、`any(kills == 1, bp == 0)` → P0 / P1 `{SOME:(40.0,), THRASH:(50.0,300.0)}`、`all((kills + bp) >= 2, not(kills >= 1))` → P2 / P3、空结果文案 `(kills + backpressure_steps) > 9 过滤后没有任何点（当前网格共 4 个点）`）、GR 走查 O / P（O `(throttled + swapped / 300) >= 3` → O2 / O3 `bg.high (1 000,)` / `zram (0, 1 000)`、`throttled / (throttled + 1) >= 0.5` → O2 ~ O4、`all(throttled >= 1, not(swapped >= 900))` → O2 / O4；P `oom_kills_total >= free_kb / 4000` → P2 / P3 `app.max (1 300,)` / `cr (2.0, 4.0)`、`[oom >= 1, free_kb + 0 < 3470]` → P2）、GS 走查 G / Q（G `(peak_some + bp) >= 30` → C / D `swap (0.0, 2.56)`、`peak_some / compress_ms >= 5.1` → 仅 D `swap (2.56,)`、`zram_compress_order` 报 `不是数值: 'adj'`；Q `total_reclaimed_kb / free_floor_kb >= 0.3` → R6 / R7 `cm (0.0, 5.12)`、`compress_ms * 2 > compress_ms` → R7 / R11 `cm (5.12,)`、`any(compress_ms >= 3, total_reclaimed_kb >= 1100)` → R6 / R7 / R11、`group.bg.high_kb` 报 `未知的 MemcgCostBenefitRow 指标`）、GT 整机联动（CP `lmkd_kills * 2 >= lmkd_blocked_steps + 3` → 仅 (800, 0)；`lmkd_blocked_steps / (lmkd_kills + 1) >= 0.5` → 后 3 点；`MetricCompare` + `criteria` 与 `filter_grid(None, criteria=...)` 等价；`[]` 无轴条件报旧文案；DI `(lmkd_kills + lmkd_blocked_steps) >= 4` → R1 / R2 `timeout (1 000, 2 000)`、子报告 `not(lmkd_kills >= 2)` → R2 `timeout (2 000,)`、`(lmkd_blocked_steps / lmkd_kills) > 5` 空结果 `当前子报告共 3 行`）。
- [ ] 知道 `bench_filter_arith.py` 四项基准的断言值（`filter_arith_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `2+3+2+2=9` 点，合计 1 200 次调用；`filter_arith_memcg` 250 轮 × 每轮 4 次 / 留 `2+2+2+1=7` 点，合计 1 000 次调用；`filter_arith_reports` 150 轮 × 每轮 4 次 / 留 `2+1+2+2=7` 行，合计 600 次调用；`filter_arith_pure` 2 000 轮 × 每轮 6 次 `filter_by_metrics` + 1 次 `describe_filter` + 1 次 `normalize_filter` / 留 `2+1+2+2+1+1=9` 点，合计 12 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_ARITH ALL PASS`。
- [ ] 能说清过滤表达式标量函数子表达式 `MetricCall` 的口径（7.48，闭合 7.47 报告遗留「`filter_grid` 缺标量函数子表达式」）：`sysperf/memcg_global_filter.py` 的 `FILTER_FUNC_ARITY = {"abs": 1, "round": 1, "floor": 1, "ceil": 1, "sqrt": 1, "min": 2, "max": 2, "clamp": 3}` / `FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)` 与 frozen 节点 `MetricCall(name, *args)`（字段 `name` / `args`，`==` / `hash` / `repr`；构造期顺序 函数名 → 参数个数 → 实参：`未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'）` / `算术函数 'min' 需要 2 个参数，得到 1 个` / 实参沿用 7.47 `_check_arith_operand` 文案且不列出 `MetricCall`）；`_call_value` 实参先左后右求 float（左侧报错优先）：`abs`、`round = float(round(x))`（银行家舍入 `2.5 → 2.0`、`3.5 → 4.0`、`0.5 → 0.0`、`-2.5 → -2.0`）、`floor / ceil`、`sqrt` 负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`、`min / max`、`clamp(x, lo, hi) = min(max(x, lo), hi)` 且 `lo > hi` 报 `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`；`MetricCall` 只是数值操作数，直接当条件 / 嵌 `all` / 嵌 `not` 报 `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`，`_describe_arith` 写 `名(参1, 参2, ...)`（`abs((kills - 1))`、`clamp((kills + steps), 0, 10)`、`max(min(a, b), abs(c))`），`describe_filter` 在 `all / any` 里按叶子不加括号；`MetricCall` 可嵌 `MetricBinary` / `MetricCompare`，六个 `filter_grid` 一行不改、六个模块同样导出 `MetricCall`，`normalize_where / check_filter_where` 仍只平铺 `MetricWhere`。
- [ ] 能复述走查 GU ~ GY：GU 纯层（构造 / 嵌套 / 四种归一写法 / 10 条描述 / `abs(kills - steps) >= 2` a·b、`clamp(kills, 1, 3) == 3` a、`floor(free / steps) >= 2` a·c、`ceil(free / steps) == 3` c、`round(free / steps) == 1` b、`round(steps / 4) == 0` a·c、`round(2.5) == 2` / `round(3.5) == 4` / `round(0.5) == 0` / `round(-2.5) == -2` / `sqrt(9) == 3` / `sqrt(zero) == 0` 全表、`sqrt(steps) >= 2` b / `text`·`flag`·`nil`·`nan`·`sqrt(-4)`·`clamp(5, 2)`·除零·未知指标报错 / `any(kills == 4, abs(nope) >= 0)` 单点短路）、GV 走查 D（`min(reclaimed_file_kb, 700) >= 700` → P2 / P3、`max(..., 700) == 700` → P0 / P1、`abs(kills - bp) >= 1` → P0 / P2 / P3、`sqrt(reclaimed / 150) >= 2.3` → P2 / P3、空结果 `min(reclaimed_file_kb, 700) > 999`）、GW 走查 O / P（O `max(throttled, swapped) >= 600` → O3 / O5、`clamp(throttled, 0, 2) == 2` → O2 / O4、`abs(throttled - 1) == 1` → O0 / O1 / O4 / O5、`ceil(swapped / 600) == 1` → O5、`any(...)` → O2 / O4 / O5；P `min(oom_kills_total, 1) == 1` → P2 / P3、`sqrt(free_kb / 100) >= 5.8` → P1 / P2 / P3 / P5 `app.max (0, 1 300, 1 600)`、`clamp(free_kb, 3300, 3400) == 3300` → P0 / P4）、GX 走查 G / Q（G `abs(peak_some - backpressure_compress_ms) >= 27` → C / D、`max(...) <= 26` → A / B、`round(peak_some / 10) == 3` → B / C / D、`all + not` → B / C、`floor(bp_compress / 3) == 1` → A / B、`sqrt(backpressure_steps - peak_some)` 报 -21.0；Q `sqrt(total_reclaimed_kb) >= 30` → R6 / R7、`max(compress_ms, 1) > 1` → R7 / R11、`min(total_reclaimed_kb, 500) == 500` → R6 / R7 / R10 / R11、`ceil(total / free_floor) == 1` → R4 ~ R11、`all(ceil(...) == 1, not(max(compress_ms, 3) > 3))` → 行 4 / 5 / 6 / 8 / 9 / 10 / 11）、GY 整机联动（CP `abs(lmkd_kills - blocked) >= 2` → 3 点、`max(...) <= 2` → (800, 0) / (800, 1 000)、`min(blocked, 2) == 2` → 后 3 点、`sqrt(blocked) >= 1.5` → (850, 0) / (850, 1 000)、`criteria={MIN_ADJ: 850}` 叠加；DI `max(kills, blocked) >= 3` → 仅 R2、`abs(kills - blocked) >= 2` → R0 / R2、`round(blocked / kills) == 1` → 仅 R1、`min(blocked, 2) == 0` → 仅 R0、子报告链式 → 仅 R2、空结果 `当前子报告共 3 行` / `1 行`）。
- [ ] 知道 `bench_filter_func.py` 四项基准的断言值（`filter_func_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `2+2+3+2=9` 点，合计 1 200 次调用；`filter_func_memcg` 250 轮 × 每轮 4 次 / 留 `2+3+4+2=11` 点，合计 1 000 次调用；`filter_func_reports` 150 轮 × 每轮 4 次 / 留 `2+3+2+7=14` 行，合计 600 次调用；`filter_func_pure` 2 000 轮 × 每轮 6 次 `filter_by_metrics` + 1 次 `describe_filter` + 1 次 `normalize_filter` / 留 `2+1+2+3+1+1=10` 点，合计 12 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_FUNC ALL PASS`）。
- [ ] 能说清过滤表达式跨点聚合子表达式 `MetricAggregate` 的口径（7.49，闭合 7.48 报告遗留「`filter_grid` 仍缺聚合子表达式」）：`sysperf/memcg_global_filter.py` 的 `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count")` 与 frozen 节点 `MetricAggregate(name, metric)`（构造期先聚合函数名 `未知聚合函数 'median'（可选: 'min', 'max', 'sum', 'avg', 'count'）` → 指标名非空 `聚合函数的指标名必须是非空字符串，得到 ''`，不校验指标存在）；`_aggregate_value` 在候选点集上求一个聚合（`min / max / sum / avg` 跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报 `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`，`count` 数非 `None` 点数、空集 `0.0`、空集 `avg` 报 `共 0 个点`）；`compute_aggregates(expr, points, *, metric_getter)` 按表达式先左后右首次出现顺序去重、单趟、过滤前预求一次（无聚合直接 `{}` 不遍历 `points`）；`aggregates` 经 `filter_by_metrics` → `_eval_node` → `_compare_matches` → `_arith_value` / `_call_value` 透传，无上下文报 `聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；`_describe_arith` 写 `名(指标)`；`normalize_filter` 拒直接把 `MetricAggregate` 当条件（`聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；聚合先于逐点过滤（短路不跳过聚合预求值）、候选集 = 调用时的点集（criteria 先收窄、子报告重算）；六个 `filter_grid` 一行不改即支持，六个模块同样导出 `MetricAggregate`。
- [ ] 能复述走查 GZ ~ HD：GZ 纯层（构造 / 嵌套 / 四种归一写法 / 十条描述 / `avg(kills) == 6.5 / 3`、`sum(kills) 6.5`、`min 0.0`、`max 4.0`、`count 3.0`、`count(nil) == 0.0`、`None` 跳过 `[None, 4, None, 2]` → avg 3 / count 2 / 空集 `count → 0.0` / `nil` 聚合报没有任何数值 / `flag` bool / `text` 非数值 / `nan` NaN / 无上下文报错；`kills > avg(kills)` → a / c、`kills < avg(kills)` → b、`kills - avg(kills) >= 1` → a、`kills * 2 >= sum(kills)` → a、`steps >= avg(steps)` → b、`free >= avg(free)` → a、`free < avg(free)` → b / c、`abs(kills - avg(kills)) >= 1` → a / b、`clamp(kills, 0, floor(avg(kills))) == 2` → a / c、`count(text) == 3` / `count(nil) == 0` → 全表、`all / any` 组合）、HA 走查 D（`reclaimed_file_kb >= avg` → P2 / P3、`< avg` → P0 / P1、`kills > avg` → P0、`kills == min` → P1 / P2 / P3、`bp <= avg(bp)` → P0 / P1、`abs(kills - bp) >= avg(bp)` → P0 / P2 / P3、`kills >= avg(kills) * 2` → P0、`count(first_kill_step) == 1` / `avg(first_kill_step) == 2` → 全留）、HB 走查 O / P（O `throttled > avg` → O2 / O4、`swapped >= avg` → O3 / O5、`free_kb > avg` → O3 / O5、`free_kb <= min` → O0 / O1；P `oom_kills_total > avg` → P2 / P3、`free_kb > avg` → P1 / P2 / P3 / P5、`free_kb >= max - 25` → P2 / P3、`free_kb < min + 100` → P0 / P4、`round(avg(free_kb)) == 3362` 银行家舍入全留）、HC 走查 G / Q（G `peak_some > avg` → C / D、`<= avg` → A / B、`backpressure_steps >= avg` → A / B、`abs(peak_some - avg(peak_some)) >= 5` → A / D、`compress_ms > avg` 空结果；Q `total > avg` → R6 / R7 / R10 / R11、`total == min` → R0 ~ R3、`compress_ms > avg` → R7 / R11、`compress_ms == max` → R7、`total >= max - 100` → R6 / R7、`abs(compress_ms - avg) >= 2` → R7 / R11、`total >= avg * 3` 空结果）、HD 整机联动（CP `kills > avg` → (800, 0) / (800, 1 000)、`blocked >= avg` → 3 点、`count(first_under_min_step) == 3` → 全留 4 点、criteria 子集重算 avg 2.5 → 仅 (850, 1 000) / avg 1.5 → 仅 (850, 0)；DI `kills > avg` → R0 / R1、`blocked > avg` 与 `blocked >= avg` → 均 R1 / R2、`kill_timeout >= max` → R2、子报告重算 avg 2.5 → 仅行 2、单行子报告 `> avg` 空结果 `当前子报告共 1 行`）。
- [ ] 知道 `bench_filter_agg.py` 四项基准的断言值（`agg_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `2+1+2+1=6` 点，合计 1 200 次调用；`agg_memcg` 250 轮 × 每轮 4 次 / 留 `2+2+4+2=10` 点，合计 1 000 次调用；`agg_reports` 150 轮 × 每轮 4 次 / 留 `2+2+4+2=10` 行，合计 600 次调用；`agg_pure` 2 000 轮 × 每轮 6 次 `filter_by_metrics` + 1 次 `compute_aggregates` + 1 次 `describe_filter` / 留 `2+1+1+1+2+3=10` 点，合计 16 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_AGG ALL PASS`）。

- [ ] 能说清过滤表达式取模 / 幂 / 一元负号的口径（7.50，闭合 7.47 / 7.48 / 7.49 报告遗留「算术表达式缺取模 / 幂 / 一元负号」）：`sysperf/memcg_global_filter.py` 的 `FILTER_ARITH_OPS = ("+", "-", "*", "/", "%", "**")`（与 `FILTER_OPS` 不相交；未知运算符报 `未知算术运算符 '//'（可选: '+', '-', '*', '/', '%', '**'）`）、`%` 右侧为 0 报 `算术表达式取模的除数不能为 0`（结果符号跟随除数）、`**` 交给 `_power_value(base, exp)`（底数 0 取负数次幂 `算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）` / 复数结果 `算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）` / 溢出 `算术表达式幂运算溢出（底数 4.0，指数 1000.0）`，`0.0 ** 0 == 1.0`）；frozen 节点 `MetricNeg(operand)`（构造期走 `_check_arith_operand`，7.47 文案不变；`_arith_value` 分支 `-_arith_value(operand, ...)` 且 `aggregates` 透传、`-0.0 == 0.0`；`_collect_arith_aggregates` 递归进 `operand`；`_describe_arith` 写 `-` + 内层，内层是 `MetricNeg` 或负数值时加括号 `-(-kills)` / `-(-2.5)`，其余 `-kills` / `-(kills + 1)` / `-abs(kills)` / `-avg(kills)` / `-2.5` / `-0`；`%` / `**` 写 `(kills % 2)` / `(steps ** 2)`）；`MetricNeg` 直接当条件 / 嵌 `all` / `not` / 序列报 `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`；`normalize_where / check_filter_where` 仍只平铺 `MetricWhere`；六个 `filter_grid` 一行不改、六个模块同样导出 `MetricNeg`。
- [ ] 能复述走查 HE ~ HI：HE 纯层（`FILTER_ARITH_OPS` 六元组、六模块同对象、`MetricNeg` 构造与 11 条报错 / `%` `**` 构造 / 12 条归一被拒 `-kills` ~ `-(-2.5)` / 18 条描述 / `kills % 2 == 0` → a·b、`-kills % 2 == 1.5` → c、`kills % -2 == -1.5` → c、`steps ** 0 == 1` 与 `zero ** 0 == 1` 全表、`steps ** -1 == 0.5` 与 `2 ** -steps >= 0.25` → a·c、`(-kills) ** 3 <= -64` → a、`-kills <= -2` → a·c、`-abs(kills - 2.5) >= -1.5` → a·c、`-kills != -0.0` → a·c、`-kills <= -avg(kills)` → a·c、`compute_aggregates(-avg - avg)` 去重只剩 avg / 模零·0 的负数次幂·复数·溢出·`nil`·`flag`·`text`·`nan`·`bogus` 报错 / OR·AND 短路）、HF 走查 D（`-kills <= -1` 与 `kills ** 2 == 1` → P0、`reclaimed_file_kb % 400 == 0` → P2 / P3、`backpressure_steps % 2 == 0` 全留、`-(reclaimed_file_kb - 800) >= 200` → P0 / P1、`all(kills >= 1, -bp <= 0)` → P0、`any(...)` → P0 / P2 / P3、四种写法等价、空结果 `(kills ** 2) > 9` / `-kills > 0`、`first_kill_step` None 文案）、HG 走查 O / P（O `throttled % 2 == 0` → O0 / O1 / O4 / O5、`-throttled <= -2` 与 `throttled ** 2 >= 4` → O2 / O4、`swapped ** 0.5 >= 30` → O3、`-(free_kb - 3000) >= 300` → O0 / O1；P `free_kb % 2 == 0` → P0 / P2 / P4、`-free_kb >= -3300` → P0 / P4、`oom_kills_total ** 2 == 1` 与 `% 2 == 1` → P2 / P3、序列 `[oom >= 1, free_kb % 50 == 0]` → P2、`first_oom_kill_step` None 文案）、HH 走查 G / Q（G `peak_some % 3 == 0` → C / D、`-(peak_some - 20) >= -11` → A / B / C、`backpressure_steps ** 2 == 4` → A / B、`any(bp <= 1, -peak_some == -30)` 与 `not(bp ** 2 == 4)` → C / D、`zram_compress_order` 报不是数值；Q `compress_ms % 2 == 1` → 行 11、`compress_ms ** 2 >= 9` → 行 7 / 11、`-(compress_ms - 6) <= 1.5` → 行 7、`-total_reclaimed_kb <= -800` → 行 6 / 7 / 10 / 11、`compress_ms % 1.5 == 0` 全 12 行）、HI 整机联动（CP `lmkd_kills % 2 == 0` → 前两点、`-lmkd_blocked_steps <= -3` → 后两点、`lmkd_kills ** 2 >= 4` → 前两点、`%` + `criteria={timeout: 1000}` → (800, 1 000)、`-(lmkd_kills * 2) >= -3` → 后两点、`-lmkd_kills == -1` + `criteria` 轴条件 → 后两点；DI `lmkd_kills % 2 == 0` → 行 0 / 1、`-lmkd_blocked_steps <= -3` → 行 2、`lmkd_blocked_steps ** 2 >= 4` → 行 1 / 2、链式 `not(lmkd_kills >= 2)` → 行 2、空结果原报告 `共 3 行` / 子报告 `共 1 行`、`first_under_min_step` 报未知）。
- [ ] 知道 `bench_filter_modpow.py` 四项基准的断言值（`modpow_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `1+1+2+2=6` 点，合计 1 200 次调用；`modpow_memcg` 250 轮 × 每轮 4 次 / 留 `4+2+2+2=10` 点，合计 1 000 次调用；`modpow_reports` 150 轮 × 每轮 4 次 / 留 `2+2+1+1=6` 行，合计 600 次调用；`modpow_pure` 2 000 轮 × 每轮 6 次 `filter_by_metrics` + 1 次 `describe_filter` / 留 `2+2+1+1+1+2=8` 点，合计 14 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_MODPOW ALL PASS`）。

- [ ] 能说清过滤表达式跨点聚合的分位口径 `median` / `p90` / `std`（7.51，闭合 7.49 / 7.50 报告遗留「聚合只有 5 个整表口径」）：`sysperf/memcg_global_filter.py` 的 `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std")`（未知函数名文案可选列表演进为八个、示例 `'mode'`）；`median` 升序排序奇数取正中 / 偶数取 `(a + b) / 2.0`；`p90` 最近秩 `rank = (90 * n + 99) // 100` 取 `ordered[rank - 1]`（`n <= 10` 等于最大值、`n = 12` 取第 11 小）；`std` 总体标准差 `sqrt(Σ(x − mean)² / n)`（`n == 1` 为 `0.0`）；三者沿用 7.49 取值口径（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报 `聚合函数 'median' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`、空候选集 `count → 0.0` / `median` 报 `共 0 个点`）；构造 / 描述 / 归一 / `compute_aggregates` / 六个 `filter_grid` 一行不改。
- [ ] 能复述走查 HJ ~ HN：HJ 纯层（八元组、模块同对象、构造与嵌套、`'mode'` / `'P90'` / `'Median'` / `'p95'` / `'median '` / `None` / `['p90']` 新文案、直接当条件被拒、10 条描述、8 点统计表 avg 5.0 / median 4.5 / p90 9.0 / std 2.0、中位数奇偶 / 负值 / 单点 / 重复 / 跳过 `None`、`p90` 最近秩 `n = 1 ~ 12` → `[1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11]` 与逆序一致、`std` 单点 0.0 / 全等 0.0 / `[1, 2, 3, 4] == sqrt(1.25)`、`compute_aggregates` 顺序 / 去重 / 无聚合不遍历 / 空候选集、`nil` / `flag` / `text` / `nan` / `bogus` / 无上下文报错、合成 3 点表 7 条过滤与 `MetricAll` 组合）、HK 走查 D（`reclaimed_file_kb > median` → P2 / P3、`>= p90` → P2 / P3、`<= avg - std` → P0 / P1、`kills > median(kills)` → 仅 P0、`backpressure_steps >= p90` → P2 / P3、`avg + std` 与 `std == 1` 全留、四种写法等价、空结果 `p90(kills) > 9`、`first_kill_step` 的 `None` 报错）、HL 走查 O / P（O `throttled > median` → O2 / O3 / O4、`>= p90` → O2、`free_kb >= median` → O2 ~ O5、`swapped > median` → O3 / O5、`free_kb >= median + std` → O3 / O5；P `oom_kills_total >= median` 全留、`> median` → P2 / P3、`free_kb >= p90` → P3、`free_kb <= median - 100` → P0 / P4、`first_oom_kill_step` 的 `None` 报错、空结果 `std(oom_kills_total) > 1`）、HM 走查 G / Q（CB `peak_some > median` → C / D、`>= avg + std` → 仅 D、`>= p90` → D、`backpressure_steps >= median` → A / B、`compress_ms == median` 全留、空结果 `median(peak_some) > 99`；Q `total_reclaimed_kb > median` → 行 6 / 7 / 10 / 11、`>= p90` → 行 6 / 7、`free_floor_kb <= median - 100` → 行 0 ~ 3、`compress_ms >= median` 全 12 行、`> median` → 行 7 / 11、`compress_ms >= avg + 2.5 * std` → 仅行 7）、HN 整机联动（CP `lmkd_kills > median` → 前两点、`lmkd_blocked_steps >= p90` → 后两点、`lmkd_kills <= avg - std` → 后两点、`std(lmkd_blocked_steps) >= 1.2` 全留、criteria 子集重算 median → 仅 (800, 1 000)、空结果 `p90(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错；DI `lmkd_kills >= median` → 行 0 / 1、`lmkd_blocked_steps > median` → 仅行 2、链式 `lmkd_kills >= median` → 行 2 仍在、`lmkd_blocked_steps >= p90` → 行 2、`lmkd_kills >= avg - std` → 行 0 / 1、空结果原报告 `共 3 行` / 子报告 `共 1 行`）。
- [ ] 知道 `bench_filter_agg_quantile.py` 四项基准的断言值（`quantile_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `2+2+2+1=7` 点，合计 1 200 次调用；`quantile_memcg` 250 轮 × 每轮 4 次 / 留 `3+4+2+1=10` 点，合计 1 000 次调用；`quantile_reports` 150 轮 × 每轮 4 次 / 留 `2+1+4+1=8` 行，合计 600 次调用；`quantile_pure` 2 000 轮 × 每轮 6 次 `filter_by_metrics` + 1 次 12 点表 `median/p90/std` 的 `compute_aggregates` + 1 次 `describe_filter` / 留 `1+1+2+1+1+1=7` 点，合计 16 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_AGG_QUANTILE ALL PASS`）。

- [ ] 能说清过滤表达式跨点聚合的补充口径 `p50` / `p95` / `std_s` 与公开纯函数 `nearest_rank_percentile(numbers, q)`（7.52，闭合 7.51 报告 §6 遗留「聚合仍缺 p50 / p95 与样本标准差、通用分位只有 p90 一个特例」）：`sysperf/memcg_global_filter.py` 的 `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")`（未知函数名文案可选列表十一个、示例仍 `'mode'`，旧测试拿 `'p95'` 当未知示例改成 `'p99'`）；`nearest_rank_percentile` 先校验 `q`（1 ~ 100 整数、`bool` 不算、`分位 q 必须是 1 ~ 100 的整数，得到 ...`）→ 元素（`分位序列里的取值 ... 不是数值`）→ 空（`分位序列不能为空`），`rank = (q * n + 99) // 100` 取 `ordered[rank - 1]` 返回 `float`；`_AGG_PERCENTILES = {"p50": 50, "p90": 90, "p95": 95}` 统一走该函数（`p90` 旧特例被取代、输出不变）；`p50` 是下中位数（偶数取较小中间数，8 点表 `[2, 4, 4, 4, 5, 5, 7, 9] → 4.0` 而 `median → 4.5`）、`p95` 在 `n <= 19` 等于最大值（`n = 20` 第 19 小、`n = 21` 第 20 小）；`std_s = sqrt(Σ(x − mean)² / (n − 1))`，只有 1 个数值报 `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；三者沿用 7.49 ~ 7.51 取值口径（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、无任何数值报 `共 N 个点`、空候选集 `共 0 个点`、`count` 只数非 `None` 点）；构造 / 描述 / 归一 / `compute_aggregates` / 六个 `filter_grid` 一行不改。
- [ ] 能复述走查 HO ~ HS：HO 纯层（十一元组、六模块同对象、`_AGG_PERCENTILES` 与 `nearest_rank_percentile` 公开导出、构造与嵌套、`'mode'` / `'P50'` / `'P95'` / `'Std_s'` / `'STD_S'` / `'p99'` / `'p50 '` / `'std '` / `None` / `['p50']` 新文案、直接当条件被拒、9 条描述、`nearest_rank_percentile` 任意 `q` / 生成器 / 不改入参 / `q` 报错 9 种 / 先校验 `q` / 空序列 / 坏元素、8 点统计表 avg 5.0 / median 4.5 / p50 4.0 / p90 9.0 / p95 9.0 / std 2.0 / std_s sqrt(32 / 7)、最近秩序列 `p50` `n = 1 ~ 12` → `[1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]`、`p90` 旧序列不变、`p95` `n = 1 ~ 12` 恒为最大值与 `n = 19 / 20 / 21` 边界、`p50` `n = 20 / 21` → `10.0 / 11.0`、`std_s` 小例 `[1, 2, 3, 4] == sqrt(5 / 3)` / `[5, 5, 5] == 0.0` / `[1, 3] == sqrt(2)` / `[0, 0, 6] == sqrt(12)` / `[None, 5, None, 9] == sqrt(8)`、单数值 `std_s` 报错、空候选集 / `bool` / 非数值 / `NaN` / 未知指标、`compute_aggregates` 顺序 / 去重（3 节点 × 3 点 = 9 次取值）/ 无聚合不遍历 / `None` / `[]` → `{}`、无上下文与有上下文 `_arith_value`、合成 3 点表 9 条过滤与 `std` vs `std_s` 区分（`abs(kills - avg) >= std_s` → 仅 b 而 `>= std` → a / b））、HP 走查 D（`reclaimed_file_kb > p50` → P2 / P3、`<= p50` → P0 / P1、`>= p95` → P2 / P3、`kills > p50(kills)` → 仅 P0、`kills >= p50` 全留 / `>= p95` → 仅 P0、`backpressure_steps >= p95` → P2 / P3、`std_s >= 1.15` 全留而 `std >= 1.15` 空、`avg - std_s` 空结果文案、四种写法等价、空结果 `p95(kills) > 9`、`std_s(first_kill_step)` 单数值报错、`first_kill_step` 的 `None` 报错）、HQ 走查 O / P（O `throttled > p50` → O2 / O3 / O4、`>= p95` → O2、`free_kb >= p50` → O2 ~ O5、`>= p95` → O3、`swapped >= p95` → O3、`>= avg` → O3 / O5、`std_s(throttled) >= 1.26` 全留而 `std >= 1.26` 空、空结果 `p95(throttled) > 9`；P `oom_kills_total >= p50` 全留、`> p50` → P2 / P3、`>= p95` → P2 / P3、`free_kb >= p50` → P1 / P2 / P3 / P5、`>= p95` → P3、`<= p50 - 100` → P0 / P4、`>= avg + std_s` → P3、`std_s(oom_kills_total) >= 0.5` 全留 / `> 1` 空、`first_oom_kill_step` 的 `None` 报错）、HR 走查 G / Q（CB `peak_some >= p50` → B / C / D 而 `>= median` → C / D、`> p50` → C / D、`<= p50` → A / B、`>= p95` → D、`avg ± std_s`、`backpressure_steps <= p50` → C / D、`>= p95` → A / B、`std_s >= 0.55` 全留而 `std >= 0.55` 空、`std_s(compress_ms) == 0` 全留、空结果 `p95(peak_some) > 99`；Q `total_reclaimed_kb > p50` → 行 6 / 7 / 10 / 11、`== p50` → 行 4 / 5 / 8 / 9、`>= p95` → 行 6 / 7、`free_floor_kb <= p50 - 100` → 行 0 ~ 3、`>= p95` → 行 6 / 7、`compress_ms > p50` → 行 7 / 11、`>= p95` → 仅行 7、`compress_ms >= avg + 2.5 * std_s` → 仅行 7、`std_s(compress_ms) >= 1.49` 全 12 行）、HS 整机联动（CP `lmkd_kills > p50` → 前两点、`>= p50` 全留、`>= p95` → 前两点、`lmkd_blocked_steps >= p95` → 后两点、`> p50` → 后两点、`>= p50` → 点 1 / 2 / 3、`std_s(lmkd_blocked_steps) >= 1.4` 全留而 `std >= 1.4` 空、`avg - std_s` 空结果文案而 `avg - std` → 后两点、criteria 子集 `{TIMEOUT: 1000}` 重算 `p50` 全 2 点 / `p95` → 仅 (800, 1 000)、空结果 `p95(lmkd_kills) > 9`、`first_under_min_step` 的 `None` 报错；DI `lmkd_kills >= p50` → 行 0 / 1、`> p50` 空、`lmkd_blocked_steps >= p95` → 行 2、`>= p50` → 行 1 / 2、链式 `lmkd_kills >= p50` → 行 2 仍在、链式 `>= p95` → 行 2、链式 `std_s` 单数值报错、`lmkd_kills <= avg - std_s` → 仅行 2、`std_s(lmkd_kills) >= 0.5` 全 3 行而 `std >= 0.5` 空、空结果原报告 `共 3 行` / 子报告 `共 1 行`）。
- [ ] 知道 `bench_filter_agg_p50_p95_stds.py` 四项基准的断言值（`stds_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `2+2+1+4=9` 点，合计 1 200 次调用；`stds_memcg` 250 轮 × 每轮 4 次 / 留 `3+1+2+1=7` 点，合计 1 000 次调用；`stds_reports` 150 轮 × 每轮 4 次 / 留 `3+1+4+1=9` 行，合计 600 次调用；`stds_pure` 2 000 轮 × 每轮 5 次 `filter_by_metrics` + 1 次 12 点表 `p50(v) / p95(v) / std_s(v)` 的 `compute_aggregates` + 1 次 `describe_filter` + 4 次 `nearest_rank_percentile`（q = 25 / 60 / 75 / 100 → 3.0 / 8.0 / 9.0 / 12.0）/ 留 `2+1+2+1+2=8` 点，合计 22 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_AGG_P50_P95_STDS ALL PASS`）。

- [ ] 能说清过滤表达式跨点聚合的任意整数分位节点 `MetricQuantile(metric, q)`（7.53，闭合 7.52 报告 §6 遗留「表达式侧仍只有 `p50 / p90 / p95` 三个固定分位特例」）：`sysperf/memcg_global_filter.py` 新增 frozen 节点 `MetricQuantile(metric, q)`——`metric` 非空字符串**先校验**（`聚合函数的指标名必须是非空字符串，得到 ...`）、`q` 为 1 ~ 100 的整数（`bool` 不算）**后校验**（`分位 q 必须是 1 ~ 100 的整数，得到 ...`）；`MetricQuantile("kills", 90) != MetricAggregate("p90", "kills")`（节点不同、数值相同）；`_check_arith_operand` 放行、可嵌 `MetricBinary / MetricCall / MetricNeg / MetricCompare`；直接当条件报 `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`（嵌 `MetricNeg` 报 `算术节点 -quantile(kills, 90) ...`）；求值 `_quantile_value` 与 `_aggregate_value` 共用 `_collect_numbers`（跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、空数值集报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`），否则 `nearest_rank_percentile(numbers, q)`；`compute_aggregates` 返回 `Dict[Any, float]` 单趟去重、两类聚合节点可混用；`aggregates` 类型放宽为 `Optional[Mapping[Any, float]]`；`_describe_arith` 写 `quantile(指标, q)`；`FILTER_AGG_FUNCS / MetricAggregate / nearest_rank_percentile / 六个 filter_grid` 一行不改，六个模块同样导出 `MetricQuantile`。
- [ ] 能复述走查 HT ~ HS：HT 纯层（六模块同导出、构造 / 字段 / `==` / `hash` / `repr`、metric 先于 q 的报错顺序与全部文案、直接当条件被拒、描述含 `all` / `not` / `MetricCall` 嵌套、8 点表 `v = [2, 4, 4, 4, 5, 5, 7, 9]` → `q50 4.0 / q90 9.0 / q95 9.0 / q75 5.0 / q25 4.0 / q1 2.0 / q13 4.0 / q100 9.0` 与 `p50 / p90 / p95` 逐点一致、`n = 1 ~ 12` 的 q25 / q50 / q75 / q95 序列、`n = 19 / 20 / 21` 边界、空候选集 / 全 None / bool / 非数值 / NaN / 未知指标、`compute_aggregates` 顺序 / 去重 / 单趟调用计数 / 无聚合不遍历 / 无上下文报错、合成 3 点表 `kills [4, 0, 2.5]` / `steps [2, 5, 2]` / `free [10, 3, 5]` 的 q 值与 5 条过滤及 `MetricAll` / `MetricNot` / `MetricBinary` / `MetricCall` 组合、四种写法等价）、HP 走查 D（`reclaimed > q50` → P2 / P3、`<= q50` → P0 / P1、`> q25` → P2 / P3、`<= q75` 全留、`>= q100` → P2 / P3、`kills > q50` → 仅 P0、`>= q10` / `>= q75` 全留、`>= q90` → 仅 P0、`bp >= q50` 全留、`> q50` / `>= q75` → P2 / P3、`<= q25` → P0 / P1、与 `p50 / p90 / p95` 等价、`quantile(first_kill_step, 50) >= 2` 全留、`quantile(kills, 50) >= 1` 空结果文案、四种写法等价、`first_kill_step` 的 None 报错、空结果 `quantile(kills, 50) > 9`、未知指标 / `[]` / 原网格不变）、HQ 走查 O / P（O `throttled > q50` → O2 / O3 / O4、`>= q75` → O2 / O4、`>= q90` → O2、`<= q25` → O0 / O1 / O5、`swapped > q50` / `>= q75` → O3 / O5、`>= q90` → O3、`free >= q75` → O3 / O5、`> q25` → O2 ~ O5、`>= q90` → O3；P `oom_kills_total >= q50` 全留、`> q50` → P2 / P3、`>= q75` / `>= q90` → P2 / P3、`quantile(oom_kills_total, 75) >= 1` 全留、`free >= q50` → P1 / P2 / P3 / P5、`>= q75` → P2 / P3、`> q75` → P3、`>= q90` → P3、`<= q25` → P0 / P4、`free - quantile(free, 50) >= 75` → P2 / P3、`first_oom_kill_step` 的 None 报错）、HR 走查 G / Q（G `peak_some >= q50` → B / C / D、`>= q75` → C / D、`> q50` → C / D、`<= q50` → A / B、`>= q90` → D、`<= q25` → A、`bp <= q50` → C / D、`>= q75` → A / B、`compress_ms >= q90` 全留、四种写法等价、空结果 / 非数值 / 未知指标 / 旧写法 / 原报告不变；Q `total_reclaimed > q50` → 行 6 / 7 / 10 / 11、`== q50` → 行 4 / 5 / 8 / 9、`>= q75` → 行 6 / 7 / 10 / 11、`<= q25` → 行 0 ~ 3、`>= q90` → 行 6 / 7、`free_floor <= q25` → 行 0 ~ 3、`>= q75` → 行 6 / 7 / 10 / 11、`>= q90` → 行 6 / 7、`compress_ms > q50` → 行 7 / 11、`>= q90` → 行 7 / 11、`>= q95` → 仅行 7、`== q80` → 除行 7 / 11 外 10 行、空结果 / 未知指标 / 原报告不变）、HS 整机联动（CP `kills > q50` → 前两点、`>= q50` 全留、`>= q75` → 前两点、`<= q25` → 后两点、`blocked >= q90` → 后两点、`> q50` → 后两点、`>= q50` → 点 1 / 2 / 3、`<= q25` → 仅 (800, 0)、`kills >= quantile(kills, 25) + 1` → 前两点、criteria 子集 `kills >= q75` → 仅 (800, 1 000)、`>= q25` → 全 2 点、空结果 / None 报错 / 未知指标 / `[]` / 原网格不变；DI `kills >= q50` → 行 0 / 1、`> q50` 空、`<= q25` → 行 2、`blocked >= q75` → 行 2、`>= q50` → 行 1 / 2、`<= q25` → 行 0、链式 `>= q50` → 仅行 1 仍在、链式单行 `>= q75` → 行 1 仍在、链式空结果文案、原报告空结果 / 未知指标 / `first_under_min_step` / `[]` / 原报告不变）。
- [ ] 知道 `bench_filter_agg_quantile_node.py` 四项基准的断言值（`quant_lmkd` 300 轮 × 每轮 4 次 `filter_grid` / 留 `2+2+1+2=7` 点，合计 1 200 次调用；`quant_memcg` 250 轮 × 每轮 4 次 / 留 `3+1+2+2=8` 点，合计 1 000 次调用；`quant_reports` 150 轮 × 每轮 4 次 / 留 `3+1+4+1=9` 行，合计 600 次调用；`quant_pure` 2 000 轮 × 每轮 5 次 `filter_by_metrics` + 1 次 12 点表 `quantile(v, 25) / quantile(v, 75) / quantile(v, 95)` 的 `compute_aggregates` + 1 次 `describe_filter` + 4 次 `nearest_rank_percentile`（q = 25 / 60 / 75 / 100 → 3.0 / 8.0 / 9.0 / 12.0）/ 留 `2+1+2+1+2=8` 点，合计 22 000 次调用；预算各 3 000 ms，结尾打印 `BENCH FILTER_QUANTILE_NODE ALL PASS`）。