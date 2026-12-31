# Lab02：oom_adj 与 Cgroup

## 目标
理解 AMS 如何计算进程优先级，以及进程如何落到内核 cgroup。

## 步骤
1. 打开 2~3 个 App，切到后台
2. 抓取：
   - `adb shell dumpsys activity processes | grep -E "oom_adj|curAdj|ProcessRecord"`
   - `adb shell cat /proc/<pid>/oom_score_adj`
   - `adb shell cat /proc/<pid>/cgroup`
   - `adb shell cat /sys/fs/cgroup/memory.events`（cgroup v2 路径，v1 为对应 memory 目录）
3. 对照 AOSP `OomAdjuster` 源码，解释每个 adj 处于哪个区间（前台 / 可见 / 服务 / 缓存 / 空进程）

## 验收问题
- 同一个进程的 `oom_adj`（AMS 里）和 `oom_score_adj`（内核里）为什么不一样？
- 进程从可见切到后台，adj 变化链路经过哪些类？
- 该进程在哪个 cgroup 里？`memory.events` 的 `oom` / `oom_kill` 字段含义？

## 产出
- 一张「进程状态 → adj → cgroup」对照表
- `notes.md`：2~3 个进程的实测值 + 解释
