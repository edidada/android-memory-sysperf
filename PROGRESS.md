# PROGRESS：Android 系统内存性能能力推进进度

> 本文件由定时任务每次执行后更新：记录已完成的能力点、最近一次测试报告与下一步候选。
> 规划来源：`code/README.md` 对照表、`docs/02-learning-roadmap.md`、`knowledge/00~12`、`labs/lab01~05`。

## 已完成

| 能力点 | 代码 / 文档 | 验证方式 | 完成时间 |
| --- | --- | --- | --- |
| `/proc/meminfo` 解析与 MemAvailable 口径 | `code/python/sysperf/meminfo.py` + `knowledge/03` | pytest（CI） | 2026-12-31（初始提交） |
| PSI 解析（some/full） | `code/python/sysperf/psi.py`、`code/c/psi_parse.c` + `knowledge/02` | pytest + gcc 自测（CI） | 2026-12-31（初始提交） |
| LMKD 压力等级与 victim 选择模型 | `code/python/sysperf/lmkd.py` + `knowledge/02` | pytest（CI） | 2026-12-31（初始提交） |
| cgroup 解析（`/proc/<pid>/cgroup`、`memory.events`） | `code/python/sysperf/cgroup.py` + `knowledge/04` | pytest（CI） | 2026-12-31（初始提交） |
| zram `mm_stat` 解析与压缩收益 | `code/python/sysperf/zram.py` + `knowledge/03` | pytest（CI） | 2026-12-31（初始提交） |
| 缓存进程 → 冻结状态机 | `code/python/sysperf/freezer_model.py` + `knowledge/05` | pytest（CI） | 2026-12-31（初始提交） |
| 应用访问预测（滑动窗口） | `code/python/sysperf/predictor.py` + `knowledge/08` | pytest（CI） | 2026-12-31（初始提交） |
| perfetto 配置草稿生成 | `code/python/sysperf/perfetto_config.py` + `knowledge/06` | pytest（CI） | 2026-12-31（初始提交） |
| AMS oom_adj 模拟器 | `code/java/OomAdjSimulator.java` + `knowledge/01` | javac 自测（CI） | 2026-12-31（初始提交） |
| 内核水位线 / kswapd / direct reclaim 判定 + 微基准 | `code/python/sysperf/watermark.py`、`benchmarks/bench_watermark.py`、`knowledge/10-zone-watermark-and-reclaim.md` | pytest + 微基准预算（CI） | 2026-12-31 11:26 定时任务 |
| 真机日志解析稳健性：`dumpsys meminfo` 分段解析 + 增量对比、`am_kill` 4/5 元组与 lmkd 日志解析（修复审核 P0-1/P0-2） | `code/python/sysperf/meminfo_diff.py`、`code/python/sysperf/lmkd_log.py`、`scripts/meminfo_diff.py`、`scripts/parse_lmkd.py`、`benchmarks/bench_parsers.py`、`knowledge/11-dumpsys-meminfo-and-lmkd-log.md` | pytest + 微基准预算 + 脚本 CLI smoke（CI） | 2026-12-31 11:43 定时任务 |
| 审核 P1 修复：cgroup hybrid 查找优先级、LMKD full/缺字段/同分边界、C PSI 解析健壮性（空指针/自动清零/尾部垃圾）、`psi_monitor` 严格阈值与 0.0 阈值、`mem_snapshot.sh` 补采 zram mm_stat/vmstat/cgroups/cached_apps_freezer/lmkd 日志 | `code/python/sysperf/cgroup.py`、`code/python/sysperf/lmkd.py`、`code/c/psi_parse.c/.h`、`code/c/psi_monitor.c`、`scripts/mem_snapshot.sh`、`benchmarks/bench_policy.py`、`knowledge/02`、`knowledge/04` | pytest 65 + C 23 checks + psi_monitor CLI 返回码断言 + `bench_policy` 微基准预算（CI） | 2026-12-31 12:08 定时任务 |
| 审核 P2 文档勘误与代码小修：knowledge/01 adj 上限 + ProcessStateRecord、knowledge/02 partial/complete stall→MEDIUM/CRITICAL、knowledge/03 ZRAM 演进、knowledge/06 `android.java_hprof` + target_buffer、knowledge/09 STAR；`zram.py` 单位说明 + `PAGE_UNIT_FIELDS`、`perfetto_config.py` 加 `target_buffer: 0`、`OomAdjSimulator.java` 备份 300 / 系统进程 -900 / `pickVictim` 跳过 `adj<0` | `knowledge/01、02、03、06、09`、`code/python/sysperf/zram.py`、`code/python/sysperf/perfetto_config.py`、`code/java/OomAdjSimulator.java`、`tests/test_zram.py`、`tests/test_perfetto_config.py`、`benchmarks/bench_config.py` | pytest 69 + Java 20 checks + `bench_config` 微基准预算（CI） | 2026-12-31 12:27 定时任务 |
| ftrace / perfetto 启动 trace 文本解析：`tracing_mark_write` B/E/S/F/C 标记 → 切片（按线程 LIFO）、冷启动阶段拆解（`startProcess`→`bindApplication`→`activityStart`→`activityResume`→`Choreographer#doFrame`）、`sched_wakeup`→`sched_switch` 等 CPU（runnable）时长统计；`perfetto_config.py` 新增 `build_memory_trace_config` 详细 pbtxt（`ftrace_config` 事件/atrace 分类/`atrace_apps`、`sys_stats_config` meminfo/vmstat 周期采样、`proc_stats`、`packages_list`） | `code/python/sysperf/ftrace_startup.py`、`code/python/sysperf/perfetto_config.py`、`tests/test_ftrace_startup.py`、`tests/test_perfetto_config.py`、`tests/fixtures/startup_trace.txt`、`benchmarks/bench_ftrace.py`、`knowledge/06-perfetto-trace.md`（2.1.1 / 3.1 / 3.2） | pytest 103 + `bench_ftrace` 微基准预算（CI） | 2026-12-31 12:47 定时任务 |
| 冻结/保活策略扩展：`KeepAliveProcess`（前台服务类型 / `top`·`visible`·`foregroundService` 绑定 / 运行中 Job 作业任一存在即保持 active 不冻结；保活事件触发解冻并计 `thaw_count`；最后保活解除后 `reenter_defer_ms=30s` + `debounce_ms=10s` 才允许冻结；`freeze_block_reason` / `advance_all` 批量验收）；`JobQuotaTracker`（按包按 24h 窗口的常规/加急配额，非 active 分桶、后台启动、与 FGS 并发 ×0.5，下限 60s，`reserve`/`remaining_ms`/`next_reset_ms`）；`JobWakeScheduler`（深度 Doze 非加急延后到维护窗口、配额耗尽延后到窗口重置，二者均不解冻不扣配额；接受时冻结进程先解冻 `run_at=now+thaw_latency_ms` 并登记 running job，`complete_job` 释放后重新计时） | `code/python/sysperf/keepalive_policy.py`、`tests/test_keepalive_policy.py`（23 例）、`benchmarks/bench_keepalive.py`（4 项微基准）、`knowledge/05-freezer-cached-keepalive.md`（2.4 / 2.5 / 面试题 +2 / 自查 +2）、`knowledge/07-android-14-16-memory-changes.md`（4.1） | pytest 126 + `bench_keepalive` 微基准预算（CI） | 2026-12-31 13:07 定时任务 |
| 端到端内存回收仿真：`MemorySimulator`（alloc → `watermark.reclaim_action` → cached/frozen 文件页回收 → zram 换出 `cost=int(x/ratio)`、`x_need=ceil(need*ratio/(ratio-1))`、受 zram 上限约束 → 仍 `< min` 才走 LMKD：`kill_timeout_ms` 冷却 `blocked_reason=kill_timeout` / 无候选 `no_victim` / `select_victim` 杀进程释放 anon+file+zram；空闲钳制为 0）；`StepResult`、`run()`、`summary()` 聚合；CI action 升 `checkout@v5` / `setup-python@v6` / `setup-java@v5` | `code/python/sysperf/reclaim_sim.py`、`tests/test_reclaim_sim.py`（13 例）、`benchmarks/bench_sim.py`（3 项微基准）、`knowledge/12-end-to-end-reclaim-simulation.md`、`code/README.md`、`README.md`、`sysperf/__init__.py` | pytest 139 + `bench_sim` 微基准预算（CI） | 2026-12-31 13:27 定时任务 |
| PSI 动态模型 + `reclaim_sim` 接入 PSI 触发路径：`PsiDynamics`（direct_reclaim 推高 some、连续 `full_after_consecutive_direct` 个 direct 才推高 full、kswapd 微增 some 并衰减 full、ok 指数衰减、低于 `min_reported` 归零、峰值记录、kill 后 `relieve()` 按 `relief_factor` 折扣并清零连续计数）；`SimConfig` 新增 `psi`（默认 None 保持仅水位）与 `psi_kill_level=CRITICAL`；`step()` 回收后用 `lmkd.decide_kill_level(free, total, some, psi_full_avg10=full)`，`level >= psi_kill_level` 时即使空闲 ≥ min 也每步多杀一个（`KillEvent.reason="psi_critical"`），冷却中 `blocked_reason="kill_timeout"` / 无候选 `no_victim` 且压力不折扣；`StepResult` 加 `psi_some_avg10/psi_full_avg10/psi_level/psi_triggered`，`summary()` 加 `psi_kills/psi_triggered_steps/psi_some_avg10/psi_full_avg10/psi_peak_some_avg10/psi_peak_full_avg10` | `code/python/sysperf/psi_dynamics.py`、`code/python/sysperf/reclaim_sim.py`、`tests/test_psi_dynamics.py`（11 例）、`code/python/benchmarks/bench_psi.py`（3 项微基准）、`knowledge/12-end-to-end-reclaim-simulation.md`（新第 7 节 + 面试题/自查/差距）、`knowledge/02-lmkd-psi.md`（4.1 指向） | pytest 150 + `bench_psi` 微基准预算（CI） | 2026-12-31 13:48 定时任务 |
| LMKD 高级策略模型 `LmkdStrategy`：PSI 等级滞回（`critical_upgrade` + `upgrade_pressure` 允许 some 升级 CRITICAL、`downgrade_pressure` 降级滞回，默认 100 = 无滞回）；thrashing 用 vmstat `pgscan/pgsteal` 累计差值 `100×(scan-steal)/max(steal,1)`，有效阈值在等级 NONE 时按 `thrashing_limit_decay` 衰减到地板（步长）、抖动命中时回升到基线；swap 余量 `swap_free_low_percentage`（无 swap 记 100%、不紧张）；门槛顺序 `no_pressure → reclaim_effective → kill_timeout → no_victim / killed`（CRITICAL 跳过抖动/swap 门槛）；按等级 `oom_adj` 阈值 MEDIUM 800 / CRITICAL 0 复用 `lmkd.select_victim`；`LmkdConfig.for_low_ram()` 低内存预设（partial 200ms / thrashing_limit 30 / decay 50） | `code/python/sysperf/lmkd_policy.py`、`tests/test_lmkd_policy.py`（18 例）、`benchmarks/bench_lmkd_policy.py`（4 项微基准）、`knowledge/02-lmkd-psi.md`（新 4.3 节 + 面试题 2 道 + 自查 2 项）、`code/README.md`、`README.md`、`sysperf/__init__.py` | pytest 168 + `bench_lmkd_policy` 微基准预算（CI） | 2026-12-31 14:06 定时任务 |
| 真机状态解析与回放校验：`dumpsys_state.py`（`parse_activity_processes`：`Proc #` 块 / kind / `oom:` cur/set adj / `isFrozen` / `thawCount` / 跨 dump 保活汇总行；`parse_jobscheduler`：待机分桶归一（数字/别名）/ 前台 / 常规与加急已用 / 运行中作业 / 深度 Doze 与维护窗口；`replay_activity`：多快照回放 `KeepAliveProcess`，首见只定种、之后按 top+保活差集迁移后 `tick` 比对三态，输出 `model_<模型>_observed_<观测>` 偏差、一致率与 `thaw_count` 对账；`reconcile_jobscheduler`：按真实分桶/前台/FGS 复算配额，输出 `over_quota` / `exhausted_with_active_jobs`）；4 份 activity + 1 份 jobscheduler 合成 fixture | `code/python/sysperf/dumpsys_state.py`、`tests/test_dumpsys_state.py`（19 例）、`benchmarks/bench_state.py`（4 项微基准）、`tests/fixtures/activity_processes_t1~t4.txt`、`tests/fixtures/jobscheduler.txt`、`knowledge/05-freezer-cached-keepalive.md`（新 2.6 节 + 面试题 1 道 + 自查 1 项）、`code/README.md`、`README.md`、`sysperf/__init__.py` | pytest 187 + `bench_state` 微基准预算（CI） | 2026-12-31 14:26 定时任务 |
| LMKD 策略模式接入端到端仿真：`reclaim_sim.MemorySimulator` 新增 `SimConfig.lmkd`（`LmkdConfig`）+ `SimConfig.swap_total_kb`，开启后杀进程由 `LmkdStrategy.decide` 决定——PSI 等级滞回、thrashing（仿真累计 `pgscan/pgsteal`：kswapd 步 `scan=steal`、direct 步 `scan=steal+alloc_kb`）、swap 余量（`swap_total_kb − Σ存活进程 swapped_kb`）、`kill_timeout_ms` 冷却、按等级 `medium_adj/critical_adj` 阈值；一次 poll（= 一步）最多杀一个进程，`KillEvent.reason="lmkd_<level>"`，杀后 `psi.relieve()`；`free<min` 且策略不放行时 `blocked_reason=decision.reason`；`StepResult.psi_level/psi_triggered` 改取 `decision.level`；`summary()` 新增 `lmkd_mode / lmkd_kills / lmkd_reason_counts / lmkd_peak_level`（旧路径恒为 `False/0/{}/"none"`，向后兼容）；旧水位 / PSI 触发路径行为不变 | `code/python/sysperf/reclaim_sim.py`、`tests/test_lmkd_sim.py`（9 例）、`tests/test_reclaim_sim.py`（summary 精确字典断言补 4 字段）、`benchmarks/bench_sim.py`（新增 `sim_lmkd_strategy_cycle`，预算 2000 ms）、`knowledge/12-end-to-end-reclaim-simulation.md`（新 7.3 节 + 走查 A/B + what-if + 面试第 7 问 + 自查 2 项）、`knowledge/02-lmkd-psi.md`（4.1 交叉引用）、`code/README.md`、`README.md`、`sysperf/__init__.py` | pytest 196 + `bench_sim` 4 项微基准预算（CI；期间一次失败：冷却用例误用 `LmkdConfig` 默认 `kill_timeout_ms=100`，改显式 1000 后通过） | 2026-12-31 14:43 定时任务 |

## 审核问题处理状态（`docs/05-repo-audit.md`，基线 `6b070c2`）

- P0-1 `scripts/meminfo_diff.py` 分段解析 → 11:43 轮已修复
- P0-2 `scripts/parse_lmkd.py` am_kill 5 元组 → 11:43 轮已修复
- P1（编号 3~7）→ 12:08 轮已修复
- P2（文档勘误与代码小修，共 8 项）→ 12:27 轮已修复
- 2026-12-31 用户要求补充「修复追踪」：`docs/05-repo-audit.md` 追加第 5 节（逐项状态表、P2 逐条、审核未覆盖的新增能力点、遗留结论），`docs-check` 清单加入 `docs/05-repo-audit.md`；审核正文保持原貌不改

## 最近测试报告

- `tests-reports/report-20261231-1443.md`（LmkdStrategy 接入 reclaim_sim 策略模式：`SimConfig.lmkd` + `swap_total_kb`、一次 poll 最多杀一个、summary `lmkd_*` 统计 + `bench_sim` 新增 `sim_lmkd_strategy_cycle`；含一次冷却用例失败与修复记录）
- `tests-reports/report-20261231-1423.md`（真机状态解析与回放校验：dumpsys activity processes / dumpsys jobscheduler → keepalive_policy 回放与配额核对 + bench_state 微基准；一次 CI 通过）
- `tests-reports/report-20261231-1406.md`（LMKD 高级策略模型 LmkdStrategy：PSI 等级滞回 / thrashing / swap 余量 / kill_timeout 冷却 / 按等级 adj 阈值 + bench_lmkd_policy 微基准；一次 CI 通过）
- `tests-reports/report-20261231-1348.md`（PSI 动态模型 + reclaim_sim 接入 PSI 触发路径 + bench_psi 微基准；含一次回归 bug 修复记录）
- `tests-reports/report-20261231-1327.md`（端到端内存回收仿真 + CI action 升级 + bench_sim 微基准；含一次 pytest 失败修复记录）
- `tests-reports/report-20261231-1307.md`（冻结/保活策略扩展：前台服务/绑定/作业的冻结资格 + JobScheduler 配额与冻结唤醒约束 + bench_keepalive 微基准）
- `tests-reports/report-20261231-1247.md`（ftrace 启动 trace 文本解析 + perfetto 内存详细配置 + bench_ftrace 微基准）
- `tests-reports/report-20261231-1227.md`（审核 P2 修复 + perfetto target_buffer + OomAdjSimulator + bench_config 微基准）
- `tests-reports/report-20261231-1208.md`（审核 P1 修复 + bench_policy 微基准）
- `tests-reports/report-20261231-1143.md`（dumpsys meminfo / LMKD 日志解析 + 微基准，修复审核 P0-1、P0-2）
- `tests-reports/report-20261231-1126.md`（内核水位线与回收判定 + 微基准）

## 下一步候选（按优先级）

1. **外部审核报告补审**：`docs/05-repo-audit.md` 第 5 节已追加「修复追踪（截至 `7a8d8cb`）」，但审核正文基线仍为 `6b070c2`，未对后续 watermark/knowledge/10、report、parsers、P1/P2 修复、ftrace 解析、`keepalive_policy.py`、`reclaim_sim.py`、`psi_dynamics.py` 与 knowledge/05、07、12 新章节做第二轮独立审核；
2. **真机样本校准回放**：本轮已交付 `dumpsys_state.py`（`dumpsys activity processes` / `dumpsys jobscheduler` 解析 + 多快照回放 + 配额核对）与 5 份**合成** fixture；尚未用真机抓取的输出替换合成 fixture，`scripts/mem_snapshot.sh` 也还没纳入这两项 dumpsys 的连续多快照采集，真实保活来源（`dumpsys activity services` / `connections` / `jobscheduler`）的交叉提取与按真实样本校准 `JobQuotaPolicy` 倍率都未做；
3. **真机 trace 回放**：用 lab01/lab03 真机抓一份 ftrace 文本 / 冷启动 trace 替换合成 fixture，验证 `ftrace_startup.py` 与 `build_memory_trace_config` 在真实数据上的表现；
4. **LMKD 高级策略剩余项**：`LmkdStrategy` 已接入 `reclaim_sim` 策略模式（`SimConfig.lmkd` + `swap_total_kb`）；尚未实现 `ro.lmk.direct_reclaim_threshold_ms`（判定卡在 direct reclaim）、`ro.lmk.pressure_after_kill_min_score`、`ro.lmk.swap_compression_ratio`、`lowmem_min_oom_score`，`workingset_refault` 未单独建模，LOW 等级与 `ro.lmk.use_minfree_levels` 水位模式不在模型内；
5. **PSI 反压回收**：让 PSI 高时参与触发更激进的回收/换出节奏（当前 PSI 只接入杀进程判定），并给 `bench_psi.py` 的 `psi_sim_rounds` 补一个会触发 direct reclaim → full 累积的场景；
6. **`ro.lmk.*` 属性解析与配置校验**：解析 `getprop` 输出的 `ro.lmk.*` 文本 → `LmkdConfig` 映射、非法值诊断、两组属性 diff（配合策略模式做 A/B 调参）；
7. **策略模式基准覆盖**：`bench_sim.bench_lmkd_strategy_cycle` 的 200 进程场景未触发 kill（peak=medium），可补一个高压力场景让策略模式 kill 路径也进 `bench_sim` 基准数据。
