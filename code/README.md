# code/：可编译/可测试的最小验证代码

> 原则：本机与 WSL 都不编译、不运行；**全部由 GitHub Actions（`.github/workflows/ci.yml`）编译并运行自测**。
> 每个模块对应一个 JD 能力点（详细原理见 `knowledge/` 同名主题文档）。

| 模块 | 语言 | 验证的能力点 | 对应知识点 |
| --- | --- | --- | --- |
| `python/sysperf/meminfo.py` | Python | 解析 `/proc/meminfo`，理解 MemAvailable 口径 | `knowledge/03-kernel-mm-zram-swap.md` |
| `python/sysperf/psi.py` | Python | 解析 `/proc/pressure/memory`（PSI some/full） | `knowledge/02-lmkd-psi.md` |
| `python/sysperf/lmkd.py` | Python | LMKD 压力等级判定 + victim 选择（教学模型） | `knowledge/02-lmkd-psi.md` |
| `python/sysperf/cgroup.py` | Python | 解析 `/proc/<pid>/cgroup` 与 `memory.events` | `knowledge/04-cgroup-v1-v2.md` |
| `python/sysperf/zram.py` | Python | 解析 zram `mm_stat`，估算压缩比与节省内存（前 6 项 bytes、后 3 项 pages） | `knowledge/03-kernel-mm-zram-swap.md` |
| `python/sysperf/freezer_model.py` | Python | 缓存进程 → 冻结 的状态机 | `knowledge/05-freezer-cached-keepalive.md` |
| `python/sysperf/keepalive_policy.py` | Python | 前台服务/绑定/运行中作业保活下的冻结资格（解冻计数、保活解除后缓冲）、JobScheduler 配额窗口与冻结进程唤醒约束（Doze/配额延后不解冻） | `knowledge/05-freezer-cached-keepalive.md`、`knowledge/07-android-14-16-memory-changes.md` |
| `python/sysperf/predictor.py` | Python | 滑动窗口应用预测（AI Runtime 预测最小原型） | `knowledge/08-ai-runtime-prediction.md` |
| `python/sysperf/perfetto_config.py` | Python | 生成 perfetto 抓取配置：最小草稿 + 内存/冷启动详细配置（`ftrace_config` 事件/atrace 分类、`sys_stats_config` meminfo/vmstat 采样、`target_buffer: 0`） | `knowledge/06-perfetto-trace.md` |
| `python/sysperf/ftrace_startup.py` | Python | 解析 ftrace 文本：`tracing_mark_write` B/E/C/S/F 标记还原切片、冷启动阶段拆解（startProcess→bindApplication→activityStart→activityResume→首帧）、`sched_wakeup`→`sched_switch` 等 CPU（runnable）时长 | `knowledge/06-perfetto-trace.md` |
| `python/sysperf/watermark.py` | Python | 解析 `/proc/zoneinfo`、计算 min/low/high 水位、判定 kswapd / direct reclaim | `knowledge/10-zone-watermark-and-reclaim.md` |
| `python/sysperf/meminfo_diff.py` | Python | 解析 `dumpsys meminfo`（仅 `Total PSS by process` 段）并做两次快照增量对比 | `knowledge/11-dumpsys-meminfo-and-lmkd-log.md` |
| `python/sysperf/lmkd_log.py` | Python | 解析 `am_kill`（4/5 元组）与 lmkd 主日志 kill 记录并聚合统计 | `knowledge/11-dumpsys-meminfo-and-lmkd-log.md` |
| `python/sysperf/reclaim_sim.py` | Python | 端到端内存回收仿真：水位判定 → cached/frozen 文件页回收 → zram 换出（压缩比/上限）→ 仍低于 min 时 LMKD 杀进程（冷却期、victim 选择、zram 释放）；可选 `SimConfig.psi` 启用 PSI 触发路径（`decide_kill_level` 到 `psi_kill_level` 即杀一个，`reason=psi_critical`）；可选 `SimConfig.lmkd` 启用策略模式（`LmkdStrategy.decide` 驱动：等级滞回/thrashing/swap 余量/按等级 adj 阈值，一次 poll 最多杀一个，`reason=lmkd_<level>`，summary 输出 `lmkd_*` 决策统计）；可选 `SimConfig.psi_backpressure` 启用 PSI 反压回收（some/full 达阈值且空闲低于 `low + target_margin_kb` 时提前回收文件页/换出到 zram，不杀进程，summary 输出 `backpressure_steps / backpressure_file_kb / backpressure_swapped_kb`）；策略模式传入运行时内存输入：`mem_available_kb = min(mem_total_kb, free_kb + cached/frozen 剩余 file_kb)`、`mem_total_kb`、`direct_reclaim_ms`（连续 direct 步按 `SimConfig.direct_reclaim_step_ms` 累加、非 direct 步清零），使 `use_minfree_levels` / `lowmem_min_oom_score` / `direct_reclaim_threshold_ms` 在仿真里可达（`StepResult` +`mem_available_kb / direct_reclaim_ms / lowmem / direct_reclaim_stuck`，summary +`lmkd_lowmem_steps / lmkd_direct_reclaim_stuck_steps / lmkd_min_available_kb`）；可选 `SimConfig.refault`（`RefaultConfig`）+ `refault_kb_per_step` 启用 workingset refault：`_reclaim_file` 回收的文件页记入 `SimProcess.evicted_kb`，每步 alloc 之后、水位判定之前回读最多 `refault_kb_per_step` kB 为常驻文件页并累计 `workingset_refault_pages`，每步用 `WorkingsetThrashTracker.observe` 算 lmkd 窗口口径 `refault_thrashing`、kill 后 `reset_after_kill`（summary +`refault_kb / workingset_refault_pages / refault_thrashing_pct / refault_max_thrashing_pct / refault_windows / evicted_file_kb`）；`SimConfig.lmkd_thrashing_source`（`"pgscan"` 默认 / `"refault"`）把 refault 窗口口径回接成策略模式 thrashing 门槛（`"refault"` 时策略与诊断共享 tracker，StepResult +`lmkd_thrashing_pct / lmkd_thrashing`，summary +`lmkd_thrashing_source / lmkd_thrashing_steps / lmkd_max_thrashing_pct`） | `knowledge/12-end-to-end-reclaim-simulation.md`（含 7.3 策略模式、7.4 PSI 反压回收、7.5 策略模式运行时内存输入、7.6 workingset refault 回读建模、7.7 refault thrashing 门槛） |
| `python/sysperf/refault.py` | Python | workingset refault（文件页工作集回读）与 lmkd 窗口 thrashing 口径：`RefaultConfig(page_kb=4, window_ms=60000)`、`kb_to_pages`、`WorkingsetThrashTracker.observe`（`thrashing = (refault - init) * 100 // (base_file_lru + 1) + prev_thrash_growth`，跨窗按 `windows_passed` 右移衰减、增长率 ≥ `thrashing_limit` 时保留）、`reset_after_kill`（重设基线并清零 `prev_thrash_growth`） | `knowledge/02-lmkd-psi.md`（4.6）、`knowledge/12-end-to-end-reclaim-simulation.md`（7.6） |
| `python/sysperf/psi_dynamics.py` | Python | PSI some/full avg10 的动态教学模型：direct_reclaim 推高 some、连续 direct 才推高 full、kswapd 微增、ok 指数衰减、kill 后 `relieve` 折扣并清零连续 direct 计数；另含反压判定器 `PsiBackpressure` / `PsiBackpressureConfig`（阈值触发一次比较 + 目标水位换算） | `knowledge/12-end-to-end-reclaim-simulation.md`、`knowledge/02-lmkd-psi.md` |
| `python/sysperf/lmkd_policy.py` | Python | LMKD 高级策略状态机 `LmkdStrategy`：PSI 等级滞回（`critical_upgrade`/`upgrade_pressure`/`downgrade_pressure`）、thrashing（`thrashing_source="pgscan"` 默认：vmstat `pgscan/pgsteal` 增量比；`"refault"`：lmkd.cpp workingset refault 窗口口径 `WorkingsetThrashTracker`，读 `MemorySample.workingset_refault_pages / file_cache_pages`、kill 后 `reset_after_kill`；均按 `thrashing_limit_decay` 升降）与 swap 余量（`swap_free_low_percentage` × `swap_compression_ratio` 折算可换出量）门槛、`kill_timeout_ms` 冷却、按等级 `oom_score_adj` 阈值（`medium_adj`/`low_adj`/`critical_adj`）、`use_minfree_levels` 水位/比例定级、`direct_reclaim_threshold_ms` 卡死绕过、`pressure_after_kill_min_score` kill 后一轮保护、`lowmem_min_oom_score` 内存极低（可换出 ≤ 2%）兜底 | `knowledge/02-lmkd-psi.md`（4.3、4.5、4.6） |
| `python/sysperf/lmkd_props.py` | Python | `ro.lmk.*` 系统属性解析与校验：`getprop` 文本（`[key]: [value]` / `key=value`）→ README 的 18 个属性全部映射 `LmkdConfig`；非法值诊断（整体校验失败再逐字段相对 base 试探，只丢真正非法的字段；跨字段冲突记 `invalid_config`）；未登记的 `ro.lmk.*` / 其它属性归为 `unknown`；`render_getprop` 反向渲染（18 行）往返一致；`diff_lmkd_props` 两套属性 A/B diff（原始变更 + 生效 `LmkdConfig` 字段变化） | `knowledge/02-lmkd-psi.md`（4.4） |
| `python/sysperf/dumpsys_state.py` | Python | 真机状态解析与回放校验：`dumpsys activity processes`（`Proc #` 块/kind/adj/`isFrozen`/`thawCount`/保活来源）与 `dumpsys jobscheduler`（待机分桶/前台/配额用量/运行中作业/Doze）→ 多快照回放 `KeepAliveProcess`（三态一致率、`thaw_count` 对账、`model_*_observed_*` 偏差）+ `reconcile_jobscheduler` 配额核对（`over_quota`/`exhausted_with_active_jobs`） | `knowledge/05-freezer-cached-keepalive.md`（2.6） |
| `c/psi_parse.c` + `c/psi_monitor.c` | C | 手写解析 `/proc/pressure/memory`（对齐 lmkd 用 C 实现的口味） | `knowledge/02-lmkd-psi.md` |
| `java/OomAdjSimulator.java` | Java | AMS oom_adj 条件 → 分数 + LMKD victim 选择（教学模型，含 backup 300 与系统进程负分跳过） | `knowledge/01-ams-process-priority.md` |

## CI 怎么跑

- Python：`cd code/python && python -m pytest -q tests`
- Python 微基准（性能预算断言）：`cd code/python && python benchmarks/bench_watermark.py && python benchmarks/bench_parsers.py && python benchmarks/bench_policy.py && python benchmarks/bench_config.py && python benchmarks/bench_ftrace.py && python benchmarks/bench_keepalive.py && python benchmarks/bench_sim.py && python benchmarks/bench_psi.py && python benchmarks/bench_lmkd_policy.py && python benchmarks/bench_lmkd_props.py && python benchmarks/bench_state.py`（输出 `BENCH ...` 行，超预算即失败）
- C：`gcc -std=c11 -Wall -Wextra -Werror` 编译 `test_psi_parse.c` 与 `psi_monitor.c` 并运行
- Java：`javac` 编译 `OomAdjSimulator.java`，`java OomAdjSimulator` 运行自测
- 采集脚本：`bash -n scripts/mem_snapshot.sh` + `python -m py_compile scripts/*.py` + 用 fixture 跑 `scripts/meminfo_diff.py`、`scripts/parse_lmkd.py`；`scripts/mem_snapshot.sh` 额外采集 `zram mm_stat`、`/proc/vmstat`、`/proc/cgroups`、`cached_apps_freezer`、`logcat -s lmkd`，支撑 lab01~lab04 数据闭环

## 提示

- 这些代码是**教学/验证模型**，不是 AOSP 源码；面试时要说清"这是我自己写的验证模型，真实实现见源码某某类"；
- 每通过一个 CI job，就代表对应能力点已经"能写成代码、能讲清楚"。
