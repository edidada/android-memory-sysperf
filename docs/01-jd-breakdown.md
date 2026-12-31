# JD 逐条拆解

> 目标岗位：Android 系统内存性能调优专家（5~10 年，30-45K，上海临港）

## 原始要求 → 能力点 → 验收标准

| # | JD 要求 | 对应能力点 | 验收标准（可自测） |
| --- | --- | --- | --- |
| 1 | 5~10 年 Android 系统开发，其中多年专注内存/性能方向 | 长期深耕，有量产经验 | 能讲清 3 个以上量产问题的完整定位链路与量化收益 |
| 2 | 深度修改与定制 LMKD 策略 | lmkd 源码、阈值、水印、kill 策略 | 能说清 `lmkd` 如何依据 PSI/水位选 victim；能改阈值并实测 |
| 3 | 理解 oom_adj / 进程优先级 | ProcessList、AMS 优先级计算、adj 变更链路 | 能说出 `oom_adj` 从 AMS 到内核的传递路径 |
| 4 | 掌握 Cgroup v1/v2 | memory cgroup、memory.limit_in_bytes、memory.events | 能抓出某进程所属 cgroup，并解释 memory.events 字段 |
| 5 | PSI 内存压力感知 | `/proc/pressure/memory`、some/full、avg10/60/300 | 能读 PSI 指标并判断是否发生压力抖动 |
| 6 | ZRAM / Swap 调优 | zram 压缩算法、swappiness、zswap | 能给出 zram 大小/算法/swappiness 的调参与 A/B 方法 |
| 7 | 后台保活、进程冻结、冷启动优化 | Cached / Frozen / App Freezer、冷启动路径 | 能定位误杀与冷启动耗时，并出优化方案 |
| 8 | C/C++ + Java/Kotlin | Framework（Java）与 native/内核（C/C++）双栈 | 能改 SystemServer 层代码并编译过 |
| 9 | perfetto / systrace / simpleperf | 性能采集与 trace 解读 | 能独立抓冷启动 trace 并定位到函数级 |
| 10 | Android 14/15/16 新 Memory API 适配 | 版本演进跟踪 | 能列出近三个版本内存相关行为变更 |
| 11 | AI Runtime 负载预测、智能预分配（加分） | 轻量模型 + 系统调度结合 | 能设计一个基于历史行为预测内存需求的方案原型 |

## 面试高频追问清单

- lmkd 在新版本（Android 11+ 基于 PSI 的 kill 策略）和老版本（基于内存水位）的区别？
- 进程被杀时 `oom_adj`、`oom_score_adj` 如何计算？AMS 里谁在更新？
- 为什么 ZRAM 能提升可用内存但可能带来卡顿？如何量化收益？
- Cgroup v2 的 `memory.high` / `memory.max` 与 lmkd 的关系？
- PSI 的 `some` 与 `full` 分别代表什么？什么情况下会触发 lmkd？
- 如何证明你的策略在量产机上带来了收益（A/B、p95、回退方案）？
