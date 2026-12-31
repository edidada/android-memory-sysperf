# PROGRESS：Android 系统内存性能能力推进进度

> 本文件由定时任务每次执行后更新：记录已完成的能力点、最近一次测试报告与下一步候选。
> 规划来源：`code/README.md` 对照表、`docs/02-learning-roadmap.md`、`knowledge/00~11`、`labs/lab01~05`。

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

## 最近测试报告

- `tests-reports/report-20261231-1208.md`（审核 P1 修复 + bench_policy 微基准）
- `tests-reports/report-20261231-1143.md`（dumpsys meminfo / LMKD 日志解析 + 微基准，修复审核 P0-1、P0-2）
- `tests-reports/report-20261231-1126.md`（内核水位线与回收判定 + 微基准）

## 下一步候选（按优先级）

1. **审核 P2 文档勘误与代码小修**：`knowledge/01` `adjs 上限`→`adj 上限` 并补 `ProcessStateRecord`、`knowledge/02` `psi_partial_stall_ms` 对应 MEDIUM 澄清、`knowledge/03` ZRAM 表述、`knowledge/06` `java_heap?`→`android.java_hprof`、`knowledge/09` `STARD`→`STAR`、`zram.py` 单位注释、`perfetto_config.py` 加 `target_buffer: 0`、`OomAdjSimulator.java` 使用 `BACKUP_APP_ADJ` 并加 `adj < 0` 保护；
2. **ftrace / perfetto 启动 trace 文本解析**：解析简化 trace 行，统计冷启动各阶段耗时（对应 `knowledge/06`、`labs/lab04` 冷启动）；
3. **冻结/保活策略扩展**：加入前台服务、JobScheduler 配额约束（对应 `knowledge/05`、`knowledge/07`）；
4. **升 CI action 版本**：处理 `actions/checkout@v4`、`actions/setup-java@v4` 的 Node.js 20 弃用告警；
5. **外部审核报告补审**：`docs/05-repo-audit.md` 基线为 `6b070c2`，未覆盖 watermark/knowledge/10、report、parsers、P1 修复等新内容。
