"""android-memory-sysperf 的内存/性能解析与策略模型（纯标准库，无第三方依赖）。

模块与 JD 能力点对应关系：
- meminfo.py        解析 /proc/meminfo（内核内存观测）
- psi.py            解析 /proc/pressure/memory（PSI 内存压力）
- lmkd.py           LMKD 压力等级判定 + victim 选择（教学模型）
- cgroup.py         解析 /proc/<pid>/cgroup 与 memory.events
- memcg.py          cgroup v2 per-group 内存控制教学模型：memory.high 节流（组内回收文件页 → 换出到共享 zram，回收后仍超 high 记节流）、memory.max 组内 OOM kill（adj >= kill_adj 按 select_victim 选触发者，默认只杀一个；MemcgGroupConfig.oom_group=True 对应 memory.oom.group=1 → 整组一起杀：再按 (-adj, pid) 杀掉其余 adj >= kill_adj 的存活成员，oom_kills 按被杀进程数、oom_group_kills 按整组杀触发次数，MemcgOomKill.group_killed_pids / MemcgGroupStep.oom_group_kill）、每组一份 PsiDynamics（触发回收记 direct、kill 后 relieve、未触发记 ok）、memory.events 计数与 memory.pressure / memory.events 文本渲染（可与 cgroup.parse_memory_events / psi.parse_psi 对账）；换出代价账本（默认 0.0 不计）：compress_ms_per_mb / swap_cost_some_per_mb 把组内每次 _reclaim 换出的 s kB 折算成 compress_ms = round(s × 系数 / 1024, 3) 与 swap_cost_some（observe 之后、relieve 之前经 add_some 叠加到该组 some），进 MemcgGroupStep 与 summary() 每组 compress_ms / swap_cost_some；组内换入（zram swap-in，默认 0 = 不换入）：swap_in_kb_per_group_per_step 每组每步从本组 cached/frozen 成员的 zram 换回最多该 kB 原始匿名页（候选按 (-adj, pid)，orig_backed = min(swapped_kb, ceil(zram_kb × ratio))，账本 anon += x / swapped −= x / zram_kb −= c / zram_used −= c / free −= x − c），换入的组视同收到 charge 做限额检查（可造出「换入 → 超 high → 又换出」组内抖动），swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb 折成 swap_in_ms 与叠加到 some 的 swap_in_cost_some（observe → 换出代价 → 换入代价 → relieve），进 MemcgGroupStep / summary() 每组 swap_in_kb / swap_in_ms / swap_in_cost_some（见 knowledge/04 4.2 / 4.4 / 4.5 / 4.6）
- memcg_whatif.py   cgroup v2 限额调参 what-if 扫描：run_memcg_grid 在 MemcgSimulator 上对 `memcg.<MemcgConfig 字段>`（zram_limit_kb / compress_ratio / kill_adj / compress_ms_per_mb / swap_cost_some_per_mb / swap_in_kb_per_group_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb）× `group.<组名>.<high_kb|max_kb|oom_group>` 笛卡尔积逐点回放，summary 扁平化成 `group.<组名>.<字段>`（含 compress_ms / swap_cost_some / oom_group_kills / swap_in_kb / swap_in_ms / swap_in_cost_some）/ `*_total`（含 compress_ms_total / swap_cost_some_total / oom_group_kills_total / swap_in_kb_total / swap_in_ms_total / swap_in_cost_some_total）/ `free_floor_kb` 指标；MemcgWhatIfResult 提供 find/values/best/marginal/pivot/pivot3/pivot_n/pareto（可 maximize）/score/rows（查询方法委托 whatif_query.py，走查 O：bg high × zram 上限 6 点；走查 P：app max × compress_ratio 6 点；oom_group bool 轴走查 S 见 knowledge/04 4.5；swap_in 预算轴 / 代价轴走查 U / V 见 4.6）
- memcg_cost_benefit.py cgroup v2 限额的代价-收益预设扫描：run_memcg_cost_benefit_scan 固定扫 `group.<组>.high_kb × memcg.zram_limit_kb`（可选追加 memcg.compress_ms_per_mb / memcg.compress_ratio），每点展开 MemcgCostBenefitRow（收益 group_peak_usage_kb / free_floor_kb / reclaimed_file_kb / swapped_kb / total_reclaimed_kb；代价 throttled_steps / high_events / compress_ms / swap_cost_some / oom_kills；体验 psi_peak_some_avg10 / zram_peak_kb）；MemcgCostBenefitReport 提供 find / pareto（默认 PARETO_METRICS = group_peak_usage_kb, throttled_steps, compress_ms）/ score / grid（pareto / score 委托 whatif_query.py，走查 Q 12 点见 knowledge/04 4.4）
- whatif_query.py   what-if 查询层公共实现（lmkd_whatif / memcg_whatif 共用，纯函数不绑定点类型）：find_point / values / best_point / marginal / pivot / pivot3 / pivot_n（通用 N 轴交叉表：1 轴 == marginal、2 轴 == pivot、3 轴 == pivot3，键按 axes 顺序 product、未选轴取均值）/ pareto / score / rows；报错文案与边界一处定义（见 knowledge/12 7.15）
- zram.py           解析 zram mm_stat 并估算压缩收益
- freezer_model.py  缓存进程 -> 冻结 的状态机模型
- keepalive_policy.py 前台服务/绑定/运行中作业保活下的冻结资格 + JobScheduler 配额与冻结唤醒约束模型
- predictor.py      滑动窗口应用预测（AI Runtime 负载预测的最小原型）
- perfetto_config.py 生成内存场景 perfetto 抓取配置（最小草稿 + 详细 ftrace/sys_stats 配置）
- ftrace_startup.py  解析 ftrace 文本：atrace 标记→切片、冷启动阶段拆解、等 CPU（runnable）时长
- watermark.py      解析 /proc/zoneinfo、计算水位并判定 kswapd / direct reclaim
- meminfo_diff.py   解析 dumpsys meminfo（仅 Total PSS by process 段）并做增量对比
- lmkd_log.py       解析 am_kill（4/5 元组）与 lmkd 主日志的 kill 记录并聚合
- reclaim_sim.py    端到端内存回收仿真：水位判定 → 文件页回收 → zram 换出 → LMKD 杀进程（可选 PSI 触发路径 / LmkdStrategy 策略模式 / PSI 反压回收 / workingset refault 回读）；策略模式传入 MemAvailable 近似 + direct reclaim 卡顿时长（lowmem / minfree / direct_reclaim_stuck 在仿真里可达）；`SimConfig.lmkd_thrashing_source="refault"` 把 refault 窗口口径回接成策略 thrashing 门槛；`SimConfig.swap_cost` 给全部换出（scope=all）或仅反压（scope=backpressure）计压缩耗时与 some 代价；`SimConfig.swap_in` 建模 zram 换入缺页（账本回退 + 解压耗时 swap_in_ms + some 反馈 swap_in_cost_some，见 knowledge/12 7.13）
- refault.py        workingset refault（文件页工作集回读）与 lmkd 窗口 thrashing 口径：WorkingsetThrashTracker（窗口衰减 / kill 后重设基线）
- psi_dynamics.py   PSI some/full avg10 动态教学模型（direct/kswapd/ok 步的累积与衰减、kill 后折扣释放）+ PSI 反压判定器
- lmkd_policy.py    LMKD 高级策略状态机（PSI 等级滞回、thrashing（pgscan 默认 / refault 窗口口径可选）/swap 余量门槛、kill_timeout 冷却、按等级 adj 阈值、minfree 水位定级 / direct reclaim 卡死 / kill 后保护 / 内存极低兜底 / swap 压缩比折算）
- lmkd_props.py     ro.lmk.* 系统属性解析/校验 → LmkdConfig 映射（18 个属性全覆盖）、getprop 反向渲染、两套属性的 A/B diff
- lmkd_whatif.py    LmkdConfig（ro.lmk.* / lmkd.* 轴）× PsiBackpressureConfig（backpressure.* 轴）× SwapCostConfig（swap_cost.* 轴）× SimConfig 标量字段（sim.* 轴：zram_limit_kb / compress_ratio / low_watermark_kb 等）× SwapInConfig（swap_in.* 轴：page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb，要求 base.swap_in 非 None）参数联合 what-if：
                    run_grid 笛卡尔积逐点回放 MemorySimulator，WhatIfResult 提供 find/values/best/marginal（主效应）/pivot（两轴交叉表）/pivot3（三轴交叉表）/pivot_n（通用 N 轴交叉表）/pareto（多指标帕累托前沿）/score（多指标 min–max 归一化加权评分排名）/rows（查询方法委托 whatif_query.py，见 knowledge/12 7.15）
- swap_cost.py       换出代价模型：SwapCostConfig（swap_cost_some_per_mb / compress_ms_per_mb / scope="all"|"backpressure"）与 SwapCostModel（charged_kb / swap_cost_some / compress_ms），把换出代价从仅反压推广到全部换出
- swapin.py          zram swap-in（换入缺页）模型：SwapInConfig（page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb）与 SwapInModel（decompress_ms / swap_in_some），换入账本回退 + 解压耗时 + some 反馈成环（经 SimConfig.swap_in 接入 reclaim_sim）
- cost_benefit.py    代价-收益联合扫描预设：some_threshold × swap_cost_some_per_mb（可选追加 backpressure.target_margin_kb / sim.zram_limit_kb / sim.compress_ratio 轴）网格 + CostBenefitRow 展开（含 zram_peak_kb / zram_used_kb 与 swap_in_kb / swap_in_pages / swap_in_ms / swap_in_cost_some / swap_in_steps）+ pareto 多指标帕累托前沿 + score 多指标加权评分（COST_METRICS 含 swap_in_ms / swap_in_cost_some）
- dumpsys_state.py  解析 dumpsys activity processes / dumpsys jobscheduler，回放进 keepalive_policy 做冻结状态与配额核对
"""
