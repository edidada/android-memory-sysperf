# android-memory-sysperf

面向「Android 系统内存 / 性能调优专家」岗位的能力积累仓库。

对应目标 JD：江波龙（Longsys）· 上海临港 · Android 系统内存性能调优专家 · 30-45K · 5~10 年
核心方向：**Android Framework（AMS）+ Linux 内核（mm）联合调优**

## 仓库用途

把招聘要求拆成可逐项验证的能力点，再用「文档 + 可运行实验脚本 + 复盘记录」把每项能力落到产出物上，方便后续：

1. 按路线推进学习，不跑偏（不浪费时间去写纯 App 业务）；
2. 每个能力点都有能写进简历、经得起面试深挖的产出（脚本、数据、量化指标）；
3. 记录每次实验的结论，形成个人知识资产。

## 仓库内容

| 路径 | 内容 |
| --- | --- |
| `knowledge/00~12` | **详细知识点**（面向只有 App 开发经验的读者）：从 App → 系统层认知地图、AMS 优先级、LMKD/PSI、内核 mm 与 ZRAM、Cgroup、冻结保活（含 dumpsys 真机状态回放校验）、perfetto、Android 14-16 变更、AI 预测、面试问答、内核水位线与回收、dumpsys meminfo 与 kill 日志解析、端到端内存回收仿真与 PSI 触发路径（含 LmkdStrategy 策略模式接入）、LMKD 高级策略（PSI 滞回 / thrashing / swap 余量 / kill_timeout）、`ro.lmk.*` 属性解析校验与 A/B diff（README 的 18 个属性全覆盖，含 minfree 水位定级 / direct reclaim 卡死 / kill 后保护 / 内存极低兜底 / swap 压缩比）、PSI 反压回收（`SimConfig.psi_backpressure` 提前换出摊平压力）、策略模式运行时内存输入（MemAvailable 近似 / direct reclaim 连续卡顿时长，让 minfree 比例定级、lowmem 兜底、direct_reclaim_stuck 在仿真里可达）、workingset refault 工作集回读建模与 lmkd 窗口 thrashing 口径（`workingset_refault` 页数 / 窗口衰减 / kill 后重设基线）、`LmkdStrategy(thrashing_source="refault")` 把 refault 窗口口径回接成策略 thrashing 门槛（`SimConfig.lmkd_thrashing_source` 切换 `pgscan` / `refault` 并对比两者判定差异）、`lmkd_whatif.run_grid` 参数联合 what-if（`ro.lmk.*` / `lmkd.*` × `backpressure.*` 笛卡尔积扫描，`marginal` 主效应 vs `pivot` 两轴交叉表揭示交互效应）、PSI 反压换出代价建模（`swap_cost_some_per_mb` 换出推高 some + `compress_ms_per_mb` 压缩 CPU 耗时累计到 `backpressure_compress_ms`，默认 0.0 不计）、换出代价推广到全部换出（`SimConfig.swap_cost` / `SwapCostConfig`：`scope="all"` 时常规 kswapd/direct 换出与反压换出一起计 `swap_compress_ms` 与 `swap_cost_some`，`scope="backpressure"` 等价旧口径）+ 代价-收益联合扫描预设（`some_threshold × swap_cost_some_per_mb` 网格 + `pareto` 多指标帕累托前沿）、what-if 轴扩展到 `sim.*`（`SimConfig` 的 `zram_limit_kb / compress_ratio / low_watermark_kb` 等 11 个标量字段）+ 三轴交叉表 `pivot3` + 多指标 min–max 加权评分 `score`；代价-收益预设网格扩展到 zram / 反压余量 5 轴（`backpressure.target_margin_kb` / `sim.zram_limit_kb` / `sim.compress_ratio`）+ `CostBenefitRow` zram 指标（`zram_peak_kb / zram_used_kb`）+ `CostBenefitReport.score`、zram swap-in 换入缺页建模（`SimConfig.swap_in` / `swapin.py`：每步 alloc 后从 zram 换入 cached/frozen 匿名页——`swapped_kb / zram_kb / zram_used_kb` 回退、free 净减 `x − int(x / ratio)`、解压耗时 `swap_in_ms`、pswpin 页数 `swap_in_pages`、`cost_some_per_mb` 经 `add_some` 叠加 some 反馈成环，走查 J 换入 200 又把同批页换出 200；换入解压代价可把 some 推满触发 `psi_critical`）+ `swap_in.*` what-if 第六种轴（`SWAP_IN_FIELDS` 4 字段 `page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb`，要求 `base.swap_in` 非 None；走查 K 8 点 `fault × decompress × cost_some`：fault=0 退回旧基线 15.0，fault=200 抖动 `swapped_kb=900 / swap_in_kb=400 / swap_in_ms=2.0`）+ `CostBenefitRow` 补 `swap_in_kb / swap_in_pages / swap_in_ms / swap_in_cost_some / swap_in_steps`、`COST_METRICS` 追加 `swap_in_ms / swap_in_cost_some`（走查 L：换入 200 把第 2 步从 kswapd 打成 direct，`peak_some` 25.93 → 33.418、`swapped_kb` 1 200 → 1 400）、cgroup v2 per-group 内存控制模型 `memcg.py`（`memory.high` 节流：组内回收文件页 → 匿名页换出到共享 zram → 回收后仍超 high 记节流；`memory.max` 组内 OOM：回收后仍超顶即按 `kill_adj` / `kill_heaviest` 在组内选 victim 释放 anon+file+zram，一次 charge 最多杀一个；每组一份 `PsiDynamics` 当 per-cgroup PSI；`memory.events` 计数与 `memory.pressure` / `memory.events` 文本可与 `cgroup.parse_memory_events` / `psi.parse_psi` 对账——走查 M：`bg` 组 high=1 000 被钉在 1 300（无限额基线 2 400）、宿主 free 多 650、`fg` 组 PSI 恒 0；走查 N：`max` 触顶组内 OOM 杀 `app_cache`（释放 zram 200））、cgroup v2 限额调参 what-if 扫描 `memcg_whatif.py`（`memcg.<MemcgConfig 字段>` × `group.<组名>.<high_kb|max_kb>` 笛卡尔积逐点回放 `MemcgSimulator`，summary 扁平化出 `group.<组名>.<字段>` / `*_total` / `free_floor_kb`，`MemcgWhatIfResult` 提供 `find / values / best / marginal / pivot / pivot3 / pareto(maximize) / score / rows`——走查 O：`bg` `high_kb ∈ {0, 1 000, 1 600}` × `zram_limit_kb ∈ {0, 1 000}` 六点（不进网格时同一套走查：无限额 2 400；只 high 2 200 且节流 3 步；high + zram 的 (1 000, 1 000) 峰值 1 500 / 节流 1 步 / `free` 3 350；高压 (1 600, 1 000) 峰值 2 000 / 节流 0 步 / `free` 3 200）；走查 P：`app` `max_kb ∈ {0, 1 300, 1 600}` × `compress_ratio ∈ {2.0, 4.0}` 六点（`max=1 300` 步 3 组内 OOM 杀 `app_cache`，`free` 3 450 / 3 475；`max=1 600` 与不设 max 完全等价，`free` 3 250 / 3 375））、what-if 查询层公共化 `whatif_query.py`（`lmkd_whatif.WhatIfResult` 与 `memcg_whatif.MemcgWhatIfResult` 同构的 `find / values / best / marginal / pivot / pivot3 / pareto / score / rows` 抽成公共纯函数层，两个 Result 同名方法一行委托、报错文案与边界一处定义；新增通用 N 轴交叉表 `pivot_n(axes, metric)`——1 轴 == `marginal`、2 轴 == `pivot`、3 轴 == `pivot3`，键按 `axes` 顺序做 product、未选轴取均值；`lmkd_whatif.WhatIfResult` 补齐 `pareto`；合成 4 轴网格 `y = 1 + a + 10b + 100c + 1000d` 手算 + 走查 O / H 真实结果复用，见 knowledge/12 第 7.15 节）、cgroup v2 限额的代价-收益账本与预设扫描 `memcg_cost_benefit.py`（`MemcgConfig` 新增换出代价系数 `compress_ms_per_mb` / `swap_cost_some_per_mb`（默认 0.0 不计）：组内每次 `_reclaim` 换出的 `s` kB 折成 `compress_ms = round(s × 系数 / 1024, 3)`，`swap_cost_some` 在 `observe` 之后、`relieve` 之前经 `add_some` 叠加到该组 some，进 `MemcgGroupStep` / `summary()` / 扁平化 `compress_ms_total · swap_cost_some_total`；`run_memcg_cost_benefit_scan` 固定扫 `group.<组>.high_kb × memcg.zram_limit_kb`、可选追加 `memcg.compress_ms_per_mb` / `memcg.compress_ratio`，`MemcgCostBenefitRow`（收益 `group_peak_usage_kb / free_floor_kb / reclaimed_file_kb / swapped_kb / total_reclaimed_kb`；代价 `throttled_steps / high_events / compress_ms / swap_cost_some / oom_kills`；体验 `psi_peak_some_avg10 / zram_peak_kb`），`MemcgCostBenefitReport` 的 `pareto / score` 委托 `whatif_query.py`；走查 Q 12 点（走查 O × 压缩代价系数 0.0 / 5.12：`(1 000, 1 000)` 换出 900 → 4.5 ms、`(1 600, 1 000)` 换出 600 → 3.0 ms，默认前沿 `(1 000, 1 000, 0.0)` 与 `(1 600, 1 000, 0.0)`）、走查 R（走查 M + 5.12 / 2.56：some 峰值 60.0 → 62.25、末态 30.0 → 31.125）、走查 N + 代价（kill 后 relieve：峰值 45.0 → 46.25、末态 16.5 → 16.75），见 knowledge/04 第 4.4 节；`memory.oom.group` 整组 OOM 击杀：`MemcgGroupConfig.oom_group`（默认 False，必须 bool）+ what-if `group.<组名>.oom_group` bool 轴，组杀按 `(-adj, pid)` 杀掉触发者与其余 `oom_score_adj >= kill_adj` 的存活成员，`oom_kills` 按被杀进程数 / `oom_group_kills` 按整组杀触发次数，`MemcgOomKill.group_killed_pids` / `oom_group_kills_total`，走查 S（`max`/`oom` 2 → 1、`free_floor` 3 500 → 4 000、PSI 末态 4.2 → 1.5）与走查 T（步 4 只剩 adj 300 不越权），见 knowledge/04 第 4.5 节）、cgroup 侧 zram 换入（swap-in）建模（`MemcgConfig.swap_in_kb_per_group_per_step` 每组每步换入预算 + `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb` 换入代价系数：每步 charge 之后、限额检查之前对每组从 `zram_kb > 0` 的 cached/frozen 成员按 `(-adj, pid)` 换回最多预算的原始匿名页（`orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`，取完释放全部 `zram_kb` 否则 `int(x / ratio)`，`anon += x / swapped −= x / zram_kb −= c / zram_used −= c / free −= x − c`），发生换入的组视同收到 charge 做限额检查 → 「换入 → 超 high → 又被换出」组内抖动；`swap_in_ms(x)` / `swap_in_cost_some(x)` 按 `round(x × 系数 / 1024, 3)` 折算，PSI 顺序 `observe → add_some(换出代价) → add_some(换入代价) → relieve`（kill 步 6.4 vs 7.0）；`MemcgGroupStep` / `summary()` 每组 `swap_in_kb / swap_in_ms / swap_in_cost_some` + 扁平化三总额 + `memcg.swap_in_*` 三个 what-if 数值轴；走查 U（预算 300 时步 2/3 每步「换入 100 → 又换出 100」，`high_events` 1 → 3、`swapped_kb` 300、`swap_in_kb` 200、`psi_some` 45.0 / `full` 24.0；预算 0 点帕累托支配）与走查 V（4 步换入 400/400/300/0 → `swap_in_kb=1 100 / swap_in_ms=5.5 / swap_in_cost_some=2.75`、`psi_some` 0.75、`zram_peak` 550、台账守恒 5 350），见 knowledge/04 第 4.6 节；随后把换入代价并入 `memcg_cost_benefit.py` 代价-收益账本：`MemcgCostBenefitRow` 增 `swap_in_kb / swap_in_ms / swap_in_cost_some` 与派生 `total_swap_ms = round(compress_ms + swap_in_ms, 3)`（进 `_row_summary` 可作 `pareto / score` 指标），`run_memcg_cost_benefit_scan` 增 3 条可选换入轴 `memcg.swap_in_kb_per_group_per_step / memcg.swap_in_decompress_ms_per_mb / memcg.swap_in_cost_some_per_mb`（`report.find` 的 `OPTIONAL_AXES` 扩到 5 条、报告存 3 个轴快照元组），走查 W（换入预算 0 / 100 / 300：high 事件 1 / 3 / 3、some 峰值 15.0 / 45.0 / 45.0、`swap_in_kb` 0 / 200 / 200，默认三指标同向量只留预算 0 行）、走查 X（解压系数 × some 代价系数 2 × 2：解压轴只动 `swap_in_ms / total_swap_ms = 5.5`、some 轴只动 `swap_in_cost_some = 2.75` 与 some 峰值 1.5）、走查 Y（`high_kb ∈ {0, 1 000}` × 换入预算 `{0, 300}`：设 high 换出 100 → free 底 2 700 → 2 750，再加预算 300 只是纯代价——free 底不变、high 事件 1 → 3、some 峰值 15.0 → 45.0、`swap_in_kb` 200），见 knowledge/04 第 4.7 节）；what-if 查询层公共化收尾：整机侧 `cost_benefit.CostBenefitReport.pareto / score` 也迁入 `whatif_query.py`（删掉一份本地实现，`pareto` 新增 `maximize=()`，与 `lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` 四个结果类共用同一份实现与报错文案），新增 `tests/test_cost_benefit_whatif_query.py` 8 例与 `bench_cost_benefit.py` 第 5 项 `cost_benefit_queries`（2 000 轮走查 I 4 行报告 + 500 轮 24 行合成权衡表），见 knowledge/12 第 7.15 节补记；整机 `cost_benefit.run_cost_benefit_scan` 内置 4 个 `swap_in.*` 可选轴（`swap_in_page_kb` / `swap_in_fault_kb_per_step` / `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb`，行里另存 4 个轴快照字段、`find` 新增 4 个关键字并抽出 `OPTIONAL_AXES`），新增 `tests/test_cost_benefit_swap_in_axes.py` 8 例与 `bench_cost_benefit.py` 第 6 项 `cost_benefit_swap_in_axes`（300 轮 `fault × cost_some` 4 点），见 knowledge/12 第 7.16 节；按访问热度的换入率（事件驱动换入）`swapin_heat.py`（`SwapInHeatConfig(decay=0.5, fault_rate=0.5)` + `SwapInHeatModel`：热度 `heat = min(1.0, round(decay × prev + min(1.0, accessed_kb / swapped_kb), 6))` 漏桶推进、每进程换入 `min(orig_backed, accessed_kb, floor(orig_backed × fault_rate × heat))`，经 `SimConfig.swap_in_heat` + `step(..., accesses=[(pid, kb)])` 接入 `reclaim_sim`，热度模式忽略 `fault_kb_per_step`、要求 `swap_in` 非 None；走查 M 单进程 4 步 heat 0.5 → 1.0 → 0.5 → 0.472222、换入 150 / 225 / 0 / 50、`swap_in_kb=425 / pages=108 / ms=2.125`，走查 N PSI 下换入 50 / 250 各把空闲打回 low 以下触发 kswapd 再换出 50 / 250、some 23.125 → 31.75），新增 `tests/test_swapin_heat.py` 8 例与 `benchmarks/bench_swapin_heat.py`（`swap_in_heat_model` / `swap_in_heat_sim`），见 knowledge/12 第 7.17 节；7.18 访问事件流接入 `reclaim_sim.run()` 三元组 steps 与 what-if / cost_benefit：`lmkd_whatif` 新增 `swap_in_heat.<字段>`（`decay / fault_rate`）轴、`cost_benefit` 新增 `swap_in_heat.decay / swap_in_heat.fault_rate` 两轴（`OPTIONAL_AXES` 9 项、`CostBenefitRow` 新增 `swap_in_heat_peak / swap_in_heat_decay / swap_in_heat_fault_rate`、`find` 新增 2 个关键字），走查 Z 4 点 `swap_in_kb=[215, 412, 262, 450]`、`swap_in_ms=[1.075, 2.06, 1.31, 2.25]`、走查 AA `pareto` / `score` 对账，新增 `tests/test_swapin_heat_whatif.py` 11 例、更新 `tests/test_cost_benefit_swap_in_axes.py`，bench 新增 `bench_swap_in_heat_axis_grid` / `bench_cost_benefit_swap_in_heat_axes`，见 knowledge/12 第 7.18 节 |
| `code/python`、`code/c`、`code/java` | **逐能力点的最小验证代码 + 自测**，本机不编译，全部由 GitHub Actions 编译运行（见 `code/README.md`） |
| `.github/workflows/ci.yml` | CI：pytest + gcc + javac + bash -n + 文档结构检查 |
| `docs/01-jd-breakdown.md` | JD 逐条拆解：要求 → 能力点 → 验收标准 → 自测题 |
| `docs/02-learning-roadmap.md` | 0→专家阶段路线（AOSP 构建 / Framework / 内核 mm / 内存策略 / 性能剖析 / AI 调度） |
| `docs/03-project-portfolio.md` | 简历与面试用的项目包装模板、量化指标模板、高频追问清单 |
| `docs/04-tools-cheatsheet.md` | adb / dumpsys meminfo / lmkd / procrank / PSI / ZRAM / Cgroup / perfetto 命令速查 |
| `labs/` | 5 个递进实验（内存基线采集 → oom_adj 与 Cgroup → PSI 与 ZRAM → 冻结/保活 → AI 负载预测） |
| `scripts/mem_snapshot.sh` | 通过 adb 一键抓取内存基线快照（meminfo、procrank、lmkd 日志、PSI、ZRAM） |
| `scripts/parse_lmkd.py` | 解析 lmkd kill 日志，统计被杀进程、oom_adj、reason、压力水位 |
| `scripts/meminfo_diff.py` | 对比两次 `dumpsys meminfo` 快照，输出增量 Top 列表 |

## 能力雷达（与 JD 一一对应）

| 能力域 | JD 关键词 | 目标产出 |
| --- | --- | --- |
| Framework 内存治理 | AMS、进程优先级、后台策略、Memory API | 能读/改 AMS、ProcessList 源码，说清优先级计算 |
| LMKD 策略 | LMKD、oom_adj、杀进程阈值 | 能解析 lmkd 日志，能改阈值并做 A/B |
| 内核内存子系统 | Linux mm、PSI、ZRAM、Swap、Cgroup (v1/v2) | 能调 ZRAM/PSI 参数，能看 `/proc/pressure/memory` |
| 后台保活/冻结 | Frozen、Cached、App Freezer、前台服务策略 | 能定位误杀/过度驻留，能出策略方案 |
| 性能剖析 | perfetto、systrace、simpleperf | 能抓冷启动、卡顿、内存增长 trace 并定位 |
| 新平台适配 | Android 14/15/16 Memory API、AI Runtime 预测 | 能跟版本变更，能设计轻量负载预测方案 |

## 工作方式（重要）

- **本地（Win11）只写代码和文档，不编译代码；WSL 也不编译代码**；
- 所有编译与测试统一由 **GitHub Actions** 完成：push 后自动触发 `.github/workflows/ci.yml`；
- 写一个能力点 → 写对应知识文档 → 写最小验证代码 + 测试 → push → 看 Actions 是否通过 → 不通过则改到通过。

## 阶段里程碑

- **M0 打基础**：本机/云机搭好 AOSP 编译与真机/模拟器调试环境，跑通 `scripts/mem_snapshot.sh`
- **M1 看懂现状**：完成 lab01、lab02，能完整解释一台设备的内存分布与 lmkd 行为
- **M2 能调能测**：完成 lab03、lab04，产出 ZRAM/PSI/冻结策略的 A/B 数据
- **M3 能剖析能定因**：用 perfetto 完成冷启动与内存增长 trace 分析
- **M4 能设计**：完成 lab05，产出 AI Runtime 负载预测/预分配的可行性方案

## 说明

- 本仓库以文档与实验脚手架为主，不包含任何公司内部资料；所有结论均来自 AOSP 开源代码、Linux 内核文档与公开技术分享。
