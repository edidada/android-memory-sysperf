# 04 Cgroup v1 / v2 与内存控制

> JD 能力点：理解 cgroup v1/v2，结合 PSI 做进程组内存治理。
> 对应代码验证：`code/python/sysperf/cgroup.py`（解析 `memory.events` 与 `/proc/<pid>/cgroup`）；`code/python/sysperf/memcg.py`（per-group 内存控制模型：`memory.high` 节流 / `memory.max` 组内 OOM / 按组 PSI / 换出代价 `compress_ms` · `swap_cost_some`，见第 4.2 节）；`code/python/sysperf/memcg_whatif.py`（限额调参 what-if 扫描：`memory.high` / `memory.max` / 共享 zram 上限 / 压缩比 / 换出代价系数，见第 4.3 节）；`code/python/sysperf/memcg_cost_benefit.py`（限额的代价-收益预设扫描与帕累托 / 评分，见第 4.4 节）；`code/python/sysperf/whatif_query.py`（what-if 查询层公共实现，与 `lmkd_whatif` 共用，见 knowledge/12 第 7.15 节）。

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
| `MemcgGroupConfig(name, high_kb=0, max_kb=0)` | 一个组的限额（0 = 未设置）；`name` 非空、两值非负 |
| `MemcgMember` | 组内进程账本：`name / pid / group / oom_score_adj / anon_kb / file_kb / state / killed / swapped_kb / zram_kb` |
| `MemcgConfig(zram_limit_kb=0, compress_ratio=2.0, psi=PsiDynamicsConfig(), kill_adj=900, kill_heaviest=True)` | 全机共享 zram 上限与压缩比（必须 > 1）、per-cgroup PSI 配置、组内 OOM 的 adj 门槛 |
| `MemcgCharge(pid, anon_kb=0, file_kb=0)` | 一次内存分配（charge）；两项都为 0 视为空操作，不算「本步收到 charge」 |
| `MemcgSimulator(groups, members, config=..., free_kb=...)` | `step(charges, ts_ms) / run(steps)`：按步 charge → 只对本步收到非零 charge 的组做限额检查 → 输出 `MemcgStepResult`（每组 `MemcgGroupStep` + 宿主 `free_kb / zram_used_kb`） |

**单步判定（`MemcgSimulator._enforce`）**

1. **`memory.high`（软上限）**：入口 usage > `high_kb` → 记 `high` 事件一次 → 组内回收 `usage − high_kb`：先回收 cached/frozen
   成员的文件页（按 `oom_score_adj` 降序、pid 升序），不够再把匿名页换出到共享 zram（净释放 `x − int(x / ratio)`）；回收后仍
   > high → 记一次**节流**（`high_throttled=True`、`throttled_steps += 1`，不杀进程）；
2. **`memory.max`（硬上限）**：max 检查时 usage > `max_kb` → 记 `max` 事件一次 → 再组内回收 `usage − max_kb`；仍 > max →
   记 `oom` 事件一次，并在组内选 victim：存活且 `oom_score_adj >= kill_adj` 的成员按 `lmkd.select_victim`（adj 最大；同分
   `kill_heaviest=True` 取 rss 最大、再取 pid 最大，`False` 取 pid 最小）→ 杀一个（`oom_kill += 1`，释放 `anon + file + zram_kb`），
   一次 charge 最多杀一个；没有够格候选就只记 `oom`、不杀（同 `reclaim_sim` 的 `blocked_reason="no_victim"` 思路）；
3. **per-cgroup PSI**：每组持有一份 `psi_dynamics.PsiDynamics`。本步触发过 high 或 max 回收 → `observe(direct_reclaim)`
   （some +15、连续两步起 full +12）；发生了组内 OOM kill → 再 `relieve()`（×0.4）；本步未触发任何限额（含没收到 charge）→
   `observe(ok)` 衰减。一个组被自己的 high 节流时，**全机 `/proc/pressure/memory` 可能很低，但该组 `memory.pressure` 的 some 很高**——
   per-cgroup PSI 就是用来定位「是哪个组在 stall」的；
4. **事件计数按「步」**（不是内核内部事件次数）：`low` / `oom_group_kill` 恒 0；`events()` 的键与 `cgroup.parse_memory_events`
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
- `memory.low`（父组 / 全局回收时对兄弟组的相对保护）未建模；整机水位、全局 kswapd / direct reclaim、LMKD 也未在本模块内
  建模（仍是 `reclaim_sim.py` 的职责），本模块只有「组内限额 + 共享 zram + 组内 OOM + per-cgroup PSI」；
- 事件计数按「步」近似内核按事件计数的 `memory.events`；`memory.oom.group`（整组一起杀）未建模，`oom_group_kill` 恒 0；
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
| 轴 `memcg.<字段>` | `MemcgConfig` 的标量数值字段：`zram_limit_kb / compress_ratio / kill_adj`（嵌套的 `psi` 与 bool 的 `kill_heaviest` 不是轴） |
| 轴 `group.<组名>.<字段>` | 某个组的限额字段 `high_kb`（`memory.high`）/ `max_kb`（`memory.max`）；组名必须在 `base_groups` 里，否则 `ValueError` |
| `parse_axis` / `canonical_axis_name` | 解析成 `(kind, group, field)` 与规范名 `memcg.<字段>` / `group.<组名>.<字段>` |
| `apply_axes(groups, config, params)` | `dataclasses.replace` 生成新组限额与新配置（frozen，不改原对象）；负限额、`compress_ratio <= 1`、`kill_adj` 越界在构造校验时 `ValueError` |
| `flatten_memcg_summary(summary)` | 把 `summary()` 扁平化成指标：`group.<组名>.<字段>`（usage / peak_usage / high·max·oom·oom_kills 事件 / throttled_steps / reclaimed_file_kb / swapped_kb / PSI 当前与峰值 / killed_pids）+ 跨组汇总 `oom_kills_total / throttled_steps_total / reclaimed_file_kb_total / swapped_kb_total` |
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

- 内核仍是 4.2 的 `MemcgSimulator`：只在本步收到 charge 的组上检查限额、只回收 cached/frozen 成员、事件按步计数、无 `memory.low` /
  `oom.group` / 整机水位，what-if 只负责「换参数重放」；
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
- 与 `reclaim_sim` 的 `SwapCostModel` / `SwapInModel` 同公式同顺序，但对象不同：这里叠加在**该组**的 per-cgroup PSI 上，不是全机 `/proc/pressure/memory`，
  也没有换入（swap-in）路径；换入代价仍只在 `reclaim_sim`（`SimConfig.swap_in`，knowledge/12 7.13）里建模；
- `pareto / score` 仍在本网格内做支配比较 / min–max 归一化（跨网格不可比），`pareto` 为 O(n²·d) 暴力、无剪枝；`max_points=256` 护栏同 4.3；
- 系数 5.12 ms/MB、2.56 点/MB 与 knowledge/12 走查 H / L 同口径，都是教学取值，不是真机标定。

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
