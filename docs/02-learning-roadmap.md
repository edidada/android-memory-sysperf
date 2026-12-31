# 学习路线图（0 → 专家）

> 原则：**只做能产出「量产可量化结果」的练习**，不以「跑通 demo」作为完成标志。
> 配套：每个阶段对应 `knowledge/` 里的详细知识点文档，以及 `code/` 里由 GitHub Actions 编译验证的最小代码（`code/README.md` 有对照表）。

## 阶段 0：环境与工具（1~2 周）

- 搭 AOSP 编译环境（Linux，推荐 Ubuntu 22.04+；磁盘 ≥ 400G；可先用预编译 `aosp_cf_x86_64` 或 Cuttlefish）
- 熟悉 `adb`、`dumpsys meminfo <pkg>`、`procrank`、`/proc/<pid>/status`、`/proc/pressure/memory`
- 跑通 `scripts/mem_snapshot.sh`，形成第一份基线快照

## 阶段 1：Framework 内存治理（2~4 周）

- 读源码：`frameworks/base/services/core/java/com/android/server/am/`（AMS、ProcessList、OomAdjuster、ActivityManagerConstants）
- 重点：进程优先级、`oom_adj` 计算、`Cached`/`Frozen` 转换、后台策略
- 产出：画一张「进程生命周期 → adj 变化」时序图

## 阶段 2：LMKD 与 PSI（2~4 周）

- 源码：`system/memory/lmkd/`
- 理解 kill 触发条件（PSI stall / 水位）、victim 选择、`ro.lmk.*` 参数
- 产出：修改阈值做一组 A/B，记录被杀进程数与后台留存率变化

## 阶段 3：内核 mm 与 ZRAM/Swap（2~4 周）

- 内核：`mm/`、`mm/zram`、`mm/vmscan.c`、`mm/psi.c`
- 调参：`swappiness`、`zram` 压缩算法、`zswap`
- 产出：一组 ZRAM 参数矩阵的收益/代价对比表

## 阶段 4：Cgroup 与隔离（2 周）

- Cgroup v1/v2 差异、`memory.max`/`memory.high`、`memory.events`
- 产出：用 cgroup 做应用组内存上限的实验及效果说明

## 阶段 5：性能剖析（2~4 周）

- `perfetto`、`systrace`、`simpleperf`、`atrace`、`ftrace`
- 目标：冷启动、卡顿、内存抖动、泄漏定位
- 产出：2 份完整 trace 分析报告（含定位结论）

## 阶段 6：新平台与 AI 调度（持续）

- 跟踪 Android 14/15/16 内存相关变更（Memory API、前台服务限制、App Freezer）
- 设计轻量负载预测模型（如 LRU/滑动窗口统计 or 小型分类模型）用于预分配/预加载
- 产出：一份可行性方案（问题定义、数据来源、模型、评估指标、风险）

## 每阶段固定产出模板

1. **问题**：要优化什么，怎么量化
2. **现状数据**：基线快照 + 指标
3. **方案**：改了哪里（源码路径 / 参数）
4. **实验**：A/B 设计，样本量，测试方法
5. **结果**：指标变化，收益与代价
6. **风险与回退**：什么场景会退化，怎么回滚
