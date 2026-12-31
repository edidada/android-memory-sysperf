# 09 面试高频问答（自测清单）

> 用法：先遮住答案自己讲一遍，讲不顺的回到对应 knowledge 文档补。
> 答案只是要点，面试时建议结合源码路径 + 实测数据 + 自己的项目展开。

## 一、进程优先级与 AMS

**Q1：`oom_adj` 和 `oom_score_adj` 区别？**
- `oom_adj` 是 AMS 内部的历史概念/常量体系（`ProcessList` 中 `*_ADJ`）；
- `oom_score_adj` 是 Linux 内核接口（`/proc/<pid>/oom_score_adj`，-1000~1000）；
- AMS 计算 adj 后通过 `Process.setProcessOomAdj()` 写入内核，内核 OOM killer 和 LMKD 都据此选择被杀进程。

**Q2：AMS 什么时候会重新计算进程 adj？**
- Activity 生命周期变化；Service 启停/绑定；Broadcast 开始结束；Provider 被访问；
- 内存紧张时 `trimApplications()`；LRU 顺序变化；锁屏/亮屏等系统事件。

**Q3：怎么证明 LMKD 杀了你们的进程，而不是内核 OOM？**
- LMKD：`logcat -b events | grep am_kill`，或 lmkd 日志 `Kill 'pkg' (pid) ... oom_adj ... to free ...`；
- 内核 OOM：`dmesg | grep -i "killed process"` / `Out of memory`，通常伴随内核调用栈信息。

## 二、LMKD 与 PSI

**Q4：PSI 的 some / full 分别是什么？**
- `some`：至少有一个任务因内存压力被 stall 的时间占比；
- `full`：所有非 idle 任务都被 stall 的时间占比；
- 读 `avg10/avg60/avg300` 看趋势，用 `total` 做差值算区间累计。

**Q5：lmkd 基于 PSI 的决策流程？**
- PSI monitor 订阅阈值（`ro.lmk.psi_partial_stall_ms` / `ro.lmk.psi_complete_stall_ms`）→ 触发后 lmkd 读 meminfo/vmstat 判断压力等级 → 按 `ro.lmk.low/medium/critical` 过滤可杀进程 → 选 victim kill → 冷却窗口内不重复杀。

**Q6：`ro.lmk.kill_heaviest_task` 的作用？**
- true：在可杀进程里选"分数高且占内存大"的，释放收益最大；
- false：随便挑一个符合条件的（快），但可能释放内存少、杀得更多。

## 三、内核与 ZRAM

**Q7：`MemAvailable` 和 `MemFree` 区别？**
- `MemFree` 是完全空闲页；
- `MemAvailable` 是内核估算的、不换出就能给新分配用的内存（含可回收的 page cache），更能代表"还能撑多久"。

**Q8：direct reclaim 为什么会卡顿？**
- 分配内存时发现低于 `min` 水位，分配者自己同步去回收页面（扫描 LRU、回写、等待），期间该线程被阻塞，表现为 UI 线程卡顿。

**Q9：ZRAM 的收益和代价？**
- 收益：压缩存 RAM，比磁盘 swap 延迟低，能显著增加可用内存；
- 代价：压缩/解压 CPU 开销、缺页路径变长、压缩率低的页收益小；
- 量化方法：对比压缩比、`MemAvailable` 变化、page fault 延迟与 UI jank。

## 四、Cgroup

**Q10：`memory.high` 和 `memory.max` 区别？**
- `high`：软限制，超过会被节流并加强回收，不直接杀；
- `max`：硬限制，超过触发回收，回收不动就组内 OOM。
- 观察：`memory.events` 中 `high` / `max` / `oom_kill` 计数。

**Q11：cgroup v1 和 v2 差异？**
- v1：每个控制器独立树；v2：统一单层；`limit_in_bytes` → `memory.max`；`memory.events`、`memory.pressure` 是 v2 新增能力。

## 五、冻结与保活

**Q12：Cached 进程与 App Freezer？**
- 缓存进程 = 无前台/可见/服务组件的进程，adj 在 900~999；
- 冻结 = 用 cgroup freezer 暂停缓存进程调度，内存保留，降低 CPU 消耗；仍会被 LMKD 杀；
- 冻结有防抖时间，避免刚切后台就冻。

**Q13：App 一直被杀，你怎么排查？**
- 看 `am_kill` 日志确认谁杀的、adj 多少、reason；
- 看被杀时系统内存/PSI 是否真的紧张；
- 看进程是否有应有的高优先级条件（前台服务、可见绑定等）；
- 对比冻结策略、机型 ROM 差异。

## 六、性能剖析

**Q14：冷启动 slow，你怎么用 perfetto 定位？**
- 抓 `sched/am/dalvik/binder_driver/mm_event/gfx/view` trace；
- 拆阶段：进程 fork → Application.onCreate → Activity onCreate/onStart/onResume → 首帧；
- 找主线程长 slice、等待 binder、缺页/回收、类加载。

**Q15：内存增长怎么定位？**
- 先 `dumpsys meminfo <pkg>` 看是哪类内存增长（Java/Native/Graphics/Code/Stack/Ashmem）；
- Java：dump heap / Profiler / LeakCanary；
- Native：heapprofd / simpleperf / ASan（debug）；
- 系统级：perfetto + mm_event 看缺页/reclaim 是否与增长同步。

## 七、项目与软技能

**Q16：讲一个你做的性能优化项目？**
- 用 STARD 结构：背景 → 问题量化 → 你的角色 → 方案（改了什么） → A/B 数据 → 风险与回退。
- 面试官最爱追问："你怎么证明是你的改动带来的收益？""怎么防止退化？"

**Q17：为什么想做系统内存/性能方向？**
- 结合你 App 开发的真实痛点（被杀、卡顿、后台保活）→ 想从"被系统约束"转向"设计系统策略"。
