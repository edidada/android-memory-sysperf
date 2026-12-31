"""android-memory-sysperf 的内存/性能解析与策略模型（纯标准库，无第三方依赖）。

模块与 JD 能力点对应关系：
- meminfo.py        解析 /proc/meminfo（内核内存观测）
- psi.py            解析 /proc/pressure/memory（PSI 内存压力）
- lmkd.py           LMKD 压力等级判定 + victim 选择（教学模型）
- cgroup.py         解析 /proc/<pid>/cgroup 与 memory.events
- zram.py           解析 zram mm_stat 并估算压缩收益
- freezer_model.py  缓存进程 -> 冻结 的状态机模型
- predictor.py      滑动窗口应用预测（AI Runtime 负载预测的最小原型）
- perfetto_config.py 生成内存场景 perfetto 抓取配置草稿
- watermark.py      解析 /proc/zoneinfo、计算水位并判定 kswapd / direct reclaim
- meminfo_diff.py   解析 dumpsys meminfo（仅 Total PSS by process 段）并做增量对比
- lmkd_log.py       解析 am_kill（4/5 元组）与 lmkd 主日志的 kill 记录并聚合
"""
