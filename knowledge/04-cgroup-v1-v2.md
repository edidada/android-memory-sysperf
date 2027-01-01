# 04 Cgroup v1 / v2 与内存控制

> JD 能力点：理解 cgroup v1/v2，结合 PSI 做进程组内存治理。
> 对应代码验证：`code/python/sysperf/cgroup.py`（解析 `memory.events` 与 `/proc/<pid>/cgroup`）；`code/python/sysperf/memcg.py`（per-group 内存控制模型：`memory.high` 节流 / `memory.max` 组内 OOM / 按组 PSI，见第 4.2 节）。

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

## 7. 自查清单

- [ ] 能用 `/proc/<pid>/cgroup` 判断一个 App 进程落在哪个组
- [ ] 能读出 `memory.events` 各字段并解释
- [ ] 能说清 v1/v2 五个以上差异点
- [ ] 知道 cgroup freezer 在 Android 冻结机制里的角色
- [ ] 能说清 `memory.high`（节流：组内回收 + 该组 PSI some 升高，不杀）与 `memory.max`（回收不够则组内 OOM，只杀本组）的区别与观测口径
- [ ] 能用 `MemcgSimulator`（`code/python/sysperf/memcg.py`）复述走查 M / N：high 把组占用钉在限额、无限额基线多占多少、max 触顶时 victim 怎么选（`kill_adj` / `kill_heaviest`）
- [ ] 知道 per-cgroup `memory.pressure` 与全机 `/proc/pressure/memory` 的差别，以及本模型的台账不变量 `free + 常驻 + zram_used` 守恒
