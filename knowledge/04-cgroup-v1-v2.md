# 04 Cgroup v1 / v2 与内存控制

> JD 能力点：理解 cgroup v1/v2，结合 PSI 做进程组内存治理。
> 对应代码验证：`code/python/sysperf/cgroup.py`（解析 `memory.events` 与 `/proc/<pid>/cgroup`）。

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

## 7. 自查清单

- [ ] 能用 `/proc/<pid>/cgroup` 判断一个 App 进程落在哪个组
- [ ] 能读出 `memory.events` 各字段并解释
- [ ] 能说清 v1/v2 五个以上差异点
- [ ] 知道 cgroup freezer 在 Android 冻结机制里的角色
