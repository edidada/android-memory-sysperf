# 12 端到端内存回收仿真：从水位线到 LMKD 杀进程

> JD 能力点：把内核回收机制（水位线 / kswapd / direct reclaim）、zram 压缩换出、LMKD 杀进程、
> 冻结进程策略**串成一条时间线**做 what-if 分析——系统内存调优的日常工作就是"改一个参数，
> 看整条链路怎么变"。
> 对应代码：`code/python/sysperf/reclaim_sim.py`（组合 `watermark.py`、`lmkd.py`、`freezer_model.py`，
> 以及策略模式下的 `lmkd_policy.py`）、
> `code/python/sysperf/psi_dynamics.py`（PSI some/full 动态教学模型与反压判定器 `PsiBackpressure`，
> 第 7 节的 PSI 触发路径、第 7.4 节的反压回收、第 7.9 节的反压换出代价系数）、
> `code/python/sysperf/swap_cost.py`（换出代价模型 `SwapCostConfig` / `SwapCostModel`，第 7.10 节）、
> `code/python/sysperf/lmkd_whatif.py`（参数联合 what-if 扫描 `run_grid` / `WhatIfResult`：`lmkd.*` / `backpressure.*` / `swap_cost.*` / `sim.*` / `swap_in.*` / `swap_in_heat.*` / `zram_compress.*` 轴 + `pivot` / `pivot3` / `pivot_n` / `pareto` / `score`，第 7.8、7.11、7.15、7.18、7.20、7.22 节）、
> `code/python/sysperf/whatif_query.py`（整机 `lmkd_whatif` / `memcg_whatif` 与两个代价-收益报告 `memcg_cost_benefit` / `cost_benefit` 共用的查询层公共实现：`find_point / values / best_point / marginal / pivot / pivot3 / pivot_n / pareto / score / rows`，第 7.15 节及补记）、
> `code/python/sysperf/cost_benefit.py`（代价-收益联合扫描预设 `run_cost_benefit_scan` / `CostBenefitRow` / `pareto(maximize)` / `score`，含 `swap_in.*`、`swap_in_heat.*` 与 6 个 `zram_compress.*` 可选轴（第 6 个 `some_per_compress_ms` + 行指标 `zram_compress_cost_some` 见第 7.22 节），第 7.10、7.15、7.16、7.18、7.20、7.22 节）、
> `code/python/sysperf/swapin_heat.py`（按访问热度的换入率 `SwapInHeatConfig` / `SwapInHeatModel` / `access_density` / `validate_swap_in_heat_config`，第 7.17 节）、
> `code/python/sysperf/zram_compress.py`（zram 非线性压缩 / 解压耗时与按代价选换出对象 `ZramCompressConfig` / `ZramCompressModel` / `validate_zram_compress_config` / `validate_compressibility`，第 7.19 节；`some_per_compress_ms` + `cost_some` 把压缩 CPU 代价反馈成 PSI some 增量，第 7.21 节）。
> 微基准：`code/python/benchmarks/bench_sim.py`（含策略模式回放 `sim_lmkd_strategy_cycle`）、
> `code/python/benchmarks/bench_psi.py`（`psi_observe / psi_sim_rounds /
> psi_direct_full_rounds / psi_backpressure_rounds / psi_backpressure_cost_helpers /
> psi_backpressure_cost_rounds`）、
> `code/python/benchmarks/bench_whatif.py`（`whatif_make_config / whatif_joint_grid /
> whatif_sim_axis_grid / whatif_pivot3_score / whatif_swap_in_grid / whatif_swap_in_heat_grid`，第 7.18 节）、
> `code/python/benchmarks/bench_whatif_query.py`（`whatif_query_pivot_n / whatif_query_pareto_score /
> whatif_query_shared_results`）、
> `code/python/benchmarks/bench_cost_benefit.py`（`swap_cost_all_rounds / cost_benefit_grid / cost_benefit_zram_grid /
> cost_benefit_swap_in / cost_benefit_queries / cost_benefit_swap_in_axes / cost_benefit_swap_in_heat_axes`，第 7.18 节）、
> `code/python/benchmarks/bench_swapin_heat.py`（`swap_in_heat_model / swap_in_heat_sim`，第 7.17 节）、
> `code/python/benchmarks/bench_zram_compress.py`（`zram_compress_model / zram_compress_sim / zram_cost_order_sim`，第 7.19 节）、
> `code/python/benchmarks/bench_zram_compress_axes.py`（`zram_compress_axis_grid / zram_compress_cost_benefit`，第 7.20 节）、
> `code/python/benchmarks/bench_zram_compress_some.py`（`zram_some_cost_helper / zram_some_feedback_sim / zram_some_escalation_scan / zram_some_backpressure_sim`，第 7.21 节）、
> `code/python/benchmarks/bench_cost_benefit_zram_some.py`（`cb_zram_some_scan_bj / cb_zram_some_two_axis_bm / cb_zram_some_query`，第 7.22 节），
> GitHub Actions 运行，输出性能数据）。

## 1. 为什么单点模型不够，要做端到端仿真

前面各章分别讲了单个机制：

- `knowledge/10` 水位线：`free < low` 唤醒 kswapd，`free < min` 走 direct reclaim；
- `knowledge/03` zram：换出匿名页，压缩比越高、同样 zram 容量能装下越多原始页；
- `knowledge/02` LMKD：按 `oom_score_adj` 选 victim 杀进程；
- `knowledge/05` 冻结：cached 进程冻结后内存仍驻留，仍可被回收。

但真机调参的难点在于**联动**：

- 把 `min_free_kbytes` 抬高 → 更早开始回收（direct reclaim 变少），但可用内存变少，LMKD 杀进程 / 换出更频繁；
- 调大 zram 上限或换更高压缩比算法 → 能少杀进程，但 CPU 花在压缩/解压上，换出太多会 refault 抖动；
- 把 LMKD 的 `kill_timeout` 调大 → 杀进程没那么激进，但压力持续时可能长时间卡在低水位以下。

`reclaim_sim.py` 就是把这些参数放进一个**确定性、可回放**的记账模型里，用固定场景验证
"参数改动 → 回收次数 / 换出量 / 杀进程数"的变化方向，再拿到真机上用 lab03/lab04 的 A/B 方法验证。

## 2. 模型范围与假设

| 现实机制 | 本模型的做法 | 简化点 |
| --- | --- | --- |
| 水位判定（min/low/high） | 复用 `watermark.reclaim_action`：`< min` direct reclaim，`[min, low)` kswapd | 只有 min/low，无 high 停回收阈值 |
| 文件页回收 | 只回收 cached/frozen 进程的 `file_kb`，按 `oom_score_adj` 从高到低 | 不区分 page cache / 匿名 LRU，active 进程文件页不回收 |
| 匿名页换出 | cached/frozen 进程 `anon_kb` 换出到 zram，压缩后占 `int(x / ratio)` kB | 不模拟 swap cache、refault、kswapd 异步延迟 |
| PSI 反压回收 | `SimConfig.psi_backpressure`：some/full 达阈值且 free < low + margin 时提前按同一阶梯回收（第 7.4 节）；换出代价可选系数 `compress_ms_per_mb` / `swap_cost_some_per_mb`（第 7.9 节，默认 0.0 不计）；`SimConfig.swap_cost`（`SwapCostConfig`，第 7.10 节）把代价推广到 `scope="all"`（常规水位换出 + 反压换出都计，默认）或 `scope="backpressure"`（等价第 7.9 节旧口径） | 未模拟换出后的 refault（第 7.6 节单独建模）、per-cgroup PSI、`watermark_boost`；压缩耗时与 some 抬升只是线性系数，zram 换入（swap-in）与写回不计代价 |
| 杀进程 | 回收后仍 `< min` → 用 `lmkd.select_victim` 选 victim 杀，释放 `anon + file + zram 占用` | 默认只按水位触发；启用 `SimConfig.psi` 后叠加 PSI 触发路径（`decide_kill_level`，见第 7 节）；设置 `SimConfig.lmkd` 后用 `LmkdStrategy.decide` 做策略决策（第 7.3 节） |
| 防连杀 | `kill_timeout_ms` 冷却：两次 kill 间隔不足则 `blocked_reason="kill_timeout"` | 无 `max_allocs_killed` 等配额 |
| 空闲为负 | 钳制在 0：分配超过空闲时记 `free_kb=0`，杀不掉用 `blocked_reason` 标记 | 真实系统此时持续 direct reclaim，极端触发内核 OOM |
| 进程状态 | 复用 `freezer_model` 的 `active / cached / frozen` | 不模拟 adj 变化、保活传播（见 `keepalive_policy.py`） |

> 面试时要说清：这是一个**教学记账模型**，用来说明联动方向与数量级；真机结论必须靠
> `/proc/zoneinfo`、`/proc/pressure/memory`、`zram mm_stat`、`am_kill` 日志实测。

## 3. 回收阶梯（`MemorySimulator.step`）

```
step(alloc_kb, ts_ms):
  free -= alloc_kb
  action = reclaim_action(free, {min, low})          # watermark.py
  if action != OK:                                   # kswapd 或 direct_reclaim
      1) 回收 cached/frozen 文件页，补到 low 水位
      2) 文件页不够 → 换出 cached/frozen 匿名页到 zram，补到 low 水位
  while free < min:                                  # 回收完仍低于 min
      if 冷却中（ts - last_kill < kill_timeout_ms）: blocked="kill_timeout"; break
      victim = select_victim(adj >= reclaim_adj_threshold, 同分看 rss/pid)
      if 无 victim: blocked="no_victim"; break
      kill(victim): free += anon + file + zram占用；记 KillEvent
```

每条 `StepResult` 记录：`action`、回收文件页量、换出原始页量、当前 zram 占用、空闲内存、
本次 kill 列表、以及"仍低于 min 但没能继续杀"的 `blocked_reason`。`run()` 按
`(ts_ms, alloc_kb)` 顺序回放，`summary()` 聚合出：各类步数、总回收文件页、总换出、
zram 峰值、kill 次数与名单、最低空闲、阻塞步数、存活进程数（启用 PSI 时还有 `psi_*` 字段，见第 7 节；
启用反压时还有 `backpressure_steps / backpressure_file_kb / backpressure_swapped_kb / backpressure_compress_ms`，见第 7.4、7.9 节；
启用有效换出代价模型后还有 `swap_compress_ms`（按 scope 计入的全部换出压缩耗时）与 `swap_cost_some`（累计叠加到 some 的代价增量），见第 7.10 节）。

> 以上是默认（`SimConfig.psi=None`）的"只按水位"路径；真实 LMKD 主要由 PSI stall 触发，
> 对应开关与动态模型见第 7 节；把 `LmkdStrategy` 接进仿真（等级滞回 / thrashing / swap 余量 /
> 按等级 adj 阈值）见第 7.3 节。

## 4. 关键公式

设压缩比 `ratio = 原始匿名页 kB / 压缩后 kB`（`compress_ratio > 1`）：

- 换出 `x` kB 原始匿名页：压缩后占用 `cost = floor(x / ratio)` kB，**空闲净增** `x - cost`；
- 要净补 `need` kB，估算需换出 `x_need = ceil(need × ratio / (ratio - 1))`；
- zram 剩余压缩容量 `zram_free_kb = zram_limit_kb - zram_used_kb` 时，本轮最多换出原始页
  `x ≤ floor(zram_free_kb × ratio)`，且受进程 `anon_kb` 限制；
- 杀进程释放：`anon_kb + file_kb + zram_kb`（该进程在 zram 里的压缩后占用），同时
  `zram_used_kb -= zram_kb`。

例：`ratio=2.0`，需要净补 100 kB → `x_need = ceil(100×2/1) = 200` kB，`cost = 100` kB，净增 100 kB。

## 5. 走查：一次 direct reclaim → zram 满 → 杀进程

配置：总内存 10000 kB，low=2500、min=2000，zram 上限 500 kB（压缩后），压缩比 2.0；
两个 cached 进程 `big`（pid 200，adj 950，anon 5000）与 `small`（pid 100，adj 900，anon 4000），
初始空闲 1500 kB。

1. 分配 300 kB → 空闲 1200 kB `< min(2000)` → `action = direct_reclaim`；
2. 文件页回收：两者 `file_kb = 0` → 回收 0；
3. zram 换出：zram 可容纳原始页 `500 × 2 = 1000` kB → 换出 `big` 的 1000 kB，
   压缩后占 500 kB，空闲净增 500 → 空闲 1700 kB；zram 已满，`small` 不动；
4. 1700 kB 仍 `< min(2000)` → LMKD：adj 更高的 `big` 被选中；
   释放 `4000(剩余 anon) + 500(zram 占用) = 4500` kB → 空闲 6200 kB；
5. 结果：`swapped_kb=1000`、`kills` 1 条（`freed_kb=4500`）、`zram_used_kb=0`、`blocked_reason=None`。

对照：若把 `kill_timeout_ms` 设为 1000，而一个场景需要连杀两个进程（空闲 2100 → 分配 1500 →
空闲 600，杀第一个后 1600 仍 `< 2000`），第二步会被 `kill_timeout` 阻塞，直到
`ts - last_kill_ts >= 1000` 才能杀第二个——这就是"冷却期内容忍低水位"的代价。

## 6. 怎么用它做 what-if 调参

用 `MemorySimulator(cfg, procs).run([(ts, alloc), ...])` 固定场景，只改一个参数对比 `summary`：

| 改动 | 预期方向 | 代价 |
| --- | --- | --- |
| 抬高 `low_watermark_kb` | 更早触发 kswapd，`kswapd_steps` 变多、direct reclaim 变少 | 可用内存变少，换出/杀进程更早到来 |
| `zram_limit_kb` 调大 | 同样压力下 `swapped_kb` 增加、`kills` 减少 | 内存被 zram 占用、CPU 压缩开销 |
| `compress_ratio` 调低（接近 1） | 同样换出量净释放更少，更快走到 kill | 需要更大 zram 才能兜住 |
| `kill_timeout_ms` 调大 | 同窗口内 `kills` 变少，但 `blocked_steps` 变多（低水位持续时间变长） | 卡顿风险 / 触发内核 OOM 风险 |
| `reclaim_adj_threshold` 调低 | 更多进程可被杀（含 perceptible 级别） | 更容易误杀用户可感知进程 |

> 与 lab03/lab04 的关系：模型负责给出假设与方向，真机实验负责验证（`scripts/mem_snapshot.sh`
> 采集 `zoneinfo` / `vmstat` / `zram mm_stat` / `PSI` / `am_kill` 日志，见 labs/）。

## 7. PSI 触发路径：从「只看水位」到「水位 + PSI」

默认（`SimConfig.psi=None`）仿真器只在"回收后空闲仍 `< min`"时杀进程；但真实 lmkd 在 Android 10+
主要靠 `/proc/pressure/memory` 的 some/full stall 触发。给 `SimConfig.psi` 传一个
`PsiDynamicsConfig` 即启用 `psi_dynamics.py` 的教学动态模型：

| 本步 `watermark.reclaim_action` | some avg10 | full avg10 | 说明 |
| --- | --- | --- | --- |
| `direct_reclaim` | `+some_gain_direct`（默认 15） | 连续第 `full_after_consecutive_direct`（默认 2）个 direct 步起 `+full_gain_direct`（默认 12） | 同步回收 stall 分配线程；持续回收才拖住整个系统 |
| `kswapd` | `+some_gain_kswapd`（默认 2） | `× decay_factor`（默认 0.5） | 后台回收也有少量 stall；连续 direct 计数清零 |
| `ok` | `× decay_factor` | `× decay_factor` | 压力解除后指数衰减，低于 `min_reported`（0.05）归零 |

每步顺序（`MemorySimulator.step`）：

1. 分配 → `reclaim_action` → 文件页回收 → zram 换出（与默认路径相同）；
2. `psi.observe(action)` 更新 some/full（更新结果 round 到 3 位小数，便于确定性断言）；
3. `level = lmkd.decide_kill_level(free_kb, mem_total_kb, some, psi_full_avg10=full)`：
   同时看**空闲比例**（≤2% critical / ≤5% medium / ≤10% low）与 **PSI**（some 10/40/70，full 40 判 critical）；
4. `level >= psi_kill_level`（默认 `CRITICAL`）即 `psi_triggered`：**即使空闲 ≥ min，本步也允许杀一个进程**
   （每步最多一次，`KillEvent.reason="psi_critical"`；若同时低于 min 仍按原逻辑连杀到 min 之上，reason 记 `direct_reclaim`）；
5. 每次 kill 后调用 `psi.relieve()`：some/full × `relief_factor`（默认 0.4）并清零连续 direct 计数
   （模拟杀进程腾出内存后 stall 消失、lmkd 重新布防）；峰值 `peak_some_avg10 / peak_full_avg10` 保留；
6. 冷却期（`kill_timeout_ms`）内 PSI 触发同样被拦下：`blocked_reason="kill_timeout"`，且**不折扣压力**；
   没有可杀 victim 时 `blocked_reason="no_victim"`，同样不折扣。

`StepResult` 新增 `psi_some_avg10 / psi_full_avg10 / psi_level / psi_triggered`；
`summary()` 新增 `psi_kills / psi_triggered_steps / psi_some_avg10 / psi_full_avg10 /
psi_peak_some_avg10 / psi_peak_full_avg10`（PSI 未启用时全为 0，行为与旧版完全一致）。

### 7.1 走查：水位不触发、PSI 触发

配置：总内存 10000 kB，low=2500、min=2000，zram 上限 10000 kB，压缩比 2.0，`psi` 用默认参数，`psi_kill_level=CRITICAL`。
进程：`swapper`（pid 100，adj 500，cached，anon 20000）负责换出；`victim`（pid 300，adj 950，
cached，anon/file=0、`zram_kb=1000` 即它占着 zram 1000 kB，不会被换出）。初始空闲 2600 kB。

每步分配 1100 kB → 空闲 1500 `< min` → `direct_reclaim` → 换出 2000/2200 kB 原始页（成本 1000/1100）
把空闲补回 low=2500，**空闲回到 min 之上，水位路径不杀进程**：

| 步 | ts | action | some / full | decide_kill_level | 本步 kill |
| --- | --- | --- | --- | --- | --- |
| 1 | 0 | direct_reclaim | 15 / 0 | low | 无 |
| 2 | 1000 | direct_reclaim | 30 / 12 | low | 无 |
| 3 | 2000 | direct_reclaim | 45 / 24 | medium | 无 |
| 4 | 3000 | direct_reclaim | 60 / 36 | medium | 无 |
| 5 | 4000 | direct_reclaim | 75 / 48 | **critical** | 杀 `victim`（`reason=psi_critical`，释放 zram 1000 → 空闲 3500），relieve 后 30.0 / 19.2 |

第 5 步 `some=75 ≥ 70`（`psi_critical`）且 `full=48 ≥ 40`（`psi_full_critical`），PSI 到 CRITICAL 才动手，
而空闲当时是 2500 kB ≥ min(2000)——复现了"空闲看着够、PSI 已经很高，lmkd 照样杀"。
反向场景（`tests/test_psi_dynamics.py` 里的 `test_psi_kill_respects_kill_timeout_and_recovers_after_cooldown`）：
PSI 连续两步 CRITICAL，第一次在 ts=100 杀 `v1` 后压力打折到 32/16，下一步又涨到 72/36，
但距上次 kill 只过了 100 ms `< kill_timeout_ms=1000` → `blocked_reason="kill_timeout"` 且压力不折扣；
到 ts=1100 冷却结束才杀 `v2`。

### 7.2 what-if：PSI 参数怎么影响杀进程时机

| 改动 | 预期方向 | 真机对应 |
| --- | --- | --- |
| `some_gain_direct` / `full_gain_direct` 调大 | PSI 更快到 CRITICAL，`psi_kills` 提前 | direct reclaim 持续更久 / stall 更严重 |
| `decay_factor` 调小（如 0.2） | 压力回落更快，等不到 critical 就衰减 | 短促压力尖峰不会触发 kill |
| `relief_factor` 调大（如 0.8） | 杀一次后压力降得少，很快再次 critical | 杀完仍紧张、连环 kill（对应 thrashing / refault） |
| `psi_kill_level=LOW` | 一有 LOW 就杀 → 更激进 | 对应把 `ro.lmk.low` 设成非 1001 的实验性调参 |
| `full_after_consecutive_direct` 调大 | 只有长时间连续 direct 才推高 full | 单次短促 direct 不应算 complete stall |

> 注意：`decide_kill_level` 同时看空闲比例，所以 `mem_total_kb` 很大而 `min_watermark_kb` 很小时
> 可能仅凭比例就判 CRITICAL（例如总内存 100000 kB、空闲 2000 kB 时比例 0.02），这时 `psi_triggered`
> 与 some/full 无关——lmkd 的两个输入是"可用内存比例"和"PSI"，不是各自独立的开关。

### 7.3 策略模式：`SimConfig.lmkd` 把 `LmkdStrategy` 接进端到端仿真

第 7 节的 PSI 触发路径仍是"`decide_kill_level`（空闲比例 + PSI）+ 手写 `kill_timeout` +
`reclaim_adj_threshold`"三层简化；`knowledge/02` 4.3 节的 `LmkdStrategy` 已经覆盖了真实 lmkd 的高级
门槛（PSI 等级滞回、thrashing、swap 余量、`kill_timeout` 冷却、按等级 `oom_adj` 阈值）。给
`SimConfig.lmkd` 传一个 `LmkdConfig` 即进入**策略模式**，把每一步的杀进程决策权交给
`LmkdStrategy.decide`（`MemorySimulator.strategy`，对应 `tests/test_lmkd_sim.py`）。

开关与输入：

| 配置 | 作用 |
| --- | --- |
| `SimConfig.lmkd=LmkdConfig(...)` | 非 None 即启用策略模式；`reclaim_adj_threshold` 被忽略（阈值改由 `medium_adj/critical_adj` 按等级决定） |
| `SimConfig.psi=PsiDynamicsConfig(...)` | 策略模式的 PSI avg10 输入；**不开 `psi` 时压力恒为 0 → 等级 NONE → `no_pressure`**。等级只看 PSI stall（不再用 `decide_kill_level` 的空闲比例口径） |
| `SimConfig.swap_total_kb` | 设备 swap 总量；`swap_free_kb = max(0, swap_total_kb − Σ存活进程 swapped_kb)`；0 = 无 swap（不紧张） |
| `SimConfig.psi_kill_level` | 仅用于 `StepResult.psi_triggered = decision.level >= psi_kill_level` 的展示，不改变策略决策 |
| `SimConfig.direct_reclaim_step_ms` | 策略模式运行时输入（7.5 节）：每个连续 direct_reclaim 步计入 `MemorySample.direct_reclaim_ms` 的毫秒数（默认 0.0 = 不模拟卡顿时长） |

每步顺序（策略模式）：

1. 分配 → `reclaim_action` → 文件页回收 → zram 换出（与旧路径完全相同）；
2. `psi.observe(action)` 更新 some/full avg10；
3. 累计 vmstat 近似计数（供下一轮 thrashing 计算）：`steal = 本轮文件页回收 + 换出原始页`；
   kswapd 步 `scan = steal`（不产生抖动），**direct_reclaim 步 `scan = steal + alloc_kb`**
   （同步回收还要为本次分配扫描那些没回收掉的页）；`pgscan += scan`、`pgsteal += steal`；
4. 构造 `MemorySample(now_ms, psi_some_avg10, psi_full_avg10, swap_total_kb, swap_free_kb, pgscan, pgsteal, mem_available_kb, mem_total_kb, direct_reclaim_ms)`
   与候选列表（**全部存活进程**的 `pid/name/oom_score_adj/rss_kb=anon+file`，不做 adj 预过滤）；后三个运行时
   内存输入的口径见第 7.5 节（`mem_available_kb ≈ free + cached/frozen 剩余文件页`，
   `direct_reclaim_ms` = 连续 direct 步累计时长，`mem_total_kb = SimConfig.mem_total_kb`）；
5. `decision = strategy.decide(sample, candidates)`：**一次 poll（= 一步）最多杀一个进程**；
   - `killed` → 杀该 victim，`KillEvent.reason="lmkd_<level>"`（`lmkd_medium` / `lmkd_critical`），
     随后 `psi.relieve()`（与旧路径一致）；
   - `no_pressure` / `reclaim_effective` / `kill_timeout` / `no_victim` → 不杀；若此时 `free < min`
     记 `blocked_reason=decision.reason`；杀成了但 `free` 仍 `< min` 时 `blocked_reason=None`
     （剩余缺口留给下一步 poll，真实 lmkd 也是每次 PSI 事件/每个 poll 周期杀一个）；
6. `StepResult.psi_level / psi_triggered` 在策略模式下来自 `decision.level`；`summary()` 新增
   `lmkd_mode / lmkd_kills / lmkd_reason_counts / lmkd_peak_level`（旧路径恒为
   `False / 0 / {} / "none"`，与旧版 summary 字段完全兼容）。

**走查 A：MEDIUM 先 `reclaim_effective`，第二轮 thrashing 才杀**

配置：总内存 10000 kB、low=2500、min=2000、zram 上限 0（不换出）；`psi` 默认参数、`LmkdConfig()` 默认；
单进程 `victim`（pid 200，adj 900，cached，anon 3000），初始空闲 1500 kB：

| 步 | ts | alloc | free | some / full | strategy 判定 | 结果 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 200 | 1300 `< min` | 15.0 / 0.0 | MEDIUM；首次 decide 无 vmstat 增量（`thrashing_pct=0`）、无 swap → `reclaim_effective` | 不杀，`blocked=reclaim_effective` |
| 2 | 1000 | 200 | 1100 `< min` | 30.0 / 12.0 | pgscan 增量 200 / pgsteal 增量 0 → `thrashing_pct=20000% > 100` → `killed` | 杀 victim（freed 3000 → free 4100），`reason=lmkd_medium`，relieve 后 12.0 / 4.8 |

**走查 B：CRITICAL 跳过抖动门槛 + `kill_timeout` 冷却**

配置：总内存 10000 kB、zram 0、`LmkdConfig(kill_timeout_ms=1_000)`（`LmkdConfig` 默认冷却只有 100ms，
这里显式调到 1000ms；`kill_heaviest_task=False`）；
三个 cached 进程 a/b/c（pid 1/2/3，adj 900，anon 1000）；`psi`：`some_gain_direct=10`、
`full_gain_direct=80`、`full_after_consecutive_direct=1`、`relief_factor=0.9`；初始空闲 1500 kB：

| 步 | ts | alloc | free | some / full | strategy 判定 | 结果 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 100 | 1400 | 10 / 80（stall 800ms ≥ 700） | CRITICAL；`min_adj=critical_adj=0` | 杀 a（同 adj 同 rss 取 pid 最小），free→2400，relieve 9.0 / 72.0 |
| 2 | 500 | 500 | 1900 | 19 / 100 | CRITICAL，但距上次 kill 500 ms `< 1000` → `kill_timeout` | 不杀，`blocked=kill_timeout`，压力**不折扣** |
| 3 | 1000 | 0 | 1900 | 29 / 100 | 冷却结束（1000−0 ≥ 1000），CRITICAL 不再看抖动/swap 门槛 | 杀 b，free→2900，relieve 26.1 / 90.0 |

**策略模式 what-if：改哪个参数会影响什么**

| 改动 | 预期方向 | 真机对应 |
| --- | --- | --- |
| `thrashing_limit` 调低（如 30，低内存预设） | MEDIUM 下更早把"回收无效"判为抖动 → 更早杀进程 | `ro.lmk.thrashing_limit` 按内存档位下发 |
| `medium_adj` 调低（如 600） | MEDIUM 下可杀进程范围扩大（adj 700 也会被杀） | `ro.lmk.medium` |
| `critical_upgrade=True` + `upgrade_pressure` | some 压力达 `complete×upgrade%` 就升 CRITICAL，不等 full stall | `ro.lmk.critical_upgrade / upgrade_pressure` |
| `kill_timeout_ms` 调大 | 同窗口 kill 变少、`kill_timeout` 阻塞步变多 | `ro.lmk.kill_timeout_ms` |
| `swap_total_kb` 调小 / 已换出页多 | `swap_low` 放行 MEDIUM 的机会变多 | `ro.lmk.swap_free_low_percentage` 对应 swap 余量 |

### 7.4 PSI 反压回收：`SimConfig.psi_backpressure` 提前换出把压力摊平

第 7 / 7.3 节的 PSI 都只用在**杀进程**判定。但真机上 stall 升高时，内核/框架能先做的第一件事是**更早回收**
（把 cached 进程的文件页与匿名页提前换出到 zram，把空闲垫高），而不是等空闲跌破 min 触发 direct reclaim
（同步回收 → some/full 继续涨 → lmkd 才杀进程）。`SimConfig.psi_backpressure`（`PsiBackpressureConfig` /
`PsiBackpressure`，定义在 `psi_dynamics.py`）把这个"提前回收"做成开关：

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `some_threshold` | 40.0 | `some avg10 >=` 该值即触发反压 |
| `full_threshold` | 10.0 | `full avg10 >=` 该值也触发反压（任一满足即触发） |
| `target_margin_kb` | 0 | 反压回收目标空闲 = `low_watermark_kb + target_margin_kb` |

规则：

1. 必须同时启用 `SimConfig.psi`（some/full 来自 `PsiDynamics`）；只设 `psi_backpressure` 不设 `psi`
   在构造 `MemorySimulator` 时直接 `ValueError`；配置校验 `0 <= 阈值 <= 100`、`target_margin_kb >= 0`；
2. 每步顺序：分配 → `reclaim_action` → 常规回收（action != OK 时补到 low）→ `psi.observe(action)` →
   **反压判定**：`triggered(some, full)` 为真且 `free < low + target_margin_kb` 时，按同一回收阶梯
   （先 cached/frozen 文件页，再 zram 换出）把空闲补齐到目标水位；
3. 反压**只做回收**：不杀进程、不改 `blocked_reason`、不额外折扣 PSI；收益体现在后续步——空闲被垫高后
   下一步落在 `ok`（`>= low`），PSI 按 `decay_factor` 衰减、连续 direct 计数清零；
4. `StepResult` 新增 `backpressure / backpressure_file_kb / backpressure_swapped_kb`；`summary()` 新增
   `backpressure_steps / backpressure_file_kb / backpressure_swapped_kb`（未启用时全为 0，与旧版兼容）；
5. 策略模式（`SimConfig.lmkd`）下反压照样在 `psi.observe` 之后执行，`LmkdStrategy.decide` 的输入与门槛不变
   （反压回收计入 `pgscan/pgsteal`：kswapd 步 `scan = steal`，不产生抖动）。

**走查 A：kswapd 步先补到 low，反压再换出垫到 low+margin，下一步回到 ok 并衰减**

配置：总内存 10000 kB、low=2600、min=2000、zram 上限 10000 kB（压缩后）、ratio 2.0；
`victim`（pid 300，adj 950，cached，file 100）与 `swapper`（pid 100，adj 500，cached，anon 10000）；
`psi`：`some_gain_kswapd=20`；反压：`some_threshold=20、full_threshold=100、target_margin_kb=400`
（目标 3000）；初始空闲 2900 kB。

| 步 | ts | alloc | free | action | 常规回收 | observe | 反压 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 400 | 2500 `< low` | kswapd | victim 文件页 100 → free 2600 | some 20 / full 0 | 20 ≥ 20 且 2600 < 3000 → 换出 800（成本 400） | free 3000、`swapped_kb=800`、zram 400、`psi_level=low`、无 kill |
| 2 | 1000 | 0 | 3000 `>= low` | ok | 无 | some 10 / full 0 | 10 < 20 → 不触发 | free 3000、压力减半到 10 |

同一配置把 `target_margin_kb` 设 0：第 1 步常规回收已把 free 补到 2600 == 目标 → `backpressure=False`、
不额外换出（`test_zero_target_margin_does_not_trigger_extra_reclaim`）。

**走查 B：有/无反压对比——总换出量不变，PSI 峰值 18 → 4**

单进程（adj 500，anon 30000，cached），初始空闲 3000 kB，连续 10 步每步分配 400 kB；`psi` 默认；
反压 `some_threshold=4、full_threshold=100、target_margin_kb=400`：

| 指标 | 无反压 | 有反压 |
| --- | --- | --- |
| `ok_steps / kswapd_steps / direct_reclaim_steps` | 1 / 9 / 0 | 5 / 5 / 0 |
| `psi_peak_some_avg10` / 最终 `psi_some_avg10` | 18.0 / 18.0 | **4.0 / 2.0** |
| `psi_peak_full_avg10` | 0.0 | 0.0 |
| `swapped_kb / zram_used_kb` | 7200 / 3600 | 7200 / 3600 |
| `backpressure_steps / backpressure_swapped_kb` | 0 / 0 | 4 / 3200 |
| `kills` | 0 | 0 |

无反压是"每步掉到 2200 再 kswapd 换 800 补回 2600"的锯齿（some 每步 +2）；有反压是"some 到 4 就多换 800
垫到 3000，下一步 ok 衰减到 2"。换出的原始页总量完全一样（7200），差别只在压力曲线。

**走查 C：反压打断连续 direct，full 起不来 → 避免 CRITICAL kill**

`swapper`（pid 100，adj 500，anon 30000）+ `victim`（pid 300，adj 950，占 zram 1000 kB、不被换出），
初始空闲 2600 kB，连续 5 步每步分配 1000 kB，zram 上限 20000 kB；反压 `some_threshold=12、full_threshold=100、
target_margin_kb=1000`（目标 3600）：

| 指标 | 无反压 | 有反压 |
| --- | --- | --- |
| `direct_reclaim_steps / ok_steps` | 5 / 0 | 3 / 2 |
| `psi_peak_some_avg10 / psi_peak_full_avg10` | 75.0 / 48.0 | 26.25 / **0.0** |
| 最终 `psi_some_avg10 / psi_full_avg10` | 30.0 / 19.2 | 26.25 / 0.0 |
| `kills / psi_kills / psi_triggered_steps` | 1 / 1 / 1（`psi_critical` 杀 victim） | **0 / 0 / 0** |
| `swapped_kb / zram_used_kb` | 10000 / 5000 | 12000 / 7000 |
| `backpressure_steps / backpressure_swapped_kb` | 0 / 0 | 3 / 6000 |

因果链：无反压时连续 5 个 direct（每步 some +15、full 从第 2 个 direct 起每步 +12）把 some/full 推到 75/48
→ `decide_kill_level` 判 CRITICAL → `psi_critical` 杀掉 victim 释放 1000 kB zram；有反压时第 1、3、5 步
some 到 12 就额外换出 2000 把空闲垫到 3600，下一步分配后仍在 low（2600）之上 → `ok` → 连续 direct 计数清零
→ full 永远到不了累积门槛 → 不触发 kill。代价是多换出 2000 kB（zram 多占 2000 kB）和压缩 CPU。

**走查 D：full 单独触发 / 没有可回收内存**

- 只看 full：`some_threshold=50`、`full_threshold=10`，两个连续 direct 步后 some=30（< 50）但 full=12（≥ 10）
  → 第 2 步仅靠 full 阈值触发反压，追加换出 800 把 free 从 2600 垫到 3000（`test_backpressure_triggered_by_full_threshold_alone`）；
- 无可回收内存：只有 active 进程且 zram 上限 0 时，`backpressure=True`（条件满足且 `free < 目标`）但
  `backpressure_file_kb = backpressure_swapped_kb = 0`，free 不变、`blocked_reason` 仍为 None
  （`test_backpressure_without_reclaimable_memory_sets_flag_but_reclaims_nothing`）。

**反压 what-if**：

| 改动 | 预期方向 | 真机对应 |
| --- | --- | --- |
| `some_threshold` / `full_threshold` 调低 | 更早反压、`backpressure_steps` 变多、PSI 峰值更低 | 提前回收/预换出的阈值更激进（如低内存机型） |
| `target_margin_kb` 调大 | 每次垫得更高、更不容易回落 direct，但换出量与 zram 占用更大 | 给分配预留的缓冲（等价于抬高 low 水位 / watermark_boost） |
| zram 上限调小或压缩比调低 | 反压补不到目标（`backpressure=True` 但 `backpressure_*_kb` 很小）→ 压力继续累积到杀进程 | zram 不足时提前回收兜不住 |
| 全是 active 进程 | 反压只置标志、回收 0 kB，压力照旧 | 没有 cached 可回收时只能靠 lmkd |

### 7.5 策略模式接入运行时内存输入：MemAvailable、lowmem 兜底与 direct reclaim 卡顿

第 7.3 节最初的策略模式只把 PSI、swap 余量与 `pgscan/pgsteal` 传进 `LmkdStrategy.decide`，`MemorySample`
里后来为 `knowledge/02` 4.5 节 6 个属性新增的 `mem_available_kb / mem_total_kb / direct_reclaim_ms`
一直是默认 0——于是 **`use_minfree_levels` 会因 `mem_total_kb == 0` 抛 `ValueError`，`lowmem` 与
`direct_reclaim_stuck` 在仿真里恒为 False（静默失效）**。本节把这三个输入接入 `reclaim_sim`：

| `MemorySample` 字段 | 仿真口径（`reclaim_sim.py`） |
| --- | --- |
| `mem_total_kb` | `SimConfig.mem_total_kb` |
| `mem_available_kb` | `min(mem_total_kb, free_kb + Σ cached/frozen 存活进程剩余 file_kb)`——教学近似 MemAvailable：**空闲 + 可立即回收的文件页**；不含 active 进程的文件页，也不含可换出匿名页（`_mem_available_kb()`） |
| `direct_reclaim_ms` | 连续 direct_reclaim 步的累计卡顿时长：每步 `action == direct_reclaim` 时 `+= SimConfig.direct_reclaim_step_ms`（`round(…, 3)`），**任一非 direct 步（ok / kswapd）清零**；默认 `0.0` = 不模拟 → `direct_reclaim_stuck` 恒 False |

配套改动与约定：

1. `SimConfig.direct_reclaim_step_ms: float = 0.0`，校验 `>= 0`；`MemorySimulator.direct_reclaim_ms` 为当前累计值；
2. 计算时机：在本步回收（文件页、zram 换出、反压回收）之后、`strategy.decide()` 之前——所以 `mem_available_kb`
   是**回收之后**的可用内存，已回收的文件页 / 已换出的匿名页不会重复计入；
3. `StepResult` 追加 4 个诊断字段：`mem_available_kb`（非策略模式恒 0）、`direct_reclaim_ms`、
   `lowmem`、`direct_reclaim_stuck`（后两个非策略模式恒 False）；
4. `summary()` 追加 3 个字段：`lmkd_lowmem_steps`（`lowmem=True` 的步数）、
   `lmkd_direct_reclaim_stuck_steps`（`direct_reclaim_stuck=True` 的步数）、`lmkd_min_available_kb`
   （策略模式各步 `mem_available_kb` 的最小值；无步 / 非策略模式为 0）；
5. 向后兼容：默认 `direct_reclaim_step_ms = 0.0` 时 `direct_reclaim_stuck` 恒 False；`lowmem` 只有
   `available ≤ 2% × mem_total_kb` 才触发，既有策略用例的 free 都远高于 2% → 既有 246 例与既有基准数字不变
   （`test_reclaim_sim.py` 的精确 summary 断言只补了 3 个零值字段）；
6. `lowmem` 兜底优先于等级分支：**不看 PSI 等级**（未开 `psi`、等级 `NONE` 时也照杀），
   `KillEvent.reason` 仍沿用 `f"lmkd_{decision.level_name}"` → 无 PSI 时是 `lmkd_none`。

**走查 A：`direct_reclaim_ms` 连续 direct 步累加、回到 OK 清零（NONE 等级不杀）**

配置：总内存 10000 kB、low=1400、min=1000、zram 上限 100000 kB（压缩比 2.0，每步能换出 1200 kB 原始页补回 low）、
`LmkdConfig(direct_reclaim_threshold_ms=60, lowmem_min_oom_score=1001)`、`direct_reclaim_step_ms=30.0`；
`victim`（pid 200，adj 900，cached，anon 20000），初始空闲 1400 kB，**未启用 psi**：

| 步 | ts | alloc | free（alloc 后 → 回收后） | action | 回收 | decide | `direct_reclaim_ms` / `stuck` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 600 | 800 → 1400 | direct | 换出 1200（成本 600） | NONE → `no_pressure` | 30.0 / False |
| 2 | 1000 | 600 | 800 → 1400 | direct | 换出 1200（成本 600） | NONE → `no_pressure` | 60.0 / **True**（但 NONE 不杀） |
| 3 | 2000 | 0 | 1400 | ok | 无 | NONE → `no_pressure` | **0.0**（清零）/ False |
| 4 | 3000 | 600 | 800 → 1400 | direct | 换出 1200 | NONE → `no_pressure` | 30.0 / False |

`summary()`：`lmkd_reason_counts={"no_pressure": 4}`、`lmkd_direct_reclaim_stuck_steps=1`、`lmkd_kills=0`、
`lmkd_min_available_kb=1400`（`test_direct_reclaim_ms_accumulates_and_resets_when_action_changes`）。
注意 direct 步的 `pgscan = steal + alloc_kb` 会造出 50% 的 `thrashing_pct`（增量 scan 1800 / steal 1200），
但 50 ≤ 阈值 100 不算抖动，且 NONE 等级先走 `no_pressure`，所以这里不杀。

**走查 B：`direct_reclaim_stuck` 在仿真里放行 MEDIUM（无 thrashing）**

配置：总内存 10000 kB、low=1400、min=1000、zram 上限 0（不能换出）；`psi`：`some_gain_direct=8`、
`full_gain_direct=0`、`some_gain_kswapd=0`；`LmkdConfig(direct_reclaim_threshold_ms=60)`、
`direct_reclaim_step_ms=30.0`；`victim`（pid 200，adj 900，cached，anon 1000），初始空闲 900 kB（`< min`）：

| 步 | ts | alloc | some | 等级 | `direct_reclaim_ms` / `stuck` | 判定 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 0 | 8.0 | MEDIUM（stall 80ms） | 30.0 / False | 首次 decide 无 vmstat 增量、无 swap → `reclaim_effective`（`blocked=reclaim_effective`，free 900 `< min`） |
| 2 | 1000 | 0 | 16.0 | MEDIUM（stall 160ms） | 60.0 / **True** | alloc=0 → direct 步 `scan = steal + 0 = 0` → `thrashing_pct=0`；stuck 绕过 `reclaim_effective` → 杀 victim（freed 1000 → free 1900），`reason=lmkd_medium`，relieve 后 some 6.4 |

`summary()`：`lmkd_kills=1`、`lmkd_reason_counts={"reclaim_effective": 1, "killed": 1}`、
`lmkd_direct_reclaim_stuck_steps=1`、`lmkd_min_available_kb=900`、`blocked_steps=1`
（`test_direct_reclaim_stuck_unlocks_medium_kill_without_thrashing`）。
对照 `direct_reclaim_threshold_ms=0`（禁用）：卡顿时长仍累计（30 → 60），但 `stuck` 恒 False → 两轮都
`reclaim_effective`、`lmkd_kills=0`（`test_direct_reclaim_threshold_zero_disables_stuck_gate`）。
**要点**：若 direct 步带着 `alloc_kb > 0`，下一轮 `thrashing_pct` 会被抬高（见走查 A 的 50%），所以本走查用
`alloc=0` 的连续 direct 步隔离“卡死”这一个门槛。

**走查 C：`use_minfree_levels` 在仿真里按可用比例定级（LOW 需门槛 + `low_adj`；CRITICAL 杀 adj 0）**

配置：总内存 10000 kB、low=800、min=500、zram 上限 0；`lmkd=LmkdConfig(use_minfree_levels=True, low_adj=900, lowmem_min_oom_score=1001)`，
**未启用 psi**（some/full 恒 0 → 只看可用比例）；`swapper`（pid 100，adj 500，cached，anon 5000，`swapped_kb=950`）与
`victim`（pid 200，adj 900，cached，anon 1000），`swap_total_kb=1000`，初始空闲 800 kB：

| 步 | ts | alloc | free | action | available / 比例 | 等级 | 判定 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 100 | 700 | kswapd | 700 / 7% | **LOW** | swap 余量 `1000−950=50` `< 10%` → `swap_low=True` 放行 → `min_adj=low_adj=900` → 杀 victim（`reason=lmkd_low`，freed 1000 → free 1700） |

`summary()`：`lmkd_kills=1`、`lmkd_reason_counts={"killed": 1}`、`lmkd_min_available_kb=700`、`lmkd_peak_level="low"`。
同一场景把 `low_adj` 换回默认 1001（禁用）：LOW 下没有进程够格 → `no_victim`（`reason_counts={"no_victim": 1}`），
victim 保住（`test_minfree_mode_low_level_needs_swap_low_gate_and_uses_low_adj`）。

再换一组：`active`（pid 300，adj 0，anon 1000）单独一个、初始空闲 300 kB、`lmkd=LmkdConfig(use_minfree_levels=True, lowmem_min_oom_score=1001)`，
`step(150, 0)`：free 150 → `1.5% ≤ 2%` → **CRITICAL** → 跳过门槛、`min_adj=critical_adj=0` → 杀 adj 0 的 active
（`reason=lmkd_critical`，free 1150，`lmkd_peak_level="critical"`，`psi_triggered=True`）。
对照不开 `use_minfree_levels`：等级只看 PSI stall（未开 psi → NONE）→ `no_pressure`、不杀
（`test_minfree_mode_critical_by_ratio_kills_adj_zero_when_lowmem_disabled`）。

**走查 D：MemAvailable 口径 = free + cached/frozen 剩余文件页（active 不计）**

总内存 10000 kB（2% = 200 kB）、low=100、min=50、zram 0、`lmkd=LmkdConfig()`（未开 psi），初始空闲 200 kB：

| 进程 | `step(0, 0)` 的 `mem_available_kb` | `lowmem` | 结果 |
| --- | --- | --- | --- |
| cached（adj 900，file 1000，anon 0）+ active（adj 0，file 2000） | `200 + 1000 = 1200`（active 的 2000 不计） | False | `no_pressure`，不杀 |
| cached（adj 900，anon 500，**file 0**）+ active（adj 0，file 2000） | `200 + 0 = 200`（恰 2%） | **True** | `min_adj=max(0, 701)=701` → 杀 cached（freed 500 → free 700，`reason=lmkd_none`，因为等级 NONE） |

（`test_mem_available_counts_cached_file_pages_only_and_lowmem_kill`）

**走查 E：回收资源耗尽后的 lowmem 兜底（A/B：701 → 杀、1001 → 退回 `reclaim_effective`）**

配置：总内存 10000 kB、low=2500、min=2000、zram 上限 0；`victim`（pid 200，adj 900，cached，anon 1000），
初始空闲 1500 kB，`step(1400, 0)` → free 100 `< min` → direct；无法换出/回收 → available 仍 100 ≤ 200（2%）：

| 配置、进程 | `lowmem` | 等级（psi 默认：some 15 → MEDIUM） | 判定 | 结果 |
| --- | --- | --- | --- | --- |
| `LmkdConfig()`（默认 `lowmem_min_oom_score=701`）+ adj 900 | True | MEDIUM | lowmem 分支 → `min_adj=701` → 杀 victim（`reason=lmkd_medium`，relieve 后 some 6.0） | `lmkd_kills=1`、`lmkd_lowmem_steps=1`、`lmkd_min_available_kb=100` |
| `LmkdConfig(lowmem_min_oom_score=1001)`（禁用）+ adj 900 | False | MEDIUM | 无门槛放行 → `reclaim_effective`（`blocked=reclaim_effective`） | `lmkd_kills=0`、`lmkd_reason_counts={"reclaim_effective": 1}` |
| `LmkdConfig()` + adj 500 | True | MEDIUM | `min_adj=701`，没有 adj ≥ 701 的进程 → `no_victim`（`blocked=no_victim`） | `lmkd_kills=0`、`lmkd_reason_counts={"no_victim": 1}` |
| `LmkdConfig()` + adj 900、**未启用 psi** | True | **NONE** | lowmem 兜底不看等级 → 杀 victim（`reason=lmkd_none`） | `lmkd_peak_level="none"`、`lmkd_kills=1` |

（`test_lowmem_fallback_in_sim_when_reclaim_resources_exhausted` / `test_lowmem_disabled_keeps_reclaim_effective_in_sim` /
`test_lowmem_no_victim_when_every_process_is_below_score` / `test_lowmem_without_psi_kills_even_when_level_is_none`）

**策略模式运行时输入 what-if（`bench_sim` 新增两项压力基准也在覆盖这些路径）**

| 改动 | 预期方向 | 真机对应 |
| --- | --- | --- |
| `direct_reclaim_step_ms` 调大（或阈值调小） | 连续 direct 步更早达到 `direct_reclaim_threshold_ms` → MEDIUM 下更早绕过 `reclaim_effective` 杀进程 | 系统卡在 direct reclaim 的容忍时长（`ro.lmk.direct_reclaim_threshold_ms`） |
| `lowmem_min_oom_score` 调低（701 → 201） | 内存极低时能杀到 adj 更低的进程（可感知进程也会被杀）→ `no_victim` 变少 | `ro.lmk.lowmem_min_oom_score` |
| `mem_total_kb` 调大 | 2% 阈值变大 → `lowmem` 更早触发（对同一 available） | 大内存机型上 2% 绝对值更大（`available ≤ 2% × total` 的模型口径） |
| `use_minfree_levels=True` | 等级改由 `available/total` 比例 + PSI 定级，可到 LOW（需 `swap_low` / thrashing / stuck 之一放行），`low_adj` 决定 LOW 能杀谁 | `ro.lmk.use_minfree_levels` + `ro.lmk.low` |
| `direct_reclaim_step_ms=0`（默认） | `direct_reclaim_stuck` 恒 False，行为退回 7.3 节 | 未接入 direct reclaim 时长观测的设备 |

**本节与真实 lmkd 的差距（补充）**

- `mem_available_kb` 只算 `free + cached/frozen 剩余文件页`，真实内核 `MemAvailable` 还会估算可换出的匿名页、
  `SReclaimable` 等；仿真里 active 进程的文件页与可换出匿名页都不计入；
- `direct_reclaim_ms` 是“连续 direct 步数 × `direct_reclaim_step_ms`”的近似，不是内核/PSI 的真实卡顿计时；
- `lowmem` 兜底在仿真里与等级正交（未开 PSI 的 `NONE` 等级也会杀，`KillEvent.reason=lmkd_none`），
  且 `min_adj` 取 `max(critical_adj, lowmem_min_oom_score)`（与 4.5 节、`LmkdStrategy` 一致）；
- `use_minfree_levels` 仍复用 `lmkd.decide_kill_level` 的「比例 + PSI」口径（见 4.5 节差距），不是真的 minfree 数组。

### 7.6 workingset refault 回读建模：被回收的文件页又被读回来

第 7.4、7.5 节留下的差距里有一条：模型只把文件页"回收掉"（从 `file_kb` 扣掉），**不建模被回收的页又被工作集回读**
（内核 `/proc/vmstat` 的 `workingset_refault`，lmkd 用它算 `ro.lmk.thrashing_limit` 对应的 thrashing）。
本节把它补上：新增 `code/python/sysperf/refault.py`（`RefaultConfig` / `kb_to_pages` / `WorkingsetThrashTracker`），
并在 `reclaim_sim` 里以 `SimConfig.refault` + `refault_kb_per_step` 接入（详细口径见 knowledge/02 第 4.6 节）。

| 配置 / 字段 | 含义 |
| --- | --- |
| `SimConfig.refault: RefaultConfig \| None = None` | 启用 workingset refault 统计（创建 `MemorySimulator.refault_tracker`）；None = 不统计、与旧版一致 |
| `SimConfig.refault_kb_per_step: int = 0` | 每步 alloc 之后、水位判定之前回读的已回收文件页上限（kB）；`> 0` 必须同时设置 `refault` |
| `RefaultConfig(page_kb=4, window_ms=60_000)` | `page_kb`：kB→refault 页数；`window_ms`：lmkd thrashing 统计窗口（对应 `THRASHING_RESET_INTERVAL_MS`） |
| `SimProcess.evicted_kb: int = 0` | 已被回收（丢弃）的 cached/frozen 文件页 kB，可被回读；`_reclaim_file` 累加、`_kill` 清零 |
| `StepResult` 新增 | `refault_kb`（本步回读 kB）、`workingset_refault_pages`（累计页数）、`refault_thrashing`（本轮窗口口径整数百分比） |
| `summary()` 新增 | `refault_kb`、`workingset_refault_pages`、`refault_thrashing_pct`（末值）、`refault_max_thrashing_pct`（峰值）、`refault_windows`（跨窗次数）、`evicted_file_kb`（存活进程剩余已回收文件页） |

**每步顺序（`step`）**：`free -= alloc` → **refault**（从 `evicted_kb` 回读，`free -= x` 触底钳制 0，累计页数）→
`watermark.reclaim_action` → 回收文件页（记入 `evicted_kb`）→ zram 换出 → `psi.observe` → PSI 反压 →
vmstat 近似 → 连续 direct 计时段 → **`refault_tracker.observe(ts_ms, 累计页数, file_cache_pages, thrashing_limit)`** →
策略模式 / 旧路径 kill → 若有 kill：**`reset_after_kill`** → `StepResult`。

其中 `file_cache_pages = kb_to_pages(Σ存活进程 file_kb)`，`thrashing_limit` 取策略模式的
`LmkdConfig.thrashing_limit`（未开策略时 100.0）；**`refault_thrashing` 只做诊断，不改变 `LmkdStrategy` 内部
仍用 `pgscan/pgsteal` 的 thrashing 判定**（保持 7.3 节既有行为与用例不变）。

**走查 A：同一分配序列，开/关 refault 的差别（`test_sim_refault_turns_kswapd_into_direct_reclaim`）**

配置：总内存 10000 kB、low=500、min=300、zram 上限 0；`cached`（pid 200，adj 900，anon 0，file 1000），初始空闲 1000 kB；
`RefaultConfig(page_kb=4, window_ms=1000)`、`refault_kb_per_step=400`；分配序列 `(0, 600) (100, 200) (200, 0)`：

| 步 | ts | alloc | free（alloc → refault → 回收后） | 关 refault | 开 refault |
| --- | --- | --- | --- | --- | --- |
| 1 | 0 | 600 | 400 → 400 → 500 | kswapd：回收 100（file 900 / evicted 100） | 同左；refault 在回收前执行 → 0 |
| 2 | 100 | 200 | 300 → **200** → 500 | kswapd：再回收 200（file 700 / evicted 300） | 回读 100（evicted→0、file 1000、free 200 `< min` → **direct**），再回收 300（file 700 / evicted 300）；`thrashing = 25×100//(225+1) = 11` |
| 3 | 200 | 0 | 500 → **200** → 500 | **ok** | 回读 300（file 1000、free 200 → **direct**），再回收 300；`thrashing = 100×100//226 = 44` |

| 指标 | 关 refault | 开 refault |
| --- | --- | --- |
| `ok_steps / kswapd_steps / direct_reclaim_steps` | 1 / 2 / 0 | 0 / 1 / 2 |
| `reclaimed_file_kb` | 300 | 700 |
| `refault_kb` / `workingset_refault_pages` | 0 / 0 | 400 / 100 |
| `refault_thrashing_pct` / `refault_max_thrashing_pct` | 0 / 0 | 44 / 44 |
| `evicted_file_kb` | 300 | 300（回读把 evicted 又抬回 file，反复循环） |

**要点**：refault 不改变总页数，但它把"已经回收掉的内存"重新变成常驻页，让 free 在每步开头掉得更低 →
同一分配序列从 kswapd 滑进 direct reclaim；`reclaimed_file_kb` 从 300 涨到 700，就是 thrashing 的
"回收—回读—再回收"放大效应。

**走查 B：跨窗衰减与 kill 后重设基线（`test_sim_refault_window_crossing_decays_accumulated_growth` / `test_sim_refault_kill_resets_window_baseline`）**

- 窗口 100 ms：`ts=0` 建基线（file 900 kB = 225 页）→ `ts=100` since=100 不跨窗 → 11 → `ts=200` since=200 > 100 跨窗：
  `growth = 100×100//226 = 44`、`windows_passed = 200//100 = 2` → `44 >> 2 = 11`，`refault_windows=1`、`base_file_pages=175`、`init_refault_pages=100`、`prev_thrash_growth=11`。
- kill 场景：`victim`（pid 200，adj 950，cached，anon 2000）+ `bg`（pid 100，adj 900，cached，file 200），初始空闲 1000 kB，
  `window_ms=1000`、`refault_kb_per_step=400`，`run` 三步 `(0,600) (0,100) (350,200)`：
  1. `alloc 600` → kswapd 回收 bg 100（file 100、evicted 100）→ free 500；基线 file 100 kB = 25 页；
  2. `alloc 0` → refault 100（free 400）→ kswapd 再回收 100 → `thrashing = 25×100//(25+1) = 96`，free 500；
  3. `alloc 350` → free 150 → refault 100（free 50 → direct）→ 回收 bg 剩余 200 文件页（free 250 `< min 300`）→ 杀 adj 最高的 victim（freed 2000 → free 2250，`reason=direct_reclaim`）；本步观测到 `thrashing = 50×100//26 = 192`，随后 `reset_after_kill` 把 `thrashing` 清零、`window_start_ms=200`、`base_file_pages=0`、`init_refault_pages=50`。
  最终 `summary()`：`kills=1`、`refault_kb=200`、`workingset_refault_pages=50`、`refault_thrashing_pct=0`、`refault_max_thrashing_pct=192`、`refault_windows=0`、`evicted_file_kb=200`。

**workingset refault 相关 what-if**

| 改动 | 预期方向 | 真机对应 |
| --- | --- | --- |
| `refault_kb_per_step` 0 → 400 | 回收后的文件页被回读，free 每步开头更低 → kswapd 步变 direct reclaim、`reclaimed_file_kb` 放大、`refault_thrashing_pct` 上升 | 应用频繁访问被回收的缓存文件（相册/WebView/地图瓦片）导致 file cache thrashing |
| `page_kb` 4 → 16 | 同一回读 kB 折成的 refault 页数变为原来的 1/4 → 同一 file cache 页数下 thrashing% 变小（仅统计口径变化） | 目标内核 `PAGE_SIZE`（4K / 16K 设备 vmstat 页数口径不同） |
| `window_ms` 调小 | 更早跨窗结算：低增长率按 `windows_passed` 右移衰减更狠，`refault_windows` 变多 | `THRASHING_RESET_INTERVAL_MS` 窗口调短会让 thrashing 更滞后地反映持续回读 |
| kill 后 `reset_after_kill` | `refault_thrashing_pct` 立即归零、`prev_thrash_growth` 清零 → 不会把 kill 前的抖动累积带进下一窗口 | lmkd 杀完进程后重设 `base_file_lru / init_ws_refault / thrashing_reset_tm` |
| 回读 + PSI 反压 / zram | 反压提前换出会增加后续 refault 的"弹药"（evicted 文件页更多）→ 回读量更大；两者联合扫描是后续 what-if 方向 | `ro.lmk.thrashing_limit` × 反压阈值联合调参 |

**本节与真实内核 / lmkd 的差距（补充）**

- `workingset_refault` 只来自“回收的 cached/frozen 文件页被回读”，真机 vmstat 还计可执行页、共享库页等；`file_cache_pages` 用存活进程 `file_kb` 之和近似 `nr_active_file + nr_inactive_file`；
- `window_ms` 默认 60000 ms 是教学默认，不同 Android 版本的 `THRASHING_RESET_INTERVAL_MS` 不同；
- 未把 `WorkingsetThrashTracker.thrashing > thrashing_limit` 回接成 `LmkdStrategy` 的门槛（策略模式 thrashing 仍是 `pgscan/pgsteal` 近似），也未建模 zram 换入（swap-in）与压缩 CPU 耗时；
- kill 后 lmkd 还会按 `thrashing_limit_decay` 下调阈值，本模块只做窗口重设与位移衰减。

### 7.7 把 refault 口径回接成策略模式 thrashing 门槛：`SimConfig.lmkd_thrashing_source`

7.6 节留下的差距是：`WorkingsetThrashTracker` 算出来的窗口 thrashing 只做诊断，`LmkdStrategy.decide` 内部的
thrashing 仍用 `pgscan/pgsteal` 近似。本节把它回接：新增 `LmkdStrategy(..., thrashing_source="pgscan" | "refault")`
与 `MemorySample.workingset_refault_pages / file_cache_pages`，仿真侧新增 `SimConfig.lmkd_thrashing_source`。

| 配置 / 字段 | 含义 |
| --- | --- |
| `SimConfig.lmkd_thrashing_source: str = "pgscan"` | 策略模式 thrashing 口径：`"pgscan"`（默认，旧行为）或 `"refault"`（lmkd.cpp 窗口口径）；其他值 / `"refault"` 缺 `lmkd` 或缺 `refault` 均 `ValueError` |
| `LmkdStrategy(..., thrashing_source="refault", tracker=...)` | refault 口径下 `decide` 用**有效阈值** `self.thrashing_limit` 调 `tracker.observe(now_ms, pages, file_cache_pages, limit)`，`pgscan/pgsteal` 被忽略；`killed` 时策略内部 `reset_after_kill` |
| 共享 tracker | `lmkd_thrashing_source="refault"` 时 `sim.strategy.refault_tracker is sim.refault_tracker`：每步只在 `decide` 里 observe 一次，不再由 `step()` 重复 observe |
| `StepResult` 新增 | `lmkd_thrashing_pct`（策略本轮判定用的 thrashing%）、`lmkd_thrashing`（策略本轮是否判定抖动）——`"refault"` 口径下 `refault_thrashing` 取决策里 kill 前的整数值 |
| `summary()` 新增 | `lmkd_thrashing_source`、`lmkd_thrashing_steps`（策略判定抖动的步数）、`lmkd_max_thrashing_pct`（策略 thrashing% 峰值） |

**走查 C：同一 7 步序列，唯一变量 `lmkd_thrashing_source`（`test_sim_pgscan_source_ignores_refault_thrashing` /
`test_sim_refault_source_blocks_reclaim_effective_and_kills`）**

配置：总内存 10000 kB、low=500、min=300、zram 上限 0；`cached`（pid 200，adj 900，anon 0，file 1000），初始空闲 1000 kB；
`PsiDynamicsConfig(some_gain_kswapd=8.0, some_gain_direct=0.0, full_gain_direct=0.0)`（每步 some +8 → 第 1 步 80ms ≥ 70ms → MEDIUM）；
`LmkdConfig(kill_timeout_ms=0)`、`RefaultConfig(page_kb=4, window_ms=60_000)`、`refault_kb_per_step=400`；
步序列 `(0,600) (100,100) (200,0) (300,0) (400,0) (500,0) (600,0)`。

| 步 | ts | alloc | refault_kb | pages | file cache 页（回收后） | `refault_thrashing` | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 600 | 0 | 0 | 900/4=225 | 0（建基线） | kswapd 回收 100（file 900 / evicted 100），free 500 |
| 2 | 100 | 100 | 100 | 25 | 800/4=200 | `25×100//226 = 11` | 回读 100 后回收 200 |
| 3 | 200 | 0 | 200 | 75 | 200 | `75×100//226 = 33` | 回读 200 后回收 200 |
| 4 | 300 | 0 | 200 | 125 | 200 | `125×100//226 = 55` | 同上 |
| 5 | 400 | 0 | 200 | 175 | 200 | `175×100//226 = 77` | 同上 |
| 6 | 500 | 0 | 200 | 225 | 200 | `225×100//226 = 99` | 同上（≤ 100 不放行） |
| 7 | 600 | 0 | 200 | 275 | 200 | `275×100//226 = 121` | `121 > 100` → 抖动 → 放行 MEDIUM 杀 victim |

| 指标 | `lmkd_thrashing_source="pgscan"` | `lmkd_thrashing_source="refault"` |
| --- | --- | --- |
| 策略 `lmkd_thrashing_pct` 序列 | 恒 `0.0`（pgscan 与 pgsteal 每步同量增长） | `0 → 11 → 33 → 55 → 77 → 99 → 121` |
| `lmkd_reason_counts` | `{"reclaim_effective": 7}` | `{"reclaim_effective": 6, "killed": 1}` |
| `lmkd_kills` / `alive` | 0 / 1（victim 存活） | 1 / 0（第 7 步 `lmkd_medium`，freed = file 800，free 1300） |
| 诊断 `refault_thrashing` 序列 | `0, 11, 33, 55, 77, 99, 121`（仅诊断，不参与决策） | 同左（即策略判定值） |
| `summary()` 的 `refault_thrashing_pct` / `refault_max_thrashing_pct` | 121 / 121 | 0（kill 后重设窗口）/ 121 |
| `refault_kb` / `workingset_refault_pages` | 1100 / 275 | 1100 / 275 |
| `evicted_file_kb` | 200 | 0（victim 已被杀） |
| `lmkd_max_thrashing_pct` / `lmkd_thrashing_steps` | 0.0 / 0 | 121.0 / 1 |

**要点**：两个口径看到的是同一份 vmstat 计数、同一份 file cache 页数，差别只在「怎么把计数折成抖动」——
`pgscan/pgsteal` 同步增长（kswapd 每次扫描都收回了页）时它认为回收有效；而 refault 口径看到的是「回收掉的页又被
回读了」，同样场景下 `reclaimed_file_kb` 被放大到 1300 kB，窗口 thrashing 一路涨到 121% 放行杀进程。
真机上如果 lmkd 在「PSI 已到 MEDIUM 但一直 `reclaim_effective`、文件页反复回收」时迟迟不杀，要想到的正是两套口径的差别。

**what-if：口径与阈值**

| 改动 | 预期方向 | 真机对应 |
| --- | --- | --- |
| `lmkd_thrashing_source` pgscan → refault | 决策改为看窗口回读百分比：回收—回读循环越重越早放行杀进程（走查 C） | 核对目标 Android 版本 `lmkd.cpp` 的 `ro.lmk.thrashing_limit` 口径 |
| `thrashing_limit` 提高（如 200） | 走查 C 第 7 步 121% 不再 > 200 → 仍需继续涨到 > 200 才杀；`thrashing_limit_decay` 也会同步变大 | 调 `ro.lmk.thrashing_limit` 做 A/B |
| `window_ms` 调小 | 更早跨窗结算：低增长率按 `windows_passed` 右移衰减 → 阈值更难被突破 | `THRASHING_RESET_INTERVAL_MS` 随版本变化 |
| `refault_kb_per_step` 为 0（不回读） | 窗口 thrashing 恒 0 → refault 口径退化成「MEDIUM 永不放行」，只剩 swap 余量 / direct 卡死门槛 | 应用工作集小、不频繁访问被回收缓存文件 |
| 关 `psi`（压力恒 0） | 等级 NONE → 不杀（`no_pressure`），窗口 thrashing 仍会涨（诊断可见） | lmkd 完全依赖 PSI 通知 |

**与真实 lmkd 的差距（针对本节）**

- `pgscan/pgsteal` 口径是教学近似（`kswapd` 步 `scan = steal`、`direct` 步 `scan = steal + alloc_kb`），真实 lmkd 只保留 workingset refault 口径；
- `file_cache_pages` 仍是「存活进程 `file_kb` 之和」，真机是 `nr_active_file + nr_inactive_file`；
- `lmkd_thrashing_source="refault"` 共享 tracker 时诊断 `refault_thrashing` 取策略决策的 kill 前值，`summary()` 的 `refault_thrashing_pct` 仍是 tracker 当前值（kill 后为 0）；
- 未建模 zram 换入、常规水位换出的压缩 CPU 耗时与 per-cgroup PSI（反压换出的压缩耗时与 some 抬升已由 7.9 节的可选代价系数建模）；
  联合 what-if（`thrashing_source` × `thrashing_limit` × 反压阈值 × 压缩比）仍留作后续（多参数网格扫描见 7.8 节 `lmkd_whatif`）。

### 7.8 参数联合 what-if 扫描：`lmkd_whatif.run_grid`

7.4 / 7.7 节的 what-if 都是「一次只改一个变量」：手工构造 `SimConfig` 回放一次、对比一个指标。真机调参更常见的问题是
**两个参数一起改会怎样**：把 `ro.lmk.thrashing_limit` 调低、同时把 PSI 反压阈值调低，谁先让策略杀进程？反压提前回收以后
thrashing 门槛还有没有机会触发？`code/python/sysperf/lmkd_whatif.py` 把这类问题做成可单测的笛卡尔积扫描：
对每个参数组合新建一次 `MemorySimulator`（进程由工厂重新构造）跑同一段 `steps`，收集 `summary()` 与 kill 步序号，
再给出**主效应**（`marginal`）与**两轴交叉表**（`pivot`）。

| 概念 | 说明 |
| --- | --- |
| 轴（axis） | `参数名 → 取值序列`。支持五种写法：`ro.lmk.<属性>`（`lmkd_props.PROPERTY_SPECS` 的 18 个属性，经 `FIELD_TO_PROPERTY` 归一成 `lmkd.<字段>`）、`lmkd.<LmkdConfig 字段>`、`backpressure.<PsiBackpressureConfig 字段>`（`some_threshold / full_threshold / target_margin_kb` 及 7.9 节代价系数）、`swap_cost.<SwapCostConfig 字段>`（7.10 节）、`sim.<SimConfig 标量数值字段>`（7.11 节：`zram_limit_kb / compress_ratio / low_watermark_kb` 等 11 个字段） |
| `normalize_axis(name)` / `canonical_axis_name(name)` | 轴名归一：`ro.lmk.thrashing_limit` → `("lmkd", "thrashing_limit")` / `"lmkd.thrashing_limit"`；未知轴名抛 `ValueError` |
| `make_config(base, params)` | `dataclasses.replace` 生成新 `SimConfig`（`base` 是 frozen 不被改）；`lmkd.*` 轴要求 `base.lmkd` 非 None、`backpressure.*` 轴要求 `base.psi_backpressure` 非 None、`swap_cost.*` 轴要求 `base.swap_cost` 非 None（`sim.*` 无前提）；`LmkdConfig` 校验在 `replace` 时立即触发 |
| `run_grid(base, processes_factory, steps, axes, *, free_kb=None, max_points=256)` | 对 `axes` 的笛卡尔积逐点回放并返回 `WhatIfResult`。校验：`axes` 非空 / 取值非空 / 归一后不重复 / 总点数 ≤ `max_points`；某个组合非法时抛 `ValueError("参数组合 {...} 非法: ...")` 并保留原始异常为 `__cause__` |
| `WhatIfPoint` | `params`（规范轴名 → 取值）、`summary`（`MemorySimulator.summary()` 原样）、`kill_steps`（出现任一 `KillEvent` 的步序号，1-based，tuple）；派生属性 `first_kill_step`（无 kill 为 `None`） |
| `WhatIfResult` | `len()`、`find({...})`（可只给部分轴，必须唯一；未匹配 `KeyError`）、`values(metric)`、`best(metric, minimize=True)`、`marginal(axis, metric)`（单轴均值 = 主效应）、`pivot(axis_a, axis_b, metric)`（两轴交叉表）、`pivot3(a, b, c, metric)`（三轴交叉表，7.11 节）、`score(weights, maximize=())`（多指标 min–max 归一化加权评分排名，7.11 节）、`rows(metrics)`（表格行） |
| 指标名（metric） | `summary()` 里的任意字段；派生指标 `first_kill_step`（首次 kill 的步序号，可能为 `None`）、`kill_steps`（出现 kill 的步数）。`marginal` / `pivot` / `best` 只接受数值（`None` 抛 `ValueError`） |

**走查 D：2×2 联合网格（`tests/test_lmkd_whatif.py::test_joint_grid_hand_traced_4_points`）**

配置：`SimConfig(mem_total_kb=40_000, low=500, min=300, zram_limit_kb=0, compress_ratio=2.0, kill_timeout_ms=1_000,
psi=PsiDynamicsConfig(some_gain_kswapd=8.0, some_gain_direct=15.0, full_gain_direct=0.0,
full_after_consecutive_direct=2, decay_factor=0.5, relief_factor=0.4),
lmkd=LmkdConfig(kill_timeout_ms=0, medium_adj=800, critical_adj=0), swap_total_kb=0,
psi_backpressure=PsiBackpressureConfig(some_threshold=40.0, full_threshold=10.0, target_margin_kb=200))`；
进程 `com.example.cached`（pid 100、adj 900、anon 0、file 1000 kB、cached），初始空闲 `free_kb=600`；
步序列 `(ts 0, alloc 350) (ts 1000, alloc 350)`。轴：`backpressure.some_threshold ∈ {40.0, 6.0}` ×
`ro.lmk.thrashing_limit ∈ {50.0, 300.0}`。

单步机制：（1）alloc；（2）空闲 < min(300) → direct_reclaim，回收文件页补到 low(500)，vmstat 记 `scan = steal + alloc`；
（3）PSI：direct 步 `some += 15.0`（连续第 2 个 direct 步才开始累计 full，但 `full_gain_direct=0` → full 恒 0）→ some 15.0 / 30.0
（150 / 300 ms ≥ 70 ms → MEDIUM，`thrashing_limit` 不衰减）；（4）反压：some ≥ 阈值且空闲 < low + 200 = 700 → 再回收文件页补到 700；
（5）`LmkdStrategy.decide`：pgscan 口径 `thrashing_pct = 100 × (scan_d − steal_d) / max(steal_d, 1)`，首次 decide 增量为 0 → `0.0`；
MEDIUM 下只有 `thrashing_pct > 有效 thrashing_limit` 才放行杀进程。

| 组合（some_threshold, thrashing_limit） | 第 1 步 | 第 2 步 | kills | `lmkd_reason_counts` | `reclaimed_file_kb` | `backpressure_steps` | `evicted_file_kb` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| (40.0, 50.0) | direct：回收 250 → free 500；pgscan/pgsteal += 600/250；`reclaim_effective` | direct：回收 350 → pgscan/pgsteal 1300/600 → 增量 700/350 → `thrashing_pct = 100 × (700−350)/350 = 100.0 > 50` → 抖动 → **kill**（freed 400，free 900，kill 后 relieve：some 30.0 → 12.0） | 1 | `{"reclaim_effective": 1, "killed": 1}` | 600 | 0 | 0 |
| (40.0, 300.0) | 同上 | 同上，但 `100.0 ≤ 300` → `reclaim_effective`，不杀（some 保持 30.0） | 0 | `{"reclaim_effective": 2}` | 600 | 0 | 600 |
| (6.0, 50.0) | direct：回收 250 → free 500；some 15.0 ≥ 6.0 → 反压再回收 200 到 700（`reclaimed_file_kb` 450，pgscan/pgsteal += 800/450）；`reclaim_effective` | alloc 350 → free 350 ∈ [300, 500) → **kswapd**：回收 150 → free 500 → some 15+8=23.0 仍 ≥ 6.0 → 反压再回收 200 到 700（`reclaimed_file_kb` 150+200=350，pgscan/pgsteal += 350/350 同步）→ 增量 350/350 → `thrashing_pct = 0.0` → `reclaim_effective` | 0 | `{"reclaim_effective": 2}` | 800 | 2（`backpressure_file_kb` 400） | 800 |
| (6.0, 300.0) | 同上 | 同上 | 0 | `{"reclaim_effective": 2}` | 800 | 2 | 800 |

| 指标 | (40.0, 50.0) | (40.0, 300.0) | (6.0, 50.0) | (6.0, 300.0) |
| --- | --- | --- | --- | --- |
| `kswapd_steps` / `direct_reclaim_steps` | 0 / 2 | 0 / 2 | 1 / 1 | 1 / 1 |
| `min_free_kb` | 500 | 500 | 700 | 700 |
| `lmkd_thrashing_steps` / `lmkd_max_thrashing_pct` | 1 / 100.0 | 0 / 100.0 | 0 / 0.0 | 0 / 0.0 |
| `lmkd_min_available_kb` | 900 | 900 | 900 | 900 |
| `psi_some_avg10`（结束值）/ `psi_peak_some_avg10` | 12.0 / 30.0 | 30.0 / 30.0 | 23.0 / 23.0 | 23.0 / 23.0 |
| `first_kill_step` | 2 | `None` | `None` | `None` |

**主效应 ≠ 交叉效应**（`test_joint_grid_marginal_and_pivot_expose_interaction`）：

| 查询 | 结果 | 解读 |
| --- | --- | --- |
| `marginal("backpressure.some_threshold", "kills")` | `{40.0: 0.5, 6.0: 0.0}` | 只看单轴均值：反压阈值 6.0 像是“把 kill 从 0.5 降到 0” |
| `marginal("lmkd.thrashing_limit", "kills")` | `{50.0: 0.5, 300.0: 0.0}` | 只看单轴均值：thrashing_limit 50 像是“把 kill 从 0 提到 0.5” |
| `pivot("backpressure.some_threshold", "lmkd.thrashing_limit", "kills")` | `{(40.0, 50.0): 1.0, (40.0, 300.0): 0.0, (6.0, 50.0): 0.0, (6.0, 300.0): 0.0}` | 交叉表才看得出：**只有 `(40.0, 50.0)` 杀进程**；把反压阈值调到 6.0 后 `thrashing_limit=50` 也不再杀——反压把第 2 步从 direct 变成 kswapd，pgscan 与 pgsteal 同步增长 → thrashing 0 → 门槛根本没有机会触发 |
| `marginal("backpressure.some_threshold", "reclaimed_file_kb")` | `{40.0: 600.0, 6.0: 800.0}` | 反压的代价是回收量：两次反压合计多回收 400 kB 文件页（`backpressure_file_kb=400`），总 `reclaimed_file_kb` 800 vs 600 |

结论：调 `thrashing_limit` 能不能影响 kill，前提是「压力路径里有 unreclaimed 的 scan」；反压阈值一旦把 direct 步摊平成 kswapd 步，
`thrashing_limit` 就变成无效参数。这正是「单参数 what-if 会误导、要看交叉表」的例子。

**what-if 指引**

| 想回答的问题 | 怎么扫 | 看哪个指标 |
| --- | --- | --- |
| 调 `ro.lmk.thrashing_limit` 与 PSI 反压阈值，谁先杀进程 | `ro.lmk.thrashing_limit` × `backpressure.some_threshold` | `kills` / `first_kill_step` 的 `pivot` 表（走查 D） |
| swap 压缩比对 swap 余量门槛的影响 | `ro.lmk.swap_compression_ratio` × `ro.lmk.swap_free_low_percentage` | `lmkd_reason_counts` / `lmkd_kills` |
| 内存极低兜底门槛与 thrashing 门槛 | `ro.lmk.lowmem_min_oom_score` × `ro.lmk.thrashing_limit` | `lmkd_reason_counts`、`lmkd_lowmem_steps` |
| 反压 margin 与换出量 | `backpressure.target_margin_kb` × `backpressure.some_threshold` | `swapped_kb` / `zram_peak_kb` / `backpressure_steps` |
| 调参组合是否非法（单字段越界 / 跨字段冲突） | 任意轴，非法值会被 `run_grid` 以 `参数组合 {...} 非法:` 报出来 | 无需指标，直接看异常 |

**与真实调参的差距（针对本节）**

- 扫描的是教学模型（`SimConfig` + `LmkdStrategy`），结论是方向性的：合成 trace 换成真机 `dumpsys` / PSI 回放才有标定意义；
- `processes_factory` 每个点重新构造进程，进程状态不会跨点串联（真机调参是多轮独立采样，这一点一致）；
- 只扫 `LmkdConfig` / `PsiBackpressureConfig` / `SwapCostConfig` 字段（`SimConfig` 自身的 `zram_limit_kb / compress_ratio / low_watermark_kb` 等标量字段已由 7.11 节的 `sim.*` 轴纳入，可做 `zram_limit_kb × compress_ratio × low_watermark_kb` 三轴交叉表）；
- 每个点的 `summary()` 只保留聚合值，逐 `StepResult` 不进入 `WhatIfPoint`（需要逐步对比时直接用 `MemorySimulator` 跑单点）。

### 7.9 PSI 反压换出代价建模：换出不是免费的（`swap_cost_some_per_mb` / `compress_ms_per_mb`）

7.4 节的反压回收把 some 峰值摊平了，但模型假设「提前换出没有代价」：反压换出的是 cached/frozen 进程的匿名页，
zram 压缩要花 CPU、压缩路径本身也会让任务多等一会儿（PSI 抬升）。本节给 `PsiBackpressureConfig` 加两个**可选**代价系数
（默认 0.0，旧行为完全不变）：

| 字段 / 方法 | 口径 |
| --- | --- |
| `swap_cost_some_per_mb`（默认 0.0） | 反压每换出 1 MB（1024 kB）原始匿名页，把 some avg10 额外推高多少个百分点。折算 `PsiBackpressure.swap_cost_some(swapped_kb) = round(swapped_kb × 系数 / 1024, 3)`（`swapped_kb <= 0` 或系数 0 → 0.0） |
| `compress_ms_per_mb`（默认 0.0） | 每 1 MB 原始匿名页的 zram 压缩 CPU 耗时（ms）。折算 `PsiBackpressure.compress_ms(swapped_kb) = round(swapped_kb × 系数 / 1024, 3)`；累计到 `StepResult.backpressure_compress_ms` 与 `summary()["backpressure_compress_ms"]` |
| `PsiDynamics.add_some(delta)` | 把外部压力源（这里就是换出代价）叠加到 some：按 `some_max` 封顶、四舍五入 3 位、刷新 `peak_some_avg10`；**不改** `full_avg10` 与 `consecutive_direct_steps`；`delta < 0` 抛 `ValueError`，`delta == 0.0` 直接返回当前值 |
| 计代价的时点 | `psi.observe(action)` → 反压回收（文件页 → zram 换出）→ 若 `bp_swapped_kb > 0` 计代价（`add_some` 更新 some、记压缩耗时）→ 之后 `decide_kill_level` / `LmkdStrategy.decide` 读到的是**计代价后**的 some |
| 只对反压换出计代价 | 常规水位回收的换出（`swapped_kb` 里非反压部分）不计；反压只回收了文件页（`bp_swapped_kb == 0`）也不计。把代价推广到全部换出见第 7.10 节（`SimConfig.swap_cost`，`scope="all"`） |
| 校验 | 两个系数必须 `>= 0`（且非 NaN），否则 `validate_backpressure_config` 抛 `ValueError`（match 字段名） |
| 与 what-if 联动 | `BACKPRESSURE_FIELDS` 由 `dataclasses.fields(PsiBackpressureConfig)` 推导 → `backpressure.swap_cost_some_per_mb` / `backpressure.compress_ms_per_mb` 自动成为 `lmkd_whatif.run_grid` 的轴 |

**走查 E：2 步反压换出 800 kB，有/无代价系数对比（`tests/test_psi_backpressure_cost.py`）**

配置：`SimConfig(mem_total_kb=20_000, low=500, min=300, zram_limit_kb=2_000, compress_ratio=2.0, kill_timeout_ms=1_000,
reclaim_adj_threshold=900, psi=PsiDynamicsConfig(some_gain_kswapd=8.0, some_gain_direct=15.0, full_gain_direct=0.0,
full_after_consecutive_direct=2, decay_factor=0.5, relief_factor=0.4), swap_total_kb=0,
psi_backpressure=PsiBackpressureConfig(some_threshold=6.0, full_threshold=100.0, target_margin_kb=200,
swap_cost_some_per_mb=2.56 或 0.0, compress_ms_per_mb=5.12 或 0.0))`；
进程 `com.example.cached`（pid 100、adj 900、anon 1 200 kB、file 200 kB、cached）；初始空闲 `free_kb=600`；
步序列 `(ts 0, alloc 350) (ts 1000, alloc 350)`。

| 步 | 机制 | 基线（系数 0.0） | 计代价（2.56 / 5.12） |
| --- | --- | --- | --- |
| 第 1 步 | alloc 350 → free 250 < min → direct：回收 200 文件页 → 450，换出 100（成本 50）→ 500；some 15.0 ≥ 6.0 → 反压换出 400 → 700 | some 15.0；压缩 0.0；`psi_level="medium"`（空闲占比 3.5% 且 some ≥ psi_low） | 反压换出 400 → 400×2.56/1024 = +1.0 → some 16.0；压缩 400×5.12/1024 = 2.0 ms；`psi_level="medium"` |
| 第 2 步 | alloc 350 → free 350 ∈ [300, 500) → kswapd：换出 300 → 500；some ≥ 6.0 → 反压换出 400 → 700 | observe +8.0 → some 23.0；压缩 0.0 | observe 16.0+8.0 = 24.0 → 反压换出 400 → 24.0+1.0 = 25.0；压缩 2.0 ms |
| `summary()` | — | `psi_peak_some_avg10=23.0`、`backpressure_compress_ms=0.0` | `psi_peak_some_avg10=25.0`、`backpressure_compress_ms=4.0` |

两组的 `swapped_kb=1 200`（第 1 步常规换出 100 + 反压 400 = 500，第 2 步常规 300 + 反压 400 = 700；其中 `backpressure_swapped_kb=800`）、`reclaimed_file_kb=200`、`zram_used_kb=600`、`min_free_kb=700`、
`kills=0` 完全一致——代价只改变 some 轨迹与压缩耗时，不改变回收账本。

**代价可以改变压力等级（`test_swap_cost_can_lift_psi_level_from_none_to_low`）**：总内存压到 4 000 kB 时，
空闲 700 kB（占比 17.5%）比例定级 NONE；some 若只有 8.5（< `psi_low` 10）也是 NONE。给 400 kB 反压换出配
`swap_cost_some_per_mb=3.84`（+1.5）→ some 10.0 ≥ 10.0 → 等级抬到 LOW，压缩耗时 `compress_ms_per_mb=5.12` 记 2.0 ms。
说明反压的「提前量」不能无脑调低：代价系数足够大时，反压本身就会把压力推过 `psi_low` 门槛。

**只回收文件页不计代价（`test_no_cost_applied_when_backpressure_only_reclaims_file_pages`）**：反压触发但只回收了
100 kB 文件页（`bp_swapped_kb=0`）→ some 保持 5.0、`backpressure_compress_ms=0.0`，压缩耗时只与**换出**挂钩。

**what-if 联动（`test_whatif_axes_include_backpressure_cost_fields`）**：以走查 E 为底（`swap_cost_some_per_mb=2.56`），
轴 `backpressure.compress_ms_per_mb ∈ {0.0, 5.12}` → `marginal("backpressure.compress_ms_per_mb", "backpressure_compress_ms")
= {0.0: 0.0, 5.12: 4.0}`，而 `psi_peak_some_avg10` 两点同为 25.0（some 代价由另一个系数决定）——两个系数可以独立扫描。

**与真实内核的差距（针对本节）**：`compress_ms_per_mb` 是固定线性系数，真实 zram 压缩耗时取决于页内容可压缩性、
CPU 频率/调度与 zstd/lz4 算法选择，且压缩在 kswapd / 提交换出的任务上下文里发生、与分配线程争 CPU；
`swap_cost_some_per_mb` 只推高 some，没有建模 zram 换入（swap-in）缺页、也没有建模 per-cgroup（`memory.pressure`）级的反压。

### 7.10 换出代价推广到全部换出 + 代价-收益联合扫描预设（`swap_cost.py` / `cost_benefit.py`）

7.9 节把「换出不是免费的」只挂在**反压**换出上，但真实内核里常规水位回收（kswapd / direct reclaim 的 `_swap_out`）
与反压提前回收走的是同一条 zram 压缩路径。本节做两件事：

1. 把代价系数提升为独立的换出代价模型 `SwapCostModel`（`sysperf/swap_cost.py`），经 `SimConfig.swap_cost` 接入
   `reclaim_sim.step()`，`scope="all"` 时**常规换出与反压换出一起计代价**，`scope="backpressure"` 保留 7.9 节旧口径做对照；
2. 在 `lmkd_whatif.run_grid` 上增加 `swap_cost.*` 轴，并给出「`some_threshold × swap_cost_some_per_mb`」的
   代价-收益联合扫描预设 `run_cost_benefit_scan`（`sysperf/cost_benefit.py`，带多指标帕累托前沿），回答
   **「调低反压阈值换来的 some 峰值收益，算上换出代价之后还剩多少」**。

**换出代价模型（`swap_cost.py`）**

| 字段 / 方法 | 口径 |
| --- | --- |
| `SwapCostConfig`（frozen） | `swap_cost_some_per_mb`（默认 0.0）、`compress_ms_per_mb`（默认 0.0）、`scope`（默认 `"all"`；可选 `"backpressure"`） |
| `validate_swap_cost_config` | `scope ∈ {"all", "backpressure"}`；两系数用 `not (x >= 0.0)` 校验（同时拦负数与 NaN），失败抛 `ValueError`（match 字段名） |
| `SwapCostModel.charged_kb(regular, bp)` | 本步计入代价的换出量：`scope="all"` → `常规 + 反压`；`scope="backpressure"` → 仅反压；负数按 0 |
| `SwapCostModel.swap_cost_some(kb)` / `compress_ms(kb)` | 与 7.9 节同公式：`round(kb × 系数 / 1024, 3)`；`kb <= 0` 或系数 0 → 0.0 |
| `SimConfig.swap_cost`（默认 None） | 非 None 即启用有效换出代价模型（同时要求 `psi` 非 None，否则构造 `MemorySimulator` 时 `ValueError`）；**设置后旧 `PsiBackpressureConfig` 两系数不再生效**；为 None 且旧系数任一 > 0 → 自动回退 `SwapCostConfig(旧系数, scope="backpressure")`；其余情况不计代价 |
| `step()` 计代价块 | 常规回收（文件页 → 换出到 low）→ `psi.observe(action)` → 反压回收（文件页 → 换出）→ 计代价：`regular_swapped = swapped_kb − bp_swapped_kb`，`charged = charged_kb(regular_swapped, bp_swapped_kb)`，`swap_compress_ms = compress_ms(charged)`，`backpressure_compress_ms = compress_ms(bp_swapped_kb)`（仍只统计反压部分），`cost_some = swap_cost_some(charged) > 0` 时 `psi.add_some(cost_some)`；时点仍在 `_update_vmstat` / refault / 策略 `decide` 之前 |
| `StepResult` 新增 | `swap_compress_ms`（本步计入的全部压缩耗时）、`swap_cost_some`（本步经 `add_some` 叠加到 some 的代价增量） |
| `summary()` 新增 | `swap_compress_ms`、`swap_cost_some`（逐 step 求和并 `round(…, 3)`）；`backpressure_compress_ms` 语义不变（只含反压换出部分） |
| 与 what-if 联动 | `lmkd_whatif.normalize_axis` 新增 `swap_cost.<字段>`（`SWAP_COST_FIELDS` 由 `dataclasses.fields(SwapCostConfig)` 推导）；`run_grid` / `make_config` 要求 `base.swap_cost` 非 None，否则 `ValueError`；非法 scope 值在构造 `MemorySimulator` 时被拦、由 `run_grid` 包成 `参数组合 {...} 非法` |

**走查 F：scope=all 把代价从「仅反压」推广到「全部换出」（`tests/test_swap_cost.py`）**

配置同走查 E（`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=2.0`、
`psi` 系数 `8.0 / 15.0 / 0.0 / 2 / 0.5 / 0.4`；进程 `com.example.cached` pid 100、adj 900、anon 1 200、file 200；
`free_kb=600`；步 `(0, 350) (1 000, 350)`），`psi_backpressure=PsiBackpressureConfig(some_threshold=6.0, full_threshold=100.0, target_margin_kb=200)`
（旧系数字段为 0）+ `swap_cost=SwapCostConfig(swap_cost_some_per_mb=2.56, compress_ms_per_mb=5.12, scope="all")`：

| 步 | 常规换出 | 反压换出 | 计费换出量 | 压缩耗时（合计 / 反压） | some 轨迹 |
| --- | --- | --- | --- | --- | --- |
| 第 1 步 direct | 100 | 400 | 500 | `swap_compress_ms=2.5`（500×5.12/1024）/ `backpressure_compress_ms=2.0` | observe 15.0 → +500×2.56/1024 = +1.25 → **16.25** |
| 第 2 步 kswapd | 300 | 400 | 700 | `swap_compress_ms=3.5`（700×5.12/1024）/ `backpressure_compress_ms=2.0` | observe 16.25+8.0=24.25 → +700×2.56/1024 = +1.75 → **26.0** |

`summary()`：`swap_compress_ms=6.0`（常规 0.5 + 1.5，反压 2.0 + 2.0）、`backpressure_compress_ms=4.0`、`swap_cost_some=3.0`、
`psi_peak_some_avg10=26.0`、`swapped_kb=1 200`、`backpressure_swapped_kb=800`、`reclaimed_file_kb=200`、
`zram_used_kb=600`、`min_free_kb=700`、`kills=0`、`backpressure_steps=2`。

与走查 E（旧口径只对 800 kB 反压换出计费）对比：`swapped_kb / backpressure_swapped_kb / reclaimed_file_kb / zram_used_kb /
min_free_kb / kills / backpressure_steps / backpressure_compress_ms` 全部相等（`backpressure_compress_ms` 都是 4.0），
但 `psi_peak_some_avg10` 25.0 → 26.0（常规 400 kB × 2.56/1024 = +1.0 被成本侵蚀）、总压缩耗时 4.0 → 6.0（常规 400 kB × 5.12/1024 = +2.0）。
`scope="backpressure"` 的 `SwapCostConfig` 与旧 `PsiBackpressureConfig` 两系数**逐字段等价**（`StepResult` 全字段与 `summary()` 相等，
`test_backpressure_scope_matches_legacy_backpressure_cost_fields`）。

无背压时常规水位换出单独计代价（`scope="all"`，系数 2.56 / 5.12）：kswapd 换出 200 kB → observe 8.0 + 200×2.56/1024（+0.5）= 8.5、
压缩 1.0 ms；direct 换出 500 kB → observe 15.0 + 1.25 = 16.25、压缩 2.5 ms；只回收文件页（无任何换出，常规与反压都只收文件页）→
`swap_compress_ms=0.0`、`swap_cost_some=0.0`、some 保持 8.0。

**代价-收益联合扫描预设（`cost_benefit.py`）**

| 对象 | 口径 |
| --- | --- |
| 默认常量 | `DEFAULT_SOME_THRESHOLDS=(6.0, 10.0, 20.0)`、`DEFAULT_SWAP_COST_SOME_PER_MB=(0.0, 1.28, 2.56)`、`PARETO_METRICS=("peak_some", "backpressure_compress_ms", "kills")`；`BENEFIT_METRICS` / `COST_METRICS` 仅作字段分组文档用 |
| `run_cost_benefit_scan(base, processes_factory, steps, *, some_thresholds=…, swap_cost_some_per_mb=…, free_kb=None, max_points=256)` | 固定两轴：`backpressure.some_threshold`（外层）× `swap_cost.swap_cost_some_per_mb`（内层），内部复用 `lmkd_whatif.run_grid`；要求 `base.psi_backpressure` 与 `base.swap_cost` 均非 None（否则 `ValueError`），两个取值序列非空（否则 `ValueError("some_thresholds 不能为空" / "swap_cost_some_per_mb 不能为空")`） |
| `CostBenefitRow` | 一行 = 一个网格点：`some_threshold`、`swap_cost_some_per_mb`、`peak_some`（`psi_peak_some_avg10`，收益侧：越低越好）、`swapped_kb`、`backpressure_swapped_kb`、`reclaimed_file_kb`、`compress_ms`（`swap_compress_ms`，全部换出压缩耗时）、`backpressure_compress_ms`（反压部分）、`kills`、`backpressure_steps`；属性 `total_reclaimed_kb = reclaimed_file_kb + swapped_kb` |
| `CostBenefitReport` | `len()`；`find(some_threshold, swap_cost_some_per_mb)`（无匹配 `KeyError`）；`rows_by_threshold(thr)`（无匹配 `KeyError`）；`pareto(metrics=PARETO_METRICS, *, maximize=())`（多指标前沿：`a` 支配 `b` ⇔ 所有指标 `a` 不差于 `b` 且至少一个严格更优；指标向量完全相同的行只保留最先出现的一行；空 `metrics` / `maximize` 越界 / 未知指标 `ValueError`；**已迁到 `whatif_query.pareto` 公共层并支持 `maximize`，见 7.15 补记**）；`score(weights, *, maximize=())`（同迁公共层）；`grid`（原始 `WhatIfResult`，可继续 `marginal` / `pivot`） |

**走查 G：阈值 × 代价系数 2×2 网格（`tests/test_cost_benefit.py`）**

底配置 = 走查 E + `swap_cost=SwapCostConfig(swap_cost_some_per_mb=0.0, compress_ms_per_mb=5.12, scope="all")`，
轴 `some_threshold ∈ {6.0, 20.0}` × `swap_cost_some_per_mb ∈ {0.0, 2.56}`，`free_kb=600`，步同走查 E：

| `some_threshold` | `swap_cost_some_per_mb` | `peak_some` | `swapped_kb` | `bp_swapped_kb` | `bp_compress_ms` | `compress_ms` | `kills` | `bp_steps` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 6.0 | 0.0 | 23.0 | 1 200 | 800 | 4.0 | 6.0 | 0 | 2 |
| 6.0 | 2.56 | 26.0 | 1 200 | 800 | 4.0 | 6.0 | 0 | 2 |
| 20.0 | 0.0 | 30.0 | 1 200 | 400 | 2.0 | 6.0 | 0 | 1 |
| 20.0 | 2.56 | 33.0 | 1 200 | 400 | 2.0 | 6.0 | 0 | 1 |

手算要点：
- 阈值 20.0 时第 1 步 direct 后 some 15.0 < 20.0 → 不触发反压，只有常规换出 100 kB（计费 100 kB → `compress_ms` 0.5，
  代价系数 2.56 时 +0.25 → some 15.25）；第 2 步 direct 常规换出 700 + 反压换出 400 = 1 100 kB（→ 压缩 5.5 ms）→ free 700、some 30.0（计代价 33.0）；
- 阈值 6.0 时两步都反压各换出 400 kB，常规换出只有 100 + 300 kB，所以 `compress_ms` 总和恒为 1 200 kB × 5.12/1024 = 6.0，
  但反压部分 4.0 vs 2.0（提前换出更多）；本场景进程 anon 只有 1 200 kB，四点最终都把 1 200 kB 换完，因此 `swapped_kb` 相同；
- 主效应（`grid.marginal`）：阈值 6.0 → 20.0 时 some 峰值均值 24.5 → 31.5（+7.0），反压压缩耗时均值 4.0 → 2.0 ms；
  代价系数 0.0 → 2.56 时 some 峰值均值 26.5 → 29.5（+3.0 = 1 200 kB × 2.56/1024，总换出量固定时严格线性）；
- 帕累托前沿（默认指标 `peak_some / backpressure_compress_ms / kills`）= `{(6.0, 0.0), (20.0, 0.0)}`：
  同阈值下计代价点被无代价点支配（压缩耗时一样、峰值更高）；真实权衡只存在于「低阈值高压缩耗时（some 峰值 23.0）」与
  「高阈值低压缩耗时（some 峰值 30.0）」之间——这正是「反压提前量值不值」的量化表达。
  换指标 `("peak_some", "compress_ms")` 时 A 支配全部（总压缩耗时四点都是 6.0）；只换 `("swapped_kb",)` 时四点指标相同、去重只留 A。

**与真实内核的差距（针对本节）**：`scope="all"` 仍只是把换出量线性折算成压缩耗时和 some 增量——`swap_cost.scope` 只改计费、
不改回收节奏（真实内核里压缩成本会通过 CPU 争用反过来影响回收速度与分配延迟）；zstd/lz4 压缩率随页内容变化、
zram 换入缺页（swap-in）、写回（writeback）、`watermark_boost` 与 per-cgroup PSI 都未建模；
联合扫描最初限定 `some_threshold × swap_cost_some_per_mb` 两轴；第 7.12 节已把 `target_margin_kb`（`backpressure.target_margin_kb`）、
`zram_limit_kb`（`sim.zram_limit_kb`）、`compress_ratio`（`sim.compress_ratio`）作为可选轴接进同一个预设网格（最多 5 轴），
并在 `CostBenefitRow` 里补上 `zram_peak_kb / zram_used_kb` 与 `CostBenefitReport.score` 加权评分；
所有系数与阈值都是教学取值，不能当作真机标定结论。

### 7.11 what-if 轴扩展到 `sim.*`（zram / 水位参数）+ 三轴交叉表 `pivot3` + 多指标加权评分 `score`

7.8 节的联合扫描只能改 `LmkdConfig` / `PsiBackpressureConfig` / `SwapCostConfig` 三组参数，`SimConfig` 自己的
`zram_limit_kb / compress_ratio / low_watermark_kb` 要改只能手改 `base` 重扫；`pivot` 只支持两轴，也没有把多个指标
合成一个排名的工具（7.10 节的 `pareto` 只服务代价-收益预设）。本节在 `lmkd_whatif.py` 上补齐三件事：

| 对象 | 口径 |
| --- | --- |
| `SIM_FIELDS` / `sim.<字段>` 轴 | 由 `dataclasses.fields(SimConfig)` 推导的 11 个标量数值字段：`mem_total_kb / low_watermark_kb / min_watermark_kb / zram_limit_kb / compress_ratio / kill_timeout_ms / reclaim_adj_threshold / psi_kill_level / swap_total_kb / direct_reclaim_step_ms / refault_kb_per_step`；排除 bool（`kill_heaviest`）、str（`lmkd_thrashing_source`）与嵌套配置（`lmkd / psi / psi_backpressure / refault / swap_cost`）；未知字段 `ValueError("未知的 SimConfig 轴字段: ...")` |
| `normalize_axis("sim.<字段>")` / `canonical_axis_name` | 返回 `("sim", <字段>)` / `"sim.<字段>"`；`make_config` 直接 `replace(cfg, **sim_updates)`（无前提条件，`SimConfig()` 默认配置也能扫）；取值合法性由 `MemorySimulator` 构造时的 `_validate_config` 校验，非法组合由 `run_grid` 包成 `参数组合 {...} 非法: ...` |
| `WhatIfResult.pivot3(axis_a, axis_b, axis_c, metric)` | 三轴交叉表：`(a 取值, b 取值, c 取值) → 指标均值`（其余轴取均值）；键按 `axis_values` 顺序展开（a 最慢、c 最快）；轴重复 `ValueError("pivot3 需要三个不同的轴")`，未知轴 / 未知指标同 `pivot` |
| `WhatIfResult.score(weights, *, maximize=())` | 多指标加权评分：每个指标先在网格内 min–max 归一化到 `[0, 1]`——默认「越小越好」`norm = (x − min) / (max − min)`，列在 `maximize` 里的指标「越大越好」`norm = (max − x) / (max − min)`，`max == min` → `0.0`；`score = round(Σ weight × norm, 6)`，返回 `[(point, score), ...]` 按 score 升序（稳定排序，并列保持网格顺序）；空 `weights` / 权重非数值或为负 / `maximize` 含不在 `weights` 的指标 / 未知指标 / 指标为 `None`（如无 kill 时 `first_kill_step`）→ `ValueError` |

**走查 H：zram 参数 3 轴 8 点网格（`tests/test_whatif_sim_axis.py`）**

基准：`SimConfig(mem_total_kb=10_000, low_watermark_kb=500, min_watermark_kb=300, zram_limit_kb=1024,
compress_ratio=2.0, kill_timeout_ms=1_000, reclaim_adj_threshold=900)`（无 PSI、无 lmkd 策略）；
进程 `com.example.cached`（pid 100、adj 900、anon 2 400、file 0、cached）；`free_kb=1_000`；步 `(0, 600)`：
alloc 后 free 400 ∈ [300, 500) → **kswapd**，目标 low，`need = low − 400`；
`_swap_out`：`x_need = ceil(need × ratio / (ratio − 1))`、`x = min(anon, x_need, int(zram_free × ratio))`、`cost = int(x / ratio)`、`free += x − cost`。
轴 `sim.compress_ratio ∈ {2.0, 4.0}` × `sim.zram_limit_kb ∈ {20, 1024}` × `sim.low_watermark_kb ∈ {500, 600}`：

| (ratio, zram_limit, low) | `need` | `x_need` | zram 容量 `zram_free × ratio` | 实际换出 `x` | `cost` | `swapped_kb` | `zram_used_kb` | `min_free_kb` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| (2.0, 20, 500) | 100 | 200 | 40 | 40 | 20 | 40 | 20 | 420 |
| (2.0, 20, 600) | 200 | 400 | 40 | 40 | 20 | 40 | 20 | 420 |
| (2.0, 1024, 500) | 100 | 200 | 2 048 | 200 | 100 | 200 | 100 | 500 |
| (2.0, 1024, 600) | 200 | 400 | 2 048 | 400 | 200 | 400 | 200 | 600 |
| (4.0, 20, 500) | 100 | 134 | 80 | 80 | 20 | 80 | 20 | 460 |
| (4.0, 20, 600) | 200 | 267 | 80 | 80 | 20 | 80 | 20 | 460 |
| (4.0, 1024, 500) | 100 | 134 | 4 096 | 134 | 33 | 134 | 33 | 501 |
| (4.0, 1024, 600) | 200 | 267 | 4 096 | 267 | 66 | 267 | 66 | 601 |

八点 `kswapd_steps=1`、`kills=0`、`alive=1`、`first_kill_step=None`。
`pivot3("sim.compress_ratio", "sim.zram_limit_kb", "sim.low_watermark_kb", "swapped_kb")` 即上表 8 个 `swapped_kb`；
（再加第 4 轴 `sim.kill_timeout_ms ∈ {1_000, 2_000}` 时 `pivot3` 对第 4 轴取均值，关键格 8 个值不变。）

解读：
- **zram 上限是硬瓶颈**：`zram_limit_kb=20` 时 `int(20 × ratio)` 决定最多只能换出 40 kB（ratio 2.0）/ 80 kB（ratio 4.0），
  把 `low_watermark_kb` 从 500 提到 600 也没有用（第 1/2 行都是 40，第 5/6 行都是 80）——此时 `low_watermark_kb` 是无效杠杆，
  调 `zram_limit_kb` / `compress_ratio` 才有效；
- **压缩比越高，换出越省**：`zram_limit_kb=1024` 不受限时 ratio 4.0 比 2.0 少换出近一半原始页（134 vs 200、267 vs 400），
  因为每换出 1 kB 原始页净释放 `1 − 1/ratio` kB（4.0 → 0.75，2.0 → 0.5），zram 占用也少（33 vs 100、66 vs 200）；
- 这正是面试官要的「zram 参数（大小 / 压缩比）× 水位参数」联动直觉：**先判断谁是瓶颈，再谈调参**。

**多指标加权评分 `score`（走查 H 同 8 点）**

`score({"swapped_kb": 1.0, "zram_used_kb": 1.0})`（`swapped_kb` span 360 = 40..400，`zram_used_kb` span 180 = 20..200）：

| 排名 | 点 (ratio, zram_limit, low) | `swapped_kb` | `zram_used_kb` | score |
| --- | --- | --- | --- | --- |
| 1 | (2.0, 20, 500) / (2.0, 20, 600) | 40 | 20 | 0.0（并列，保持网格顺序） |
| 3 | (4.0, 20, 500) / (4.0, 20, 600) | 80 | 20 | 0.111111（并列） |
| 5 | (4.0, 1024, 500) | 134 | 33 | 0.333333 |
| 6 | (4.0, 1024, 600) | 267 | 66 | 0.886111 |
| 7 | (2.0, 1024, 500) | 200 | 100 | 0.888889 |
| 8 | (2.0, 1024, 600) | 400 | 200 | 2.0 |

- 加权评分只看「数量」：`(2.0, 20, 500)` 排第一是因为 zram 满（只换出 40 kB、free 420 未回到 low，换出能力受限），
  并不代表它更优——所以 `score` 必须和 `pivot3` / `marginal` 一起看（`marginal("sim.compress_ratio", "swapped_kb") = {2.0: 170.0, 4.0: 140.25}`，
  只能看出「4.0 换出更少」，看不出是容量瓶颈还是压缩比收益）；
- `maximize=("swapped_kb",)` 反向归一化后 `(2.0, 1024, 600)`（400 kB）得 0.0 排第一——方向不同排名就反转，权重与方向要写清楚；
- 权重 0 的指标不贡献得分（`{"swapped_kb": 0.0, "zram_used_kb": 1.0}` 只剩 zram 排序）；所有点取值相同的指标（`kills` 恒 0）归一化为 0.0；
  `first_kill_step` 在无 kill 网格全为 `None`，进 `score` 会 `ValueError`。

**与真实调参的差距（针对本节）**：`score` 的 min–max 归一化对离群点敏感（0/1 由网格极值决定），权重与 `maximize`
完全由人给，不是真机 ROI/功耗折中；`sim.*` 只覆盖 `SimConfig` 标量数值字段，嵌套配置仍走各自前缀轴；
所有结论基于教学模型，方向性可信、数值不可当标定。

### 7.12 代价-收益预设网格扩展到 zram / 反压余量轴（5 轴）+ `score`（`cost_benefit.py`）

7.10 节的 `run_cost_benefit_scan` 只固定扫 `some_threshold × swap_cost_some_per_mb` 两轴，`zram_limit_kb` /
`compress_ratio` / `target_margin_kb` 要改只能手改 `base` 重扫（7.10 节差距段也留了这一条）；7.11 节的 `sim.*` 轴虽然
能扫 zram 参数，但代价-收益行（`CostBenefitRow`）里没有 zram 指标，也没有把代价-收益行拿来做多指标评分的方法。
本节把预设网格补齐：

| 对象 | 口径 |
| --- | --- |
| `run_cost_benefit_scan` 新参数 | `target_margin_kb: Optional[Sequence[int]] = None`、`zram_limit_kb: Optional[Sequence[int]] = None`、`compress_ratio: Optional[Sequence[float]] = None`；`None` = 不扫该轴（网格仍是原两轴、行字段取 `base` 的值，**100% 向后兼容**）；传序列则按 `backpressure.target_margin_kb`（`TARGET_MARGIN_AXIS`）→ `sim.zram_limit_kb`（`ZRAM_LIMIT_AXIS`）→ `sim.compress_ratio`（`COMPRESS_RATIO_AXIS`）顺序追加为内层轴（`backpressure.some_threshold` 始终最外层、`swap_cost.swap_cost_some_per_mb` 次之）；空序列 `ValueError("target_margin_kb 不能为空" / "zram_limit_kb 不能为空" / "compress_ratio 不能为空")`；非法取值由 `MemorySimulator` 校验后被 `run_grid` 包成 `参数组合 {...} 非法`（如 `compress_ratio=1.0`、`zram_limit_kb=-1`、`target_margin_kb=-5`） |
| `CostBenefitRow` 新字段（带默认值，旧行构造不变） | `target_margin_kb` / `zram_limit_kb` / `compress_ratio`：本点轴取值（未扫该轴时取 `base.psi_backpressure.target_margin_kb` / `base.zram_limit_kb` / `base.compress_ratio`）；`zram_peak_kb` / `zram_used_kb`：取自 `summary()["zram_peak_kb"]` / `summary()["zram_used_kb"]`（回放中 zram 占用峰值 / 结束时占用），可直接作为 `pareto(metrics)` 与 `score` 的指标名 |
| `CostBenefitReport` 新字段 | `target_margin_kb` / `zram_limit_kb` / `compress_ratio`：本次扫描传入的取值序列，未扫描的轴为 `()` |
| `CostBenefitReport.find(some, cost, *, target_margin_kb=None, zram_limit_kb=None, compress_ratio=None)` | 只给部分键时要求匹配唯一：无匹配 `KeyError`，匹配到多个点 `ValueError("{...} 匹配到 N 个点，请补全其余轴: ...")`；给全轴键（或旧两轴网格只给两键）返回唯一 `CostBenefitRow` |
| `CostBenefitReport.rows_by_zram_limit(zram_limit_kb)` | 取某个 `sim.zram_limit_kb` 下的所有行（保持网格顺序）；无匹配 `KeyError` |
| `CostBenefitReport.score(weights, *, maximize=())` | 指标名 = `CostBenefitRow` 字段 / 属性名（含 `total_reclaimed_kb`），规则与 7.11 节 `WhatIfResult.score` 完全一致（现直接委托 `whatif_query.score`，见 7.15 补记）：min–max 归一化、默认越小越好、`maximize` 越大越好、`max==min` 记 0.0、`round(Σ weight × norm, 6)`、按 score 升序稳定排序；空 `weights` / 非数值或负权重 / `maximize` 越界 → `ValueError`，未知指标 `ValueError("未知的 CostBenefitRow 指标 ...")` |

**走查 I：zram 上限 × 压缩比 2×2（`tests/test_cost_benefit_zram.py`）**

底配置：`SimConfig(mem_total_kb=10_000, low_watermark_kb=500, min_watermark_kb=300, zram_limit_kb=2_000,
compress_ratio=2.0, kill_timeout_ms=1_000, reclaim_adj_threshold=900)`，`psi` 系数 `8.0 / 15.0 / 0.0 / 2 / 0.5 / 0.4`，
`psi_backpressure=PsiBackpressureConfig(some_threshold=6.0, full_threshold=100.0, target_margin_kb=200)`，
`swap_cost=SwapCostConfig(swap_cost_some_per_mb=2.5, compress_ms_per_mb=5.0, scope="all")`——这里用 5.0 / 2.5 而不是
走查 G 的 5.12 / 2.56，是因为二者是二进制可精确表示的数，`swap_compress_ms = round(charged × 5.0 / 1024, 3)` 的手算结果
不会卡在四舍五入边界上；进程 `com.example.cached`（pid 100、adj 900、anon 1 200、file 200）、`free_kb=600`、
步 `(0, 350) (1 000, 350)`；`mem_total_kb=10_000` 使最小空闲 400 kB → 空闲比例 4% 只到 `MEDIUM`，不会误触 CRITICAL 杀进程。
轴 `some_thresholds=(6.0,)` × `swap_cost_some_per_mb=(2.5,)` × `sim.zram_limit_kb=(300, 2 000)` ×
`sim.compress_ratio=(2.0, 4.0)`（4 点，`kills` 全 0）：

| 点 (zram_limit, ratio) | 步 | 动作 | 常规换出 | 反压换出 | 计费 kB | 本步压缩 / 反压耗时 | some 轨迹 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| p1 (300, 2.0) | 第 1 步 direct | 文件页 200 → free 450；换出 100 → free 500；反压目标 700 再换 400 → zram 250 | 100 | 400 | 500 | 2.441 / 1.953 | observe 15.0 → +1.221 → **16.221** |
| p1 (300, 2.0) | 第 2 步 kswapd | free 350；zram 余量 50 → 容量 100，只换出 100 → free 400；反压触发但 zram 满（余量 0）换不出 | 100 | 0 | 100 | 0.488 / 0.0 | observe 24.221 → +0.244 → **24.465** |
| p2 (300, 4.0) / p4 (2 000, 4.0) | 第 1 步 direct | 文件页 200 → 450；`x_need=ceil(50×4/3)=67`、cost 16 → free 501；反压 `need=199` → `x_need=266`、cost 66 → free 701（zram 82） | 67 | 266 | 333 | 1.626 / 1.299 | observe 15.0 → +0.813 → **15.813** |
| p2 / p4 | 第 2 步 kswapd | free 351；换出 199（cost 49）→ 501；反压再换出 266（cost 66）→ 701（zram 197） | 199 | 266 | 465 | 2.271 / 1.299 | observe 23.813 → +1.135 → **24.948** |
| p3 (2 000, 2.0) | 第 1 步 direct | 同 p1 第 1 步（zram 250） | 100 | 400 | 500 | 2.441 / 1.953 | 16.221 |
| p3 (2 000, 2.0) | 第 2 步 kswapd | free 350；换出 300（cost 150）→ 500；反压再换出 400（cost 200）→ 700（zram 600） | 300 | 400 | 700 | 3.418 / 1.953 | observe 24.221 → +1.709 → **25.93** |

`CostBenefitRow` 汇总（行顺序：threshold → cost → zram_limit → compress_ratio，最后者最快）：

| 点 (zram_limit, ratio) | `peak_some` | `swapped_kb` | `bp_swapped_kb` | `bp_steps` | `compress_ms` | `bp_compress_ms` | `zram_peak_kb` | `zram_used_kb` | `min_free_kb` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| p1 (300, 2.0) | 24.465 | 600 | 400 | 2 | 2.929 | 1.953 | 300 | 300 | 400 |
| p2 (300, 4.0) | 24.948 | 798 | 532 | 2 | 3.897 | 2.598 | 197 | 197 | 701 |
| p3 (2 000, 2.0) | 25.93 | 1 200 | 800 | 2 | 5.859 | 3.906 | 600 | 600 | 700 |
| p4 (2 000, 4.0) | 24.948 | 798 | 532 | 2 | 3.897 | 2.598 | 197 | 197 | 701 |

（`min_free_kb` 不在行里，取自 `report.grid.points[i].summary`；四点都是第 1 步 direct、第 2 步 kswapd，`kills=0`、
`psi_full_avg10=0.0`、`swap_cost_some` 依次 1.465 / 1.948 / 2.93 / 1.948。）

解读：
- **zram 上限 300 在 ratio=2.0 时成为硬瓶颈**：第 1 步反压就把 250 kB zram 打满，第 2 步只剩 50 kB 余量
  （容量 `50×2=100` kB 原始页），总换出只有 600 kB（对比上限 2 000 的 1 200 kB），`zram_peak_kb=300` 满载、
  `min_free_kb` 被压在 400（上限 2 000 时是 700）——代价是**空闲余量变薄**（下一步更易掉进 direct）；
- **压缩比 4.0 时上限 300 与 2 000 完全等价**：`zram_peak_kb=197 < 300` 没打满，p2 与 p4 的换出 / 压缩 / some 全同；
- **压缩比越高越省代价**：同为不设限（p3 vs p4），ratio 4.0 换出 798 vs 1 200、压缩耗时 3.897 vs 5.859 ms、
  some 峰值 24.948 vs 25.93——代价项下来了，但每步也少了 near-low 的换出余量（free 701 vs 700 基本持平）；
- **帕累托前沿随指标变化**：默认指标 `(peak_some, backpressure_compress_ms, kills)` 只剩 `p1 (300, 2.0)`
  （它同时有最低 some 峰值和最低压缩耗时，p2/p4 向量相同去重、p3 被支配）；把 `zram_peak_kb` 加入指标后
  前沿变成 `[p1, p2]`——p2 的 zram 占用只有 197（p1 是 300），「代价低 vs zram 占用高」才是真实权衡；
  只看 `zram_peak_kb` 时前沿是 `[p2]`（p2 / p4 并列 197，去重保留先出现的 p2）。

**`CostBenefitReport.score`（走查 I 同 4 行）**

`score({"peak_some": 1.0, "zram_peak_kb": 1.0})`：`peak_some` 极差 `25.93 − 24.465 = 1.465`、`zram_peak_kb` 极差
`600 − 197 = 403`：

| 排名 | 点 (zram_limit, ratio) | `peak_some` 归一化 | `zram_peak_kb` 归一化 | score |
| --- | --- | --- | --- | --- |
| 1 | p1 (300, 2.0) | 0.0 | 103/403 = 0.255583 | **0.255583** |
| 2 | p2 (300, 4.0) | 0.483/1.465 = 0.329693 | 0.0 | **0.329693** |
| 2（并列） | p4 (2 000, 4.0) | 0.329693 | 0.0 | **0.329693** |
| 4 | p3 (2 000, 2.0) | 1.0 | 1.0 | **2.0** |

- `maximize=("zram_peak_kb",)` 反向归一化后排名变为 p1 (0.744417) → p3 (1.0) → p2 / p4 (1.329693)——
  zram 占用越低越「好」，但 p2/p4 在 `peak_some` 上仍输给 p1，说明权重方向一改，结论就从「省代价」切到「省 zram」；
- 单指标 `{"zram_peak_kb": 1.0}`：p2 / p4 得 0.0 并列第一（稳定排序保持网格顺序），p1 0.255583，p3 1.0；
- 评分和 7.11 节一样只是粗筛：p1 排第一是因为它的 `peak_some` 最低 + zram 占用只有 300（没到 600），
  但它的 `swapped_kb=600` 恰恰说明 zram 被容量卡住、空闲只回到 400——必须配合上表的 `min_free_kb` / `swapped_kb` 一起读。

**反压余量轴 `target_margin_kb`（走查 I 同底配置，`target_margin_kb=(0, 200)` × `zram_limit_kb=(300, 2 000)`，ratio=2.0）**

- `target_margin_kb=0` → 反压目标 = `low + 0 = 500`：正常回收把 `free` 补到 500 后 `free < 500` 不成立 → 不触发反压；
  第 2 步 alloc 350 后 free 150 < min 300 → 两步都是 direct reclaim（`kswapd_steps=0`、`direct_reclaim_steps=2`、
  `psi_full_avg10` 仍 0 因 `full_gain_direct=0`）；上限 300 时换出 100+500=600（zram 满载 300、`free=400`、
  `peak_some=31.465`、`compress_ms=2.929`、`bp_swapped_kb=0`）——注意此时第 2 步容量受限只补到 400 < target 500，
  且 some 30.244 ≥ 阈值，反压判定为真但 zram 余量 0 换不出，所以 `backpressure_steps=1` 而不是 0；
  上限 2 000 时换出 100+700=800（zram 400、`free=500` 正好等于 target → `backpressure_steps=0`、
  `peak_some=31.953`、`compress_ms=3.906`）；
- `target_margin_kb=200` → 与走查 I 的 p1 / p3 逐字段一致（反压两步都触发，`peak_some` 24.465 / 25.93）——
  余量把「两步 direct + some 31.5」换成「direct + kswapd + some 24.5」，代价是反压提前换出与压缩耗时（1.953 vs 0.0 ms 反压部分）。

**与真实内核的差距（针对本节）**：新增轴只是把 `run_grid` 已有的 `backpressure.*` / `sim.*` 能力接进代价-收益预设，
`cost_benefit` 仍假设各轴独立可加（没有把 zram 容量上限与 PSI 动态做成反馈环）；`score` 的权重与
`maximize` 完全由人给，且行指标里没有功耗 / 延迟数据；`zram_peak_kb` 只反映本段 2 步回放，不代表稳态；
所有数值仍是教学模型确定性回放，不是真机标定。

### 7.13 zram swap-in 缺页建模：换入不是免费的（`SimConfig.swap_in` / `swapin.py`）

7.4~7.12 节把「换出」这一侧越做越细（压缩耗时、some 代价、`scope`、zram 容量 / 压缩比轴），但**换出到 zram
的匿名页被再次访问时的 swap-in fault**（`/proc/vmstat` 的 `pswpin`，单位页）一直是第 8 节差距第 3 条的
「zram 换入 / 写回仍不计」。本节补上换入这一侧：

| 对象 | 口径 |
| --- | --- |
| `SwapInConfig`（`swapin.py`） | `page_kb=4`（换算 `pswpin` 页数的内核页大小）、`fault_kb_per_step=0`（每步 alloc 之后最多换入多少原始匿名页 kB，0 = 不换入）、`decompress_ms_per_mb=0.0`（zram 解压每 MB 原始匿名页的 CPU 耗时，ms）、`cost_some_per_mb=0.0`（每换入 1 MB 原始匿名页额外把 some avg10 推高多少个百分点）；校验：`page_kb > 0`、`fault_kb_per_step >= 0`、两系数非负且非 NaN（`not (x >= 0.0)` 拦 NaN） |
| `SwapInModel`（`swapin.py`） | 无状态折算：`decompress_ms(kb)` / `swap_in_some(kb)` = `round(kb × 系数 / 1024, 3)`（`kb <= 0` 或系数 0 → 0.0） |
| `SimConfig.swap_in` | `SwapInConfig` 或 `None`（默认，不换入、与旧版逐字段一致）；`cost_some_per_mb > 0` 必须同时启用 `psi`（some 增量经 `PsiDynamics.add_some` 叠加），否则构造 `MemorySimulator` 报 `ValueError("swap_in.cost_some_per_mb > 0 需要同时启用 psi...")`；只有解压耗时不要求 `psi` |
| `MemorySimulator._swap_in(limit_kb)` | 候选：`zram_kb > 0` 的 cached/frozen 存活进程，按 `oom_score_adj` 降序、pid 升序（与 `_swap_out` / `_refault_file` 同序）；每个进程仍在 zram 的原始页 `orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`，换入 `x = min(remaining, orig_backed)`：取完（`x >= orig_backed`）时 `c = zram_kb`，否则 `c = min(zram_kb, int(x / ratio))`（与换出 `cost = int(x / ratio)` 截断对称）；账本 `anon_kb += x`、`swapped_kb -= x`、`zram_kb -= c`、`zram_used_kb -= c`、`free_kb = max(0, free_kb − (x − c))` |
| `step()` 里的位置 | 每步 alloc（与 workingset refault）**之后、水位判定之前**：换入让空闲下降，直接进入本步 `reclaim_action` → 可能当步就被 kswapd / direct 再换出（换入-换出抖动）；代价叠加时点在 `psi.observe` 与换出代价（7.9 / 7.10）**之后**、策略 `decide` 之前——不改本步反压判定，但进入本步 `psi_level` 与策略输入 |
| `StepResult` 新字段 | `swap_in_kb`（本步换入原始匿名页 kB）、`swap_in_pages`（累计换入页数，pswpin 口径，按 `page_kb` 向上取整）、`swap_in_ms`（本步解压耗时）、`swap_in_cost_some`（本步经 `add_some` 叠加的 some 增量） |
| `summary()` 新键 | `swap_in_kb`（合计）、`swap_in_pages`、`swap_in_ms`（合计，3 位小数）、`swap_in_cost_some`（合计，3 位小数）、`swap_in_steps`（发生换入的步数）；未设 `swap_in` 时恒为 `0 / 0 / 0.0 / 0.0 / 0` |

**走查 J：换入 200 → 空闲打回 low 以下 → 同一步又换出 200（`tests/test_swap_in.py`）**

底配置同走查 E/F：`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=2.0`、
`kill_timeout_ms=1_000`、`reclaim_adj_threshold=900`、`psi` 系数 `8.0 / 15.0 / 0.0 / 2 / 0.5 / 0.4`；
`swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=2.56)`；
进程 `com.example.cached`（pid 100、adj 900、anon 1 200、file 0）、`free_kb=600`、
步 `(0, 350) (1 000, 0) (2 000, 0)`：

| 步 | 入口 free | 动作 | 换入 / 换出 | free / zram | some | 本步 `swap_in_ms` / `swap_in_cost_some` |
| --- | --- | --- | --- | --- | --- | --- |
| 第 1 步 ts=0 alloc 350 | 600 → 250 | direct | 文件页 0；换出 500（cost 250） | 500 / 250 | observe direct **15.0** | 0 / 0.0（zram 还没有页） |
| 第 2 步 ts=1000 alloc 0 | 500 | kswapd | 换入 200（释放 `c = int(200/2) = 100`）→ free 400；kswapd 再换出 200（cost 100） | 500 / 250 | observe 15.0 + 8.0 = 23.0 → +0.5 → **23.5** | 1.0 / 0.5 |
| 第 3 步 ts=2000 alloc 0 | 500 | kswapd | 再换入 200 / 换出 200 | 500 / 250 | observe 23.5 + 8.0 = 31.5 → +0.5 → **32.0** | 1.0 / 0.5 |

汇总：`swapped_kb=900`（500 + 200 + 200：同 200 kB 被换了两次出去）、`zram_used_kb=250`、`zram_peak_kb=250`、
`kills=0`、`min_free_kb=500`、`swap_in_kb=400`、`swap_in_pages=100`（400 / 4）、`swap_in_ms=2.0`、
`swap_in_cost_some=1.0`、`swap_in_steps=2`、`psi_peak_some_avg10=32.0`、`ok_steps=0 / kswapd_steps=2 /
direct_reclaim_steps=1`；进程账本守恒：常驻 `anon_kb=700` + 仍在 zram 的 `swapped_kb=500` = 原始匿名 1 200。

解读：
- **换入的净效应与换出相反**：换入 200 kB 原始页只释放 100 kB 压缩块，空闲净减 `x − c = 100`，于是
  `free` 从 500（= low）掉到 400 < low → 本步就落进 kswapd，`need=100` → `x_need=200` 把同样 200 kB 又换出；
  每步净效果是「同一批页在 zram 和物理内存之间来回搬」，`swapped_kb` 单调累加但 `zram_used_kb` 始终 250；
- **换入也推高 some**：每步 some = observe（kswapd +8.0）+ 换入代价 0.5，3 步到 32.0——与反压换出代价同一
  `add_some` 通道，所以「换出压缩耗时 → some 升 → 反压提前换出 → 需要时再换入解压耗时 → some 再升」成环；
- **不加 `swap_in` 的旧基线**：同 3 步序列是 `direct, ok, ok`、`swapped_kb=500`、`zram_used=250`、
  `psi_peak_some_avg10=15.0`、`swap_in_*=0`（`tests/test_swap_in.py` 的兼容性用例断言 `StepResult` /
  `summary()` 逐字段一致）。

**一次性全量换入：free 500 → 250 掉回 direct**

`fault_kb_per_step=10_000`（预算足够大）同底配置：第 2 步把 zram 里全部 500 kB（`orig_backed = min(500,
ceil(250×2)) = 500`）取完、`c = zram_kb = 250` 全部释放 → `free = 500 − (500 − 250) = 250 < min 300` → **direct**
→ 当步再换出 500；some = `observe direct 30.0 + 500×2.56/1024 = 1.25` → **31.25**（`some < 40`，仍 MEDIUM）；
`swap_in_kb=500`、`swap_in_pages=125`、`swap_in_ms=2.5`（500×5.12/1024）、`swap_in_cost_some=1.25`。
汇总：`swapped_kb=1_000`、`zram_used_kb=250`、`direct_reclaim_steps=2`、`swap_in_steps=1`。
对比走查 J（每步 200）：一次性全量换入把「每步 kswapd」变成「当步 direct」，因为净减的 `x − c` 一次就是 250。

**多进程顺序与预算截断（`swapped_kb` / `zram_kb` 预置）**

进程 `hi`（pid 101、adj 950、anon 800、swapped 400、zram 200）与 `lo`（pid 100、adj 900、anon 900、swapped 200、
zram 100），`fault_kb_per_step=300`、`decompress_ms_per_mb=5.12`、`cost_some_per_mb=0.0`（不需要 `psi`）、
`free_kb=2_000`：
- 第 1 步：预算 300 全给 adj 更高的 `hi`，`300 < orig_backed 400` → `c = int(300/2) = 150`；`hi.anon=1 100 /
  swapped=100 / zram=50`（`lo` 未被动到），`zram_used=150`、`free=2 000 − 150 = 1 850`、`swap_in_ms=1.5`；
- 第 2 步：`hi` 剩余 `orig_backed = min(100, ceil(50×2)) = 100` 取完（`c = zram_kb = 50`），余下 200 把 `lo`
  的 200 取完（`c = 100`）；两者 `swapped_kb=0 / zram_kb=0`，`zram_used=0`、`free=1 850 − 150 = 1 700`；
- 汇总：`swap_in_kb=600`、`swap_in_pages=150`、`swap_in_ms=3.0`、`swap_in_steps=2`、`zram_peak_kb=300`
  （初值 `zram_used_kb` 计入峰值）。

**反馈成环：换入解压代价把 some 推满 → CRITICAL → `psi_critical` 杀进程**

进程预置 `anon 700 / swapped 600 / zram 300`、`free_kb=1 000`、`psi` 增量全 0（`relief_factor=0.4`）、
`swap_in=SwapInConfig(fault_kb_per_step=300, decompress_ms_per_mb=5.12, cost_some_per_mb=1024.0)`：
`alloc 0` → 换入 300（释放 150）→ `free=850 ≥ low 500` → `observe(ok)` 在 some 0 上衰减仍为 0.0 →
`add_some(300×1024/1024 = 300.0)` 被 `some_max=100` 封顶到 **100.0** → `decide_kill_level(850, 10 000, 100.0, 0.0)`
= CRITICAL（`some >= 70`）→ 旧路径 `psi_triggered` 且 `first_attempt` → 杀 adj 900 进程（释放 `anon 1 000 + zram 150
= 1 150`，`free=2 000`、`zram_used=0`，`reason="psi_critical"`）→ `relieve` 后 `psi_some_avg10 = 40.0`、峰值 100.0。
这说明换入解压同样是 LMKD 的压力来源：**只看换出侧会低估 some**，尤其 zram 容量小、换入-换出频繁时。

**与真实内核的差距（针对本节）**：`fault_kb_per_step` 是固定预算，不是「按访问概率 / 进程前台状态决定的缺页率」；
换入顺序用 adj 降序 / pid 升序近似（真实是 LRU 活跃度 + 前台进程优先）；zram 解压耗时与 some 增量仍是线性系数，
未区分 `zram_wait` 队列、异步预读（readahead）与 partial swap-in；`swapped_kb` 只记录原始页量、未建原子账本，
`int(x / ratio)` 截断的零头在非整除比例下会留在 `zram_kb`（取完该进程全部页时随 `c = zram_kb` 一起释放）；
zram 写回（writeback）与 swap 文件仍未建模；所有数值仍是教学模型确定性回放，不是真机标定。

### 7.14 `swap_in.*` 接入 what-if 轴与代价-收益指标（走查 K / L）

7.13 节给 `SimConfig` 加了换入模型、`summary()` 加了 5 个 swap-in 键，但换入参数还没法被扫、换入代价也进不了
代价-收益账本。本节把这两件事补齐：

| 对象 | 口径 |
| --- | --- |
| `lmkd_whatif` 第六种轴 | `swap_in.<SwapInConfig 字段>`，`SWAP_IN_FIELDS = {page_kb, fault_kb_per_step, decompress_ms_per_mb, cost_some_per_mb}`；`normalize_axis` → `("swap_in", field)`，未知字段 `ValueError("未知的 SwapInConfig 字段: ...")`；`canonical_axis_name("swap_in.x") == "swap_in.x"` |
| `make_config` / `run_grid` 前提 | `swap_in.*` 轴要求 `base.swap_in` 非 None，否则 `ValueError("swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）")`（`run_grid` 在展开笛卡尔积前先查 `swap_in` 这个 kind）；替换用 `replace(cfg, swap_in=replace(cfg.swap_in, **swap_in_updates))`，`base`（frozen）不被修改；字段合法性（`page_kb > 0`、`fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb >= 0`、`cost_some_per_mb > 0` 需要 `psi`）仍由 `MemorySimulator` 构造时校验，`run_grid` 包成 `参数组合 {...} 非法: ...` |
| `WhatIfResult` | 无需改代码：`swap_in_kb / swap_in_pages / swap_in_ms / swap_in_cost_some / swap_in_steps` 本来就在 `summary()` 里，可直接进 `values / best / marginal / pivot / pivot3 / score` |
| `CostBenefitRow` | 末尾追加 5 个带默认值字段：`swap_in_kb=0`、`swap_in_pages=0`、`swap_in_ms=0.0`、`swap_in_cost_some=0.0`、`swap_in_steps=0`（来自 `summary()` 同名键；`base.swap_in` 未设时恒 0）；`total_reclaimed_kb` 口径不变（`reclaimed_file_kb + swapped_kb`，换入回退体现在 `swapped_kb` 不再增长） |
| `COST_METRICS` | 追加 `"swap_in_ms"`、`"swap_in_cost_some"`（`(peak_some, compress_ms, backpressure_compress_ms, swap_in_ms, swap_in_cost_some, kills)`）；`PARETO_METRICS` 不变，`pareto(metrics)` / `score(weights)` 可直接传 `swap_in_ms` / `swap_in_cost_some` |
| `run_cost_benefit_scan` | 7.14 当轮不新增轴：swap-in 指标来自 `base.swap_in` 回放后的 `summary()`；4 个 `swap_in.*` 可选轴已在 7.16 补齐（`swap_in_page_kb` / `swap_in_fault_kb_per_step` / `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb`，不再需要外层替换 `base.swap_in`） |

**走查 K：`swap_in.*` 三轴 8 点 what-if 网格（`tests/test_swap_in_axes.py`）**

底配置 = 走查 J 底配置（`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=2.0`、
`kill_timeout_ms=1_000`、`reclaim_adj_threshold=900`、`psi` 系数 `8.0 / 15.0 / 0.0 / 2 / 0.5 / 0.4`、`swap_total_kb=0`）+
`swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=2.56)`；
进程 `com.example.cached`（pid 100、adj 900、anon 1 200、file 0）、`free_kb=600`、步 `(0, 350) (1 000, 0) (2 000, 0)`；
轴按顺序 `swap_in.fault_kb_per_step ∈ {0, 200}` × `swap_in.decompress_ms_per_mb ∈ {0.0, 5.12}` ×
`swap_in.cost_some_per_mb ∈ {0.0, 2.56}`：

| 点 | (fault, decompress, cost_some) | 动作序列 | swapped_kb | swap_in_kb / pages | swap_in_ms | swap_in_cost_some | peak some |
| --- | --- | --- | --- | --- | --- | --- | --- |
| p1 | (0, 0.0, 0.0) | direct, ok, ok | 500 | 0 / 0 | 0.0 | 0.0 | 15.0 |
| p2 | (0, 0.0, 2.56) | direct, ok, ok | 500 | 0 / 0 | 0.0 | 0.0 | 15.0 |
| p3 | (0, 5.12, 0.0) | direct, ok, ok | 500 | 0 / 0 | 0.0 | 0.0 | 15.0 |
| p4 | (0, 5.12, 2.56) | direct, ok, ok | 500 | 0 / 0 | 0.0 | 0.0 | 15.0 |
| p5 | (200, 0.0, 0.0) | direct, kswapd, kswapd | 900 | 400 / 100 | 0.0 | 0.0 | 31.0 |
| p6 | (200, 0.0, 2.56) | direct, kswapd, kswapd | 900 | 400 / 100 | 0.0 | 1.0 | 32.0 |
| p7 | (200, 5.12, 0.0) | direct, kswapd, kswapd | 900 | 400 / 100 | 2.0 | 0.0 | 31.0 |
| p8 | (200, 5.12, 2.56) | direct, kswapd, kswapd | 900 | 400 / 100 | 2.0 | 1.0 | 32.0 |

所有点 `zram_used_kb = zram_peak_kb = 250`、`kills=0`、`min_free_kb=500`、`steps=3`；`fault=0` 四点
`ok_steps=2 / kswapd_steps=0 / direct_reclaim_steps=1`，`fault=200` 四点 `ok_steps=0 / kswapd_steps=2 /
direct_reclaim_steps=1`（第 1 步 direct 换出 500、zram 250；第 2/3 步各换入 200 → 释放 100 → free 400 → kswapd 再换出 200 → free 500）。
解读：
- **`fault_kb_per_step=0` 退回旧基线**：换入关闭时 `cost_some` / `decompress` 两个轴是无效因子（p1~p4 全等），
  `swapped_kb=500`、峰值 15.0——说明换入代价只有在真的发生换入时才进账，不会凭空污染基线；
- **`fault=200` 是换入-换出抖动**：`swapped_kb` 500 → 900、`swap_in_kb=400 / swap_in_pages=100`（400/4）、
  `swap_in_steps=2`；`some` 基线从 15 抬到 31（第 2 步 `observe kswapd` 从 15 加到 23，第 3 步到 31），
  `cost_some=2.56` 每步再 `add_some(200×2.56/1024 = 0.5)` → 23.5 → 32.0（`swap_in_cost_some=1.0`）；
- **`decompress_ms_per_mb` 只进 `swap_in_ms`、不进 some**：p7/p8 的 `swap_in_ms=2.0`（每步 200×5.12/1024 = 1.0），
  峰值与 p5/p6 相同（p7 31.0、p8 32.0）——解压耗时是 CPU 成本，some 是 stall 成本，两者在本模型里分开记账；
- **`marginal`（8 点均值）**：`swap_in.fault_kb_per_step` 对 `psi_peak_some_avg10` = `{0: 15.0, 200: 31.5}`；
  `swap_in.cost_some_per_mb` 对 `psi_peak_some_avg10` = `{0.0: 23.0, 2.56: 23.5}`（只在 fault=200 的一半点生效，+1.0/2 = +0.5）；
  `swap_in.decompress_ms_per_mb` 对 `psi_peak_some_avg10` = `{0.0: 23.25, 5.12: 23.25}`，对 `swap_in_ms` = `{0.0: 0.0, 5.12: 1.0}`；
  `swap_in.fault_kb_per_step` 对 `swap_in_kb` = `{0: 0.0, 200: 400.0}`；
- **`pivot3("swap_in.fault_kb_per_step","swap_in.decompress_ms_per_mb","swap_in.cost_some_per_mb","psi_peak_some_avg10")`**：
  fault=0 四格全 15.0；fault=200 为 `(200, 0.0, 0.0) 31.0`、`(200, 0.0, 2.56) 32.0`、`(200, 5.12, 0.0) 31.0`、`(200, 5.12, 2.56) 32.0`；
- **`score({"psi_peak_some_avg10": 1.0, "swap_in_ms": 1.0})`**（peak span 15..32 = 17、swap_in_ms span 0..2 = 2）：
  p1~p4 都是 0.0 → p5 0.941176（16/17）→ p6 1.0 → p7 1.941176（16/17 + 1.0）→ p8 2.0；等权下「不换入」天然占优，
  要让换入被选上必须把换出侧收益（`swapped_kb` 或 `backpressure_compress_ms`）以 `maximize` 纳入权重。

**走查 L：换入进入代价-收益账本（`CostBenefitRow.swap_in_*`）**

底配置 = 走查 I p3 底配置（`mem_total_kb=10_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=2.0`、
`psi` 系数同上、`psi_backpressure=PsiBackpressureConfig(some_threshold=6.0, full_threshold=100.0, target_margin_kb=200)`、
`swap_cost=SwapCostConfig(swap_cost_some_per_mb=2.5, compress_ms_per_mb=5.0, scope="all")`、`swap_total_kb=0`）
+ `swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0)`；
进程 `com.example.cached`（pid 100、adj 900、anon 1 200、file 200）、`free_kb=600`、步 `(0, 350) (1 000, 350)`；
扫描 `some_thresholds=(6.0,)`、`swap_cost_some_per_mb=(2.5,)`（单点）：

| 指标 | 无 `swap_in`（走查 I p3 旧口径） | 有 `swap_in`（走查 L） |
| --- | --- | --- |
| 第 1 步（alloc 350 → free 250 → direct） | 文件 200；换出 100 → 反压再换出 400 → free 700；some `15.0 + 500×2.5/1024 = 16.221` | 同左（zram 还是空的，不换入） |
| 第 2 步（alloc 350 → free 350） | kswapd：换出 300 → 反压再换出 400，some `16.221 + 8.0 + 700×2.5/1024 = 25.93` | 先换入 200（释放压缩块 `c = 100`）→ free 250 < min 300 → **direct**：换出 500 → 反压再换出 400，some `16.221 + 15.0 + 900×2.5/1024 = 33.418` |
| `peak_some` | 25.93 | **33.418** |
| `swapped_kb` / `backpressure_swapped_kb` | 1 200 / 800（500 + 700） | **1 400** / 800（500 + 900） |
| `reclaimed_file_kb` / `total_reclaimed_kb` | 200 / 1 400 | 200 / **1 600** |
| `compress_ms` / `backpressure_compress_ms` | 5.859 / 3.906 | **6.836** / 3.906（500×5/1024 = 2.441；900×5/1024 = 4.395） |
| `zram_peak_kb` / `zram_used_kb` | 600 / 600 | 600 / 600 |
| `swap_in_kb` / `swap_in_pages` | 0 / 0 | **200 / 50** |
| `swap_in_ms` / `swap_in_cost_some` / `swap_in_steps` | 0.0 / 0.0 / 0 | **1.0**（200×5.12/1024）/ 0.0 / **1** |
| `direct_reclaim_steps` / `kswapd_steps` | 1 / 1 | 2 / 0 |
| `kills` / `backpressure_steps` | 0 / 2 | 0 / 2 |

- 换入 200 kB 的净效应是空闲 `−（200 − 100）= −100`：第 2 步 free 从 350 掉到 250，跌破 min 300，**回收档位从
  kswapd（some +8）升到 direct（some +15）**，并且补到 low 500 要多换出 200 kB（常规换出 300 → 500）——
  `peak_some` 25.93 → 33.418（+7.488）、`compress_ms` +0.977、`total_reclaimed_kb` +200；
- `cost_some_per_mb=2.56` 的变体：换入 200 再 `add_some(0.5)` → `swap_in_cost_some=0.5`、`peak_some=33.918`，
  账本与耗时不变（`swapped_kb=1 400`、`compress_ms=6.836`、`swap_in_ms=1.0`）——some 代价只叠加压力、不改回收路径；
- 代价-收益视角：**开启换入会同时推高收益侧（`total_reclaimed_kb`）与代价侧（`peak_some` / `compress_ms` / `swap_in_ms`）**，
  它把「之前换出的页」又请回内存、逼着系统多换出一轮，所以做帕累托时要把 `swap_in_ms` / `swap_in_cost_some` 纳入
  `pareto(("peak_some", "swap_in_ms", "kills"))` 或 `score({"peak_some": 1.0, "swap_in_ms": 1.0})`，不能只看 `total_reclaimed_kb`；
- **非法组合包装**：`swap_in.page_kb=0` → `参数组合 {...} 非法: page_kb 必须 > 0`；`swap_in.fault_kb_per_step=-1` →
  `fault_kb_per_step 不能为负`；`swap_in.decompress_ms_per_mb=-0.1` → `decompress_ms_per_mb 不能为负`；`psi=None` 且
  `swap_in.cost_some_per_mb=2.56` → `... 需要同时启用 psi`；只扫 `decompress_ms_per_mb` 不要求 `psi`（`swap_in_ms=2.0`）。

**与真实内核的差距（针对本节）**：`swap_in.*` 轴只是把 7.13 节的 4 个线性系数暴露给 `run_grid`，换入缺页率仍是固定预算
（非访问概率 / 工作集模型），扫轴时每个点的初始 zram 状态都是空的，只能靠步序列自己积累换出页；what-if 一次只扫
`SwapInConfig` 字段，不同时改初始 `swapped_kb` 分布；`cost_benefit` 当轮未把 `swap_in.*` 作为内置轴（已在 7.16 补齐：4 个
`swap_in.*` 轴进 `run_cost_benefit_scan`，行里另存 4 个轴快照）；没有能耗 / 延迟真机数据，也没有 per-cgroup PSI 与 zram 写回；所有数值仍是教学模型确定性回放，不是真机标定。

### 7.15 查询层公共化：`whatif_query.py` 与通用 N 轴交叉表 `pivot_n`（合成 4 轴网格 + 走查 O / H 复用）

**为什么要抽公共层**：`lmkd_whatif.WhatIfResult`（7.8 / 7.11 节）与 `memcg_whatif.MemcgWhatIfResult`
（knowledge/04 第 4.3 节）的查询方法 `find / values / best / marginal / pivot / pivot3 / pareto / score / rows`
算法逐行同构——差别只在三处：轴名归一（`canonical_axis_name`：`ro.lmk.*`→`lmkd.*` / `memcg.*` / `group.<组>.*`）、
指标读取（`metric_value`：summary 字段 + 派生指标）、点类型（`WhatIfPoint` / `MemcgWhatIfPoint`）。两份实现
各写一遍会让口径漂移（例如 `pareto` 先在 `memcg_whatif` 落地，`lmkd_whatif` 一直缺），报错文案也要抄两遍。
所以把查询算法抽成 `code/python/sysperf/whatif_query.py` 的**纯函数层**：只读 `point.params` 与回调
`metric_value(point, name)`，不依赖具体点类；两个 Result 的同名方法只剩一行委托（`return pivot_query(...)`），
报错文案与边界语义天然一处定义。

| 公共函数（`whatif_query.py`） | 语义 | 关键校验 / 报错文案 |
|---|---|---|
| `numeric_metric(value, metric)` | 把指标值转 `float` | bool / str / None / list → `指标 ... 不是数值: ...` |
| `format_params(params)` | `{轴=值, ...}` 字符串（给 `参数组合 {...} 非法` 用） | — |
| `require_axis(axis_names, axis, canonicalize)` | 归一轴名并校验属于本网格 | `未知轴 ...（本网格的轴: ...）` |
| `find_point(points, axis_names, params, canonicalize)` | 按（部分）轴查唯一点 | 未知轴 `ValueError` / 无匹配 `KeyError` / 多匹配 `参数 {...} 匹配到 N 个点` |
| `values` / `rows` | 按 `points` 顺序取指标 / 展开表格行 | 未知指标由各模块 `metric_value` 抛 |
| `best_point(points, metric, minimize, metric_value)` | 数值指标最小 / 最大（并列取先出现） | 指标为 None → `无法比较`；空点集 → `points 不能为空` |
| `marginal(..., axis, metric, ...)` | 单轴主效应：该轴每档指标均值（其余轴平均） | 未知轴 `ValueError` |
| `pivot` / `pivot3` | 2 轴 / 3 轴交叉表（键按 `axis_values` 顺序 product 展开，空格 0.0） | `pivot 需要两个不同的轴` / `pivot3 需要三个不同的轴` |
| `pivot_n(..., axes, metric, ...)` | **通用 N 轴交叉表**：`(a 取值, …, n 取值) → 指标均值`（未选轴平均） | `pivot_n 至少需要一个轴` / 传单字符串 `axes 必须是轴名序列` / 重复轴 `pivot_n 需要 N 个不同的轴（... 重复）` / 未知轴 |
| `pareto(points, metrics, maximize, metric_value)` | 多指标帕累托前沿（保持网格顺序；同向量只留先出现） | `metrics 不能为空` / `maximize 含有不在 metrics 中的指标` / 指标为 None → `无法比较` |
| `score(points, weights, maximize, metric_value)` | min–max 归一化加权评分 `round(Σ w×norm, 6)`，稳定升序 | `weights 不能为空` / `权重 ... 不是数值` / `权重 ... 不能为负` / `maximize 含有不在 weights 中的指标` / 指标为 None → `无法评分` |

**`pivot_n` 的语义（四个规则）**：

1. `axes` 必须是非空**轴名序列**：传单个字符串 `"sim.compress_ratio"` 会报 `ValueError("axes 必须是轴名序列...")`
   （否则 `for a in "sim.compress_ratio"` 会静默拆成 16 个单字符轴）；
2. 每个轴先经 `canonicalize` 归一，再校验属于本网格轴，且归一后**不能重复**（重复报 `pivot_n 需要 N 个不同的轴`）；
3. 键 = 所选轴按 `axes` 顺序做 `itertools.product`（第 1 个轴最外层，每个轴按 `axis_values` 的顺序展开）；
   每格的值 = 落在该组合上的点的指标算术均值（未选中的轴在求均值时被平均掉），空格子填 `0.0`；
4. 退化关系：**1 个轴 == `marginal`**（键包一层 1 元组）、**2 个轴 == `pivot`**、**3 个轴 == `pivot3`**；
   k 个轴就是 k 维切片。内部共用同一个 `_pivot_cells` 内核，只是 `canon_axes` 长度不同。

**手算网格（合成 4 轴 16 点，测试与基准共用）**：轴 `a, b, c, d ∈ {0, 1}`，
`y = 1 + a + 10b + 100c + 1000d`、`k = a + b`（`b` 比 `a` 重 10 倍，`c` 比 `b` 重 10 倍，`d` 比 `c` 重 10 倍，
这样每一维的均值贡献都能心算：`b` 平均 +5、`c` 平均 +50、`d` 平均 +500）。

| `pivot_n` 调用 | 键数 | 手算结果（关键格） |
|---|---|---|
| `["a"]`，`y` | 2 | `(0,)=556.0`（1+0+5+50+500）、`(1,)=557.0`；与 `marginal("a","y") = {0: 556.0, 1: 557.0}` 同值（键包 1 元组） |
| `["a","b"]`，`y` | 4 | `(0,0)=551.0`、`(0,1)=561.0`、`(1,0)=552.0`、`(1,1)=562.0`（= 1+a+10b+550）；与 `pivot("a","b","y")` 逐键相等 |
| `["b","a"]`，`y` | 4 | `(0,0)=551.0`、`(0,1)=552.0`、`(1,0)=561.0`、`(1,1)=562.0`（键列顺序随 `axes` 反转） |
| `["a","b","c"]`，`y` | 8 | `(0,0,0)=501.0`、`(0,1,1)=611.0`、`(1,1,1)=612.0`（只剩 `d` 平均 500）；与 `pivot3` 逐键相等 |
| `["a","b","c","d"]`，`y` | 16 | 退化成逐点原值：`(0,0,0,0)=1.0`、`(1,0,1,0)=102.0`、`(1,1,1,1)=1112.0` |
| `["d","c"]`，`y` | 4 | `(0,0)=6.5`、`(0,1)=106.5`、`(1,0)=1006.5`、`(1,1)=1106.5`（跳过外层 `a,b`，被平均成 0.5 + 5 = 5.5） |

**合成网格上的 `pareto` 与 `score`（公共层直接手算）**：

- `pareto(("y", "k"), maximize=("k",))` → 三档权衡前沿，`(y, k)` 依次为 `(1, 0) / (2, 1) / (12, 2)`，对应
  `(a,b,c,d) = (0,0,0,0) / (1,0,0,0) / (1,1,0,0)`：同一 `k` 档内 `y` 最小的点支配其余（如 `k=1` 的 `(1,0,0,0)` y=2 支配
  `(0,1,0,0)` y=11）；跨档则 `y` 与 `k` 反向（`k` 越大 `y` 越大），三点互不支配；
  单指标 `pareto(("y",))` → `(0,0,0,0)`（y=1），`maximize=("y",)` → `(1,1,1,1)`（y=1112）；
- `score({"y": 1.0, "k": 1.0}, maximize=("k",))`：`y` 范围 1..1112（span 1111）、`k` 范围 0..2（span 2，越大越好）；
  最优 `(1,1,0,0)`：`y=12 → 11/1111 = 0.009900…` + `k` 归一 0 → **0.009901**；最差 `(0,0,1,1)`：
  `y=1101 → 1100/1111 = 0.990099…` + `k=0` 归一 1.0 → **1.990099**；
- `score({"y": 1.0})`：`(0,0,0,0) = 0.0`、`(1,0,0,0) = 1/1111 → 0.0009`、`(1,1,1,1) = 1.0`。

**两个真实 what-if 结果复用同一份实现（`tests/test_whatif_query.py` 与 `benchmarks/bench_whatif_query.py` 断言）**：

| 结果 | `pivot_n` 调用 | 断言（与手推 / 原 `pivot` / `marginal` / `pivot3` 闭包） |
|---|---|---|
| `memcg_whatif` 走查 O 6 点 | `["group.bg.high_kb","memcg.zram_limit_kb"]`，`free_kb` | `== pivot(...)`：`(0,0)=2 700`、`(0,1 000)=2 700`、`(1 000,0)=2 900`、`(1 000,1 000)=3 350`、`(1 600,0)=2 900`、`(1 600,1 000)=3 200` |
| 同上 | `["group.bg.high_kb"]`，`free_kb` | `== marginal`：`(0,)=2 700.0`、`(1 000,)=3 125.0`、`(1 600,)=3 050.0` |
| 同上（倒序轴） | `["memcg.zram_limit_kb","group.bg.high_kb"]`，`free_kb` | `{(z, h): v for (h, z), v in table.items()}`（键列互换、值对应） |
| 同上 | `["memcg.zram_limit_kb"]`，`group.bg.throttled_steps` | `{(0,): 5/3, (1 000,): 1/3}`（非整数均值：zram=0 三点节流 0+3+2） |
| 走查 O 3 轴 8 点（加 `group.fg.max_kb=0`） | 3 轴，`free_kb` | `== pivot3`：`(1 000,1 000,0)=3 350.0`、`(1 600,1 000,0)=3 200.0`；去掉第 3 轴仍得 `(1 000,1 000)=3 350.0` |
| `lmkd_whatif` 走查 H 8 点 | `["sim.zram_limit_kb","sim.low_watermark_kb"]`，`swapped_kb` | `== pivot(...)`：`(20,500)=60.0`、`(20,600)=60.0`、`(1 024,500)=167.0`、`(1 024,600)=333.5` |
| 同上 | `["sim.compress_ratio"]`，`swapped_kb` | `== marginal`：`(2.0,)=170.0`、`(4.0,)=140.25` |
| 同上 | `["sim.compress_ratio","sim.zram_limit_kb","sim.low_watermark_kb"]`，`swapped_kb` | `== pivot3`：`(4.0,1 024,600)=267.0`、`(2.0,20,500)=40.0` |

**`lmkd_whatif.WhatIfResult.pareto` 是本次新增能力**（此前只有 `memcg_whatif` 有），走查 H 8 点
`swapped_kb = [40, 40, 200, 400, 80, 80, 134, 267]`、`zram_used_kb = [20, 20, 100, 200, 20, 20, 33, 66]`：

- `pareto(("swapped_kb", "zram_used_kb"))`（都越小越好）→ 只剩 `p0 = (2.0, 20, 500)`：`(40, 20)` 支配其余 7 点
  （`p1` 与 `p0` 向量完全相同、后出现被丢；`p4/p5 (80,20)`、`p6 (134,33)`、`p7 (267,66)`、`p2 (200,100)`、`p3 (400,200)` 都两项不优于 `p0`）；
- `pareto(("swapped_kb", "zram_used_kb"), maximize=("zram_used_kb",))` → 4 点
  `[p0 (40,20), p2 (200,100), p3 (400,200), p6 (134,33)]`：`p6` 换出比 `p0` 多但 zram 也更大，二者互不支配；
  `p7 (267,66)` 被 `p2 (200,100)` 支配；`p4/p5` 被 `p0` 支配；
- `pareto(("swapped_kb",), maximize=("swapped_kb",))` → `[(2.0, 1 024, 600)]`（swapped 400，8 点里最大；`(4.0, 1 024, 600)` 的 267 次之）；
- `pareto(("first_kill_step",))` → `ValueError`（走查 H 全程无 kill，`None` 不能进 pareto）。

**边界与教学简化**：

- `pivot_n` / `pivot` / `pivot3` 都是「已回放好的网格点集上的内存均值」，网格必须事先由 `run_grid` /
  `run_memcg_grid` 跑完（受 `max_points=256` 约束），没有惰性求值或按需补点；某轴组合缺测（空格子）填 `0.0`
  而不是抛错或 NaN——所以 `pivot_n` 的键数 = `∏ 所选轴取值数`，与网格里实际有多少点无关；
- `pareto` 是 O(n² d) 暴力两两比较、`score` 是 O(n d) 两遍扫描，n ≤ 256 时开销可忽略（基准里 16 点网格
  2 000 轮 × (pareto + score) 仍在预算的一个数量级以内）；没有排序剪枝或分治；
- `score` 的 min–max 归一化依赖「网格内 min / max」：加宽网格（多扫一档极端取值）会改变所有点得分的分母，
  跨网格的 score 不可直接比较；权重为 0 的指标不贡献得分，但仍会先被求值并做 `None` 检查；
- 公共层只解决「怎么查」（表头语义、均值口径、边界与文案），不解决「做什么实验」：`cost_benefit.py` 的
  `CostBenefitReport.pareto` / `.score` 原先是按 `CostBenefitRow` 属性口径自带的一份实现（且 `pareto` 只能
  越小越好），已在 7.15 补记迁到 `whatif_query.py`，四个结果类（`lmkd_whatif` / `memcg_whatif` /
  `memcg_cost_benefit` / `cost_benefit`）共用同一份实现；
- 报错文案跨模块共用一份：`lmkd_whatif` 与 `memcg_whatif` 各自的测试里对 `未知轴` / `未知指标` / `不是数值` /
  `pivot 需要两个不同的轴` 等的 `pytest.raises(match=...)` 同时约束这份公共实现，改文案会同时影响两边测试。

**与真实内核的差距（针对本节）**：这一节是查询/报表层重构与 `pivot_n` 泛化，不新增内核行为模型；`pivot_n`
只是把「扫完网格之后怎么切片」做成通用函数，网格本身仍受 `max_points=256` 与仿真步数限制；`pareto` 前沿、
`score` 排名仍建立在教学模型的确定性回放数值上，不是真机数据；`cost_benefit` 的 `pareto` / `score` 已在
7.15 补记迁入公共层并补上 `pareto(maximize=())`，四个结果类的边界处理（None 指标、重复向量、`maximize` 越界）
只有一份实现。

**7.15 补记（2027-01-02 定时任务轮）：整机侧 `cost_benefit` 的 `pareto / score` 迁入公共层 + `pareto(maximize=())`**

7.15 节把 `lmkd_whatif` / `memcg_whatif` 两个 what-if 结果的查询方法抽成 `whatif_query.py` 之后，`memcg_cost_benefit.py`
的 `pareto / score` 当时就直接委托了公共层，但**整机侧** `cost_benefit.CostBenefitReport` 仍保留一份
「所有指标越小越好」的本地实现：`pareto` 没有 `maximize` 关键字（收益类指标 `total_reclaimed_kb` / `swapped_kb`
无法按「越大越好」进前沿），报错文案与边界（重复向量去重、空 `metrics` / `maximize` 校验）也要各看一份。本补记把它收尾：

| 对象 | 口径 |
| --- | --- |
| `CostBenefitReport.pareto(metrics=PARETO_METRICS, *, maximize=())` | 直接 `whatif_query.pareto(self.rows, metrics, maximize=maximize, metric_value=_row_metric)`；新增 `maximize=` 关键字（越大越好的指标）；`metrics` 为空 `metrics 不能为空`、`maximize` 越界 `maximize 含有不在 metrics 中的指标: ...`；未知指标 / 非数值仍由 `_row_metric` 抛 `未知的 CostBenefitRow 指标 ...` / `指标 ... 不是数值: ...` |
| `CostBenefitReport.score(weights, *, maximize=())` | 直接 `whatif_query.score(self.rows, weights, maximize=maximize, metric_value=_row_metric)`；报错文案（`weights 不能为空` / `权重 ... 不是数值` / `权重 ... 不能为负` / `maximize 含有不在 weights 中的指标`）与 `lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` 逐字一致 |
| `_row_metric(row, name)` | 指标读取回调不变：行字段 / 属性（含 `total_reclaimed_kb`），bool / str / None 非数值报错 |
| 去掉的本地实现 | 原先 `CostBenefitReport.pareto` 的 O(n²) 双重循环与 `score` 的 min–max 归一化循环整体删除，由公共层一份实现兜底 |

（`pareto` 的 `maximize` 是相对原实现的**新增能力**；旧调用 `report.pareto()` / `report.pareto(("peak_some", "compress_ms"))` 语义不变，既有 `test_cost_benefit.py` / `test_cost_benefit_zram.py` 零改动全过。）

**走查（`tests/test_cost_benefit_whatif_query.py` 8 例）**：

*合成 24 行权衡表*（`some_threshold = 6.0 + i`、`peak_some = 20 + i` 递增、`compress_ms = 24 − i` 递减，直接 `CostBenefitReport(rows=...)` 只读查询）：

| 调用 | 结果（手算） |
| --- | --- |
| `pareto(("peak_some", "compress_ms"))` | 24 行逐行权衡、互不支配 → 全部 24 行进入前沿（保持原序） |
| `pareto(("peak_some", "compress_ms"), maximize=("compress_ms",))` | 第 0 行 `(20, 24)` 同时 peak 最小、compress 最大 → 支配其余 23 行，前沿 `[第 0 行]` |
| `pareto(("peak_some",), maximize=("peak_some",))` / `pareto(("compress_ms",))` | 均 `[第 23 行]`（peak 43.0 / compress 1.0）；`pareto(("peak_some",))`、`pareto(("compress_ms",), maximize=("compress_ms",))` 均 `[第 0 行]` |
| `score({"peak_some": 1.0, "compress_ms": 1.0}, maximize=("compress_ms",))` | 两项归一都是 `i/23` → `score = 2i/23`：首 0.0、i=1 0.086957、i=2 0.173913、i=11 0.956522、i=12 1.043478、末 2.0 |
| 同权重都 minimize | peak 归一 `i/23`、compress 归一 `(23−i)/23` → 每行恰为 1.0，并列稳定排序保持原序 |
| `score({"peak_some": 2.0, "compress_ms": 1.0}, maximize=("compress_ms",))` | `3i/23`：首 0.0、i=11 1.434783、末 3.0 |
| `score({"peak_some": 1.0, "kills": 5.0})` | `kills` 全 0（`max == min`）→ 归一 0.0，得分就是 `round(i/23, 6)` |
| `pareto(("swapped_kb",))` | `swapped_kb` 全 1 000、向量相同只留先出现 → `[第 0 行]` |

*走查 I（4 行真实回放：p1 (300, 2.0) / p2 (300, 4.0) / p3 (2 000, 2.0) / p4 (2 000, 4.0)；`peak_some` 24.465 / 24.948 / 25.93 / 24.948、`zram_peak_kb` 300 / 197 / 600 / 197、`backpressure_compress_ms` 1.953 / 2.598 / 3.906 / 2.598、`total_reclaimed_kb` 800 / 998 / 1 400 / 998）*：

- `pareto(("peak_some", "zram_peak_kb"), maximize=("zram_peak_kb",))` → `[p1, p3]`：p1 `(24.465, −300)` 支配 p2 / p4 `(24.948, −197)`；p3 `(25.93, −600)` some 峰值更高但 zram 峰值最大 → 与 p1 互不支配；同指标都 minimize → `[p1, p2]`（p1 代价低、p2/p4 zram 占用 197 最低，p4 与 p2 同向量去重）；单指标 `zram_peak_kb` maximize → `[p3]`、minimize → `[p2]`；
- `pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))` → `[p1, p2, p3]`（换出 600 / 798 / 1 200 三档各自换来一段 peak，两两互不支配；p4 与 p2 同向量去重）；
- `score({"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",))` → `[(p3, 0.0), (p2, 0.67), (p4, 0.67), (p1, 1.0)]`（极差 600：`402/600 = 0.67`）；不加 `maximize` 则反过来 `[(p1, 0.0), (p2, 0.33), (p4, 0.33), (p3, 1.0)]`；
- 收益 + 代价混合 `score({"total_reclaimed_kb": 1.0, "backpressure_compress_ms": 1.0}, maximize=("total_reclaimed_kb",))`：reclaimed 归一等 1.0 / 0.67 / 0.0 / 0.67，bp 压缩耗时归一 0.0 / `645/1953 = 0.330261` / 1.0 / 0.330261 → 得分 p1 1.0、p3 1.0、p2 / p4 1.000261 → 稳定排序 `[p1, p3, p2, p4]`（p1 与 p3 并列 1.0 保持网格先后）。

*走查 G（4 行真实回放：A (6.0, 0.0) / B (6.0, 2.56) / C (20.0, 0.0) / D (20.0, 2.56)；`peak_some` 23.0 / 26.0 / 30.0 / 33.0、`backpressure_compress_ms` 4.0 / 4.0 / 2.0 / 2.0）*：

- `score({"peak_some": 1.0, "backpressure_compress_ms": 1.0}, maximize=("backpressure_compress_ms",))` → 0.0 / 0.3 / 1.7 / 2.0（peak 归一等 0 / 0.3 / 0.7 / 1.0，bp 压缩耗时按越大越好归一 0 / 0 / 1 / 1）；
- 同权重都 minimize → A 1.0 / B 1.3 / C 0.7 / D 1.0 → 排序 `[C, A, D, B]`（A / D 并列 1.0 保持网格先后）；
- `pareto(("backpressure_compress_ms",), maximize=("backpressure_compress_ms",))` → A / B 并列最大 4.0 → 取先出现的 A；`pareto(("peak_some", "backpressure_compress_ms"), maximize=("backpressure_compress_ms",))` → A `(23, −4)` 同时支配 B `(26, −4)` 与 C / D `(30 / 33, −2)` → `[A]`。

*校验文案 / 空报告 / 参考实现对照*：`metrics 不能为空`、`maximize 含有不在 metrics 中的指标`、`未知的 CostBenefitRow 指标`（`pareto(("peak_some", "bogus"), maximize=("peak_some",))` 与 `score({"bogus": 1.0})`）、`weights 不能为空`、`不是数值`（`"1"` 与 `True`）、`不能为负`、`maximize 含有不在 weights 中的指标` 全部用 `pytest.raises(match=...)` 锁住；空报告（`rows=()`）`pareto` / `score` 返回 `[]`，但参数校验先于空表判断（`empty.score({})` 仍报 `weights 不能为空`）；测试内另写一份独立的 O(n²) 暴力参考实现 `_ref_pareto` / `_ref_score`，对走查 I 与合成 24 行表跑 6 组指标 × 5 组 `maximize` 的 `pareto`、7 组权重 × 6 组 `maximize` 的 `score` 逐项对照一致；同一配置扫两遍的 `pareto` / `score` 结果一致。

**性能基准（`benchmarks/bench_cost_benefit.py` 第 5 项 `cost_benefit_queries`，预算 2 500 ms）**：2 000 轮 × 走查 I 4 行报告（默认 `pareto()` + `pareto(..., maximize=("zram_peak_kb",))` + `score(..., maximize=("zram_peak_kb",))` + `score({"total_reclaimed_kb": 1.0}, maximize=...)`）+ 500 轮 × 24 行合成表（`pareto` 24 行全前沿 + `pareto(maximize=("compress_ms",))` 1 行 + `score`），断言 `front_total == 3 × 2 000 + 25 × 500 = 18 500`、`score_q_total == 744 417 × 2 000 + 2 000 000 × 500 = 2 488 834 000`；实测耗时见当轮 `tests-reports/` 报告。

**边界与教学简化（本补记）**：

- 迁入公共层后 `CostBenefitReport.pareto` 的复杂度仍是 O(n²·d) 无剪枝（与 7.15 节相同），`score` 仍是 O(n·d) 两遍扫描；`max_points=256` 时最坏 65 536 对比较；
- `maximize` 的语义是「越大越好」（`score` 里 `norm = (max − x) / span`，`pareto` 里取负号再比较），与默认「代价越小越好」方向相反——收益类指标（`total_reclaimed_kb` / `swapped_kb` 等）要显式列进 `maximize`，否则会被当成越小越好；
- `score` 的 min–max 归一化仍依赖网格内极差，跨网格不可比；`_row_metric` 只认 `CostBenefitRow` 的字段 / 属性，未知名字抛 `未知的 CostBenefitRow 指标`；
- 空报告 `score` / `pareto` 返回 `[]` 由公共层兜底，校验顺序（先校验参数、再看空表）与 `whatif_query.score` 一致。

**与真实内核的差距（针对本补记）**：纯查询层重构，不新增内核行为模型；`pareto` / `score` 的数值仍来自教学模型的确定性回放与合成表，不是真机标定。

### 7.16 整机代价-收益预设内置 `swap_in.*` 可选轴（网格 A / B / C + `find` + `pareto / score`）

7.14 节把 5 个 swap-in 指标接进 `CostBenefitRow`、把 `swap_in.*` 接成 `lmkd_whatif` 的轴，但整机
`run_cost_benefit_scan` 本身没有换入轴：要扫多组换入参数只能外层替换 `base.swap_in` 重新建报告，或者退回
`lmkd_whatif.run_grid`（拿不到 `CostBenefitRow` 的代价-收益账本）。本节把 4 个 `swap_in.*` 轴内置进预设
（与 knowledge/04 第 4.7 节 `memcg_cost_benefit` 内置 3 条换入轴同构），并把 `find` 的可选轴清单抽成 `OPTIONAL_AXES`：

| 对象 | 口径 |
| --- | --- |
| `run_cost_benefit_scan` 新关键字 | `swap_in_page_kb` / `swap_in_fault_kb_per_step` / `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb`，均默认 `None` = 不扫（行快照取 `base.swap_in` 的值，`base.swap_in is None` 时取 `SwapInConfig()` 默认值 4 / 0 / 0.0 / 0.0）；空序列 `ValueError("<参数名> 不能为空")`；任一传入要求 `base.swap_in` 非 None，否则 `run_grid` 抛 `swap_in.* 轴需要 base 配置已设置 swap_in（SwapInConfig）`；字段非法值仍由 `MemorySimulator` 校验后被包成 `参数组合 {...} 非法: ...`（`page_kb 必须 > 0` / `fault_kb_per_step 不能为负` / `decompress_ms_per_mb 不能为负` / `cost_some_per_mb 不能为负`） |
| 轴顺序 | `backpressure.some_threshold` → `swap_cost.swap_cost_some_per_mb` → [`backpressure.target_margin_kb`] → [`sim.zram_limit_kb`] → [`sim.compress_ratio`] → [`swap_in.page_kb`] → [`swap_in.fault_kb_per_step`] → [`swap_in.decompress_ms_per_mb`] → [`swap_in.cost_some_per_mb`]（括号内为可选，最后者最快；最多 9 轴，`max_points=256` 仍有效） |
| `CostBenefitRow` 轴快照 | 末尾追加 4 个带默认值字段：`swap_in_page_kb=4`、`swap_in_fault_kb_per_step=0`、`swap_in_decompress_ms_per_mb=0.0`、`swap_in_cost_some_per_mb=0.0`（取值优先级：本点 `params` → `base.swap_in` → `SwapInConfig()` 默认值）；与 7.14 的 5 个**结果**字段 `swap_in_kb / swap_in_pages / swap_in_ms / swap_in_cost_some / swap_in_steps` 区分开 |
| `CostBenefitReport` | 新增 4 个轴取值序列字段 `swap_in_page_kb / swap_in_fault_kb_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`（未扫为 `()`）；`find(some_threshold, swap_cost_some_per_mb, *, …)` 新增这 4 个关键字，歧义时 `rest` 按 `OPTIONAL_AXES` 列出未给轴 |
| `OPTIONAL_AXES` | `(target_margin_kb, zram_limit_kb, compress_ratio, swap_in_page_kb, swap_in_fault_kb_per_step, swap_in_decompress_ms_per_mb, swap_in_cost_some_per_mb)`，`find` 用它生成「请补全其余轴」提示 |

**网格 A：`swap_in.fault_kb_per_step × swap_in.cost_some_per_mb` 4 点（`tests/test_cost_benefit_swap_in_axes.py`）**

底配置 = 走查 L（走查 I p3 底配置：`mem_total_kb=10_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、
`compress_ratio=2.0`、`kill_timeout_ms=1_000`、`reclaim_adj_threshold=900`、`psi` 系数 `8.0 / 15.0 / 0.0 / 2 / 0.5 / 0.4`、
`psi_backpressure=PsiBackpressureConfig(some_threshold=6.0, full_threshold=100.0, target_margin_kb=200)`、
`swap_cost=SwapCostConfig(swap_cost_some_per_mb=2.5, compress_ms_per_mb=5.0, scope="all")`、`swap_total_kb=0`）
+ `swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=200, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0)`；
进程 `com.example.cached`（pid 100、adj 900、anon 1 200、file 200）、`free_kb=600`、步 `(0, 350) (1 000, 350)`、
`some_thresholds=(6.0,)`、`swap_cost_some_per_mb=(2.5,)`；轴按顺序
`swap_in.fault_kb_per_step ∈ {0, 200}` × `swap_in.cost_some_per_mb ∈ {0.0, 2.56}`：

| 点 | (fault, cost_some) | peak_some | swapped_kb / 反压 | compress_ms / 反压 | swap_in_kb / pages | swap_in_ms | swap_in_cost_some | swap_in_steps |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| p1 | (0, 0.0) | 25.93 | 1 200 / 800 | 5.859 / 3.906 | 0 / 0 | 0.0 | 0.0 | 0 |
| p2 | (0, 2.56) | 25.93 | 1 200 / 800 | 5.859 / 3.906 | 0 / 0 | 0.0 | 0.0 | 0 |
| p3 | (200, 0.0) | 33.418 | 1 400 / 800 | 6.836 / 3.906 | 200 / 50 | 1.0 | 0.0 | 1 |
| p4 | (200, 2.56) | 33.918 | 1 400 / 800 | 6.836 / 3.906 | 200 / 50 | 1.0 | 0.5 | 1 |

所有点 `kills=0`、`backpressure_steps=2`、`reclaimed_file_kb=200`、`zram_peak_kb = zram_used_kb = 600`、
`target_margin_kb=200`、`zram_limit_kb=2 000`、`compress_ratio=2.0`；未扫描的换入轴快照取 `base.swap_in` 的值
（`swap_in_page_kb=4`、`swap_in_decompress_ms_per_mb=5.12`）。解读：

- **p1 / p2 退回走查 I p3 旧基线**：`fault=0` 不触发 `_swap_in`，`cost_some` 轴是无效因子（p1 / p2 除快照外的
  所有指标逐字段相等：`peak_some=25.93`、`swapped_kb=1 200`、`compress_ms=5.859`、`swap_in_*` 全 0）；
- **p3 = 走查 L**：换入 200 kB 净吃 100 kB 空闲把第 2 步从 kswapd 打成 direct（`direct_reclaim_steps=2`、
  `kswapd_steps=0`），`peak_some` 33.418、`swapped_kb` 1 400、`compress_ms` 6.836、`swap_in_kb=200 / pages=50 /
  ms=1.0 / steps=1`、`total_reclaimed_kb=1 600`；
- **p4**：`cost_some=2.56` 使换入 200 kB 经 `add_some(0.5)` 叠加 → `swap_in_cost_some=0.5`、`peak_some=33.918`，
  账本 / 耗时 / 页数不变；
- 网格点的 `params` 只含实际扫描的 4 个轴（未扫轴的键不出现，由行快照补 `base` 值）。

**网格 B：`swap_in.page_kb × swap_in.decompress_ms_per_mb` 4 点（fault 取 base 的 200、cost_some 取 base 的 0.0）**

| 点 | (page_kb, decompress) | swap_in_pages | swap_in_ms | peak_some | swapped_kb | compress_ms | swap_in_kb | swap_in_cost_some | swap_in_steps |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| p1 | (4, 0.0) | 50 | 0.0 | 33.418 | 1 400 | 6.836 | 200 | 0.0 | 1 |
| p2 | (4, 5.12) | 50 | 1.0 | 33.418 | 1 400 | 6.836 | 200 | 0.0 | 1 |
| p3 | (16, 0.0) | 13 | 0.0 | 33.418 | 1 400 | 6.836 | 200 | 0.0 | 1 |
| p4 | (16, 5.12) | 13 | 1.0 | 33.418 | 1 400 | 6.836 | 200 | 0.0 | 1 |

- **`page_kb` 只改 pswpin 页数口径**：`kb_to_pages(200, 4) = 50`、`kb_to_pages(200, 16) = ceil(12.5) = 13`；
  不改账本、峰值与耗时（页大小不进 `_swap_in` 的换入量 / 释放量计算）；
- **`decompress_ms_per_mb` 只改 `swap_in_ms`**：200 × 5.12 / 1024 = 1.0，峰值恒 33.418（解压耗时是 CPU 成本、
  some 是 stall 成本，本模型分开记账）。

**网格 C：4 轴 2×2×2×2 = 16 点（轴顺序与逐点快照）**：`swap_in.page_kb ∈ {4, 16}` ×
`swap_in.fault_kb_per_step ∈ {0, 200}` × `swap_in.decompress_ms_per_mb ∈ {0.0, 5.12}` ×
`swap_in.cost_some_per_mb ∈ {0.0, 2.56}`，`grid.axis_names` 为六元组（前两轴 = 阈值 / 代价系数，后四轴按上述顺序），
行序 `page×8 + fault×4 + decompress×2 + cost_some`（`cost_some` 最快）；逐点
`(peak_some, swap_in_kb, swap_in_pages, swap_in_ms, swap_in_cost_some)`：

- `fault=0` 的 8 点：`(25.93, 0, 0, 0.0, 0.0)`；
- `fault=200` 的 8 点：`peak_some = 33.418`（`cost_some=0.0`）/ `33.918`（`2.56`），`swap_in_kb=200`，
  `swap_in_pages = 50`（page 4）/ `13`（page 16），`swap_in_ms = 0.0`（decompress 0.0）/ `1.0`（5.12），
  `swap_in_cost_some = 0.0`（0.0）/ `0.5`（2.56）。四个轴两两之间没有交叉项（`page_kb` 只动页数、解压只动耗时、
  some 代价只动峰值、fault 决定是否换入），16 点正好把四个因子的主效应分开看。

**`find` 与快照回退（网格 A / 走查 I 底配置）**：

- `find(6.0, 2.5, swap_in_fault_kb_per_step=0, swap_in_cost_some_per_mb=0.0)` → p1；
  `(…, 200, 2.56)` → p4；再补未扫描轴的 base 值（`swap_in_page_kb=4, swap_in_decompress_ms_per_mb=5.12`）对
  `(200, 0.0)` 仍唯一定位 p3；未扫描轴取别的值（`swap_in_page_kb=16`）→ `KeyError`；
- `find(6.0, 2.5, swap_in_fault_kb_per_step=200)` 匹配 p3 / p4 两行 → `ValueError(... 匹配到 2 个点 ...)`，
  消息含「请补全其余轴」与未给轴名（含 `swap_in_cost_some_per_mb`）；只给两轴 → 匹配 4 个点；
- **快照回退**：base 无 `swap_in`（走查 I 配置）且不扫换入轴 → 行快照 `4 / 0 / 0.0 / 0.0`、报告 4 个轴元组均 `()`，
  指标仍是走查 I p3 旧口径（`peak_some=25.93`、`swapped_kb=1 200`、`swap_in_kb=0`）；base 带
  `SwapInConfig(page_kb=8, fault_kb_per_step=120, decompress_ms_per_mb=2.56, cost_some_per_mb=1.28)` 且不扫换入轴 →
  快照等于这 4 个 base 值，并且能当 `find` 的键（`find(6.0, 2.5, swap_in_page_kb=8, swap_in_fault_kb_per_step=120)`
  命中；`swap_in_page_kb=4` 报 `KeyError`）——未扫描的轴不是「没有值」，而是「取 base 的值」。

**网格 A 上的 `pareto / score`**（仍委托 `whatif_query.py`，指标名 = 行字段 / 属性）：

- `pareto()`（默认 `(peak_some, backpressure_compress_ms, kills)`）→ `[p1]`（p2 与 p1 同向量去重；
  p1 两项不差于且峰值严格优于 p3 / p4）；
- `pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))` → `[p1, p3]`（p1 峰值最低但换出 1 200 最少、
  p3 换出 1 400 最多但峰值 33.418 更高；p4 被 p3 支配）；
- `pareto(("swap_in_kb", "swap_in_pages", "swap_in_ms"), maximize=("swap_in_kb",))` → `[p1, p3]`（不换入的
  `(0, 0, 0.0)` 与换入 200 kB 的 `(200, 50, 1.0)` 互不支配；p4 与 p3 同向量去重）；
- `pareto(("swap_in_steps", "swap_in_ms"))` → `[p1]`；`pareto(("swapped_kb",), maximize=("swapped_kb",))` → `[p3]`；
- `score({"swapped_kb": 1.0, "compress_ms": 1.0})` → `[p1 0.0, p2 0.0, p3 2.0, p4 2.0]`（换出 / 压缩耗时极差都是
  0 → 1 的两档，p1 / p2 占优）；
- `score({"swapped_kb": 1.0}, maximize=("swapped_kb",))` → `[p3 0.0, p4 0.0, p1 1.0, p2 1.0]`（收益方向反过来）；
- `score({"swap_in_pages": 1.0, "kills": 5.0})` → `[0.0, 0.0, 1.0, 1.0]`（`kills` 全 0 → 归一 0.0 不贡献）；
- `score({"swap_in_cost_some": 1.0})` → `[p1 0.0, p2 0.0, p3 0.0, p4 1.0]`（只有 p4 的 0.5 非零）；
- `score({"peak_some": 1.0})` → `[0.0, 0.0, 0.937406, 1.0]`（极差 7.988：`(33.418 − 25.93) / 7.988 = 0.937406`）。

**性能基准（`benchmarks/bench_cost_benefit.py` 第 6 项 `cost_benefit_swap_in_axes`，预算 2 500 ms）**：
300 轮 × 网格 A 4 点（4 点 × 2 步 + `pareto()` + `pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))` +
`score({"swapped_kb": 1.0, "compress_ms": 1.0})`），逐轮断言行快照 / 换入指标与 `front=[p1]`、`front_swap=[p1, p3]`、
`ranked=[0.0, 0.0, 2.0, 2.0]`，累计断言 `swapped_total == 5 200 × 300`（每轮 1 200 + 1 200 + 1 400 + 1 400）；
实测耗时见当轮 `tests-reports/` 报告。

**边界与教学简化（本节）**：

- 4 个换入轴只能在 `base.swap_in` 非 None 时扫描；`swap_in.cost_some_per_mb > 0` 需要 `psi` 的组合校验在
  `cost_benefit` 入口不可达（`run_cost_benefit_scan` 要求 `base.psi_backpressure` 与 `base.swap_cost` 非 None，
  `SimConfig` 校验已要求这两者启用 `psi`），该组合由 `lmkd_whatif.run_grid` 的 `test_swap_in_axes.py` 覆盖；
- `page_kb` 轴只改 pswpin 页数口径，不改账本 / 峰值 / 耗时；`fault=0` 时 `cost_some` / `decompress` / `page_kb`
  都是无效因子（同 7.14 走查 K）；
- 换入缺页率仍是固定预算（`fault_kb_per_step`）而非访问概率 / 工作集模型（按访问热度的换入率已在 7.17 节补上：
  `SimConfig.swap_in_heat` + `step(..., accesses=[(pid, kb)])` 的事件驱动换入，固定预算模式保留为默认路径）；
  每个点的初始 zram 为空，只能靠步序列积累换出页；非线性压缩 / 解压耗时、按压缩代价选换出对象、zram 写回、per-cgroup PSI 在本模块未建模（per-cgroup 组内限额 / 组 PSI 见 knowledge/04 4.2 的 `memcg.py`，整机水位 × cgroup 联动见 4.8 的 `memcg_global.py`）；
- 最多 9 个轴，网格规模按笛卡尔积增长，`max_points=256` 上限意味着不能全量扫大序列。

**与真实内核的差距（针对本节）**：本节只是把 7.13 / 7.14 的线性换入模型接进整机代价-收益预设，不新增内核行为；
所有数值仍是教学模型的确定性回放结果，不是真机标定。

### 7.17 按访问热度的换入率：事件驱动换入（`SimConfig.swap_in_heat` / `swapin_heat.py`）

7.13 节的换入缺页是「每步固定预算 `fault_kb_per_step` + 候选按 `(-oom_score_adj, pid)` 取」：它回答的是
「每步**最多换回多少**」，不是「**谁**会被换回」。真实内核里 swap-in fault 是**访问事件驱动**的：进程访问了
已换出到 zram 的匿名页 → 缺页 → 从 zram 解压换回；被频繁访问的进程（热）换入率高，长期不访问的进程（冷）
几乎不换入，而且同一步里多个进程的换入量取决于各自的访问热度而不是 adj 排序。本节把「访问热度 → 换入率」
抽成独立模块 `swapin_heat.py`，并通过 `SimConfig.swap_in_heat` + `step(..., accesses=...)` 接进整机回放：

| 对象 | 口径 |
| --- | --- |
| `SwapInHeatConfig`（`swapin_heat.py`） | `decay=0.5`（每步热度保留系数，`0 < decay <= 1`）、`fault_rate=0.5`（满热进程每步最多换回其 zram 原始匿名页的比例，`0 < fault_rate <= 1`）；`validate_swap_in_heat_config` 用 `not (x > 0.0 and x <= 1.0)` 同时拦住 0、负数、>1 与 NaN，报 `decay 必须在 (0, 1] 内` / `fault_rate 必须在 (0, 1] 内` |
| `access_density(accessed_kb, swapped_kb)` | 本步访问密度 `min(1.0, accessed_kb / swapped_kb)`：`accessed_kb <= 0` 或 `swapped_kb <= 0` 时 0.0；访问量超过已换出页按 1.0 封顶 |
| `SwapInHeatModel.next_heat(prev, accessed, swapped)` | 漏桶式热度 `heat = min(1.0, round(decay × prev_heat + density, 6))`：无访问只按 `decay` 衰减（`heat = decay × prev`），首次全量访问（density = 1.0）一步满热；`prev < 0` 按 0 处理 |
| `SwapInHeatModel.rate(heat)` | 本步换入率 `fault_rate × heat`（`heat` 钳制到 `[0, 1]`，round 6） |
| `SwapInHeatModel.fault_kb(heat, accessed_kb, orig_backed_kb)` | `min(orig_backed_kb, accessed_kb, floor(orig_backed_kb × fault_rate × heat + 1e-9))`——**三个上限取最小**：「zram 里还在的页」是供给上限、「本步访问了多少」是事件需求上限、「`fault_rate × heat`」是换入率上限；任一输入 `<= 0` 返回 0；`+1e-9` 只抵消浮点乘法误差，不是四舍五入 |
| `SimConfig.swap_in_heat` | `SwapInHeatConfig` 或 `None`（默认，不走热度模式、与旧版逐字段一致）；**要求同时设置 `SimConfig.swap_in`**（页大小、解压耗时与 some 代价系数仍来自 `SwapInConfig`），否则构造 `MemorySimulator` 报 `ValueError("swap_in_heat 需要同时设置 SimConfig.swap_in（页大小、解压耗时与代价系数来自 SwapInConfig）")`；heat 字段非法在构造时直接报 `decay` / `fault_rate` |
| `MemorySimulator.step(alloc_kb, ts_ms, *, accesses=())` | `accesses: Iterable[tuple[int, int]]` = 本步**被访问的已换出页** `(pid, kb)`：`_collect_accesses` 先合并成 `{pid: kb}`（同一 pid 多条累加、`kb == 0` 忽略、`kb < 0` 在 alloc / 热度推进**之前**报 `ValueError("accesses 的访问量不能为负")`）；非空事件但 `swap_in_heat is None` 同样在状态变更前报 `ValueError("accesses 事件需要同时设置 SimConfig.swap_in_heat（事件驱动换入率）")`；空 `accesses` 与非空但全被归一为空（`kb=0`）都不报错 |
| 热度推进位置与范围 | 每步 alloc（与 refault）之后、换入之前，对**全部存活进程**各推进一次热度：`cached / frozen` 用 `events.get(pid, 0)` 与 `swapped_kb` 算密度，`active` 进程访问量按 0、已换出页按 0（只衰减）；事件里的未知 pid 不建热度；被杀进程在 `_kill` 里从 `heat_by_pid` 清除 |
| 换入执行 | 候选：`zram_kb > 0` 且有**正访问事件**的 cached/frozen 存活进程（按 `(-adj, pid)` 遍历保证确定性）；每进程 `orig_backed = min(swapped_kb, ceil(zram_kb × ratio))`、`x = fault_kb(heat, accessed_kb, orig_backed)`，账本回退复用 `_apply_swap_in`（取完 `c = zram_kb`，否则 `c = min(zram_kb, int(x / ratio))`；`anon_kb += x`、`swapped_kb -= x`、`zram_kb -= c`、`zram_used_kb -= c`）；空闲净减 `Σ(x − c)`、触底钳制为 0；`swap_in_pages` / `swap_in_ms` / `swap_in_cost_some` 与 7.13 完全同口径（换来多少 kB 就记多少页 / 解压 ms / some 增量） |
| 固定预算被忽略 | 热度模式下 `SwapInConfig.fault_kb_per_step` **不生效**（事件驱动换入率替代全局固定预算）：`fault_kb_per_step=200` + 无访问事件 → 一步也不换入；有全量访问事件时按 `fault_rate × heat` 换入（默认 300 kB），不被 200 截断。不设 `swap_in_heat` 时仍是 7.13 的固定预算路径 |
| 新增状态 / summary 键 | `MemorySimulator.heat_by_pid: dict[int, float]`（每进程当前热度）、`heat_peak`（历史最大热度）；`summary()` 追加 `swap_in_heat_mode`（bool）与 `swap_in_heat_peak`（round 6），未开热度模式恒 `False / 0.0` |

**走查 M：单进程 4 步——半量访问 → 满热 → 无访问衰减 → 小访问被需求封顶（`tests/test_swapin_heat.py`）**

底配置：`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=2.0`、
`kill_timeout_ms=1_000`、`reclaim_adj_threshold=900`、`psi=None`；`swap_in=SwapInConfig(page_kb=4,
fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0)`；`swap_in_heat=SwapInHeatConfig(decay=0.5,
fault_rate=0.5)`；进程 `com.example.cached`（pid 100、adj 900、`anon 700 / swapped 600 / zram 300` 预置）、
`free_kb=1_000`（初始 `zram_used=300`、`zram_peak=300`）：

| 步 | 访问事件 | 密度 → 热度 | `orig_backed` / 换入率上限 / 需求 | 换入 `x`（`c`） | free / zram_used | `swap_in_pages` / `swap_in_ms` |
| --- | --- | --- | --- | --- | --- | --- |
| 第 1 步 ts=0 alloc 0 | `(100, 300)` | 300/600 = 0.5 → heat **0.5** | 600 / `floor(600×0.5×0.5)` = 150 / 300 | **150**（75） | 925 / 225 | 38（`ceil(150/4)`） / 0.75 |
| 第 2 步 ts=1000 alloc 0 | `(100, 450)` | 450/450 = 1.0 → `0.25 + 1.0` → heat **1.0** | 450 / `floor(450×0.5×1.0)` = 225 / 450 | **225**（112） | 812 / 113 | 95（+57） / 1.125 |
| 第 3 步 ts=2000 alloc 0 | 无 | 只衰减 → heat **0.5** | 无事件 → 不换入 | 0 | 812 / 113 | 95 / 0.0 |
| 第 4 步 ts=3000 alloc 0 | `(100, 50)` | 50/225 = 0.222222 → `0.25 + 0.222222` → heat **0.472222** | 225 / `floor(225×0.5×0.472222)` = 53 / **50** | **50**（25，被需求封顶） | 787 / 88 | 108（+13） / 0.25 |

汇总：`ok_steps=4`、`swapped_kb=0`（全程未换出）、`swap_in_kb=425`（150 + 225 + 0 + 50）、`swap_in_pages=108`、
`swap_in_ms=2.125`、`swap_in_steps=3`、`swap_in_heat_mode=True`、`swap_in_heat_peak=1.0`、`zram_used_kb=88`、
`zram_peak_kb=300`、`min_free_kb=787`、`kills=0`；进程账本守恒：`anon 1 125 + swapped 175 = 1 300`（原始匿名
700 + 600）。注意第 2 步 `c = int(225 / 2) = 112`（`x < orig_backed` 走截断分支，零头 1 kB 留在 `zram_kb = 113`），
到第 4 步才随 `int(50 / 2) = 25` 继续释放。

**多进程按访问事件分账（不再是 adj 固定预算）**

`hot`（pid 102、adj 950、`anon 800 / swapped 400 / zram 200`）与 `cold`（pid 101、adj 900、`anon 900 /
swapped 200 / zram 100`），`free_kb=2_000`、同款 heat 配置：
- 第 1 步 `accesses=[(101, 200), (102, 400)]`：两者密度都 1.0 → heat 都 1.0 → 各换回一半：`hot` 200（c 100）、
  `cold` 100（c 50），`swap_in_kb=300 / pages=75 / ms=1.5 / free=1 850 / zram_used=150`——同样 300 kB 预算，
  固定预算模式会按 adj 全给 `hot`（`hot` 换入 300），热度模式按访问事件分账；
- 第 2 步只有 `cold` 被访问 `(101, 200)`（200 ≥ 已换出 100 → 密度 1.0 → heat 维持 1.0）→ `cold` 换回 50（c 25）；
  `hot` 无访问 → heat 衰减到 0.5、不换入；`free=1 825 / zram_used=125`；
- 第 3 步无访问：heat `1.0 → 0.5`、`0.5 → 0.25`，不换入；
- 第 4 步 `hot` 访问 `(102, 100)`（100/200 = 0.5 → `0.5×0.25 + 0.5` → heat 0.625）：换入率上限
  `floor(200×0.5×0.625) = 62` 小于访问 100 → 换入 **62**（c 31），`swap_in_ms=0.31`、`free=1 794`、`zram_used=94`。
汇总：`swap_in_kb=412`、`swap_in_pages=104`、`swap_in_ms=2.06`、`swap_in_steps=3`、`swap_in_heat_peak=1.0`、`kills=0`。

**走查 N：PSI 下的换入-换出抖动与 some 反馈（`psi` 走查 J 系数、`cost_some_per_mb=2.56`）**

进程 `com.example.cached`（pid 100、adj 900、anon 1 200、file 0、初始无 zram），`free_kb=600`，
`swap_in_heat=SwapInHeatConfig(0.5, 0.5)`：

| 步 | 入口 free | 动作 | 热度 → 换入（c） | 当步再换出 | free / zram | some |
| --- | --- | --- | --- | --- | --- | --- |
| 第 1 步 ts=0 alloc 350 | 600 → 250 | direct | 无事件，heat 0.0 → 0 | 换出 500（cost 250） | 500 / 250 | observe direct **15.0** |
| 第 2 步 ts=1000 alloc 0，访问 100 | 500 | kswapd | 100/500 = 0.2 → heat 0.2 → 换入 **50**（25）→ free 475 | 换出 50（cost 25） | 500 / 250 | observe 23.0 → +0.125 → **23.125** |
| 第 3 步 ts=2000 alloc 0，访问 450 | 500 | kswapd | 450/500 = 0.9 → `0.1 + 0.9` → heat 1.0 → 换入 **250**（125）→ free 375 | 换出 250（cost 125） | 500 / 250 | observe 31.125 → +0.625 → **31.75** |

汇总：`kswapd_steps=2 / direct_reclaim_steps=1`、`swapped_kb=800`（500 + 50 + 250，同批页被换出两次）、
`swap_in_kb=300`、`swap_in_pages=76`（`ceil(50/4)=13` + `ceil(250/4)=63`）、`swap_in_ms=1.5`（0.25 + 1.25）、
`swap_in_cost_some=0.75`（0.125 + 0.625）、`swap_in_steps=2`、`psi_peak_some_avg10=31.75`、`psi_level=medium`、
`kills=0`、`min_free_kb=500`、`zram_used_kb=250`、`swap_in_heat_peak=1.0`；进程账本守恒：
`anon 700 + swapped 500 = 1 200`。对比 7.13 走查 J（固定 200 预算每步都换 200、some 23.5 → 32.0）：热度模式第 2 步
只换 50（访问少），第 3 步访问变多、热度升到 1.0 才换 250——**换入量随访问热度变化，抖动强度也跟着变**。

**事件边界与反馈**

- 同一 pid 多条事件累加：`[(100, 150), (100, 150), (100, 0)]` 等价 `(100, 300)`（密度 0.5 → heat 0.5 → 换入 150）；
  `accesses` 可以是生成器（`step` 一开始就消费成 dict）；
- 未知 pid 的事件忽略（不建热度、不换入），已有进程热度照常衰减；`active` 进程不参与换入、访问事件也不让热度上升
  （密度按 0）；`cached` 进程 `swapped_kb > 0` 但 `zram_kb == 0`（没有压缩块可换回）时热度照常记录但不换入；
- 换入解压 some 代价成环：走查 M 进程 + `cost_some_per_mb=1024.0`、PSI 增量全 0 → 换入 300（c 150）→ free 850 ≥ low
  → `observe(OK)` 仍 0.0 → `add_some(300×1024/1024 = 300)` 被 `some_max=100` 封顶 → CRITICAL → 旧路径 `psi_critical`
  杀进程（`freed_kb=1 150`、`free=2 000`、`zram_used=0`），`relieve` 后 some 40.0、峰值 100.0，被杀进程从
  `heat_by_pid` 清除；
- 向后兼容：不设 `swap_in_heat` 时 `step(alloc, ts, accesses=())` 与旧调用 `step(alloc, ts)` 的 `StepResult` /
  `summary()` 逐字段一致；固定预算路径 4 步（走查 J 加一步）`swap_in_kb=600 / swap_in_steps=3`、some 40.5、`kills=0`。

**性能基准（`benchmarks/bench_swapin_heat.py`，预算 2 000 / 2 500 ms）**：

- `swap_in_heat_model`：2 000 轮 × 64 进程 × (`next_heat(0.5, 100, 400)` + `fault_kb(heat, (i+1)×10, 400)`）
  ——热度恒 0.5、换入率上限 100：i = 0..8（访问 10..90）被需求封顶和 450、i = 9..63 共 55 个被换入率封顶到 100
  （5 500）→ 每轮 `5 950`；
- `swap_in_heat_sim`：200 轮 × 走查 M 4 步真实 `MemorySimulator` 回放，逐轮断言换入 `[150, 225, 0, 50]`、
  `zram_used [225, 113, 113, 88]`、`free [925, 812, 812, 787]`，累计断言 `swap_in_total == 425 × 200`；
  实测耗时见当轮 `tests-reports/` 报告。

**边界与教学简化（本节）**：
- 热度是单标量漏桶（`decay` + 密度），不是内核的活跃 / 非活跃 LRU、workingset 或 `refault` 影子项；不建模
  fault-around（一次缺页预读相邻页）、swap readahead、zram partial read 与 swap slot 映射；
- 换入需求上限就是「本步访问了多少 kB」，默认访问的页全部落在已换出页里；没有 per-page 访问分布，也没有
  access 频率以外的进程前台 / 可见性权重（`fault_rate` 对所有进程相同）；
- 热度模式与固定预算互斥：开了 `swap_in_heat` 就忽略 `fault_kb_per_step`，不能「先按预算再按热度」叠加；
- 热度 / 换入轴还没有接进 `lmkd_whatif` what-if 轴（`SwapInHeatConfig` 只有 2 个字段，本轮没加 `swap_in_heat.*` 轴），
  也没进 `cost_benefit` 代价-收益预设（7.18 节已补上 `reclaim_sim.run()` 三元组 steps、`swap_in_heat.*` what-if 轴与
  `cost_benefit` 两个热度轴）；`memcg.py` 的组内换入仍是 7.13 同款固定预算（knowledge/04 4.6）；
- 所有数值仍是教学模型确定性回放，不是真机标定。

### 7.18 访问事件流接入 what-if / 代价-收益轴：`reclaim_sim.run()` 三元组 steps + `swap_in_heat.*` 轴（走查 Z / AA）

7.17 节把按访问热度的换入率接进了 `MemorySimulator.step(..., accesses=...)`，但整机调参入口仍停在 7.16：
`lmkd_whatif.run_grid` / `cost_benefit.run_cost_benefit_scan` 的 `steps` 只认 `(ts_ms, alloc_kb)` 二元组（没法带访问事件），
`lmkd_whatif` 的轴不支持 `swap_in_heat.*`，`cost_benefit` 也没有热度轴与 `swap_in_heat_peak` 行字段。本节把「访问事件流」
接进 what-if 与代价-收益预设，并用走查 Z（what-if 4 点）与走查 AA（`cost_benefit` 4 行）锁定口径：

| 对象 | 口径 |
| --- | --- |
| `MemorySimulator.run(steps)` | 每步可为 `(ts_ms, alloc_kb)` 二元组，或 `(ts_ms, alloc_kb, accesses)` 三元组——三元组的 `accesses` 原样透传给 `step(alloc_kb, ts_ms, accesses=accesses)`（可为列表 / 元组 / 生成器 / 空事件）；其它长度的步骤抛 `ValueError("steps 的每一步必须是 (ts_ms, alloc_kb) 或 (ts_ms, alloc_kb, accesses)")`（在第一步非法形状处即抛，此前状态不变）；二元组步骤与旧版 `run` 逐字段一致，热度模式下二元组步骤 = 无访问事件（不换入、热度只衰减） |
| `lmkd_whatif` 轴常量 | `SWAP_IN_HEAT_FIELDS = frozenset({"decay", "fault_rate"})`（由 `dataclasses.fields(SwapInHeatConfig)` 推导）、`SWAP_IN_HEAT_AXIS_PREFIX = "swap_in_heat."` |
| `normalize_axis` / `canonical_axis_name` | `swap_in_heat.<字段>` → `("swap_in_heat", <字段>)`（轴名的**第七种写法**：`ro.lmk.*` / `lmkd.*` / `backpressure.*` / `swap_cost.*` / `sim.*` / `swap_in.*` / `swap_in_heat.*`）；未知字段报 `未知的 SwapInHeatConfig 字段: {name}`；裸 `swap_in_heat`（无点号）落到 `无法识别的轴名 ...`（提示里列出 `swap_in_heat.<字段>`）；`swap_in_heat` 不在 `SIM_FIELDS` 里（嵌套配置不是 `sim.*` 标量轴）；`canonical_axis_name` 原样返回 `swap_in_heat.<字段>` |
| `make_config(base, params)` | `swap_in_heat.*` 轴要求 `base.swap_in_heat` 非 None，否则 `ValueError("swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）")`；用 `dataclasses.replace` 生成新的 `SwapInHeatConfig` 挂回 frozen `SimConfig`（`base` 不被修改、`swap_in` 等其它配置保持引用）；可与 `sim.*` / `swap_in.*` 轴混用；`swap_in_heat` 自身还要求 `base.swap_in` 非 None，由 `MemorySimulator` 构造时校验 |
| `run_grid` 前提与 steps 物化 | 前提检查在调用 `processes_factory` **之前**：带 `swap_in_heat.*` 轴但 `base.swap_in_heat is None` 抛 `swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）`；`steps` 先物化成 list 供每个点复用：二元组原样、三元组的 `accesses` 物化成 `tuple((int(pid), int(kb)) ...)`、其它长度抛 `ValueError("steps 的每一步必须是 ...")`（同样在展开网格之前）；组合非法（`base.swap_in_heat` 有值却 `base.swap_in is None`）由 `MemorySimulator` 报 `swap_in_heat 需要同时设置 SimConfig.swap_in（页大小、解压耗时与代价系数来自 SwapInConfig）`，被包成 `参数组合 {...} 非法: ...`；非热度模式（无 `swap_in_heat`）传非空 `accesses` 被包成 `参数组合 {...} 非法: accesses 事件需要同时设置 SimConfig.swap_in_heat（事件驱动换入率）`，传入全空 `accesses`（`()` / `[]`）的三元组等价二元组 |
| `cost_benefit` 新轴与参数 | 轴常量 `SWAP_IN_HEAT_DECAY_AXIS = "swap_in_heat.decay"`、`SWAP_IN_HEAT_FAULT_RATE_AXIS = "swap_in_heat.fault_rate"`；`OPTIONAL_AXES` 末尾追加 `swap_in_heat_decay`、`swap_in_heat_fault_rate`（共 **9** 项）；`run_cost_benefit_scan(..., swap_in_heat_decay=None, swap_in_heat_fault_rate=None, ...)`：`None` = 不扫、取 `base`、向后兼容；非 None 先物化成元组，空序列抛 `ValueError("swap_in_heat_decay 不能为空" / "swap_in_heat_fault_rate 不能为空")`；轴接在 `swap_in.cost_some_per_mb` 之后（`swap_in_heat.decay` 在前、`swap_in_heat.fault_rate` 最内层）；任一热度轴传入要求 `base.swap_in_heat` 非 None（`run_grid` 抛 `swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）`）；非法 `decay` / `fault_rate` 由 `MemorySimulator` 校验、包成 `参数组合 {...} 非法: decay 必须在 (0, 1] 内` / `fault_rate 必须在 (0, 1] 内`；`steps` 支持三元组 |
| `CostBenefitRow` / `CostBenefitReport` 新字段 | 行新增 `swap_in_heat_peak: float = 0.0`（来自 `summary()["swap_in_heat_peak"]`，未开热度模式恒 0.0）、`swap_in_heat_decay: float = 0.5`、`swap_in_heat_fault_rate: float = 0.5`（行快照：扫了该轴取本点参数，未扫取 `base.swap_in_heat` 的值，`base.swap_in_heat is None` 取 `SwapInHeatConfig()` 默认 0.5 / 0.5）；报告新增 `swap_in_heat_decay: Tuple[float, ...] = ()`、`swap_in_heat_fault_rate: Tuple[float, ...] = ()`（未扫的轴元组为空）；`find` 新增 2 个可选关键字（共 9 个），部分键匹配多个点时错误提示列出未给的轴；`COST_METRICS` 不变（仍 6 项，`swap_in_heat_peak` 用行字段名进 `pareto / score`） |

**走查 Z：`swap_in_heat.decay × swap_in_heat.fault_rate` 4 点 what-if 网格（`tests/test_swapin_heat_whatif.py`）**

底配置：`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=2.0`、`kill_timeout_ms=1_000`、
`reclaim_adj_threshold=900`、`psi=None`；`swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=0, decompress_ms_per_mb=5.12, cost_some_per_mb=0.0)`；
`swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.5)`；进程 `com.example.cached`（pid 100、adj 900、`anon 700 / swapped 600 / zram 300`）、
`free_kb=1_000`。steps 为三元组：`(0, 0, [(100, 600)]) → (1_000, 0) → (2_000, 0, [(100, 150)])`；轴
`{"swap_in_heat.decay": (0.5, 1.0), "swap_in_heat.fault_rate": (0.25, 0.5)}`（decay 最外、fault_rate 最内），
网格顺序 p1 `(0.5, 0.25)` / p2 `(0.5, 0.5)` / p3 `(1.0, 0.25)` / p4 `(1.0, 0.5)`：

| 点 | `(decay, fault_rate)` | 步 1：heat 1.0 → 换入 `x`（`c`） | 步 2：无访问 → heat | 步 3：density → heat → `orig_backed` → `x`（`c`） | `swap_in_kb` / `pages` / `ms` | 终态 `zram_used` / `min_free` |
| --- | --- | --- | --- | --- | --- | --- |
| p1 | (0.5, 0.25) | `x=floor(600×0.25)=150`（75）→ free 925、swapped 450、zram 225 | 0.5×1.0 = **0.5** | 150/450 = 0.333333 → `round(0.25+0.333333,6)` = **0.583333** → 450 / `floor(450×0.25×0.583333)=65`（32）→ free 892 | **215** / 55 / 1.075 | 193 / 892 |
| p2 | (0.5, 0.5) | `x=300`（150）→ free 850、swapped 300、zram 150 | **0.5** | 150/300 = 0.5 → **0.75** → 300 / `floor(300×0.5×0.75)=112`（56）→ free 794 | **412** / 103 / 2.06 | 94 / 794 |
| p3 | (1.0, 0.25) | `x=150`（75）→ free 925、swapped 450、zram 225 | **1.0** | 0.333333 → `1.0 + 0.333333` 封顶 **1.0** → 450 / `floor(450×0.25×1.0)=112`（56）→ free 869 | **262** / 66 / 1.31 | 169 / 869 |
| p4 | (1.0, 0.5) | `x=300`（150）→ free 850、swapped 300、zram 150 | **1.0** | 0.5 → 封顶 **1.0** → 300 / `floor(300×0.5×1.0)=150`（75，与访问需求 150 相等）→ free 775 | **450** / 113 / 2.25 | 75 / 775 |

四点共同口径：`swap_in_steps=2`（步 2 无访问不换入）、`swap_in_heat_mode=True`、`swap_in_heat_peak=1.0`、
`zram_peak_kb=300`、`swapped_kb=0`、`kills=0`、`ok_steps=3`、`first_kill_step=None`、`kill_steps=()`；
终态热度 `heat_by_pid[100]` 分别为 `0.583333 / 0.75 / 1.0 / 1.0`（与逐个 `step(..., accesses=...)` 手工回放一致，
两遍 `run_grid` 结果逐字段一致）。解压耗时严格线性于换入量（`0.005 ms/kB`）：`ms = 换入 kB × 5.12 / 1024`。

- **`marginal`（主效应）**：`swap_in_kb`——decay 0.5 → **313.5**、1.0 → **356.0**；fault_rate 0.25 → **238.5**、0.5 → **431.0**；
  `swap_in_ms`——decay 0.5 → 1.5675、1.0 → 1.78；fault_rate 0.25 → 1.1925、0.5 → 2.155（浮点 `2.1550000000000002`，测试用 `pytest.approx`）。
  方向解读：`decay` 只在「无访问步之后的再次访问」起作用（步 3 的衰减残留 0.5 / 1.0），所以它对总量的主效应远小于
  `fault_rate`（`fault_rate` 直接乘在两步的换入率上限上）；`decay=1.0` 的 p3 / p4 步 3 热度都封顶 1.0，`decay` 的差别只体现在 p1 / p2。
- **`pivot` 交叉表**：`swap_in_kb` 四格 215 / 412 / 262 / 450；`swap_in_ms` 四格 1.075 / 2.06 / 1.31 / 2.25；
  `zram_used_kb` 四格 193 / 94 / 169 / 75。
- **`pareto`**：`pareto(("swap_in_kb", "swap_in_ms"))` 默认越小越好 → 只剩 **`[p1]`**（p1 换入最少且解压最少，支配其余三点）；
  `pareto(("swap_in_kb", "swap_in_ms"), maximize=("swap_in_kb",))` → **四点全在前沿**（换入量越大解压耗时越大，严格单调权衡，无支配点）。
- **`score`**：`score({"swap_in_kb": 1.0, "swap_in_ms": 1.0})` → `p1 0.0 → p3 0.4 → p2 1.676596 → p4 2.0`
  （两指标严格线性同因子，得分 = 2 × 归一化换入量：`p3 2×0.2=0.4`、`p2 2×(197/235)=1.676596`）；
  `score({"swap_in_kb": 1.0, "swap_in_ms": 1.0}, maximize=("swap_in_kb",))` → **四点并列 1.0**、稳定排序保持网格顺序
  `p1, p2, p3, p4`：maximize 的 kb 归一化 `1 − a` 与 minimize 的 ms 归一化 `a` 互补（`a` 为同一线性因子），等权相加恒为 1.0——
  教学点：**收益与代价来自同一因子时，等权 `score` 会退化成常数，评分必须换用真正独立的指标（如 `swap_in_kb` vs `zram_used_kb`）
  或调整权重**。
- **`find`**：`result.find({"swap_in_heat.decay": 1.0, "swap_in_heat.fault_rate": 0.25})` → p3。

**三元组 steps 与形状校验**：`sim.run(Z_STEPS)` 与三次 `step(..., accesses=...)` 等价（p1：`swap_in_kb=215 / pages=55 / ms=1.075 / heat_peak=1.0`、
`heat_by_pid={100: 0.583333}`）；`accesses` 可为元组或生成器、`steps` 可为生成器；非法步骤 `[(0,)]` / `[(0, 0, (), "extra")]`
抛 `ValueError` 且 `history == []`、`free_kb == 1_000`（未消费任何步骤）；全二元组步骤在热度模式下 `swap_in_kb=0 / swap_in_steps=0 /
swap_in_heat_mode=True / swap_in_heat_peak=0.0`、`heat_by_pid={100: 0.0}`、`free_kb=1_000 / zram_used_kb=300`；
三元组空事件 `(0, 0, ())` / `(1_000, 0, [])` 的 `summary()` 与二元组完全相同；`run_grid` 非热度模式传非空 accesses 被包成
`参数组合 {...} 非法: accesses 事件需要同时设置 SimConfig.swap_in_heat（事件驱动换入率）`，传全空事件等价旧二元组
（`steps=2 / swap_in_kb=0 / swap_in_heat_mode=False`）。

**走查 AA：`run_cost_benefit_scan` 内置 `swap_in_heat_decay × swap_in_heat_fault_rate` 4 点报告（`tests/test_swapin_heat_whatif.py`）**

底配置 `_aa_cfg` = 走查 Z 底配置 + `PsiDynamicsConfig(some_gain_kswapd=8.0, some_gain_direct=15.0, full_gain_direct=0.0,
full_after_consecutive_direct=2, decay_factor=0.5, relief_factor=0.4)` + `PsiBackpressureConfig(some_threshold=100.0,
full_threshold=100.0, target_margin_kb=0)` + `SwapCostConfig(swap_cost_some_per_mb=0.0, compress_ms_per_mb=0.0, scope="all")`
（反压阈值 100 永不触发、代价系数 0、三步都是 `ok` → 换出 / PSI / 压缩耗时侧全 0）；调用：
`run_cost_benefit_scan(cfg, lambda: [_z_proc()], Z_STEPS, some_thresholds=(100.0,), swap_cost_some_per_mb=(0.0,),
swap_in_heat_decay=(0.5, 1.0), swap_in_heat_fault_rate=(0.25, 0.5), free_kb=1_000)`：

- 报告口径：`len(report) == 4`、`report.some_thresholds == (100.0,)`、`report.swap_cost_some_per_mb == (0.0,)`、
  `report.swap_in_heat_decay == (0.5, 1.0)`、`report.swap_in_heat_fault_rate == (0.25, 0.5)`；其它可选轴元组为 `()`；
  `report.grid.axis_names == ("backpressure.some_threshold", "swap_cost.swap_cost_some_per_mb", "swap_in_heat.decay", "swap_in_heat.fault_rate")`；
- 行序与快照：四行 `(some_threshold, swap_cost_some_per_mb)` 恒 `(100.0, 0.0)`，`(swap_in_heat_decay, swap_in_heat_fault_rate)` 依次
  `(0.5, 0.25) / (0.5, 0.5) / (1.0, 0.25) / (1.0, 0.5)`；未扫的 `swap_in.*` 4 个轴快照取 `base.swap_in`：`4 / 0 / 5.12 / 0.0`；
- 换入侧指标与走查 Z 逐行一致：`swap_in_kb=[215, 412, 262, 450]`、`swap_in_pages=[55, 103, 66, 113]`、
  `swap_in_ms=[1.075, 2.06, 1.31, 2.25]`、`swap_in_steps=[2, 2, 2, 2]`、`swap_in_cost_some=[0.0]×4`、`swap_in_heat_peak=[1.0]×4`、
  `zram_used_kb=[193, 94, 169, 75]`、`zram_peak_kb=[300]×4`；收益-代价主指标 `peak_some / swapped_kb / backpressure_swapped_kb /
  reclaimed_file_kb / compress_ms / backpressure_compress_ms / kills / backpressure_steps / total_reclaimed_kb` 全 0；
- 查询：默认 `pareto()`（指标 `peak_some / backpressure_compress_ms / kills` 四点全 0，向量相同去重）→ **`[rows[0]]`**；
  `pareto(("swap_in_kb", "swap_in_ms"), maximize=("swap_in_kb",))` → 四行全在前沿；`pareto(("swap_in_kb", "swap_in_ms"))` → `[rows[0]]`；
  `score({"swap_in_kb": 1.0, "swap_in_ms": 1.0})` → `p1 0.0 → p3 0.4 → p2 1.676596 → p4 2.0`，加 `maximize=("swap_in_kb",)` → 四点并列 1.0（网格顺序）；
  `report.grid.pivot("swap_in_heat.decay", "swap_in_heat.fault_rate", "swap_in_kb")` 四格 215 / 412 / 262 / 450；
- `find`：`find(100.0, 0.0, swap_in_heat_decay=0.5, swap_in_heat_fault_rate=0.25) is rows[0]`、
  `find(100.0, 0.0, swap_in_heat_decay=1.0, swap_in_heat_fault_rate=0.5) is rows[3]`；只给 `swap_in_heat_decay=1.0` → `ValueError("匹配到 2 个点")`
  且提示含「请补全其余轴」与 `swap_in_heat_fault_rate`；只给两轴 → `匹配到 4 个点`；未扫取值 `0.75 / 0.25` → `KeyError`；
  `OPTIONAL_AXES[-2:] == ("swap_in_heat_decay", "swap_in_heat_fault_rate")`。

**未扫热度轴时的快照回退与校验**

- `base.swap_in_heat = SwapInHeatConfig(decay=0.75, fault_rate=0.4)`、不扫热度轴、三元组 `Z_STEPS`：1 行，行快照
  `swap_in_heat_decay=0.75 / swap_in_heat_fault_rate=0.4`、`swap_in_heat_peak=1.0`、`swap_in_kb=381`、`swap_in_steps=2`
  ——手算：步 1 `x=floor(600×0.4×1.0)=240`（c 120）→ free 880、swapped 360；步 2 heat 0.75；步 3 density=`150/360` →
  `heat=round(0.75×0.75 + 150/360, 6)=round(0.5625+0.416667, 6)=0.979167` → `x=floor(360×0.4×0.979167 + 1e-9)=141`（c 70）→ 240+141=381；
- `base` 无 `swap_in` / 无 `swap_in_heat`、二元组 steps：快照取 `SwapInHeatConfig()` 默认 `0.5 / 0.5`、`swap_in_heat_peak=0.0`、
  `swap_in_kb=0 / swap_in_steps=0`；非热度模式（有 `swap_in`、无 `swap_in_heat`）：快照仍取默认 `0.5 / 0.5`、`swap_in_heat_peak=0.0`、
  `swap_in_kb=0 / swap_in_fault_kb_per_step=0`（旧口径回归）；
- 校验：`swap_in_heat_decay=()` / `swap_in_heat_fault_rate=()` → 对应 `不能为空`；`base.swap_in_heat is None` 时传任一热度轴 →
  `需要 base 配置已设置 swap_in_heat` 且 `processes_factory` 未被调用；`swap_in_heat_decay=(0.5, 0.0)` → `非法: decay 必须在 (0, 1] 内`；
  `swap_in_heat_fault_rate=(1.5,)` → `非法: fault_rate 必须在 (0, 1] 内`；`base` 有 `swap_in_heat` 却缺 `swap_in` → `非法: swap_in_heat 需要同时设置 SimConfig.swap_in`。

**性能基准（新增两项，均由 GitHub Actions 运行并断言预算）**：

- `benchmarks/bench_whatif.py` → `bench_swap_in_heat_axis_grid`（预算 `SWAP_IN_HEAT_AXIS_GRID_BUDGET_MS = 1500.0`）：
  300 轮 × 走查 Z 4 点 × 3 步三元组 `run_grid`，逐轮断言 `swap_in_kb=[215, 412, 262, 450]`、`swap_in_pages=[55, 103, 66, 113]`、
  `swap_in_ms=[1.075, 2.06, 1.31, 2.25]`、`zram_used=[193, 94, 169, 75]`、`swap_in_heat_peak` 全 1.0、`kills` 全 0、
  每轮换入合计 `1 339 kB`（`1 339 × 300`）；
- `benchmarks/bench_cost_benefit.py` → `bench_cost_benefit_swap_in_heat_axes`（预算 `COST_BENEFIT_SWAP_IN_HEAT_AXES_BUDGET_MS = 2500.0`）：
  300 轮 × 走查 AA 4 点（`4 点 × 3 步 + 3 次 pareto + 2 次 score`），断言四行换入指标 / 快照 / `swap_in_heat_peak` 全 1.0、
  默认 `pareto()` `[rows[0]]`、`pareto(..., maximize=("swap_in_kb",))` 四行全前沿、`pareto(("swap_in_kb", "swap_in_ms"))` `[rows[0]]`、
  `score` 最小化 `[0.0, 0.4, 1.676596, 2.0]`、最大化四点并列 `1.0`、每轮换入合计 `1 339 kB`；实测耗时见 `tests-reports/` 当轮报告；
- 测试：新增 `code/python/tests/test_swapin_heat_whatif.py` 11 例（轴归一 / `make_config` 前提 / `run_grid` 前提 / 走查 Z 指标 /
  走查 Z 查询 / 逐步等价与确定性 / `run()` 三元组与坏形状 / `run_grid` step 形状与非热度事件 / 走查 AA 报告 / 走查 AA 校验 /
  `find` 与快照回退），并把 `tests/test_cost_benefit_swap_in_axes.py` 的 `OPTIONAL_AXES` 精确断言从 7 项更新为 9 项。

**边界与教学简化（本节）**：
- 热度仍是 7.17 的单标量漏桶（`decay` + 访问密度），不是 per-page LRU / workingset / fault-around / swap readahead / partial read；
  访问需求默认只落在已换出页上，`fault_rate` 对所有进程相同；
- 热度模式与固定预算仍互斥（开 `swap_in_heat` 就忽略 `fault_kb_per_step`），本轮只是把它接进 what-if 与代价-收益轴，
  没有建模「先预算再热度」的叠加；
- `cost_benefit` 的 `steps` 三元组仅在热度模式有效（非热度模式传非空 `accesses` 直接报 `参数组合 ... 非法`）；热度模式下二元组 steps
  合法但不换入（只衰减），扫热度轴却不带访问事件得到的会是全 0 换入网格；
- `CostBenefitRow` 的轴快照字段只覆盖 `swap_in_heat_decay / swap_in_heat_fault_rate`，`some_threshold / swap_cost_some_per_mb` 仍不在行快照里；
- `swap_in_heat_peak` 只作行字段 / 查询指标，未加入 `COST_METRICS` 与默认 `pareto` 指标集；`score` 在收益-代价共线时退化（见走查 Z）；
- 仍未接 `memcg.py` 的组内换入（7.13 同款固定预算，knowledge/04 4.6）；所有数值仍是教学模型确定性回放，不是真机标定；
- 换出压缩耗时与换入解压耗时仍是线性系数（7.9 / 7.10 / 7.13），没有按进程可压缩性区分、也没有按代价选换出对象——
  已由第 7.19 节（`zram_compress.py` + `SimProcess.compressibility` + `SimConfig.zram_compress`）补上。

### 7.19 zram 非线性压缩 / 解压耗时 + 按进程可压缩性选换出对象（走查 AB / AC）

7.9 / 7.10 的换出代价（`SwapCostConfig.compress_ms_per_mb` / `swap_cost_some_per_mb`）与 7.13 / 7.17 的换入解压耗时
（`SwapInConfig.decompress_ms_per_mb`）都是**线性系数**：对每 MB 原始页一视同仁；`_swap_out` 也只用全局
`SimConfig.compress_ratio` 折算压缩后占用、按 `(-oom_score_adj, pid)` 顺序挑换出对象。真实 zram（lz4 / lz4hc / zstd）
里不同进程的页可压缩性差别很大：高熵数据（已压缩的图片 / 视频 / 加密数据）要完整跑一遍压缩算法才会被判为**不可压缩**，
耗时更高（`incompressible_ms_per_mb`），然后按原样 1:1 存进 zram——**CPU 花了，内存没省**；换入时不可压缩页只是原样拷贝
（`copy_ms_per_mb`，远低于解压）。本节把「可压缩页比例 c（`SimProcess.compressibility`）→ 有效压缩比 / 压缩耗时 /
解压耗时 / 每净释放 kB 代价」建成 `zram_compress.py`，并给 `_swap_out` 加一种按代价排序的候选顺序（`order="cost"`），
用走查 AB / AC 锁定口径：

| 对象 | 口径 |
| --- | --- |
| `ZramCompressConfig`（frozen） | `compress_ms_per_mb=0.0`（可压缩页每 MB 原始页压缩耗时 ms）、`incompressible_ms_per_mb=0.0`（不可压缩页**尝试压缩**的每 MB 耗时，通常高于可压缩页）、`decompress_ms_per_mb=0.0`（可压缩页换入解压 ms/MB）、`copy_ms_per_mb=0.0`（不可压缩页换入拷贝 ms/MB）、`order="adj"`（`ORDER_ADJ="adj"` / `ORDER_COST="cost"` / `ORDERS=("adj", "cost")`）；默认全 0 = 不计耗时、顺序与旧版一致 |
| 校验 | `validate_zram_compress_config`：`order` 不在 `ORDERS` → `ValueError("order 必须是 'adj' 或 'cost' 之一")`；四系数用 `not (x >= 0.0)` 拦负数与 NaN → `"<name> 不能为负"`；`validate_compressibility(c)`：`not (c > 0.0 and c <= 1.0)` → `"compressibility 必须在 (0, 1] 内"`（同时拦 0、负数、>1、NaN） |
| `effective_ratio(R, c)` | `R / (R − c·(R − 1))`：换出 x kB 压缩后占 `c·x/R + (1−c)·x` → 等效压缩比从 R（c = 1）单调降到 1（c → 0，不省内存）。`R=3.0` 时 c = 1.0 / 0.75 / 0.5 → **3.0 / 2.0 / 1.5**（全为精确二进制值，避免 `ceil` 边界误差）；不 round。c = 1.0 时恰好等于 `R`（`_ratio_for` 退化为全局 `compress_ratio`） |
| `compress_ms(kb, c)` | `round((c·kb·b + (1−c)·kb·h) / 1024, 3)`（b = `compress_ms_per_mb`、h = `incompressible_ms_per_mb`）；`kb <= 0` 或 b = h = 0 → 0.0。b=5.12 / h=10.24 时 `compress_ms(300, c)`：c=1.0 → **1.5**、0.75 → **1.875**、0.5 → **2.25**（不可压缩页越贵越快涨） |
| `decompress_ms(kb, c)` | `round((c·kb·d + (1−c)·kb·k) / 1024, 3)`（d = `decompress_ms_per_mb`、k = `copy_ms_per_mb`）；`kb <= 0` 或 d = k = 0 → 0.0。d=5.12 / k=0.512 时 `decompress_ms(200, c)`：1.0 → **1.0**、0.75 → **0.775**、0.5 → **0.55** |
| `cost_per_freed_kb(R, c)` | `round((c·b + (1−c)·h) / (1024·c·(1 − 1/R)), 6)` = `(b + ((1−c)/c)·h) / (1024·(1 − 1/R))`：每**净释放** 1 kB 的压缩代价（连续近似，不含 `int()` 截断），关于 c 的**双曲非线性**。b=5.12 / h=10.24 / R=3.0：c=1.0 → **0.0075**、0.75 → **0.0125**、0.5 → **0.0225**（1 : 1.667 : 3——c 减半不是 ×2 而是 `(b + h) / b = 3` 倍；c=0.25 → **0.0525** = 7 倍）；b = h = 0 → 0.0（全同价，排序回退 adj） |
| `SimProcess.compressibility` | frozen 之后的普通 dataclass 字段，末尾 `c: float = 1.0`（默认全部可压缩）；仅 `SimConfig.zram_compress` 非 None 时改变账本；`c != 1.0` 但未设 `zram_compress` → `MemorySimulator` 构造时 `ValueError("compressibility != 1.0 需要同时设置 SimConfig.zram_compress（ZramCompressConfig）")`（先校验范围，非法 c 报 `(0, 1]` 错） |
| `SimConfig.zram_compress` | 末尾 `zram_compress: ZramCompressConfig \| None = None`；`_validate_config` 末尾调 `validate_zram_compress_config`；`MemorySimulator.zram_compress = ZramCompressModel(config.zram_compress)` 或 None；**不新增 what-if 轴**（`lmkd_whatif.SIM_FIELDS` 由 `isinstance(f.default, (int, float))` 推导，None 默认值自动被排除） |
| 账本（按进程 ratio） | `_ratio_for(p)`：未设 `zram_compress` 返回 `compress_ratio`，否则 `effective_ratio(compress_ratio, p.compressibility)`；`_swap_out` 的 `x_need = ceil(need × ratio / (ratio − 1.0))`、`orig_capacity = int(zram_free × ratio)`、`cost = int(x / ratio)` 全部换成该进程的 `ratio`；`_apply_swap_in` / `_swap_in` / `_swap_in_by_heat` 的 `orig_backed = min(swapped_kb, ceil(zram_kb × ratio))` 与 `c = min(zram_kb, int(x / ratio))` 同理 |
| 换出候选排序 | `order="adj"`（默认）：`(-oom_score_adj, pid)`，与旧版一致；`order="cost"`：`(cost_per_freed_kb(R, c), -oom_score_adj, pid)`——每净释放 kB 越便宜越先换；所有进程 c 相同或系数全 0 → 代价相同 → 回退 `(-adj, pid)`（与 "adj" 逐字段等价） |
| 耗时记账 | `_swap_out` 返回 `(swapped_kb, round(Σ compress_ms(x, c), 3))`；`_swap_in` / `_swap_in_by_heat` 返回 `(swap_in_kb, round(Σ decompress_ms(x, c), 3))`（`_apply_swap_in` 签名不变）；`StepResult` 末尾 +`zram_compress_ms`（本步换出压缩，含反压换出：常规 + 反压两段各自 round 后相加再 round）/`zram_decompress_ms`（本步换入解压 + 拷贝）；`summary()` 末尾 +`zram_compress_ms / zram_decompress_ms`（对步结果求和 round 3）；未设 `zram_compress` 恒 0.0；**不混入** 既有 `swap_compress_ms / backpressure_compress_ms / swap_in_ms`（两套耗时口径分开记账、互不覆盖） |

**系数基准（`ZramCompressModel` 纯折算，`tests/test_zram_compress.py`）**

`R=3.0`、b=5.12、h=10.24、d=5.12、k=0.512：

| c | `effective_ratio(3.0, c)` | `compress_ms(300, c)` | `decompress_ms(200, c)` | `cost_per_freed_kb(3.0, c)` | 相对 c=1 的每净释放 kB 代价 |
| --- | --- | --- | --- | --- | --- |
| 1.0 | 3.0 | 1.5 | 1.0 | 0.0075 | ×1 |
| 0.75 | 2.0 | 1.875 | 0.775 | 0.0125 | ×1.667 |
| 0.5 | 1.5 | 2.25 | 0.55 | 0.0225 | ×3 |
| 0.25 | 1.2 | — | — | 0.0525 | ×7 |

`kb <= 0` 与系数全 0 时 `compress_ms / decompress_ms / cost_per_freed_kb` 都返回 0.0；
`effective_ratio(3.0, 1e-9) < 1.001`（c → 0 趋于 1）；`compress_ms(300, c)` 随 c 减小而增大（不可压缩页按更贵的 h 计费）。

**走查 AB：单进程 c=0.5 的换出 → 换入 → 再换出（`test_walkthrough_ab_incompressible_half`）**

底配置：`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=3.0`、`kill_timeout_ms=1_000`、
`reclaim_adj_threshold=900`、`psi=None`、`swap_total_kb=0`；
`zram_compress=ZramCompressConfig(5.12, 10.24, 5.12, 0.512, order="adj")`；
`swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0)`；
进程 `com.example.mid`（pid 100、adj 900、anon 900、cached、`compressibility=0.5`）、`free_kb=400`；两步 `(0, 0)` / `(1_000, 0)`：

| 步 | 过程 | 步末关键数字 |
| --- | --- | --- |
| 1 | free 400 < low 500 → kswapd；r = 1.5，need = 100 → `x_need = ceil(100×1.5/0.5) = 300`，`orig_capacity = int(2 000×1.5)`，x = 300；`cost = int(300/1.5) = 200`；compress = 300 × 0.0075 = **2.25** | `swapped_kb=300`、`zram_used_kb=200`、`free_kb=500`、`zram_compress_ms=2.25`、`zram_decompress_ms=0.0`；anon 600 / swapped 300 / zram 200 |
| 2 | 先换入 100：`orig_backed = min(300, ceil(200×1.5)) = 300`，x = 100 < 300 → `c = int(100/1.5) = 66` → free 500 − 34 = **466**、decompress = 100 × 0.00275 = **0.275**（pages +25）；再 kswapd：need = 34 → `x_need = ceil(34×1.5/0.5) = 102` → `cost = int(102/1.5) = 68` → free = 466 + 34 = 500、compress = 102 × 0.0075 = **0.765** | `swap_in_kb=100`、`swap_in_pages=25`、`zram_decompress_ms=0.275`、`swapped_kb=102`、`zram_used_kb=202`、`free_kb=500`、`zram_compress_ms=0.765`；anon 598 / swapped 302 / zram 202 |

汇总：`swapped_kb=402`、`zram_used_kb=202`、`zram_peak_kb=202`、`min_free_kb=500`（**取各步步末 free 的最小值**——
换入瞬时压低的 466 在步中被随后的 kswapd 补回，不进入 `min_free_kb`，要观察它只能看步内中间量 / `free_kb` 的换入净消耗）、
`kswapd_steps=2`、`ok_steps=0`、`kills=0`、`swap_in_kb=100`、`swap_in_pages=25`、`swap_in_ms=0.0`、`swap_in_steps=1`、
`zram_compress_ms=3.015`（= 2.25 + 0.765）、`zram_decompress_ms=0.275`。

**对照 c=1.0（`test_walkthrough_ab_fully_compressible_baseline`，其余配置相同）**：步 1 r = 3.0、`x_need = ceil(100×3/2) = 150`、
`cost = 50` → free 500、zram 50、compress = 150 × 0.005 = **0.75**；步 2 换入 100（`c = int(100/3) = 33`）→ free **433**、
decompress = 100 × 0.005 = **0.5**，再换出 `x_need = ceil(67×3/2) = ceil(100.5) = 101`、`cost = int(101/3) = 33` → free **501**、
compress = 101 × 0.005 = **0.505**；汇总 `swapped_kb=251`、`zram_used_kb=50`、`zram_peak_kb=50`、`min_free_kb=500`、
`zram_compress_ms=1.255`（0.75 + 0.505）、`zram_decompress_ms=0.5`、`swap_in_kb=100`、`swap_in_pages=25`、`kills=0`。
结论（`test_c_half_costs_three_times_per_freed_kb`）：c 从 1.0 减到 0.5，每净释放 kB 的压缩代价 0.0075 → 0.0225 ms/kB（**×3**，不是 ×2），
同一个 2 步场景压缩耗时 1.255 → 3.015 ms、换出原始页 251 → 402、zram 终态 50 → 202、换入瞬时把 free 打到 433 → 466
——**不可压缩页是双重惩罚：换出更多原始页才够同一份净释放，还按更贵的 h 计费**。

**走查 AC：按代价选换出对象（`test_walkthrough_ac_adj_vs_cost`）**

底配置：`mem_total_kb=20_000`、`low=500`、`min=300`、`zram_limit_kb=2_000`、`compress_ratio=3.0`、`kill_timeout_ms=1_000`、
`reclaim_adj_threshold=900`、`psi=None`、`free_kb=400`、无 `swap_in`；`zram_compress=ZramCompressConfig(5.12, 10.24, 5.12, 0.512, order=?)`；
进程 `com.example.costly`（pid 100、adj 950、anon 600、`c=0.5`）与 `com.example.cheap`（pid 101、adj 900、anon 600、`c=1.0`）；
一步 `step(0, 0)`：

| order | 谁先换 | 步末 `swapped_kb` / `zram_used_kb` / `zram_compress_ms` | 进程终态 |
| --- | --- | --- | --- |
| `"adj"` | costly（adj 950）：x = 300、cost = 200、compress 2.25 | **300 / 200 / 2.25** | costly anon 300 / swapped 300；cheap 未动 anon 600 |
| `"cost"` | cheap（代价 0.0075 < 0.0225，尽管 adj 低 50）：r = 3.0、x = 150、cost = 50、compress 0.75 | **150 / 50 / 0.75** | cheap anon 450 / swapped 150；costly 未动 anon 600 |

两者都 `free_kb=500`、`min_free_kb=500`、`kills=0`：`"cost"` 少换出 150 kB 原始页、少占 150 kB zram、压缩耗时是 `"adj"` 的 1/3；
代价是**保住了便宜的进程、先动了 adj 更低的进程**——调参时必须把 `order` 放进「按 adj 保活」与「按代价省 CPU / zram」的权衡里看。

**走查 AC 变体：第一个候选 anon 不够（`test_walkthrough_ac_variant_first_candidate_insufficient`）**：costly 的 anon 只有 100：
- `"adj"`：costly x = min(100, 300, 3 000) = 100 → `cost = int(100/1.5) = 66` → free 434、compress = 100 × 0.0075 = 0.75；
  继续由 cheap 补 need = 66 → `x_need = ceil(66×3/2) = 99` → `cost = 33` → free 500、compress += 99 × 0.005 = 0.495 → **1.245**；
  步末 `swapped_kb=199`、`zram_used_kb=99`（costly 0/100/66，cheap 501/99/33）。
- `"cost"`：cheap 先 x = 150 → cost = 50 → free 500、compress **0.75**、`swapped_kb=150`、`zram_used_kb=50`；costly 完全不动（anon 100）。

**容量边界（`test_capacity_boundary_zram_limit_caps_swap_out`）**：`zram_limit_kb=100`、单进程 c=0.5、anon 900、free 400：
`orig_capacity = int(100 × 1.5) = 150` → x = min(900, 300, 150) = 150 → `cost = int(150/1.5) = 100` → free = 400 + 50 = **450**
（zram 打满，没补到 low 500 且候选耗尽）、`zram_used_kb=100`、`zram_peak_kb=100`、compress = 150 × 0.0075 = **1.125**。
**可压缩性差 → 同一份 zram 容量能装下的原始页更少**（c=0.5 只有 `100×1.5 = 150` kB，c=1.0 是 300 kB），容量瓶颈更早出现。

**排序回退（`test_cost_order_falls_back_to_adj_on_tie_and_zero_coefficients`）**：
两进程 compressibility 相同（都 0.5）→ 代价相同 → `order="cost"` 按 `(-adj, pid)` 仍先换 adj 950 的进程：
步结果与 `summary()` 与 `order="adj"` 逐字段相等（`swapped_kb=300`、`compress 2.25`）；系数全 0（`ZramCompressConfig(order="cost")`）→
`cost_per_freed_kb` 恒 0.0 → 仍回退 adj 顺序先换 costly（x=300、cost=200、`zram_compress_ms=0.0`、`zram_decompress_ms=0.0`）。

**热度模式换入也计 `zram_decompress_ms`（`test_heat_mode_swap_in_accumulates_zram_decompress_ms`）**：
`swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=0, ...)` + `swap_in_heat=SwapInHeatConfig(decay=0.5, fault_rate=0.4)` + 走查 AB 的 c=0.5 进程与 `zram_compress`：
步 1 `step(0, 0, accesses=[(100, 600)])`：`swapped_kb` 还是 0 → density 0 → heat 0，无 zram 页可换入；kswapd 换出同走查 AB（swapped 300、compress 2.25）。
步 2 `step(0, 1_000, accesses=[(100, 300)])`：density = 300/300 = 1.0 → heat 1.0；`orig_backed = 300`；
`x = min(300, 300, floor(300×0.4×1.0)) = 120` → `c = int(120/1.5) = 80` → free 500 − 40 = **460**、
decompress = (60 × 5.12 + 60 × 0.512) / 1024 = **0.33**（pages 30）；随后 kswapd need = 40 → x = 120 → cost = 80 → free 500、
compress = (60 × 5.12 + 60 × 10.24) / 1024 = **0.9**；汇总 `swapped_kb=420`、`swap_in_kb=120`、`swap_in_pages=30`、
`zram_compress_ms=3.15`、`zram_decompress_ms=0.33`、`zram_used_kb=200`、`min_free_kb=500`、`swap_in_heat_peak=1.0`、`kills=0`。
——`_swap_in_by_heat` 与固定预算 `_swap_in` 一样按进程 `_ratio_for(p)` 取 `orig_backed`、累计 `decompress_ms(x, c)`。

**回归（`test_regression_full_compressibility_adj_matches_legacy_ledger` / `test_no_zram_compress_config_keeps_summary_zero_times`）**：
`zram_compress` + 进程 c=1.0 + `order="adj"` 与不设 `zram_compress` 的旧 sim 走同一 2 步序列，`StepResult` 与 `summary()` 除新增的
`zram_compress_ms / zram_decompress_ms` 外**逐字段相等**（新 sim 只是多记了耗时：`zram_compress_ms=1.255`、`zram_decompress_ms=0.5`）；
不设 `zram_compress` 时新耗时字段恒 0.0（`swapped_kb=150 / zram_used_kb=50 / free_kb=500` 不变）。校验：
`MemorySimulator` 拒绝负数系数（`compress_ms_per_mb 不能为负`）与非法 order（`order 必须是 'adj' 或 'cost' 之一`）；
未设 `zram_compress` 但 c=0.5 → `compressibility != 1.0 需要同时设置 SimConfig.zram_compress（ZramCompressConfig）`；
设了 `zram_compress` 但 c ∈ {0.0, 1.5, NaN} → `compressibility 必须在 (0, 1] 内`；`ZramCompressModel(ZramCompressConfig(order="lru"))` 同样报 order 错。

**性能基准（新增 `benchmarks/bench_zram_compress.py`，由 GitHub Actions 运行并断言预算）**：

- `bench_zram_compress_model`（预算 `ZRAM_COMPRESS_MODEL_BUDGET_MS = 2000.0`）：2000 轮 × 64 进程纯折算，c = `(1.0, 0.75, 0.5)[i % 3]`，
  每进程 `effective_ratio(3.0,c) + compress_ms(300,c) + decompress_ms(200,c) + cost_per_freed_kb(3.0,c)`：
  c=1.0 → 3.0 + 1.5 + 1.0 + 0.0075 = **5.5075**（22 个）、c=0.75 → 2.0 + 1.875 + 0.775 + 0.0125 = **4.6625**（21 个）、
  c=0.5 → 1.5 + 2.25 + 0.55 + 0.0225 = **4.3225**（21 个）→ 每轮 `round(total, 6) == 309.85`（`22×5.5075 + 21×4.6625 + 21×4.3225`）、
  2000 轮累计 `619 700`（`abs(acc − 309.85×2000) < 1e-3`）；
- `bench_zram_compress_sim`（预算 `ZRAM_COMPRESS_SIM_BUDGET_MS = 2500.0`）：200 轮 × 走查 AB 2 步（单进程 c=0.5 + `swap_in` 固定预算 100），
  逐步断言步 1（300 / 200 / 500 / 2.25 / 0.0）与步 2（换入 100、pages 25、decompress 0.275、换出 102、zram 202、free 500、compress 0.765）及
  汇总 `swapped_kb=402 / zram_used_kb=202 / zram_peak_kb=202 / zram_compress_ms=3.015 / zram_decompress_ms=0.275 /
  swap_in_kb=100 / swap_in_pages=25 / min_free_kb=500 / kswapd_steps=2 / kills=0`，累计换出 `402 × 200`；
- `bench_zram_cost_order_sim`（预算 `ZRAM_COST_ORDER_SIM_BUDGET_MS = 2000.0`）：200 轮 × 走查 AC（`order="adj"` 与 `"cost"` 各一次单步回放），
  逐轮断言 adj `swapped_kb=300 / zram_used_kb=200 / zram_compress_ms=2.25 / min_free_kb=500 / kills=0`、cost `swapped_kb=150 /
  zram_used_kb=50 / zram_compress_ms=0.75 / min_free_kb=500 / kills=0`，累计换出 `300×200` vs `150×200`、zram `200×200` vs `50×200`、
  压缩耗时 `2.25×200 = 450` vs `0.75×200 = 150`；实测耗时见 `tests-reports/` 当轮报告；
- 测试：新增 `code/python/tests/test_zram_compress.py` 18 例（常量 / 纯折算 4 例 / 校验 3 例 / 走查 AB 3 例 / 走查 AC 3 例 /
  容量边界 1 例 / 排序回退 1 例 / 热度模式换入 1 例 / 回归 2 例）；并给 `tests/test_reclaim_sim.py` 的
  `test_run_replays_allocation_sequence_and_summarises` 精确 `summary()` 断言补上 `zram_compress_ms=0.0 / zram_decompress_ms=0.0`
  两键（新增 summary 键的唯一旧断言破口）；`ci.yml` 微基准清单追加 `benchmarks/bench_zram_compress.py`（18 → 19 个脚本）。

**边界与教学简化（本节）**：
- 可压缩性是**进程级单标量** c（不是 per-page 分布 / 也不是随时间变化的熵），有效压缩比用线性混合
  `c·x/R + (1−c)·x` 推得，忽略了页粒度对齐与 zram 的同一性（identical pages）去重；
- 压缩 / 解压耗时仍是**线性于处理 kB** 的系数（只是按 c 混合两档 b / d，不可压缩页另按 h / k）——
  「非线性」体现在压缩比 `r_eff(c)` 与每净释放 kB 代价 `cost_per_freed_kb(c)` 的双曲关系上，不是逐算法的实测曲线；
- `order="cost"` 的排序键是**连续近似** `(c·b + (1−c)·h) / (1024·c·(1−1/R))`，不是该进程第一步实际 `x` 的精确代价
  （`x` 还取决于 `need` 与候选顺序）；同价回退 `(-adj, pid)`，没有按优先级加权、也没有「换出耗尽后重排」；
- `zram_compress` 在 7.19 时暂未接入 `lmkd_whatif` / `cost_benefit` 轴（`SIM_FIELDS` 自动排除 None 外嵌套配置），
  some 抬升（压缩 CPU 对 PSI 的反馈）也未由本模型产生——`SwapCostConfig` 的线性口径保持独立、互不覆盖
  （轴接入见 7.20 节；some 抬升仍未接）；
- 不可压缩页仍是「尝试压缩后原样存 zram」的简化（没有 zram 写回 swap 文件、也没有拒绝换出）；真机标定待补。

### 7.20 `zram_compress.*` 接 what-if / cost_benefit 轴（第八种轴 + 5 个可选轴 + 2 个行指标）

7.19 节把 zram 的非线性压缩 / 解压耗时与「按代价选换出对象」做进了 `reclaim_sim.py`，但 `zram_compress` 是
嵌套配置对象（默认 None），`lmkd_whatif.SIM_FIELDS` 用 `isinstance(f.default, (int, float))` 推导时会自动把它
排除——7.19 的模型没法用轴扫。7.20 把 `zram_compress.*` 接成 what-if 的**第八种轴写法**，并在整机
`cost_benefit` 预设里补 5 个可选轴与两个非线性耗时行指标，让「可压缩性 / 压缩系数 / 换出顺序」可以和反压阈值、
换出代价系数放进同一张代价-收益表里比。

**对象口径（新增的轴 / 字段）**

| 层 | 名字 | 类型 | 含义 / 前提 |
| --- | --- | --- | --- |
| 轴 | `zram_compress.order` | `"adj"` / `"cost"` | 换出排序：`adj` = 旧的 `(-adj, pid)`；`cost` = 按 `cost_per_freed_kb(R, c)` 升序（同价回退 `(-adj, pid)`） |
| 轴 | `zram_compress.compress_ms_per_mb` | float ≥ 0 | 可压缩页压缩耗时系数 b |
| 轴 | `zram_compress.incompressible_ms_per_mb` | float ≥ 0 | 不可压缩页「尝试压缩」耗时系数 h |
| 轴 | `zram_compress.decompress_ms_per_mb` | float ≥ 0 | 可压缩页解压系数 d |
| 轴 | `zram_compress.copy_ms_per_mb` | float ≥ 0 | 不可压缩页拷贝系数 k |
| cost_benefit 轴参数 | `zram_compress_order / zram_compress_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_decompress_ms_per_mb / zram_compress_copy_ms_per_mb` | 序列 | 接在 `swap_in_heat.fault_rate` 之后按此顺序追加（`order` 最外、`copy` 最快）；空序列报 `<名> 不能为空` |
| 行指标 | `CostBenefitRow.zram_compress_ms` | float | `summary()["zram_compress_ms"]`：非线性压缩耗时合计（含反压换出）；未设 `base.zram_compress` 恒 0.0 |
| 行指标 | `CostBenefitRow.zram_decompress_ms` | float | `summary()["zram_decompress_ms"]`：换入解压 + 拷贝耗时合计 |
| 行快照 | `zram_compress_order / zram_compress_compress_ms_per_mb / zram_compress_incompressible_ms_per_mb / zram_compress_decompress_ms_per_mb / zram_compress_copy_ms_per_mb` | str / float | 未扫该轴取 `base.zram_compress` 的字段值，`base.zram_compress is None` 取 `ZramCompressConfig()` 默认值 `"adj"` / 0.0 × 4 |

常量与校验：
- `lmkd_whatif.ZRAM_COMPRESS_FIELDS`（= `dataclasses.fields(ZramCompressConfig)` 的 5 个名字）与前缀 `zram_compress.`；
  未知字段报 `未知的 ZramCompressConfig 字段: zram_compress.xxx`，不带点的裸名字 `zram_compress` 落进
  `无法识别的轴名 ... zram_compress.<字段>`；与 `swap_cost.compress_ms_per_mb` / `backpressure.compress_ms_per_mb` /
  `swap_in.decompress_ms_per_mb` 这些形似名字互不干扰（按前缀各自归属）；
- `make_config` / `run_grid` 要求 `base.zram_compress` 非 None，否则抛
  `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`（在 `processes_factory` 之前）；
  有 base 时 `make_config` 用 frozen `replace` 只改指定字段、`base.zram_compress` 不变；
- 非法取值由 `MemorySimulator` 构造时经 `validate_zram_compress_config` 校验后被包成
  `参数组合 {...} 非法: order 必须是 'adj' 或 'cost' 之一` / `... 非法: compress_ms_per_mb 不能为负`；
- `cost_benefit`：`OPTIONAL_AXES` 9 → **14** 项（末尾 5 个 zram 轴），`find` 可选关键字 14 个，`COST_METRICS` 6 → **8** 项
  （末尾 `zram_compress_ms / zram_decompress_ms`），`CostBenefitReport` 5 个轴元组字段与 `run_cost_benefit_scan` 5 个
  可选参数一一对应。

**走查 AD（what-if 网格：`zram_compress.order × zram_compress.compress_ms_per_mb`，无 psi）**

底座：`mem_total_kb=20_000`、`zram_limit_kb=2_000`、`compress_ratio=3.0`、`low=500`、`min=300`、`reclaim_adj_threshold=900`，`zram_compress=ZramCompressConfig(5.12, 10.24, 5.12, 0.512, order="adj")`；
进程 costly（pid 100、adj 950、c=0.5、anon 600）与 cheap（pid 101、adj 900、c=1.0、anon 600）；`free_kb=500`、`steps=[(0, 100)]`。
轨迹：alloc 100 → free 400 < low 500 → kswapd `_swap_out(500)`，need = 100：
- `order="adj"`：costly 先（adj 950）→ `r_eff = 1.5`、`x = ceil(100×1.5/0.5) = 300`、`orig_capacity = int(2000×1.5) = 3000`、
  `cost = int(300/1.5) = 200` → free 500、swapped 300、zram 200；
- `order="cost"`：每净释放 kB 代价 cheap 0.0075 < costly 0.0225（b=5.12）/ cheap 0.0 < costly 0.015（b=0）→ cheap 先：
  `r_eff = 3.0`、`x = ceil(100×3/2) = 150`、`cost = 50` → free 500、swapped 150、zram 50。

| order | compress_ms_per_mb | swapped_kb | zram_used / peak | zram_compress_ms | free_kb |
| --- | --- | --- | --- | --- | --- |
| adj | 0.0 | 300 | 200 | 1.5 | 500 |
| adj | 5.12 | 300 | 200 | 2.25 | 500 |
| cost | 0.0 | 150 | 50 | 0.0 | 500 |
| cost | 5.12 | 150 | 50 | 0.75 | 500 |

四点的 `min_free_kb` 恒 500、`kswapd_steps` 恒 1、`kills` 恒 0、`zram_decompress_ms` 恒 0.0。查询层：
`marginal("zram_compress.order", "swapped_kb") == {"adj": 300.0, "cost": 150.0}`、
`marginal("zram_compress.compress_ms_per_mb", "zram_compress_ms") == {0.0: 0.75, 5.12: 1.5}`、
`pivot` 四格 `1.5 / 2.25 / 0.0 / 0.75`；`best("zram_compress_ms")` 是 `("cost", 0.0)`，`minimize=False` 是 `("adj", 5.12)`；
`pareto(("zram_compress_ms", "swapped_kb"))` 只剩 p3（0.0, 150 支配其余三点），`maximize=("swapped_kb",)` 得
`[p1, p3]`；`score({"zram_compress_ms": 1.0})` → 0.0 / 0.333333 / 0.666667 / 1.0（p3、p4、p1、p2），
`score({"zram_compress_ms": 1.0, "swapped_kb": 1.0})` → `p3 0.0 / p4 0.333333 / p1 1.666667 / p2 2.0`。

**走查 AD 单轴 `incompressible_ms_per_mb`（0.0 / 10.24，base：order=adj、b=5.12）**

`compress_ms = (0.5×300×5.12 + 0.5×300×h)/1024` → h=0.0 时 0.75、h=10.24 时 2.25；账本完全不动
（swapped 300、zram 200、free 500、kills 0）——只有 c < 1 的进程换出时才花「尝试压缩」那笔钱。

**走查 AE（`zram_compress.decompress_ms_per_mb × zram_compress.copy_ms_per_mb`，走查 AB 单进程 + swap_in）**

底座：单进程 pid 100、adj 900、anon 900、c=0.5；`swap_in=SwapInConfig(page_kb=4, fault_kb_per_step=100,
decompress_ms_per_mb=0.0, cost_some_per_mb=0.0)`；`free_kb=400`；`steps=[(0, 0), (1_000, 0)]`；轴
`decompress_ms_per_mb ∈ {0.0, 5.12}` × `copy_ms_per_mb ∈ {0.0, 0.512}`。四点账本与 7.19 走查 AB 逐字段一致：
步 1 kswapd 换出 300（zram 200、compress 2.25）→ 步 2 换入 100（c=66、free 466、pages 25）→ 再换出 102
（cost 68、compress 0.765），汇总 `swapped_kb=402 / zram_used_kb=202 / zram_compress_ms=3.015 / swap_in_kb=100 /
swap_in_pages=25 / min_free_kb=500 / kswapd_steps=2 / kills=0`（系数只改耗时、不改决策）。解压 + 拷贝耗时
`(c·kb·d + (1−c)·kb·k)/1024`（kb=100、c=0.5）：`(0, 0) → 0.0`、`(0, 0.512) → 0.025`、`(5.12, 0) → 0.25`、
`(5.12, 0.512) → 0.275`；`marginal(decompress) = {0.0: 0.0125, 5.12: 0.2625}`、
`marginal(copy) = {0.0: 0.125, 0.512: 0.15}`。

**走查 AF（cost_benefit 内置 zram 轴：`zram_compress_order × zram_compress_compress_ms_per_mb`）**

底座：psi `some_gain_kswapd=8.0 / some_gain_direct=15.0 / full_gain_direct=0.0 / full_after_consecutive_direct=2 /
decay_factor=0.5 / relief_factor=0.4`、反压 `some_threshold=100.0 / full_threshold=100.0 / target_margin_kb=0`、
`swap_cost=SwapCostConfig(0.0, 0.0, scope="all")`、`zram_compress` 基准系数（order adj）；进程 costly / cheap；
`free_kb=500`、`steps=[(0, 100)]`、`some_thresholds=(100.0,)`、`swap_cost_some_per_mb=(0.0,)`。
每行：kswapd 后 psi some = 8.0（< 100 不触发反压；free 500 ≥ min 300 不杀）→ `peak_some=8.0`、`kills=0`；
`swap_cost` 系数全 0 → 线性口径 `compress_ms` 恒 0.0，只有非线性口径 `zram_compress_ms` 有值。
4 行 `zram_compress_ms = [1.5, 2.25, 0.0, 0.75]`、`swapped_kb = [300, 300, 150, 150]`、
`zram_peak_kb = [200, 200, 50, 50]`；快照 `zram_compress_order = [adj, adj, cost, cost]`、
`zram_compress_compress_ms_per_mb = [0.0, 5.12, 0.0, 5.12]`，未扫轴取 base（h=10.24 / d=5.12 / k=0.512），
`swap_in_*` 与热度字段取默认（4 / 0 / 0.0 / 0.0 / 0.5 / 0.5，`swap_in_heat_peak=0.0`）。`report.zram_compress_order
== ("adj", "cost")`、`report.zram_compress_compress_ms_per_mb == (0.0, 5.12)`、其余三个轴元组为 `()`。
`find(100.0, 0.0, zram_compress_order="cost", zram_compress_compress_ms_per_mb=5.12)` 定位第 4 行；只给 order 报
`匹配到 2 个点` 并提示补全（含 `zram_compress_compress_ms_per_mb`）；给全集但无匹配 `KeyError`。
默认 `pareto()` 四行同向量 → `[rows[0]]`；`pareto(("zram_compress_ms", "swapped_kb"))` → `[rows[2]]`；
`maximize=("swapped_kb",)` → `[rows[0], rows[2]]`；`score` 与走查 AD 的 `zram_compress_ms` 相同（0.0 / 0.333333 /
0.666667 / 1.0）；`score({"zram_compress_order": 1.0})` 与 `pareto(("zram_compress_order",))` 报 `不是数值`。

**走查 AG（cost_benefit 三轴 `order × compress × incompressible`，8 点）**

轴顺序 `backpressure.some_threshold → swap_cost.swap_cost_some_per_mb → zram_compress.order →
zram_compress.compress_ms_per_mb → zram_compress.incompressible_ms_per_mb`（incompressible 最快）：
`swapped_kb = [300, 300, 300, 300, 300, 150, 300, 150]`、`zram_used_kb = [200, 200, 200, 200, 200, 50, 200, 50]`、
`zram_compress_ms = [0.0, 1.5, 0.75, 2.25, 0.0, 0.0, 0.75, 0.75]`、`zram_decompress_ms = [0.0]×8`、
`psi_peak_some_avg10 = [8.0]×8`。cost 块四点的差别正是「同价回退」的教学点（每净释放 kB 代价 =
`(c·b + (1−c)·h) / (1024·c·(1−1/R))`，R=3）：
- `(cost, 0.0, 0.0)`：b = h = 0 → 两进程代价都是 0.0 → 同价回退 `(-adj, pid)` → 先换 costly（adj 950）→
  swapped 300 / zram 200、compress 0.0；
- `(cost, 0.0, 10.24)`：cheap 代价 0.0 < costly `(0.5×10.24)/(1024×0.5×(1−1/3)) = 0.015` → 先换 cheap → swapped 150、compress 0.0；
- `(cost, 5.12, 0.0)`：**h = 0 时代价退化成 `b/(1024·(1−1/R)) = 0.0075`，与 c 无关** → costly 0.5×5.12/(1024×0.5×2/3) = 0.0075
  == cheap 5.12/(1024×1×2/3) = 0.0075 → 同价回退 `(-adj, pid)` → 先换 costly → swapped 300 / zram 200、
  compress `(0.5×300×5.12 + 0)/1024 = 0.75`（与先换 cheap 的 150×5.12/1024 = 0.75 同值）；
- `(cost, 5.12, 10.24)`：cheap 0.0075 < costly `(0.5×5.12 + 0.5×10.24)/(1024×0.5×2/3) = 0.0225` → 先换 cheap
  （c=1.0 全是可压缩页 → h 不起作用，x=150、cost=50）→ swapped 150 / zram 50、compress 0.75。
也就是「h=0 时代价对 c 退化 → cost 序全列回退成 adj 序、swapped 300」，代价函数必须给出稳定的二级排序 `(-adj, pid)`，
否则同一个 `order="cost"` 会在不同系数下换出不同进程、网格结果不可复现。
交叉表 `pivot_n(["zram_compress.order", "zram_compress.incompressible_ms_per_mb"], "zram_compress_ms") =
{("adj", 0.0): 0.375, ("adj", 10.24): 1.875, ("cost", 0.0): 0.375, ("cost", 10.24): 0.375}`（每格是另两轴平均）；
`pareto(("zram_compress_ms", "swapped_kb"))` 只剩 `rows[5]`（cost, b=0.0, h=10.24）——`(0.0, 150)` 同时支配其余 7 点
（含 `(cost, 0.0, 0.0)` 与 `(cost, 5.12, 0.0)` 的 swapped 300、以及 `(adj, …)` 的 `(…, 300)`）。

**未扫 zram 轴的快照回退**

- `base.zram_compress is None`（进程只能 c=1.0）：单进程 anon 600、adj 900、free 500、alloc 100 → kswapd need=100 →
  `x=150`、`cost=50` → swapped 150、zram 50、peak_some 8.0；行快照取默认 `"adj"` / 0.0 × 4，
  `zram_compress_ms = zram_decompress_ms = 0.0`，`report` 的 5 个轴元组全 `()`；
- `base.zram_compress = ZramCompressConfig(order="cost", 5.12, 10.24, 5.12, 0.512)` 但不扫 zram 轴：快照取 base 值，
  `zram_compress_ms = 150×5.12/1024 = 0.75`、`zram_decompress_ms = 0.0`（没有 swap_in），swapped 150、zram 50；
  `report.zram_compress_order == ()`（本轮没扫轴）；`find(100.0, 0.0, zram_compress_order="cost")` 可按快照定位这一行。

**微基准 `bench_zram_compress_axes.py`（ci.yml 微基准 19 → 20 个脚本）**

- `zram_compress_axis_grid`（预算 `ZRAM_AXIS_GRID_BUDGET_MS = 3000.0`）：200 轮 × 走查 AD 4 点，逐轮断言
  `swapped_kb = [300, 300, 150, 150]`、`zram_used_kb = zram_peak_kb = [200, 200, 50, 50]`、
  `zram_compress_ms = [1.5, 2.25, 0.0, 0.75]`、`zram_decompress_ms = [0.0]×4`、`min_free_kb = [500]×4`、`kills = [0]×4`；
  累计换出 `900×200 = 180 000 kB`、压缩 `4.5×200 = 900.0 ms`；
- `zram_compress_cost_benefit`（预算 `ZRAM_COST_BENEFIT_BUDGET_MS = 4000.0`）：100 轮 × 走查 AF 4 行，逐轮断言行指标
  （`zram_compress_ms / swapped_kb / zram_peak_kb / peak_some / compress_ms / kills`）与 5 个轴快照、`report` 轴元组；
  累计 `4.5×100` 与 `900×100`；结尾输出 `BENCH ZRAM_COMPRESS_AXES ALL PASS`。

**测试**

新增 `code/python/tests/test_zram_compress_axes.py` 12 例：字段集合 / 归一 1 例、未知轴 1 例、前提与 `make_config`
1 例、非法值包装 1 例、走查 AD 网格（含 `marginal / pivot / best / pareto / score / find`）1 例、走查 AD 单轴 1 例、
走查 AE 4 点 1 例、cost_benefit 常量与默认值 1 例、扫描参数校验 1 例、走查 AF 4 行 + `find / pareto / score` 1 例、
走查 AG 8 点 1 例、未扫回退 1 例。并改 3 处旧断言：`tests/test_cost_benefit_swap_in_axes.py` 的 `OPTIONAL_AXES`
（9 → 14 项）、`tests/test_swapin_heat_whatif.py` 的 `OPTIONAL_AXES[-2:]`（改为 `[7:9]`，另加末尾 5 项断言）、
`tests/test_swap_in_axes.py` 的 `COST_METRICS`（6 → 8 项）。

**边界与教学简化（本节）**：
- 轴只扫「配置对象」的 5 个字段；`compressibility` 是进程属性（`SimProcess.compressibility`），不是配置轴——
  要扫它得在 `processes_factory` 里按场景造进程；
- `zram_compress_ms / zram_decompress_ms` 与 `compress_ms / swap_in_ms` 是两套口径（非线性 vs 线性），同一场景同时设
  `swap_cost` 与 `zram_compress` 时两者各自累计、互不覆盖；
- 压缩 CPU 对 PSI 的反馈（some 抬升）仍未由 `zram_compress` 产生——`swap_cost.swap_cost_some_per_mb` 只管线性口径的换出代价；
- `zram_compress_order` 是 str 快照字段，不能作为 `pareto / score` 的数值指标（报 `指标 ... 不是数值`）；
- 非线性系数仍是「可压缩 / 不可压缩」两档线性混合，未做真机标定。

### 7.21 闭合 7.20 缺口：zram 非线性压缩 CPU 代价反馈成 PSI some（走查 BD~BI）

7.20 节边界第 3 条写明「压缩 CPU 对 PSI 的反馈（some 抬升）仍未由 `zram_compress` 产生——`swap_cost.swap_cost_some_per_mb` 只管线性口径」。7.19 已经能把非线性压缩耗时算成 `zram_compress_ms`，但它只进账本、不进 PSI：换出再慢，`some` 也不动，`psi_backpressure` 与 `decide_kill_level` 两条下游路径都看不到压缩 CPU 的压力。本节补上这条边：`ZramCompressConfig.some_per_compress_ms` 把本步非线性压缩耗时折成 some avg10 增量，经 `PsiDynamics.add_some` 叠加，让「换出 → 压缩耗时 → some 抬升 → 反压 / psi_critical kill」成为可回放的反馈环。

**对象与口径**

| 对象 | 口径 |
| --- | --- |
| `ZramCompressConfig.some_per_compress_ms: float = 0.0` | 每 1 ms 非线性压缩耗时折算出的 some avg10 增量；写在 `order` 之后（位置参数兼容旧构造）；`validate_zram_compress_config` 只要求「不能为负」（NaN 同样拦） |
| `ZramCompressModel.cost_some(compress_ms)` | `compress_ms <= 0` 或系数 `<= 0` → `0.0`；否则 `round(compress_ms × 系数, 3)` |
| 构造前提（`reclaim_sim._validate_config`） | 系数 `> 0` 且 `psi is None` → `ValueError("zram_compress.some_per_compress_ms > 0 需要同时启用 psi（压缩代价的 some 增量经 PsiDynamics.add_some 叠加）")`；系数 0 不要求 psi |
| 叠加时点（`step()`） | `psi.observe` → 换出代价 → 换入代价之后、策略 `decide` / `decide_kill_level` 之前：不改本步反压判定（反压判定在本步 `observe` 之后、代价叠加之前就已做出），但进入本步 `psi_level`、策略输入与下一步 `observe` 起点 |
| 本步耗时口径 | 本步 `zram_compress_ms`（常规换出 + 反压换出的合计，7.19 口径）；换入侧的 `zram_decompress_ms` 不反馈（按 `SwapInConfig.cost_some_per_mb` 线性口径独立记账） |
| 记账 | `StepResult.zram_compress_cost_some`（`summary()` 同名累计键，round 3）；系数 0 / 未设 `zram_compress` / 无 psi / 本步没换出 → **不调用 `add_some`**（不刷峰值） |
| what-if | `lmkd_whatif.ZRAM_COMPRESS_FIELDS = frozenset(f.name for f in fields(ZramCompressConfig))` 自动多出第 6 个字段 → `zram_compress.some_per_compress_ms` 轴（`normalize_axis` / `make_config` 自动生效，不用手改字段清单）；`cost_benefit` / `memcg_cost_benefit` 本轮不动（第 15 轴会动 `OPTIONAL_AXES` / `COST_METRICS` 精确断言，留给后续轮） |

**叠加顺序（`step()` 里的位置）**

```text
psi_some = psi.observe(action)            # kswapd +2.0 / direct +15.0 / ok 衰减 …
psi_some = psi.add_some(swap_cost_some)   # 7.10 线性换出代价
psi_some = psi.add_some(swap_in_some)     # 7.13 换入代价
if zram_compress is not None and psi is not None and zram_compress_ms > 0:
    zc = zram_compress.cost_some(zram_compress_ms)   # round(ms × 系数, 3)
    if zc > 0:
        psi_some = psi.add_some(zc)                   # 7.21 非线性压缩代价
psi_level = decide_kill_level(free_kb, mem_total_kb, psi_some, psi_full_avg10=psi_full)
```

为什么放在 `observe` 之后：`add_some` 只做「累加 + 刷新峰值 + `some_max` 封顶」，不新开 `observe` 的 full 衰减 / direct 连续计数那一套；为什么放在反压判定之后：反压按本步 `observe` 的 some 决定换出量，压缩耗时是「换出完才知道」的代价，所以本轮让它影响本步 `psi_level`（走查 BF 直接 `critical`）与下一步的 `observe` 起点（走查 BH 第二步被第一步的反馈推过反压阈值），而不是回头改本步反压。

**走查 BD（单进程 c=0.5 + 默认 PSI + 系数 4.0，`steps=[(0, 0), (1_000, 0)]`）**

底座同 7.19 走查 AB，再开 `psi=PsiDynamicsConfig()`、`zram_compress.some_per_compress_ms=4.0`：

- 步 1：kswapd 换出 300（zram 200、free 500）→ `zram_compress_ms = 2.25` → `cost_some = round(2.25×4, 3) = 9.0`；`observe(kswapd)` 得 some 2.0 → `add_some(9.0)` → **11.0**；`psi_level = "medium"`（free 500 / 20 000 = 0.025 ≤ 0.05 → MEDIUM，some 11 只到 LOW，取高）、`psi_triggered=False`、`kills=()`；
- 步 2：换入 100（25 页、解压 0.275）→ free 466 → kswapd 再换出 102（zram 202、free 500）→ `zram_compress_ms = 0.765` → `cost_some = round(0.765×4, 3) = 3.06`；`observe` 11.0 + 2.0 = 13.0 → `add_some(3.06)` → **16.06**；
- 汇总：`zram_compress_ms=3.015 / zram_compress_cost_some=12.06 / psi_some_avg10=16.06 / psi_peak_some_avg10=16.06 / psi_full_avg10=0.0 / swapped_kb=402 / zram_used_kb=202 / swap_in_kb=100 / min_free_kb=500 / kswapd_steps=2 / kills=0`；
- 对照系数 0 基线：账本逐字段一致（402 / 202 / 3.015 / 100 / 25 页 / 500），只有 PSI 不同：some 2.0 → 4.0、峰值 4.0；**峰值抬升 12.06 == 累计代价**（代价叠加在当步 some 上并刷新峰值，最后一步就是峰值）。

**走查 BE（同底座 c=1.0 全可压缩，系数 4.0）**

- 步 1：换出 150（zram 50、free 500）→ compress 0.75 → cost 3.0；some 2.0 + 3.0 = **5.0**；
- 步 2：换入 100（解压 0.5）→ free 433 → 再换出 101（free 501、zram 50）→ compress 0.505 → cost 2.02；`observe` 7.0 → **9.02**；
- 汇总 `zram_compress_ms=1.255 / zram_compress_cost_some=5.02 / psi_peak_some_avg10=9.02 / swapped_kb=251 / zram_used_kb=50 / kills=0`；
- 非线性对照：c=0.5（走查 BD）与 c=1.0 的压缩耗时（3.015 / 1.255）与 some 代价（12.06 / 5.02）比值都是约 **2.4**，而换出量是 402 vs 251（多 151）——半不可压缩页让同一个分配压力既多换出、又多花 CPU、还多抬 some。

**走查 BF（系数 32.0、`mem_total_kb=4_000`、1 步：some 顶过 psi_critical 触发 kill）**

- `free=500 / 4 000 = 0.125 > 0.10` → 比例不定级，等级全看 some；
- 步 1：kswapd 换出 300（zram 200、free 500）→ compress 2.25 → `cost_some = round(2.25×32, 3) = 72.0`；`observe` 2.0 → `add_some(72.0)` → **74.0 ≥ psi_critical=70** → `psi_level="critical"`、`psi_triggered=True`；
- 旧路径 `while free < min or (psi_triggered and first_attempt)` 拿到一次尝试：杀唯一进程（adj 900）→ `freed = anon 600 + zram 200 = 800` → free **1 300**、zram 0，`KillEvent(ts_ms=0, pid=100, name="com.example.mid", oom_score_adj=900, freed_kb=800, reason="psi_critical")`；`relieve()` → some `round(74×0.4, 3) = 29.6`；
- 汇总 `kills=1 / psi_kills=1 / psi_triggered_steps=1 / psi_peak_some_avg10=74.0（峰值保留）/ psi_some_avg10=29.6 / zram_compress_cost_some=72.0 / zram_used_kb=0 / swapped_kb=300 / min_free_kb=1_300 / killed_names=["com.example.mid"]`；
- 系数 0 对照：some 2.0 < 10、比例 0.125 无等级 → `psi_level="none"`、`psi_triggered=False`、不杀（free 500、zram 200、峰值 2.0）。**同一个内存场景，唯一区别是压缩 CPU 系数，杀 / 不杀就分岔了**。

**走查 BG（`zram_compress.some_per_compress_ms` what-if 轴的升级阶梯，`mem_total_kb=4_000`，5 点）**

轴取值 `(0.0, 4.0, 16.0, 17.0, 32.0)`，单步 `[(0, 0)]`、`free_kb=400`：

| 系数 k | 步 1 compress | cost_some | some（observe 2.0 + 代价） | 等级（some 阈值 10 / 40 / 70） | kills |
| --- | --- | --- | --- | --- | --- |
| 0.0 | 2.25 | 0.0 | 2.0 | none | 0 |
| 4.0 | 2.25 | 9.0 | 11.0 | low | 0 |
| 16.0 | 2.25 | 36.0 | 38.0 | low | 0 |
| 17.0 | 2.25 | 38.25 | 40.25 | medium | 0 |
| 32.0 | 2.25 | 72.0 | 74.0 → relieve 29.6 | critical | 1 |

- 账本与系数无关：`swapped_kb=[300]×5`、`zram_used_kb=[200, 200, 200, 200, 0]`、`zram_compress_ms=[2.25]×5`、`min_free_kb=[500, 500, 500, 500, 1_300]`；
- `zram_compress_cost_some=[0.0, 9.0, 36.0, 38.25, 72.0]`、`psi_peak_some_avg10=[2.0, 11.0, 38.0, 40.25, 74.0]`、`psi_some_avg10=[2.0, 11.0, 38.0, 40.25, 29.6]`、`kills=[0, 0, 0, 0, 1]`、`[p.kill_steps for p in grid.points] == [(), (), (), (), (1,)]`；
- `marginal("zram_compress.some_per_compress_ms", "zram_compress_cost_some")` 就是逐点线性取值 `{0.0: 0.0, 4.0: 9.0, 16.0: 36.0, 17.0: 38.25, 32.0: 72.0}`；`make_config(base, {"zram_compress.some_per_compress_ms": 17.0})` 只改这一个字段（compress / incompressible 仍是 base 的 5.12 / 10.24），`base` 不变（仍是 0.0）。

**走查 BH（反馈把下一步推过反压阈值：`psi_backpressure` 再多换出 300）**

BD 底座 + `psi_backpressure=PsiBackpressureConfig(some_threshold=10.0, full_threshold=100.0, target_margin_kb=100)`、k=4.0：

- 步 1：`observe` 时 some 只有 2.0 < 10.0 → 判过不反压 → `backpressure=False`；本步代价 9.0 只把 some 抬到 11.0；
- 步 2：换入 100 → free 466 → kswapd 换出 102 → free 500 → `observe` 11.0 + 2.0 = 13.0 ≥ 10.0 且 free < 600 → **反压**再换出 300（free 600、zram 402）→ 本步 `zram_compress_ms = 0.765 + 2.25 = 3.015` → `cost_some = round(3.015×4, 3) = 12.06` → some **25.06**；`backpressure=True / backpressure_swapped_kb=300 / backpressure_compress_ms=0.0`（线性反压系数未设，反压耗时只走非线性口径）；
- 汇总：`swapped_kb=702 / zram_used_kb=402 / zram_peak_kb=402 / backpressure_steps=1 / zram_compress_ms=5.265 / zram_compress_cost_some=21.06 / psi_some_avg10=psi_peak_some_avg10=25.06 / min_free_kb=500 / kills=0`（步 1 末 free 500 低于步 2 末 600，全步最小值仍是 500）；
- 系数 0 对照：some 只到 4.0 < 10.0 → 反压永不触发 → swapped 402 / zram 202 / `backpressure_steps=0` / some 峰值 4.0 / min_free 500。**反馈把「永不触发」变成了「触发一次反压」**。

**走查 BI（线性 `swap_cost` 与非线性 zram 两套换出代价叠加）**

BD 底座 + `swap_cost=SwapCostConfig(swap_cost_some_per_mb=2.0, compress_ms_per_mb=5.12, scope="all")`、k=4.0：

- 步 1：线性 300 kB → `swap_compress_ms = round(300×5.12/1024, 3) = 1.5`、`swap_cost_some = round(300×2/1024, 3) = 0.586` → some `2.0 + 0.586 = 2.586`；再叠加非线性 `2.25 → 9.0` → some **11.586**；
- 步 2：换入 100 → kswapd 换出 102 → 线性 `0.51 / 0.199` → `observe` 13.586 + 0.199 = 13.785 → 非线性 `0.765 → 3.06` → some **16.845**；
- 汇总：`swap_compress_ms=2.01 / swap_cost_some=0.785 / zram_compress_ms=3.015 / zram_compress_cost_some=12.06 / psi_peak_some_avg10=16.845 / kills=0 / swapped_kb=402 / zram_used_kb=202`；
- 两套口径互不覆盖、各自累计后在同一步叠加：只开线性（k=0）时 some 峰值 `4.0 + 0.785 = 4.785`、`zram_compress_cost_some=0.0`；同系数 5.12 ms/MB 下非线性（3.015 ms）比线性（2.01 ms）更贵——不可压缩页的 `h=10.24` 让压缩耗时随 c 下降放大。

**校验与回归（不改旧行为）**

- `some_per_compress_ms ∈ {-0.1, NaN}` → `ValueError("some_per_compress_ms 不能为负")`（构造 `ZramCompressModel` 与 `validate_zram_compress_config` 同样拦）；
- 系数 > 0 且 `psi=None` → 构造 `MemorySimulator` 报 `zram_compress.some_per_compress_ms > 0 需要同时启用 psi（压缩代价的 some 增量经 PsiDynamics.add_some 叠加）`；
- 系数 0 且 `psi=None` → 构造成功，两步 `zram_compress_cost_some` 与 summary 恒 0.0，账本（402 / 3.015 / 202）与 7.19 走查 AB 一致：默认值不改旧行为；
- 开了 psi + 系数 4.0 但本步 ok（free 600、没有换出）→ 不调用 `add_some`：`action="ok" / zram_compress_ms=0.0 / zram_compress_cost_some=0.0 / psi_some_avg10=0.0 / psi_peak_some_avg10=0.0`；
- `run_grid` 非法取值：`参数组合 {zram_compress.some_per_compress_ms=-1.0} 非法: some_per_compress_ms 不能为负`（`__cause__` 为原 ValueError）；缺 psi 的 base + 轴 4.0 → `参数组合 {zram_compress.some_per_compress_ms=4.0} 非法: zram_compress.some_per_compress_ms > 0 需要同时启用 psi ...`；
- `ZRAM_COMPRESS_FIELDS` 5 → 6（`fields()` 自动推导，多 `some_per_compress_ms`）：`tests/test_zram_compress_axes.py` 的字段集合 / normalize 循环断言同步加字段；`tests/test_reclaim_sim.py` 的精确 `summary()` 断言加 `zram_compress_cost_some=0.0`。

**微基准 `bench_zram_compress_some.py`（ci.yml 微基准 23 → 24 个脚本）**

- `zram_some_cost_helper`（预算 `ZRAM_SOME_HELPER_BUDGET_MS = 2000.0`）：2000 轮 × 64 进程 `cost_some(compress_ms(300, c))`（k=4.0，c = `(1.0, 0.75, 0.5)[i % 3]`）：1.5→6.0（22 个）、1.875→7.5（21 个）、2.25→9.0（21 个）→ 每轮 `478.5`、累计 `957 000`（`abs(acc − 478.5×2000) < 1e-3`）；
- `zram_some_feedback_sim`（预算 `ZRAM_SOME_FEEDBACK_SIM_BUDGET_MS = 2500.0`）：200 轮 × 走查 BD 2 步，逐轮断言两步 `cost 9.0 / 3.06`、some `11.0 / 16.06` 与汇总 `cost_some=12.06 / psi_peak=16.06`，累计换出 `402×200`、代价 `12.06×200`（round 3）、末态 some `16.06×200`；
- `zram_some_escalation_scan`（预算 `ZRAM_SOME_ESCALATION_SCAN_BUDGET_MS = 3000.0`）：100 轮 × 走查 BG 5 点，逐轮断言 `cost_some / psi_peak / psi_some / kills / kill_steps`，累计代价 `155.25×100`、kills `1×100`；
- `zram_some_backpressure_sim`（预算 `ZRAM_SOME_BACKPRESSURE_SIM_BUDGET_MS = 2500.0`）：200 轮 × 走查 BH 2 步，逐轮断言反压步与 some 25.06，累计换出 `702×200`、代价 `21.06×200`；实测耗时见 `tests-reports/` 当轮报告。

**测试**

新增 `code/python/tests/test_zram_compress_some_feedback.py` 8 例：纯折算与校验 1 例、走查 BD 1 例、走查 BE 1 例、走查 BF 1 例、走查 BG 1 例、走查 BH 1 例、走查 BI 1 例、psi 前提 / 系数 0 回归 / ok 步 / `run_grid` 报错包装 1 例；并改 2 处旧断言：`tests/test_zram_compress_axes.py` 的字段集合 5 → 6（加 `some_per_compress_ms` 与 normalize 循环）、`tests/test_reclaim_sim.py` 的精确 `summary()` 字典加 `zram_compress_cost_some=0.0`。

**边界与教学简化（本节）**：

- 系数是**线性标量**：`some 增量 = round(压缩耗时 × k, 3)`，不分进程、不分页、也不随 c 变化（真机里压缩 CPU 的 stall 贡献与负载 / 调度延迟相关，非线性在 k 之外没有建模）；一步 `add_some` 只叠加（刷新峰值、`some_max=100` 封顶），不产生 full、不改 direct 连续计数；
- 只在本步 `zram_compress_ms > 0` 时反馈（常规换出 + 反压换出的合计）：`swap_in` 的解压耗时仍走 `SwapInConfig.cost_some_per_mb` 线性口径，`zram_decompress_ms` 不进 some（留给后续轮）；
- 反馈时点在反压判定**之后**、策略 `decide` / `decide_kill_level` 之前：不改本步反压（BH 里体现为「第 2 步才触发」），但会进本步 `psi_level`（BF 直接 `critical` 触发杀进程）；
- `cost_benefit` 的 `zram_compress.some_per_compress_ms` 轴与 `zram_compress_cost_some` 行指标已在第 7.22 节补齐（`OPTIONAL_AXES` 15 项、`COST_METRICS` 9 项）；`memcg_cost_benefit`（组内账本）未加该轴（组内 `compress_ms` 本就是线性系数口径，非线性 zram 只接在整机 `reclaim_sim` 上）；
- 没有 zram 写回、也不模拟并发压缩队列；「压缩 CPU 压力」只用 some 体现，不折算成吞吐 / CPU 利用率，系数仍需真机样本标定。

### 7.22 闭合 7.21 遗留：`cost_benefit` 第 15 轴 `zram_compress.some_per_compress_ms` 与行指标 `zram_compress_cost_some`（走查 BJ~BM）

7.20 节把 5 个 zram 非线性压缩轴内置进 `cost_benefit`，7.21 节又给 `zram_compress` 加了「压缩 CPU 代价 → PSI some」的反馈系数，但当时只接在 `lmkd_whatif` 的 `zram_compress.*` 轴写法里，7.21 节边界明确写着「`cost_benefit` / `memcg_cost_benefit` 未加 `zram_compress.some_per_compress_ms` 轴」。这直接造成一个**看表看不到代价**的盲区：在代价-收益表里把 zram 系数调大，`peak_some` 会变，可 `CostBenefitRow` 里没有任何字段告诉你为什么变（`COST_METRICS` 只有耗时 `zram_compress_ms`，没有它折出来的 some 增量）。本节把这条轴和对应指标补进 `cost_benefit`：

**对象与口径**

| 对象 | 口径 |
| --- | --- |
| `ZRAM_COMPRESS_SOME_AXIS = "zram_compress.some_per_compress_ms"` | 第 6 个 zram 压缩轴名（`OPTIONAL_AXES` 末尾追加 `"zram_compress_some_per_compress_ms"`，14 → **15 项**） |
| `run_cost_benefit_scan(..., zram_compress_some_per_compress_ms=None, ...)` | 默认 `None` = 不扫（行字段快照取 `base.zram_compress.some_per_compress_ms`，`base.zram_compress is None` 取 `ZramCompressConfig()` 默认 0.0）；传入后接在 `zram_compress.copy_ms_per_mb` 之后作为**最内层**轴；空序列报 `zram_compress_some_per_compress_ms 不能为空` |
| 轴写法与前提 | 复用 7.21 节已自动出现的 `lmkd_whatif` `zram_compress.*` 写法：`base.zram_compress is None` → `run_grid` 抛 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`；负值 / NaN → `参数组合 {...} 非法: some_per_compress_ms 不能为负` |
| `CostBenefitRow.zram_compress_cost_some: float = 0.0` | 行指标 = `summary()["zram_compress_cost_some"]`（7.21 节口径：本回放压缩耗时折成 some 的累计增量），追加进 `COST_METRICS`（8 → **9 项**，排在 `zram_decompress_ms` 之后） |
| `CostBenefitRow.zram_compress_some_per_compress_ms: float = 0.0` | 第 6 个 zram 轴快照（未扫取 base / 默认 0.0）；`CostBenefitReport.zram_compress_some_per_compress_ms: Tuple[float, ...] = ()` 记录本次传入的取值序列；`find(..., zram_compress_some_per_compress_ms=...)` 新增关键字（15 个可选轴） |
| 未设 `base.zram_compress` / 系数 0 | 新指标恒 0.0（`summary()` 的 `zram_compress_cost_some` 本就是 0.0，系数 0 时 `cost_some` 恒 0 且不调用 `add_some`）——旧扫描逐字段零回归 |

为什么新轴接在 zram 块**最内层**（在 `copy_ms_per_mb` 之后）：`run_grid` 的笛卡尔积把越靠后的轴转得越快（最内层），行顺序就是 `axis_names` 的字典序；把 some 系数放在最后，和 7.20 节里 `order → compress → incompressible → decompress → copy` 的「从换出策略到耗时系数」顺序一致：外轴决定「花多少时间」，内轴决定「这些时间折成多少 some」（走查 BM 的 2×2 表就是这个读法）。

**走查 BJ（走查 BG 5 点经 `cost_benefit` 回放：k ∈ (0.0, 4.0, 16.0, 17.0, 32.0)、mem_total 4 000、1 步、free 400、`some_thresholds=(100.0,)`、`swap_cost_some_per_mb=(0.0,)`）**

底座同 7.21 走查 BG（`c=0.5`、默认 PSI、`zram_compress` 四耗时系数 5.12 / 10.24 / 5.12 / 0.512），额外补上 `cost_benefit` 要求的 `psi_backpressure`（阈值 100.0 / 100.0、余量 0 → 永不触发反压）与 `swap_cost`（两系数 0.0，使行里的 `compress_ms` 恒 0.0）：

- 5 行 `zram_compress_cost_some = [0.0, 9.0, 36.0, 38.25, 72.0]`、`peak_some = [2.0, 11.0, 38.0, 40.25, 74.0]`、`kills = [0, 0, 0, 0, 1]`、`zram_used_kb = [200, 200, 200, 200, 0]`、`zram_peak_kb = [200]×5`、`swapped_kb = [300]×5`、`zram_compress_ms = [2.25]×5`、`min_free_kb = [500, 500, 500, 500, 1 300]`；
- 每点 `psi_some_avg10 = [2.0, 11.0, 38.0, 40.25, 29.6]`（k=32 被 `psi_critical` 杀掉唯一进程后 `relieve ×0.4` 得 29.6）；
- 其余字段与系数无关：`some_threshold=100.0`、`swap_cost_some_per_mb=0.0`、`reclaimed_file_kb=0`、`backpressure_swapped_kb=0`、`backpressure_steps=0`、`compress_ms=0.0`、`backpressure_compress_ms=0.0`、`zram_decompress_ms=0.0`、`target_margin_kb=0`、`zram_limit_kb=2 000`、`compress_ratio=3.0`；未扫的 5 个 zram 轴快照取 base（`"adj"` / 5.12 / 10.24 / 5.12 / 0.512）；未启用 `swap_in` / 热度模式时换入侧与热度侧全取默认（`swap_in_kb=0 / pages=0 / ms=0.0 / cost_some=0.0 / steps=0 / page_kb=4 / fault_kb_per_step=0 / decompress_ms_per_mb=0.0 / cost_some_per_mb=0.0 / heat_peak=0.0 / heat_decay=0.5 / heat_fault_rate=0.5`）；
- `report.zram_compress_some_per_compress_ms == (0.0, 4.0, 16.0, 17.0, 32.0)`，其余 14 个可选轴元组为 `()`；两次扫描 `report == report`。

**走查 BK（走查 BD 两步骤经 `cost_benefit` 回放：k ∈ (0.0, 4.0, 17.0)、mem_total 20 000、`swap_in` 预算 100、`steps=[(0, 0), (1_000, 0)]`）**

- 步 1 换出 300 → compress 2.25 → 代价 `round(2.25k, 3)`：k=4 → 9.0、k=17 → 38.25；步 2 换入 100（解压 0.275）→ kswapd 再换出 102（compress 0.765 → 代价 `round(0.765k, 3)`：3.06 / 13.005）→ `observe`（前值 + 2.0）后再叠加；
- 3 行 `zram_compress_cost_some = [0.0, 12.06, 51.255]`、`peak_some = [4.0, 16.06, 55.255]`（k=0 / 4 即走查 BD；k=17：40.25 → 42.25 + 13.005 = 55.255，只到 `medium` 不触发杀进程）；
- 账本与系数无关：每行 `swapped_kb=402 / zram_used_kb=202 / zram_peak_kb=202 / zram_compress_ms=3.015 / zram_decompress_ms=0.275 / swap_in_kb=100 / swap_in_pages=25 / swap_in_steps=1 / swap_in_ms=0.0 / swap_in_cost_some=0.0 / kills=0 / backpressure_steps=0`，`min_free_kb=[500, 500, 500]`。

**走查 BL（走查 BH 反压回路经 `cost_benefit` 回放：`some_threshold=10.0`、`full_threshold=100.0`、余量 100、k ∈ (0.0, 4.0)）**

- k=4（走查 BH）：步 1 `observe` 2.0 < 10 不反压 → 代价 9.0 抬到 11.0；步 2 `observe` 13.0 ≥ 10 → 反压再换出 300 → 本步 compress 3.015 → 代价 12.06 → some 25.06。行：`peak_some=25.06 / swapped_kb=702 / backpressure_swapped_kb=300 / backpressure_steps=1 / zram_used_kb=402 / zram_peak_kb=402 / zram_compress_ms=5.265 / zram_decompress_ms=0.275 / zram_compress_cost_some=21.06 / compress_ms=0.0 / backpressure_compress_ms=0.0 / target_margin_kb=100 / swap_in_kb=100 / swap_in_pages=25 / swap_in_steps=1 / kills=0`；
- k=0 对照：`peak_some=4.0 / swapped_kb=402 / backpressure_swapped_kb=0 / backpressure_steps=0 / zram_used_kb=202 / zram_peak_kb=202 / zram_compress_ms=3.015 / zram_compress_cost_some=0.0`（反压永不触发）；
- 表格：`min_free_kb=[500, 500]`、`backpressure_steps=[0, 1]`、`zram_compress_cost_some=[0.0, 21.06]`。

**假收益陷阱：`pareto(("zram_compress_cost_some", "zram_used_kb"))` 为什么留下了 k=32**

走查 BJ 报告上：

| 查询 | 结果 | 读法 |
| --- | --- | --- |
| `pareto()`（默认 `peak_some, backpressure_compress_ms, kills`） | `[rows[0]]` | k=0（2.0 / 0.0 / 0）支配全部 |
| `pareto(("zram_compress_cost_some", "zram_used_kb"))` | `[rows[0], rows[4]]` | k=32 的 zram 占用是 **0**（`psi_critical` 杀掉唯一进程把 zram 清了），在「zram 越少越好」口径下反而「更优」——这是 kill 换来的假收益 |
| `pareto(("zram_compress_cost_some", "kills"))` | `[rows[0]]` | 把 `kills` 加进指标后假收益消失（k=0 的 (0.0, 0) 支配全部） |
| `score({"zram_compress_cost_some": 1.0})` | `[0.0, 0.125, 0.5, 0.53125, 1.0]` | min–max（min 0.0 / max 72.0）：0 / 9 / 36 / 38.25 / 72 归一化 |
| `score({"zram_compress_cost_some": 1.0, "kills": 1.0})` | 末位 `2.0` | k=32 = 1.0 + 1.0；前四行不变 |
| `score({"zram_compress_cost_some": 1.0}, maximize=("zram_compress_cost_some",))` | `[0.0, 0.46875, 0.5, 0.875, 1.0]` | 反向后按系数从大到小（k=32 → k=0） |
| `score({"zram_compress_some_per_compress_ms": 1.0})` | `[0.0, 0.125, 0.5, 0.53125, 1.0]` | 轴快照本身就是数值指标（可当「调参量 → 代价」单调性的检查） |

`find`：`find(100.0, 0.0, zram_compress_some_per_compress_ms=k)` 对 5 个取值逐一定位；与其它 zram 轴快照组合（如 `zram_compress_order="adj", zram_compress_compress_ms_per_mb=5.12`）仍唯一；只给两轴 → `ValueError` 提示 `匹配到 5 个点，请补全其余轴` 且列表含 `zram_compress_some_per_compress_ms`；取未扫到的值（如 1.0）→ `KeyError`。

**未扫该轴的快照回退**

- `base.zram_compress is None`：行快照 `zram_compress_some_per_compress_ms=0.0`、指标 `zram_compress_cost_some=0.0`、两耗时键 0.0；c=1.0 一步（free 400 → kswapd need 100 → 换出 150、zram 50、free 500）`swapped_kb=150 / zram_used_kb=50 / zram_peak_kb=50 / peak_some=2.0 / kills=0`；`report.zram_compress_some_per_compress_ms == ()`；
- `base.zram_compress.some_per_compress_ms = 4.0` 但本轮不扫该轴：行快照取 base（**4.0**），c=1.0 一步换出 150 → compress `150×5.12/1024 = 0.75` → 代价 `3.0` → `peak_some = 2.0 + 3.0 = 5.0`；`find(100.0, 0.0, zram_compress_some_per_compress_ms=4.0)` 能按行快照定位这一行。

**走查 BM（`zram_compress.compress_ms_per_mb ∈ (0.0, 5.12)` × `zram_compress.some_per_compress_ms ∈ (0.0, 4.0)` 2×2，mem_total 4 000、1 步、free 400）**

`axis_names = ("backpressure.some_threshold", "swap_cost.swap_cost_some_per_mb", "zram_compress.compress_ms_per_mb", "zram_compress.some_per_compress_ms")`，4 行按 (b, k) 字典序 = (0,0) / (0,4) / (5.12,0) / (5.12,4)：

- c=0.5 换出 300（150 可压缩 + 150 不可压缩，`h=10.24` 取 base）：`compress_ms = (150×b + 150×10.24)/1024` → b=0.0 时 **1.5**、b=5.12 时 **2.25**（与 k 无关，两列各重复一次）；
- 代价 `round(compress × k, 3)` → `[0.0, 6.0, 0.0, 9.0]`；`peak_some = 2.0 + 代价` → `[2.0, 8.0, 2.0, 11.0]`（8.0 < psi_low 10、11.0 → low，均不触发杀进程）；
- 每行账本一致：`swapped_kb=300 / zram_used_kb=200 / zram_peak_kb=200 / kills=0 / zram_decompress_ms=0.0 / zram_compress_order="adj"`；
- `pivot_n(["zram_compress.compress_ms_per_mb", "zram_compress.some_per_compress_ms"], "zram_compress_cost_some") == {(0.0, 0.0): 0.0, (0.0, 4.0): 6.0, (5.12, 0.0): 0.0, (5.12, 4.0): 9.0}`；
- `marginal("zram_compress.some_per_compress_ms", "zram_compress_cost_some") == {0.0: 0.0, 4.0: 7.5}`（对 b 取均值：(0.0+0.0)/2 = 0.0、(6.0+9.0)/2 = 7.5）；`marginal("zram_compress.compress_ms_per_mb", "zram_compress_cost_some") == {0.0: 3.0, 5.12: 4.5}`（对 k 取均值：(0.0+6.0)/2 = 3.0、(0.0+9.0)/2 = 4.5）；
- `find(100.0, 0.0, zram_compress_compress_ms_per_mb=5.12, zram_compress_some_per_compress_ms=4.0)` → `rows[3]`；
- 帕累托：`pareto(("zram_compress_cost_some", "zram_compress_ms")) == [rows[0]]`（都越小越好：0.0 / 1.5 支配全部）；`maximize=("zram_compress_ms",)` 时 `[rows[2]]`（b=5.12、k=0：代价仍 0.0 而耗时最大 2.25 被当成「收益」——又一个「指标方向选错会把纯代价看成收益」的例子）。

**校验与回归（不改旧行为）**

- `zram_compress_some_per_compress_ms=()` → `ValueError("zram_compress_some_per_compress_ms 不能为空")`；
- `base.zram_compress is None` + 传入轴 → `run_grid` 抛 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`；
- 取值 `-1.0` → `参数组合 {backpressure.some_threshold=100.0, swap_cost.swap_cost_some_per_mb=0.0, zram_compress.some_per_compress_ms=-1.0} 非法: some_per_compress_ms 不能为负`（`__cause__` 为 `ValueError`）；
- 缺 `psi` 的 base：`cost_benefit` 静态要求 `base.psi_backpressure` 与 `base.swap_cost` 非 None，而这两者在 `reclaim_sim._validate_config` 里本身就要求 `psi` → 构造期先报 `非法: psi_backpressure 需要同时启用 psi（...）`；zram 反馈系数的 `> 0 需要同时启用 psi` 前提与之同源（在 `lmkd_whatif.run_grid` 下单独可达，见 7.21 节测试）；
- 旧精确断言同步（共 4 处）：`tests/test_cost_benefit_swap_in_axes.py` 的 `OPTIONAL_AXES` 14 → 15 项；`tests/test_swapin_heat_whatif.py` 的 `OPTIONAL_AXES[-5:]` → `[-6:]`（zram 块 5 → 6 项）；`tests/test_swap_in_axes.py` 的 `COST_METRICS` 8 → 9 项；`tests/test_zram_compress_axes.py` 的 `OPTIONAL_AXES` 拼接块 / `len == 15` / `COST_METRICS` 9 项 / 行默认值加 `zram_compress_cost_some == 0.0` 与 `zram_compress_some_per_compress_ms == 0.0`；另顺手订正 7.21 节自查清单里走查 BH 的 `min_free_kb=600` 笔误 → **500**。

**微基准 `bench_cost_benefit_zram_some.py`（ci.yml 微基准 24 → 25 个脚本）**

- `cb_zram_some_scan_bj`（预算 `CB_ZRAM_SOME_SCAN_BUDGET_MS = 4000.0`）：60 轮 × 走查 BJ 5 点 `cost_benefit` 扫描，逐轮断言 `axis_names` / `zram_compress_cost_some` / `peak_some` / `kills` / `zram_used_kb` 与行字段 `cost_some` / `order`，累计代价 `155.25×60 = 9 315.0`、kills `1×60 = 60`；
- `cb_zram_some_two_axis_bm`（预算 `CB_ZRAM_SOME_TWO_AXIS_BUDGET_MS = 3000.0`）：100 轮 × 走查 BM 2×2 扫描 + `pivot_n` + 两条 `marginal`，逐轮断言 `zram_compress_ms [1.5, 1.5, 2.25, 2.25]`、代价 `[0.0, 6.0, 0.0, 9.0]`、峰值 `[2.0, 8.0, 2.0, 11.0]`、`marginal(some) {0.0: 0.0, 4.0: 7.5}`、`marginal(compress) {0.0: 3.0, 5.12: 4.5}`，累计代价 `15.0×100 = 1 500.0`；
- `cb_zram_some_query`（预算 `CB_ZRAM_SOME_QUERY_BUDGET_MS = 2500.0`）：复用一次走查 BJ 报告，5000 轮 `find(新轴快照)` + `pareto((cost_some, zram_used_kb))` + `score({cost_some: 1.0, kills: 1.0})`，逐轮断言命中的行是 `rows[i % 5]`、前沿 `[rows[0], rows[4]]`、`scored[0]/[3]/[4]` 得分 0.0 / 0.53125 / 2.0，累计得分 `2.0×5000 = 10 000.0`；实测耗时见 `tests-reports/` 当轮报告。

**测试**

新增 `code/python/tests/test_cost_benefit_zram_some_axis.py` 8 例：常量与行默认值 1 例、校验（空序列 / 缺 `base.zram_compress` / 负值包装 / 缺 psi 被更早前提拦住）1 例、走查 BJ 1 例、走查 BK 1 例、走查 BL 1 例、`find / pareto / score` 1 例、未扫快照回退 1 例、走查 BM 2×2 1 例；并改 4 个旧测试文件的精确断言（见上）。

**边界与教学简化（本节）**

- 只补了整机 `cost_benefit`，`memcg_cost_benefit` / `memcg_global_cost_benefit` 未加（组内账本的换出代价本就是线性系数 `compress_ms_per_mb / swap_cost_some_per_mb`，非线性 zram 只接在 `reclaim_sim` 上）；
- 指标只记累计 some 增量，不记「因代价而多发生的反压换出」归因（BL 里 `swapped_kb 702` 与 k=0 的 402 之差只能在 `backpressure_swapped_kb` 里看到，行里没有「副产品换出」字段）；
- 行字段 `zram_compress_cost_some` 是回放**末态累计值**（`summary()` 口径），不是峰值时的瞬时值；`peak_some` 与它一起看才能读出「峰值抬升 == 累计代价」的关系（仅当 peak 落在最后一步时，如 BJ / BK）；
- 系数仍是教学线性标量，没有真机标定；反压判定仍在本步 `observe` 之后、代价叠加之前（7.21 节边界不变）。

## 8. 与真实内核 / LMKD 的差距

1. **kswapd 是异步的**：模型里 kswapd 步把空闲补到 low 是"瞬时完成"，现实里回收速度跟不上
   分配速度时就会掉到 min 并触发 direct reclaim（PSI some/full 上升）；
2. **PSI 才是 LMKD 的主触发**：真实 lmkd 看 `/proc/pressure/memory` 的 some/full stall 和
   `MemAvailable`，不是"空闲 < min"直接杀；`lmkd.py` 的 `decide_kill_level` 已单独建模这部分；
3. **换出有代价**：模型只算"压缩后占用"，不算 CPU 压缩耗时、zram 换入（swap-in）与 zram 写回；
   换出的压缩耗时与 some 抬升已由第 7.9 节的反压代价系数（`compress_ms_per_mb` / `swap_cost_some_per_mb`，默认 0.0 = 不计）
   与第 7.10 节的换出代价模型（`SimConfig.swap_cost`，`scope="all"` 把常规水位换出与反压换出一起计费，
   `scope="backpressure"` 等价旧口径）建模，但仍是线性系数；**zram 换入**已由第 7.13 节（`SimConfig.swap_in` +
   `swapin.py`：账本回退、解压耗时 `swap_in_ms`、pswpin 页数、some 反馈成环）建模，并在第 7.14 节接入 what-if 轴
   （`swap_in.*` 4 字段）与代价-收益行（`CostBenefitRow.swap_in_*` 5 字段）、第 7.16 节内置进整机
   `run_cost_benefit_scan` 的 4 个可选轴（`swap_in_page_kb / swap_in_fault_kb_per_step /
   swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`）、第 7.17 节进一步把固定预算换成按访问热度的
   事件驱动换入率（`SimConfig.swap_in_heat` + `step(..., accesses=[(pid, kb)])`，漏桶热度 `decay` + 访问密度，
   每进程换入 `min(orig_backed, accessed_kb, floor(orig_backed × fault_rate × heat))`，第 7.18 节再把访问事件流接入 what-if 与代价-收益预设：`reclaim_sim.run()` 支持 `(ts_ms, alloc_kb, accesses)` 三元组 steps，`lmkd_whatif` 新增 `swap_in_heat.decay / fault_rate` 轴、`cost_benefit` 新增 `swap_in_heat_decay / swap_in_heat_fault_rate` 可选轴与 `CostBenefitRow.swap_in_heat_peak / swap_in_heat_decay / swap_in_heat_fault_rate`，走查 Z / AA 可回放 4 点网格与 pareto / score 对账）；第 7.19 节再把线性压缩 / 解压耗时换成按进程可压缩性区分的非线性模型（`zram_compress.py` + `SimProcess.compressibility` + `SimConfig.zram_compress`：等效压缩比 `r_eff(c) = R / (R − c·(R − 1))`、换出压缩耗时 `zram_compress_ms`、换入解压 + 拷贝耗时 `zram_decompress_ms`、`order="cost"` 按每净释放 kB 压缩代价 `cost_per_freed_kb(c)` 选换出对象——走查 AB / AC），第 7.20 节再把 `zram_compress.*` 接成 what-if 第八种轴（5 字段）并内置进 `cost_benefit` 的 5 个可选轴与 `COST_METRICS` 的 `zram_compress_ms / zram_decompress_ms`（走查 AD / AE / AF / AG），但仍是「可压缩 / 不可压缩」两档系数按进程级单标量 c 线性混合，不是 per-page 实测曲线；zram 写回仍不计；
   per-cgroup（每个 App 的 `memory.high` / `memory.max` / `memory.low` / `memory.pressure`）已由独立模块 `memcg.py` 建模
   （knowledge/04 第 4.2 节：组内回收 + 组内 OOM + 按组 PSI，走查 M / N），且「整机水位 × cgroup 限额」的联动已在
   `memcg_global.py`（knowledge/04 第 4.8 节，走查 AH~AN：组内结算 → 整机水位判定 → 遵守各组 `memory.low` 的跨组全局回收
   （文件页 → 匿名页换出两段阶梯，共用同一共享 zram）→ 整机 PSI / `under_min_kb`）里建模；但 `reclaim_sim.MemorySimulator`
   本身仍不读 cgroup（固定 `memcg` 之外仍是整机一条线：LMKD / refault / 反压 / 换入都不看 per-cgroup 限额），
   两层联动只存在于 `memcg_global.MemcgGlobalLink` 之内；
   文件页被回收后的**工作集回读**（`workingset_refault`）已由第 7.6 节（`SimConfig.refault` + `refault.py`）建模，
   并在第 7.7 节通过 `lmkd_thrashing_source="refault"` 回接成 `LmkdStrategy` 的 thrashing 门槛（默认仍是 `pgscan` 口径）；
4. **文件页回收不挑进程**：内核回收 page cache 是全局 LRU，不按进程 adj 排序，
   但 Android 场景下 cached 进程的文件页占比最高，模型用 adj 排序近似；
5. **kill 之后不一定恢复**：模型假设杀完立刻释放全部内存，现实里还有 munmap、释放延迟、
   socket / shared memory 等复杂账本；
6. **PSI 动态是线性近似**：真实内核按 10s/60s/300s 窗口做指数衰减并区分任务 stall 时长，
   模型只有 some/full 两个标量、每步固定增量 + 固定衰减系数，只能表达方向不能标定数值；
   真实 lmkd 的 `ro.lmk.upgrade_pressure / downgrade_pressure`、thrashing 限速、swap 余量、
   按等级 adj 阈值已由第 7.3 节策略模式（`LmkdStrategy`）覆盖，但策略模式的 vmstat 计数是教学
   构造（direct 步 `scan = steal + alloc_kb`）；`ro.lmk.pressure_after_kill_min_score`、
   `ro.lmk.swap_compression_ratio`、`ro.lmk.lowmem_min_oom_score`、`ro.lmk.use_minfree_levels`、
   `ro.lmk.direct_reclaim_threshold_ms` 已在 `LmkdStrategy`（knowledge/02 4.5 节）与第 7.5 节的
   仿真运行时输入里建模；`workingset_refault` 已在 `refault.py`（knowledge/02 4.6 节）与第 7.6 节的
   `SimConfig.refault` 里按 lmkd 窗口口径建模（`pgscan/pgsteal` 口径仍保留在 `LmkdStrategy` 内，默认 `thrashing_source="pgscan"`；第 7.7 节可切到 `"refault"` 作为策略门槛）。
7. **PSI 反压回收也是简化**：模型只在 some/full 达固定阈值时按"low + 固定 margin"提前回收 cached/frozen 页，
   不算压缩 CPU 耗时与 per-cgroup PSI（`memory.pressure`）和 memcg 级回收（per-cgroup PSI 与 memcg 级回收已在独立模块 `memcg.py` 里建模，见 knowledge/04 第 4.2 节，per-cgroup 限额（`memory.high` / `memory.max` / 共享 zram 上限 / 压缩比）的参数 what-if 扫描已由 `memcg_whatif.py` 覆盖，见 knowledge/04 第 4.3 节走查 O / P，cgroup 侧的换出代价账本（`MemcgConfig.compress_ms_per_mb` / `swap_cost_some_per_mb`：每次组内 `_reclaim` 把换出量折成 `compress_ms` 与经 `add_some` 叠加的 `swap_cost_some`，进 `MemcgGroupStep` / `summary()` / 扁平化 `compress_ms_total · swap_cost_some_total`；走查 R：900 kB 换出 = 4.5 ms + 2.25 点，some 峰值 60.0 → 62.25）与限额代价-收益预设扫描 `memcg_cost_benefit.run_memcg_cost_benefit_scan`（走查 Q 12 点 `high_kb × zram_limit_kb × compress_ms_per_mb`，`pareto / score` 委托 `whatif_query.py`）已由 `memcg_cost_benefit.py` 覆盖，见 knowledge/04 第 4.4 节；`memory.oom.group` 整组 OOM 击杀也已建模（`MemcgGroupConfig.oom_group` 默认 False、`group.<组名>.oom_group` what-if bool 轴，`oom_kills` 按被杀进程数 / `oom_group_kills` 按整组杀触发次数，走查 S / T 见 knowledge/04 第 4.5 节）；cgroup 侧换入（zram swap-in）也已建模（`MemcgConfig.swap_in_kb_per_group_per_step` 每组每步换入预算 + `swap_in_decompress_ms_per_mb` / `swap_in_cost_some_per_mb` 换入代价系数，发生换入的组视同收到 charge 做限额检查 → 「换入 → 超 high → 又被换出」组内抖动，走查 U / V 与 `memcg.swap_in_*` what-if 三轴见 knowledge/04 第 4.6 节），但都还没接进 `reclaim_sim` 的整机回放）；内核的 `watermark_boost` 是
   动态抬升水位，模型用固定 `target_margin_kb` 近似；反压多换出的缓存进程匿名页与被回读的文件页
   （第 7.6 节）之间的交叉影响也尚未做联合 what-if。多参数联合 what-if 已由第 7.8 节的 `lmkd_whatif.run_grid`
   覆盖（`lmkd.*` / `ro.lmk.*` × `backpressure.*` 的笛卡尔积 + `marginal` / `pivot`），但仍只是教学模型上的方向性结论；
   反压换出的压缩 CPU 耗时与 some 抬升已由第 7.9 节的可选代价系数（`compress_ms_per_mb` / `swap_cost_some_per_mb`，
   默认 0.0）建模，且第 7.10 节通过 `SimConfig.swap_cost`（`SwapCostConfig`，`scope="all"` / `"backpressure"`）把代价推广到全部换出，
   并给出 `some_threshold × swap_cost_some_per_mb` 的代价-收益联合扫描预设（`cost_benefit.run_cost_benefit_scan` + 帕累托前沿），
   但代价仍只是线性近似、`swap_cost.scope` 也只改计费不改回收节奏；
   `SimConfig` 自身的标量数值字段（`compress_ratio` / `zram_limit_kb` / `low_watermark_kb` 等 11 个）已由第 7.11 节的 `sim.*` 轴纳入联合扫描（`pivot3` 三轴交叉表 + `score` 多指标 min–max 加权评分）；第 7.12 节进一步把 `backpressure.target_margin_kb` / `sim.zram_limit_kb` / `sim.compress_ratio` 三个轴接进代价-收益预设网格（5 轴），`CostBenefitRow` 补 `zram_peak_kb / zram_used_kb` 并新增 `CostBenefitReport.score`；第 7.13 节补上 zram **换入**（`SimConfig.swap_in` / `swapin.py`：换入 200 又把同批页换出 200、解压耗时与 some 反馈把压力推满触发 `psi_critical`），换出-换入反馈成环的数值已可回放，但换入缺页率仍是固定预算（`fault_kb_per_step`）而非按访问概率生成（第 7.17 节已补上按访问热度的换入率 `swapin_heat.py` / `SimConfig.swap_in_heat`：事件驱动换入、热度漏桶衰减与三上限取最小，走查 M / N 可回放换入量随访问热度变化与 PSI 下的换入-换出抖动）；第 7.14 节把 `swap_in.*` 4 个字段接成 what-if 第六种轴（走查 K：8 点网格 `fault × decompress × cost_some`，fault=0 四点退回旧基线 15.0、fault=200 四点 `swapped_kb=900 / swap_in_kb=400 / swap_in_ms=2.0`、`decompress` 只进耗时不入 some）并为 `CostBenefitRow` 补 `swap_in_kb / swap_in_pages / swap_in_ms / swap_in_cost_some / swap_in_steps`（`COST_METRICS` 追加 `swap_in_ms / swap_in_cost_some`；走查 L：换入 200 把第 2 步从 kswapd 打成 direct，`peak_some` 25.93 → 33.418、`swapped_kb` 1 200 → 1 400、`swap_in_ms=1.0`）；第 7.16 节把 4 个 `swap_in.*` 轴内置进整机 `cost_benefit.run_cost_benefit_scan`（网格 A `fault × cost_some` 4 点：`fault=0` 退回走查 I p3 旧基线 25.93、`fault=200` 为走查 L 33.418、`cost_some=2.56` 抬到 33.918；网格 B `page_kb × decompress`：页数 50 / 13、耗时 0.0 / 1.0；`CostBenefitRow` 另存 4 个轴快照字段、`find` 支持 4 个新可选轴并抽出 `OPTIONAL_AXES` 提示，见 knowledge/12 7.16 节）；第 7.18 节把访问事件流接进两端（`run()` 三元组 steps 透传 `accesses`；`lmkd_whatif` 新增 `swap_in_heat.*` 轴、`cost_benefit` 新增 `swap_in_heat_decay / swap_in_heat_fault_rate` 两轴与 `swap_in_heat_peak` 行字段，`OPTIONAL_AXES` 9 项、`find` 9 个可选关键字；走查 Z 4 点 `swap_in_kb=[215, 412, 262, 450]`、走查 AA 默认 `pareto()` 去重剩 `[rows[0]]`、`maximize=("swap_in_kb",)` 四行全前沿、`score` 最大化解四点并列 1.0）；第 7.15 节把两个 what-if 结果
（`lmkd_whatif.WhatIfResult` / `memcg_whatif.MemcgWhatIfResult`）同构的查询方法抽成公共模块 `whatif_query.py`
（`find / values / best / marginal / pivot / pivot3 / pivot_n / pareto / score / rows`，报错文案与边界一处定义），新增
通用 N 轴交叉表 `pivot_n`（1 轴 == `marginal`、2 轴 == `pivot`、3 轴 == `pivot3`）并给 `lmkd_whatif.WhatIfResult`
补齐 `pareto`；整机侧 `cost_benefit.CostBenefitReport` 的 `pareto / score` 也已迁入公共层并给 `pareto` 补上
`maximize=()`（7.15 补记），但网格仍须事先回放（`max_points=256`）。

## 9. 面试问答

1. **为什么最后要同时看水位和 PSI？**
   水位驱动内核回收（kswapd/direct reclaim），PSI 把回收造成的 stall 暴露出来；
   direct reclaim 是同步发生在分配线程上的，哪怕 free 很高，只要 PSI 高就说明有线程在等内存。
2. **zram 压缩比从 2.0 提到 3.0，同场景下 LMKD 杀进程会怎么变？**
   同样 zram 上限能装下的原始页从 `limit×2` 变 `limit×3`，换出能兜住更多压力，
   杀进程更晚/更少；但压缩 CPU 开销和 refault 风险上升，需要用 lab03 的 A/B 验证。
3. **`kill_timeout` 调大有什么风险？**
   压力持续时两次 kill 之间空闲一直在 min 以下，分配线程持续 direct reclaim → 卡顿/ANR，
   极端情况触发内核 OOM killer（按 `oom_score_adj` 杀，可能连带杀到不想杀的进程）。
4. **为什么 `select_victim` 要先杀 adj 最大，再看 rss？**
   先保住用户可感知进程；同 adj 下杀 rss 最大的回收收益最高，能一次让空闲回到水位之上，
   减少连续 kill 次数（也减少 kill 抖动）。
5. **为什么模型里 full 要"连续 direct reclaim"才累积，而 some 一步就涨？**
   some 统计"至少一个任务被 stall"，一次同步回收只会 stall 分配线程自己；
   full 统计"所有非 idle 任务都被 stall"，只有回收持续发生、kswapd 也顶不住时才会出现，
   lmkd 的 critical 通知（complete stall）正对应这种情况。
6. **杀进程后为什么要把 PSI 打折？不打折会怎样？**
   真机上 kill 掉一个进程会立刻释放内存、stall 消失，lmkd 要等压力再次累积才会下一次 kill；
   模型里用 `relieve()` 的 `relief_factor` 折扣 + 清零连续 direct 计数来近似这个过程。
   不打折的话 PSI 一直停在 critical，每步都会尝试杀一个进程，变成"一紧张就杀光缓存"。
7. **`SimConfig.psi` 的 PSI 触发路径和 `SimConfig.lmkd` 策略模式有什么区别，什么时候用哪个？**
   前者是"空闲比例 + PSI 等级到 `psi_kill_level` 就杀一个"的粗粒度触发，适合只看"有 PSI 就会杀"
   的时序；后者把决策权交给 `LmkdStrategy`（MEDIUM 还要过 thrashing / swap 余量门槛、按等级
   取 `medium_adj / critical_adj`、`kill_timeout` 冷却、CRITICAL 跳过门槛），适合回答"调
   `thrashing_limit` / `medium_adj` / `kill_timeout` 后谁会被杀、早几轮被杀"这类参数敏感性问题。
   注意策略模式的等级只由 PSI stall 决定（不再看空闲比例），且不开 `psi` 时恒为 `no_pressure`。
8. **PSI 反压回收和基于水位的 kswapd 是什么关系？为什么要把空闲垫到 low 之上？**
   kswapd 只看空闲是否跌破 low：掉下去才回收、补回 low 就停，于是"分配 → 跌破 → 补回 → 再跌破"在 low
   附近锯齿，压力高时很容易连成 direct reclaim（同步回收 → some/full 继续累积 → lmkd 杀进程）。
   反压回收用 PSI 当提前量：压力已经起来但空闲还在 low 之上时就多换出一段（`low + target_margin_kb`），
   把下一次分配挡在 low 以上，连续 direct 计数被打断、full 起不来。走查 B 里它不改变总换出量（7200），
   只把 some 峰值从 18 压到 4；走查 C 里它用多 2000 kB 换出换来 0 次杀进程。代价是 zram 占用、压缩 CPU
   与潜在 refault，所以阈值不能盲目调低。
9. **为什么 `lowmem` / `direct_reclaim_stuck` 在策略模式仿真里曾经恒为 False？要怎么让它们可达？**
   `MemorySample` 的 `mem_available_kb / mem_total_kb / direct_reclaim_ms` 默认 0，仿真只填了 PSI、swap、
   pgscan/pgsteal → `available ≤ 2% total` 永远不成立、`direct_reclaim_ms ≥ 阈值` 也永远不成立。7.5 节接入后：
   `mem_available_kb = min(mem_total_kb, free + cached/frozen 剩余 file_kb)`（回收之后算）→ 只有回收资源耗尽
   （无文件页、zram 满/为 0）把可用内存打到 ≤ 2% 才触发 `lowmem`；`direct_reclaim_ms` 按
   `SimConfig.direct_reclaim_step_ms` 在连续 direct 步累加、非 direct 步清零 → 可达 `direct_reclaim_stuck`。
   默认 `direct_reclaim_step_ms=0` 时不模拟卡顿时长，保持旧基线数字不变。
10. **为什么 `direct_reclaim_stuck` 的仿真走查要用 `alloc=0` 的 direct 步？**
    模型里 direct 步的 vmstat 记 `scan = steal + alloc_kb`，只要 direct 步带了分配量，下一轮的
    `thrashing_pct` 就会被抬高（如 50% 或 20000%），可能先被 thrashing 门槛放行，干扰“卡死”这一个变量的隔离；
    `alloc=0` 时 `scan=steal`，thrashing 为 0，才能确认是 `direct_reclaim_stuck` 把 MEDIUM 的
    `reclaim_effective` 绕过去的。真机上同理：区分“回收一直没效果（thrashing/refault 高）”与“回收卡住很久
    （direct reclaim 卡顿）”，要看的是不同的指标。
11. **`workingset_refault` 口径的 thrashing 和 `pgscan/pgsteal` 口径差在哪？为什么仿真里回读会让 kswapd 变 direct reclaim？**
    lmkd 的 `ro.lmk.thrashing_limit` 语义是「被回收的 file cache 页又被回读的页数占 file cache 页数的百分比」
    （`thrashing = (workingset_refault − init) × 100 // (base_file_lru + 1) + prev_thrash_growth`，窗口重置 + kill 后清零），
    衡量的是工作集被反复踢出又拉回的“抖动”；`pgscan/pgsteal` 衡量的是扫描多少页才回收到一页，反映同步回收效率。
    仿真里文件页被回收后进入 `evicted_kb`，下一步若被回读就重新变回常驻文件页并消耗 free：总页数没变，但每步开头
    free 更低、回收量被放大（走查 A：`reclaimed_file_kb` 300 → 700，kswapd 2 → direct 2），这就是 thrashing 的放大效应。
12. **同一份仿真数据，为什么 `lmkd_thrashing_source` 选 `"pgscan"` 和 `"refault"` 会一个杀、一个不杀？**
    `pgscan/pgsteal` 口径看的是增量 `100×(scan−steal)/max(steal,1)`：kswapd 每次扫描都把页收回了（scan 与 steal 同步增长），
    它认为回收有效 → MEDIUM 下一直 `reclaim_effective`；refault 口径看的是「回收掉的 file cache 又被回读的比例」
    （`(workingset_refault − init)×100//(base_file_lru+1) + prev_thrash_growth`），回收—回读循环会让它一路涨过有效
    `thrashing_limit` → 放行 MEDIUM 杀进程。走查 C（7.7 节）：同一 7 步序列 pgscan 口径 `reclaim_effective ×7`、victim 存活；
    refault 口径第 7 步 121% > 100% 杀掉 victim（free 500 → 1300）。此外 refault 口径用的是**衰减后的有效阈值**
    （NONE 时每轮减 `thrashing_limit × decay%`，抖动命中加回基线），kill 后策略内部 `reset_after_kill` 重设窗口。
13. **为什么要做参数联合 what-if，而不是一次只改一个参数？`marginal` 和 `pivot` 的区别是什么？**
    单轴均值（`marginal`，主效应）会把交互效应平均掉：7.8 节走查 D 里 `thrashing_limit` 的 `marginal` 显示
    `{50.0: 0.5, 300.0: 0.0}`，单看像是“50 就会杀”，但交叉表 `pivot("backpressure.some_threshold", "lmkd.thrashing_limit", "kills")`
    显示只有 `(40.0, 50.0)` 这一格杀进程——反压阈值调到 6.0 后第 2 步从 direct 变成 kswapd（pgscan/pgsteal 同步 +350），
    thrashing 恒 0，`thrashing_limit=50` 也没有机会触发。所以调两个以上参数时要用 `run_grid` 扫笛卡尔积、用 `pivot`
    看交叉表，并配合 `first_kill_step` / `lmkd_reason_counts` 定位是哪条门槛先放行或拦截（无 kill 的 `first_kill_step` 是
    `None`，不能直接进 `marginal`）。
14. **反压回收为什么不是「免费午餐」？代价系数怎么影响结论？**
    反压把空闲提前垫到 `low + target_margin_kb`，换来更低的 some 峰值，但代价是三件事：多换出的匿名页占用 zram、
    zram 压缩消耗 CPU（`compress_ms_per_mb` 折算成 `backpressure_compress_ms`）、压缩/回收路径本身拖慢分配线程
    （`swap_cost_some_per_mb` 经 `PsiDynamics.add_some` 额外推高 some，刷新峰值）。走查 E 里 800 kB 反压换出在
    2.56 / 5.12 系数下把 some 峰值从 23.0 抬到 25.0、压缩耗时从 0 记到 4.0 ms，而换出账本（`swapped_kb` 1 200，
    其中反压 800）、
    `zram_used_kb` 600、`min_free_kb` 700）完全不变；系数足够大时（如总内存 4 000 kB、`swap_cost_some_per_mb=3.84`）
    代价能把 some 从 8.5 推到 10.0，`psi_level` 由 none 抬到 low。所以调反压阈值不能只看「some 被压到多低」，
    要把代价系数一起放进 `run_grid` 扫描（`backpressure.compress_ms_per_mb` / `backpressure.swap_cost_some_per_mb` 已是合法轴）。
15. **`scope="all"` 和 `scope="backpressure"` 差在哪？做反压调参时怎么看「代价-收益」？**
    `scope="backpressure"` 只对反压换出计代价（与 7.9 节的旧 `PsiBackpressureConfig` 两系数逐字段等价，仅用于对照）；
    `scope="all"` 把常规水位回收（kswapd / direct 的 `_swap_out`）也一起计费——在走查 F 里同一个 2 步场景，两者的
    `swapped_kb=1 200 / backpressure_swapped_kb=800 / zram_used_kb=600 / kills=0 / backpressure_compress_ms=4.0` 完全一致，
    但 `all` 多计了常规 400 kB 的压缩耗时（`swap_compress_ms` 4.0 → 6.0）与 some 增量（峰值 25.0 → 26.0）。
    做调参时用 `cost_benefit.run_cost_benefit_scan` 扫 `some_threshold × swap_cost_some_per_mb`（走查 G 2×2）：
    反压阈值 6.0 → 20.0 把 some 峰值均值从 24.5 压到 31.5 的另一面，是反压压缩耗时均值从 4.0 降到 2.0 ms；
    代价系数把峰值均值整体抬 +3.0（= 1 200 kB × 2.56/1024）；默认帕累托前沿只剩 `(6.0, 0.0)` 与 `(20.0, 0.0)`——
    同阈值下计代价点被无代价点支配，真正的权衡只在「低阈值高压缩耗时」和「高阈值低压缩耗时」之间。
    这和面试官想听的「调参要有代价-收益账本、不能只看 some 被压到多低」是同一件事。
16. **为什么要把 zram / 水位参数也做成 what-if 轴？`pivot3` 和 `score` 各解决什么问题？**
    只扫 lmkd / 反压 / 代价系数时 `zram_limit_kb`、`compress_ratio`、`low_watermark_kb` 只能手改 `base` 重跑；
    7.11 节的 `sim.*` 轴（由 `dataclasses.fields(SimConfig)` 推导的 11 个标量数值字段）把它们纳入同一个 `run_grid`。
    走查 H（`mem_total_kb=10_000`、anon 2 400、free 1 000、alloc 600 → kswapd）的 8 点网格说明要先判断瓶颈：
    `zram_limit_kb=20` 时 `int(20 × ratio)` 把换出量卡死在 40 kB（ratio 2）/ 80 kB（ratio 4），提高 `low_watermark_kb` 完全无效；
    `zram_limit_kb=1024` 时 ratio 4.0 比 2.0 少换出近一半原始页（134 vs 200、267 vs 400），因为净释放是 `1 − 1/ratio`。
    `pivot3` 就是在三轴网格里看这种「谁和谁的交互决定结果」的交叉表（两轴 `pivot` 只能容纳两维）；
    `score(weights, maximize=())` 则把多指标做 min–max 归一化后加权排名（越小越好，`maximize` 里的指标越大越好，返回按分数升序的
    `(point, score)`）——它适合粗筛候选点，但会丢掉「为什么」：`(2.0, 20, 500)` 在 `swapped_kb + zram_used_kb` 等权下排名第一，
    只是因为 zram 满导致只换出 40 kB（free 420 没回到 low），不代表配置更优；所以评分要配合 `pivot3` / `marginal` 解读，
    还要注意 `first_kill_step` 在无 kill 网格里是 `None`、不能进 `score`。
17. **调 zram 参数（容量上限 / 压缩比）和反压余量时，怎样把「代价-收益」账本合起来看？**
    7.12 节把 `backpressure.target_margin_kb`、`sim.zram_limit_kb`、`sim.compress_ratio` 三个轴接进
    `run_cost_benefit_scan`（最多 5 轴，`None` 不扫该轴保持向后兼容），`CostBenefitRow` 补上本点轴取值与
    `zram_peak_kb / zram_used_kb`，`CostBenefitReport` 新增多轴 `find` / `rows_by_zram_limit` / `score`。
    走查 I（`mem_total_kb=10_000`、`swap_cost_some_per_mb=2.5`、`compress_ms_per_mb=5.0`、`scope="all"`、
    轴 `sim.zram_limit_kb ∈ {300, 2 000}` × `sim.compress_ratio ∈ {2.0, 4.0}`）给出三点面试结论：
    ① 上限 300 在 ratio 2.0 时是硬瓶颈——第 1 步反压就把 zram 打满（250），第 2 步只换出 100，总换出 600 vs 1 200、
    `min_free_kb` 400 vs 700（余量变薄）；② ratio 4.0 时上限 300 与 2 000 完全等价（峰值 197 < 300）；
    ③ 默认帕累托前沿只剩 `(300, 2.0)`，把 `zram_peak_kb` 加入指标后变成 `[(300, 2.0), (300, 4.0)]`——
    代价低（1.953 ms）与 zram 占用低（197 kB）是真实权衡；`target_margin_kb=0` 时反压永不触发（正常回收补到 low 就停），
    两步全变 direct、`peak_some` 从 24.465 抬到 31.465（且 zram 上限 300 时第 2 步反压判定为真但换不出，
    `backpressure_steps=1`、`bp_swapped_kb=0`；上限 2 000 时 free 正好 500 = target，`backpressure_steps=0`）。
    回答时要强调：**先看瓶颈（容量还是压缩比），再谈代价-收益**。
18. **zram 换入（swap-in）为什么不是免费的？它和换出代价怎么成环？**
    7.13 节把「换出的匿名页被再次访问」建成 `SimConfig.swap_in`（`SwapInConfig`：`fault_kb_per_step` 每步换入预算、
    `decompress_ms_per_mb` 解压耗时、`cost_some_per_mb` some 增量、`page_kb` 折 pswpin 页数）。换入的账本与换出相反：
    恢复 `x` kB 原始匿名页只释放 `c = int(x / ratio)`（取完时 `c = zram_kb`）kB 压缩块，空闲净减 `x − c`，
    `swapped_kb` 回退、`zram_used_kb` 下降、`anon_kb` 增加；换入发生在 alloc 之后、水位判定之前，所以空闲本来在 low
    附近时，换入会把空闲打回 low 以下——走查 J 里换入 200 → free 500→400 → 本步 kswapd 又换出 200，`swapped_kb`
    累加到 900 而 `zram_used_kb` 始终 250（同一批页来回搬）；一次性全量换入 500 更把第 2 步打成 direct（free 250）。
    代价侧：解压耗时累计到 `swap_in_ms`、`cost_some_per_mb` 经 `add_some` 叠加 `swap_in_cost_some`（叠加在 observe /
    换出代价之后、策略 decide 之前，不改本步反压判定但进入本步 `psi_level`）；反馈成环把一个极端配置
    （`cost_some_per_mb=1024`、换入 300 → 300 封顶到 some_max 100）直接推到 CRITICAL → `psi_critical` 杀进程。
    面试要点：**只看换出侧会低估 some**——zram 容量小、压缩比低、换入-换出频繁（thrashing）时解压 CPU 与 stall
    同样会触发 LMKD；同时换入不是「回收收益」，它是把之前换出的收益退回去（`total_reclaimed_kb` 之类的账本必须把
    仍在 zram 里的 `swapped_kb` 扣掉，模型用 `swapped_kb` 回退来体现）。仍属差距的：换入率是固定预算不是访问概率、
    没有 zram 写回与 swap 文件、没有 per-cgroup PSI。
19. **调 zram 换入参数时怎么扫、怎么算代价？为什么 `fault=0` 的点和旧基线完全一样？**
    7.14 节给 `lmkd_whatif` 加了第六种轴 `swap_in.<SwapInConfig 字段>`（`page_kb / fault_kb_per_step /
    decompress_ms_per_mb / cost_some_per_mb`，要求 `base.swap_in` 非 None，非法取值由 `MemorySimulator` 校验后包成
    `参数组合 {...} 非法`），`WhatIfResult` 不用改——`summary()` 里的 5 个 swap-in 键本来就能进 `marginal / pivot3 /
    score`。走查 K（走查 J 底配置、3 步、8 点）里：`fault=0` 的四点不触发 `_swap_in`、`cost_some` 与 `decompress` 两个轴
    失效，`swapped_kb=500 / peak_some=15.0` 与旧基线逐字段一致；`fault=200` 的四点 `swapped_kb=900 / swap_in_kb=400 /
    swap_in_pages=100 / swap_in_steps=2`，`decompress=5.12` 只把 `swap_in_ms` 从 0.0 记到 2.0、不改 some；
    `cost_some=2.56` 每步 `add_some(0.5)` 把峰值从 31.0 抬到 32.0（`swap_in_cost_some=1.0`）。代价-收益侧
    （走查 L）把 5 个 swap-in 字段接进 `CostBenefitRow` 并把 `swap_in_ms / swap_in_cost_some` 加入 `COST_METRICS`：
    同一条 2 步序列，开换入后换入 200 kB 净吃 100 kB 空闲，把第 2 步从 kswapd（some +8）打成 direct（some +15）并多换出
    200 kB——`peak_some` 25.93 → 33.418、`swapped_kb` 1 200 → 1 400、`compress_ms` 5.859 → 6.836、`total_reclaimed_kb`
    1 400 → 1 600、`swap_in_ms=1.0`；`cost_some_per_mb=2.56` 时峰值再到 33.918。面试要点：**换入是「把之前换出的收益退回去」**，
    账本上总回收变大只是同一批页被搬了两次，代价侧（some 峰值 / 压缩与解压耗时）必须同表展示，帕累托要用
    `pareto(("peak_some", "swap_in_ms", "kills"))` 这类组合，不能只看 `total_reclaimed_kb`。
20. **`lmkd_whatif` 和 `memcg_whatif` 的查询方法为什么抽到 `whatif_query.py`？`pivot_n` 和 `pivot` / `pivot3` 是什么关系？**
    两个 Result 的 `find / values / best / marginal / pivot / pivot3 / pareto / score / rows` 算法逐行同构，差别只在轴名归一
    （`canonical_axis_name`）与指标读取（`metric_value`）两个回调；两套实现会让口径漂移（`pareto` 先在 `memcg_whatif` 落地、
    `lmkd_whatif` 长期缺）并抄两遍报错文案。抽成 `whatif_query.py` 的纯函数层后，两个 Result 的同名方法都是一行委托
    （只读 `point.params` 与 `metric_value` 回调，不绑定点类型），`lmkd_whatif.WhatIfResult` 因此免费获得 `pareto`。
    `pivot_n(axes, metric)` 是通用 N 轴交叉表：内部和 `pivot` / `pivot3` 共用 `_pivot_cells` 内核，键按 `axes` 顺序做
    `itertools.product`（第一个轴最外层），每格是落在该组合上的点的指标均值（未选中的轴被平均），空格子填 0.0；
    **1 轴 == `marginal`（键包一层 1 元组）、2 轴 == `pivot`、3 轴 == `pivot3`**。校验：`axes` 必须是非空序列
    （传单个字符串会报 `axes 必须是轴名序列`，防止被拆成单字符轴）、轴须属于本网格且归一后不重复（`pivot_n 需要 N 个不同的轴`）。
    面试要点：这是**报表层重构**——把「扫完网格之后怎么切片 / 选前沿 / 打分」沉淀成可复用查询层，新增维度时不用再写
    `pivot4`；但网格仍要事先 `run_grid`（`max_points=256`）。`cost_benefit.py` 的 `pareto / score` 当时还留着一份
    本地实现，已在 7.15 补记迁入公共层（见第 21 题）。
21. **`cost_benefit.CostBenefitReport.pareto / score` 迁到 `whatif_query.py` 之后有什么变化？`pareto(maximize=())` 在收益-代价账本里怎么用？**
    之前整机侧 `CostBenefitReport.pareto` 只能「所有指标越小越好」、`score` 自己写了一份 min–max 归一化循环：
    收益类指标（`total_reclaimed_kb` / `swapped_kb`）想按「越大越好」进前沿做不到，重复向量去重、空 `metrics` /
    `maximize` 越界等边界还要和公共层各维护一份。7.15 补记把两者改为直接委托 `whatif_query.pareto / score`
    （`metric_value=_row_metric` 读行字段 / 属性，未知指标仍报 `未知的 CostBenefitRow 指标 ...`），并给 `pareto`
    补上 `maximize=` 关键字——现在四个结果类（`lmkd_whatif` / `memcg_whatif` / `memcg_cost_benefit` / `cost_benefit`）
    的查询语义与报错文案完全一处定义。用法举例（走查 I 4 行）：`pareto(("peak_some", "zram_peak_kb"),
    maximize=("zram_peak_kb",))` 得 `[p1 (300, 2.0), p3 (2 000, 2.0)]`（p1 代价最低、p3 zram 峰值最大，中间 p2/p4 被 p1 支配）；
    `score({"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",))` 排名 `p3 0.0 → p2/p4 0.67 → p1 1.0`，
    反过来不加 `maximize` 就变成 `p1 0.0 → … → p3 1.0`。合成 24 行表（`peak_some = 20 + i`、`compress_ms = 24 − i`）最能说明方向：
    两指标都 minimize 时 24 行逐行权衡全在前沿；`maximize=("compress_ms",)` 时第 0 行同时 peak 最小、compress 最大，
    一行支配其余 23 行。面试要点：**`maximize` 不是「越大越好」的万能开关，而是「这个指标是收益还是代价」的显式声明**——
    收益类指标必须列进 `maximize`，代价类保持默认；`score` 的归一化仍依赖网格极差，跨网格不可比。
22. **整机 `run_cost_benefit_scan` 为什么要把 `swap_in.*` 内置成可选轴？`fault=0` 的点和 `cost_some` 轴是什么关系？**
    7.14 节给 `CostBenefitRow` 加了 5 个 swap-in 指标，但预设本身没有换入轴：要扫多组换入参数只能外层替换
    `base.swap_in` 重建报告，或退回 `lmkd_whatif.run_grid`（拿不到代价-收益行）。7.16 节把 4 个
    `swap_in.*` 轴内置进 `run_cost_benefit_scan`（`swap_in_page_kb / swap_in_fault_kb_per_step /
    swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`，默认 `None` = 不扫、行快照取 `base.swap_in` 值），
    轴顺序接在 `sim.compress_ratio` 之后，`CostBenefitRow` 另存 4 个轴快照字段，`find` 新增 4 个关键字并把
    可选轴清单抽成 `OPTIONAL_AXES`。网格 A（`fault ∈ {0, 200}` × `cost_some ∈ {0.0, 2.56}`）里：`fault=0`
    的两点不触发 `_swap_in`，`cost_some` 是无效因子（p1 / p2 除快照外逐字段相等，退回走查 I p3 旧基线
    `peak_some=25.93`、`swapped_kb=1 200`）；`fault=200` 是走查 L（`33.418`、换入 200 kB 把第 2 步从 kswapd
    打成 direct），`cost_some=2.56` 再 `add_some(0.5)` → `33.918`。网格 B 说明 `page_kb` 只改 pswpin 页数
    （50 vs 13 = `ceil(200/16)`）、`decompress` 只改 `swap_in_ms`（0.0 / 1.0），都不动峰值与账本。面试要点：
    **换入参数进代价-收益预设后，「不换入」天然占优（峰值低、无换入耗时），要做帕累托必须把收益侧
    （`swapped_kb` / `swap_in_kb`）显式 `maximize`**——`pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))`
    才得到 `[p1, p3]` 的权衡前沿。
23. **按访问热度的换入率是怎么算的？为什么热度模式要忽略固定预算 `fault_kb_per_step`？**
    7.13 的换入缺页是每步固定预算 `fault_kb_per_step`、按 `(-adj, pid)` 依次填满预算——它只回答「每步最多换回多少」，
    不回答「谁被换回」。7.17 节补的是事件驱动：`step(alloc, ts, accesses=[(pid, kb)])` 传入本步各进程访问的已换出页，
    热度是单标量漏桶 `heat = min(1.0, round(decay × prev + min(1.0, accessed_kb / swapped_kb), 6))`——无访问只按
    `decay` 衰减，首次全量访问一步满热；每进程换入 `x = min(orig_backed, accessed_kb, floor(orig_backed × fault_rate × heat + 1e-9))`，
    即「zram 里还在的页」「本步访问量」「换入率上限」三上限取最小，账本回退与 `swap_in_pages / swap_in_ms /
    swap_in_cost_some` 与 7.13 完全同口径。开 `swap_in_heat` 后 `fault_kb_per_step` 不再生效：固定预算是一个全局
    「每步换回总量」的粗粒度抽象，与逐进程的访问驱动模型叠加会出现两套互相矛盾的限流（预算截断会把热度算出的
    per-process 量再砍一刀，且截断顺序又回到 adj 排序）；默认不设 `swap_in_heat` 时保留固定预算旧路径逐字段不变。
    走查 M 单进程 4 步：访问 300 → heat 0.5 → 换入 150（c 75）；访问 450 → heat 1.0 → 换入 225（c 112）；
    无访问 → heat 0.5 → 0；访问 50 → `0.25 + 0.222222` → heat 0.472222，换入率上限 53 > 访问 50 → 换入 50（c 25）；
    汇总 `swap_in_kb=425 / pages=108 / ms=2.125`、`min_free=787`、`heat_peak=1.0`。走查 N 在 PSI 下展示反馈：
    访问 100 → heat 0.2 → 换入 50 → free 475 < low → kswapd 再换出 50，some 23.125；访问 450 → heat 1.0 →
    换入 250 → 再换出 250，some 31.75——换入量随热度变化，抖动强度也跟着变。面试要点：**缺页是事件，
    不是预算**；热度是「衰减 + 密度」的指数滑动平均（`decay` 越小越健忘），换入率上限 `fault_rate × heat`
    体现「热进程才值得从 zram 换回」。与真实内核差距：没有 per-page LRU / workingset / fault-around / zram partial read，
    访问需求也默认只落在已换出页上。
24. **按访问热度的换入怎么进 what-if 和代价-收益扫描？为什么 `steps` 要支持三元组、`swap_in_heat.*` 轴为什么要独立前缀？**
    7.17 的 `step(..., accesses=...)` 只能手工逐步调用；要扫 `decay × fault_rate` 网格，回放入口 `run()` / `run_grid` /
    `run_cost_benefit_scan` 必须能在每一步携带访问事件——所以 7.18 节把 `steps` 扩成 `(ts_ms, alloc_kb)` 二元组或
    `(ts_ms, alloc_kb, accesses)` 三元组（`accesses` 原样透传给 `step`，`run_grid` 物化为 `tuple((int(pid), int(kb)) ...)`，
    其它长度抛 `ValueError`，二元组在热度模式下合法但不换入、只衰减）。`swap_in_heat.*` 作为独立前缀（第七种轴写法）而不是折进
    `swap_in.*`：两者是不同配置对象（换入固定预算 vs 事件驱动换入率），前提也不同——`swap_in.*` 轴要求 `base.swap_in` 非 None，
    `swap_in_heat.*` 轴要求 `base.swap_in_heat` 非 None（缺则 `make_config` / `run_grid` 直接报 `swap_in_heat.* 轴需要 base 配置已设置
    swap_in_heat（SwapInHeatConfig）`，在调用 `processes_factory` 之前），且 `swap_in_heat` 自身还要求 `base.swap_in` 非 None
    （`MemorySimulator` 校验被包成 `参数组合 {...} 非法`）。`cost_benefit` 侧把它做成 `swap_in_heat_decay / swap_in_heat_fault_rate`
    两个可选序列（`None` = 不扫，接在 `swap_in.cost_some_per_mb` 之后，空序列报 `不能为空`），行上补 `swap_in_heat_peak` 与两个
    轴快照（未扫取 `base.swap_in_heat`，None 取默认 0.5 / 0.5），`OPTIONAL_AXES` 增至 9 项、`find` 增至 9 个可选关键字。
    走查 Z（decay ∈ {0.5, 1.0} × fault_rate ∈ {0.25, 0.5}，steps 访问 600 → 无 → 150）：`swap_in_kb=[215, 412, 262, 450]`、
    `swap_in_pages=[55, 103, 66, 113]`、`swap_in_ms=[1.075, 2.06, 1.31, 2.25]`、`zram_used=[193, 94, 169, 75]`；默认 `pareto` 只剩 `[p1]`、
    `maximize=("swap_in_kb",)` 四点全前沿、`score` 最小化 0.0 / 0.4 / 1.676596 / 2.0，而 `maximize=("swap_in_kb",)` 四点并列 1.0
    （kb 收益归一化 `1−a` 与 ms 代价归一化 `a` 互补，等权相加恒为 1——**评分的两个指标来自同一线性因子时权重失去分辨力**）。
    面试要点：**事件驱动的模型必须把事件流带进批量回放入口**；轴前缀隔离不同配置对象及其前提；`pareto` 要看收益侧必须显式
    `maximize`；`score` 要挑不是同一因子的收益-代价对。
25. **zram 的「非线性压缩耗时」非线性在哪？为什么 c 从 1 减到 0.5，每净释放 kB 的压缩代价是 ×3 而不是 ×2？**
    7.19 节把进程匿名页按可压缩比例 c（`SimProcess.compressibility`）分成两档：可压缩页按全局压缩比 R 压到 1/R、压缩耗时 b
    （`compress_ms_per_mb`）；不可压缩页要完整跑一遍算法才被判定不可压缩（耗时 h = `incompressible_ms_per_mb` > b），之后按原样 1:1 存。
    非线性体现在三处：① 有效压缩比 `r_eff = R / (R − c·(R − 1))` 从 R 降到 1（c → 0 不省内存；R=3.0、c=1/0.75/0.5 → 3.0/2.0/1.5）；
    ② 要净释放同样多内存就得换出更多原始页 `x ≈ need·r_eff/(r_eff − 1)`（走查 AB：c=0.5 换出 300 kB 才净释放 100 kB，c=1.0 只要 150 kB）；
    ③ 每净释放 kB 代价 `(c·b + (1−c)·h) / (1024·c·(1 − 1/R)) = (b + ((1−c)/c)·h) / (1024·(1 − 1/R))` 关于 c 是**双曲**的：
    b=5.12 / h=10.24 / R=3.0 时 c=1.0 / 0.75 / 0.5 / 0.25 → 0.0075 / 0.0125 / 0.0225 / 0.0525 ms/kB（1 : 1.667 : 3 : 7）。
    走查 AB 两步总压缩 1.255 → 3.015 ms、换出原始页 251 → 402、zram 终态 50 → 202、换入瞬时压低 free 433 → 466。
    面试要点：**不可压缩页是双重惩罚（多换出 + 按更贵的 h 计费）**，估 zram 容量与压缩 CPU 要用「有效压缩比」而不是全局 `compress_ratio`。
26. **`order="cost"` 为什么能省 CPU 和省 zram？什么时候它会和「按 adj 保活」冲突？**
    走查 AC：costly（adj 950、c=0.5）与 cheap（adj 900、c=1.0）各 600 kB，free 400、need 100。`order="adj"` 先换 costly：
    x=300、cost=200、compress 2.25 ms；`order="cost"` 按代价 0.0075 < 0.0225 先换 cheap（尽管 adj 低 50）：x=150、cost=50、compress 0.75 ms
    ——少换出 150 kB、少占 150 kB zram、耗时 1/3，两者都 `free=500`、`kills=0`。变体（costly anon 只有 100）：adj 先换 costly 100
    （cost 66、free 434、compress 0.75）再由 cheap 补 99（cost 33、compress 0.495）→ `swapped 199 / zram 99 / compress 1.245`；
    cost 只换 cheap 150（0.75）、costly 不动。代价是把「adj 更低（更该保活）」的进程先换到 zram，它的下次访问要付解压 + 缺页代价——
    `order` 是「保活优先级 vs 回收成本」的显式取舍；同价（c 相同或系数全 0）回退 `(-adj, pid)`，与 `order="adj"` 逐字段一致。
    容量边界（`zram_limit_kb=100`、c=0.5）：`orig_capacity = int(100×1.5) = 150`、compress 1.125、free 450 补不满——
    可压缩性差 → 同一份 zram 上限能装下的原始页更少。
27. **为什么 `zram_compress` 要默认 None 且「不设就完全不变」？接入时怎么保证零回归？**
    `SimConfig.zram_compress=None` 时 `MemorySimulator.zram_compress=None`，`_ratio_for(p)` 直接返回全局 `compress_ratio`、
    `order="adj"` 排序不变、`StepResult.zram_compress_ms / zram_decompress_ms` 与 `summary()` 同名字段恒 0.0；进程 c 默认 1.0 且
    `effective_ratio(R, 1.0) == R`，所以即使设了 `zram_compress` + c=1.0 + `order="adj"`，账本与旧 sim 除两个新耗时键外逐字段相等
    （回归测试对 `StepResult` 与 `summary()` 逐字段比对）。反向保护：c != 1.0 但未设 `zram_compress` 构造时直接报错（避免「写了可压缩性
    却悄悄退回全局 ratio」）；`lmkd_whatif.SIM_FIELDS` 用 `isinstance(f.default, (int, float))` 推导 → None 默认值自动不进 what-if 轴，
    现有轴与网格结果零变化；`swap_compress_ms / swap_in_ms`（线性口径）与 `zram_*_ms`（非线性口径）分开记账、互不覆盖，同一场景可对照。
28. **为什么 `zram_compress` 要用独立前缀 `zram_compress.*` 做轴，而不是塞进 `sim.*` 或 `swap_cost.*`？**
   `lmkd_whatif.SIM_FIELDS` 用 `isinstance(f.default, (int, float))` 推导，`SimConfig.zram_compress` 是 `None` 默认的嵌套
   配置对象、`swap_cost` 是另一个对象（线性系数 + scope）——两者语义与前提都不同：塞进 `sim.*` 会被 `bool` / `None`
   过滤掉，塞进 `swap_cost.*` 会混淆「线性每 MB 压缩耗时」与「按 c 混合两档的非线性耗时」。独立前缀的三条约定：
   ① `ZRAM_COMPRESS_FIELDS = {compress_ms_per_mb, incompressible_ms_per_mb, decompress_ms_per_mb, copy_ms_per_mb, order}`
   （`dataclasses.fields(ZramCompressConfig)` 推导，新字段自动进轴）；② 前提 `base.zram_compress` 非 None（`make_config` /
   `run_grid` 在 `processes_factory` 之前报 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`）；
   ③ 取值合法性交给 `MemorySimulator`（`validate_zram_compress_config`），`run_grid` 包成 `参数组合 {...} 非法: ...`。
   形似名字靠前缀归属隔离：`swap_cost.compress_ms_per_mb` / `backpressure.compress_ms_per_mb` / `sim.zram_limit_kb` 各回各家；
   裸名字 `zram_compress` 落进 `无法识别的轴名`（提示里列 `zram_compress.<字段>`）。
   面试要点：**嵌套配置对象要么单独起轴前缀 + 单独写前提，要么就别暴露成轴**；用 `fields()` 推导字段集合可以避免「加了字段忘了加轴」。
29. **`cost_benefit` 里 `zram_compress_ms` 和 `compress_ms` 为什么是两个指标？各什么时候用？**
   `compress_ms` 来自 `summary()["swap_compress_ms"]`，是 `SwapCostConfig`（`swap_cost_some_per_mb` / `compress_ms_per_mb`）
   的**线性口径**（每 MB 换出固定耗时，按 `scope` 决定是否含反压）；`zram_compress_ms` 来自 `summary()["zram_compress_ms"]`，
   是 7.19 非线性口径（`(c·b + (1−c)·h)/1024` 乘该进程换出 kB，含反压换出）；`zram_decompress_ms` 是换入解压 + 拷贝耗时。
   两者在 `COST_METRICS` 里并列（6 → 8 项），互为「口径对照」：同一场景若同时设 `swap_cost` 与 `zram_compress`，两条账各自
   累加、互不覆盖；只设 `zram_compress` 时 `compress_ms` 恒 0.0（走查 AF：`peak_some=8.0`、`compress_ms=0.0`、
   `zram_compress_ms = [1.5, 2.25, 0.0, 0.75]`）。`order` 是 str 快照字段（`zram_compress_order`），进 `pareto / score`
   会报 `指标 'zram_compress_order' 不是数值`——**轴快照字段和指标字段必须分开看**。
   走查 AF 的读法：默认 `pareto()`（peak_some / backpressure_compress_ms / kills）四行同向量只留 `rows[0]`；
   换成 `pareto(("zram_compress_ms", "swapped_kb"))` 时 p3（cost + b=0）支配全部；`maximize=("swapped_kb",)` 才留下
   p1 / p3 —— 因为「少换出」既是收益侧（省 zram）也是代价侧（换入缺页的原料），要看你在优化什么。
   面试要点：**同一物理量有线性 / 非线性两套口径时，指标命名要带口径前缀，别互相覆盖**；成本-收益表先问「我在最小化什么」。
30. **`zram_compress.some_per_compress_ms` 为什么放在反压判定之后、`decide_kill_level` 之前叠加？系数 > 0 为什么要强制开 `psi`？**
   这一条是「反馈环」的因果方向问题。本步反压（`psi_backpressure`）是按 `observe(action)` 得到的 some 判的，那一刻换出还没发生、
   压缩耗时还不存在；压缩代价是「换出完才知道」的结果，所以本轮把它放在换出代价 / 换入代价之后叠加，只影响**本步 `psi_level`**
   （走查 BF：some 74.0 ≥ `psi_critical=70` → 直接 `psi_critical` 杀进程、`relieve` 后 29.6、峰值保留 74.0）与**下一步 `observe` 的起点**
   （走查 BH：步 1 的 9.0 把 some 抬到 11.0，步 2 `observe` 到 13.0 才越过 `some_threshold=10.0` → 反压再换出 300）。若反过来放在反压前，
   就得在同一帧里循环解「反压 → 耗时代价 → 更高 some → 更多反压」，模型会变成不动点求解、也失去确定性。
   强制开 `psi` 的理由同 7.10 / 7.13：`add_some` 是 `PsiDynamics` 的方法，没有 psi 就无处叠加——与其悄悄把代价扔掉（账上说省了 some、
   实际没人看），不如构造期直接报 `zram_compress.some_per_compress_ms > 0 需要同时启用 psi（压缩代价的 some 增量经 PsiDynamics.add_some 叠加）`。
   面试要点：**反馈边要写清时点（进本步判定还是下一步起点）与前提（下游没开就报错，不要静默丢代价）**；同一场景「杀 / 不杀」因
   一个 CPU 系数分岔（BF：k=0 `none` 不杀、k=32 `critical` 杀），就是 compression CPU 这个物理量真的进了 LMKD 决策的证据。
31. **`cost_benefit` 里把 `zram_compress.some_per_compress_ms` 当轴扫，为什么 `pareto(("zram_compress_cost_some", "zram_used_kb"))` 会把「杀进程」的点留下？第 15 轴为什么接在 zram 块最内层？**
   前者是「指标口径选错把代价看成收益」的典型：走查 BJ 里 k=32 的 some 峰值 74.0 ≥ `psi_critical=70` 把唯一进程杀了，`zram` 随之清空
   （`zram_used_kb` 200 → **0**），在「zram 占用越小越好」的口径下它反而比 k=0 更优；可它同时 `kills=1`、`peak_some=74.0`、`cost_some=72.0`。
   把 `kills` 加进指标（或看默认 `pareto()`）后前沿立刻收敛成 `[rows[0]]`。面试要点：**收益指标要能区分「没用到」和「被清空」**，
   否则「杀进程」会被读成「省内存」。第 15 轴接在最内层（`zram_compress.copy_ms_per_mb` 之后）是为了让 `run_grid` 的字典序读成
   「外轴 = 压缩系数（决定耗时多少），内轴 = some 系数（决定耗时折成多少 some）」——走查 BM 里两列 `zram_compress_ms` 各重复一次
   （1.5 / 1.5 / 2.25 / 2.25），行代价 `0.0 / 6.0 / 0.0 / 9.0`，`marginal(some) = {0.0: 0.0, 4.0: 7.5}` 就是「内轴主效应」的读法。
   另一面：`CostBenefitRow.zram_compress_cost_some` 只是累计值（`summary()` 口径），必须和 `peak_some` 并排看——走查 BK 里
   `peak_some 16.06` 与 `cost_some 12.06` 之差 4.0 就是系数 0 时的同步 kswapd 观测基线；两者之差 = 基线时才能说「峰值抬升 == 累计代价」。

## 10. 自查清单

- [ ] 能说清 `step()` 里的回收顺序：文件页 → zram 换出 → 仍低于 min 才杀进程
- [ ] 能手算 `ratio=2.0`、`need=100 kB` 时应换出多少原始页（200 kB，压缩后 100 kB）
- [ ] 能解释 `blocked_reason` 的 `kill_timeout` / `no_victim` 分别对应什么真实现象
- [ ] 能用 `reclaim_sim.py` 做一组 what-if 对比并解释方向
- [ ] 能说出本模型与真实内核/LMKD 的至少 4 个差距
- [ ] 能说清 PSI 触发路径的三条规则：some 一步涨 / full 连续 direct 才涨 / kill 后 relieve 折扣并重置计数
- [ ] 能手算 5 个连续 direct_reclaim 步后 some/full（75 / 48 → critical），以及 kill 后的值（30.0 / 19.2）
- [ ] 能解释 `psi_triggered` 为真但 `kills` 为空的原因（kill_timeout 冷却 / no_victim，且压力不折扣）
- [ ] 能说清策略模式（`SimConfig.lmkd`）与旧路径的区别：谁定阈值、PSI 从哪来、每步最多杀几个、`blocked_reason` 取什么
- [ ] 能手算策略模式走查 B：CRITICAL + `kill_timeout=1000` 时 ts=500 被拦、ts=1000 才杀第二个（且 pressure 不折扣）
- [ ] 能说清 PSI 反压回收的触发条件（some/full 任一达阈值且 `free < low + target_margin_kb`）以及它为什么不杀进程
- [ ] 能手算走查 B 的关键数字：无反压 `ok/kswapd = 1/9`、some 峰值 18；有反压 `ok/kswapd = 5/5`、some 峰值 4、`backpressure_steps=4`，而两者 `swapped_kb` 都是 7200
- [ ] 能解释反压为什么能让 full 保持 0（打断连续 direct 计数）以及它的代价（更多换出 / zram 占用 / 压缩 CPU）
- [ ] 能说清策略模式三个运行时输入的口径：`mem_available_kb = min(mem_total_kb, free + cached/frozen 剩余 file_kb)`（回收之后算、不含 active 文件页与可换出匿名页）、`mem_total_kb`、`direct_reclaim_ms` 连续 direct 步累加 / 非 direct 步清零
- [ ] 能手算走查 A 的 `direct_reclaim_ms` 序列（30 → 60 → 0 → 30）并解释 NONE 等级下 stuck 不杀
- [ ] 能手算走查 E：free 1500、alloc 1400 → available 100（1%）→ `lowmem=True` / `min_adj=701` 杀 adj 900；换成 `lowmem_min_oom_score=1001` 则退回 `reclaim_effective`
- [ ] 能解释 `use_minfree_levels=True` 为什么在仿真里 7% 只能到 LOW、还需要 `swap_low`/thrashing/stuck 之一放行，以及 `low_adj=1001` 时为什么 `no_victim`
- [ ] 能说清 refault 在 `step()` 里的位置（alloc 之后、水位判定之前）以及它和 `_reclaim_file` 的 `evicted_kb` 是什么关系
- [ ] 能手算走查 A 开 refault 的关键数字：第 2 步 free 300 → 回读 100 → 200 触发 direct，`thrashing = 25×100//226 = 11`；第 3 步累计 100 页得 44；`reclaimed_file_kb` 300 → 700
- [ ] 能手算 `WorkingsetThrashTracker` 跨窗衰减（`growth=44`、`windows_passed=2` → `44>>2=11`），并解释 kill 后 `reset_after_kill` 使 `refault_thrashing_pct` 归零、`refault_max_thrashing_pct` 保留峰值
- [ ] 能说清 `SimConfig.lmkd_thrashing_source` 的两种取值与配置校验（`"refault"` 必须同时有 `lmkd` 与 `refault`），以及策略与诊断为什么共享同一个 tracker
- [ ] 能手算走查 C 的 `refault_thrashing` 序列 `0 → 11 → 33 → 55 → 77 → 99 → 121`，并解释为什么 pgscan 口径 7 步全 `reclaim_effective` 而 refault 口径第 7 步杀进程（7.7 节）
- [ ] 能说清 `lmkd_whatif.run_grid` 的六种轴写法（`ro.lmk.*` / `lmkd.<字段>` / `backpressure.<字段>` / `swap_cost.<字段>` / `sim.<字段>` / `swap_in.<字段>`）与校验（空 axes、空取值、归一重复、`max_points`、组合非法抛 `参数组合 {...} 非法`）
- [ ] 能手算走查 D 的 `(40.0, 50.0)`：第 2 步 pgscan 增量 700 / pgsteal 增量 350 → `thrashing_pct = 100.0 > 50` → kill；并解释为什么 `(6.0, 50.0)` 不杀（反压把 direct 变 kswapd）
- [ ] 能解释 `marginal`（主效应）与 `pivot`（交叉表）在走查 D 里结论为什么不同，以及 `first_kill_step` 为 `None` 时为什么不能直接进 `marginal`（7.8 节）
- [ ] 能说出 hit/未命中阈值时 `_apply_limit_decay` 对 refault 口径有效阈值的影响（NONE 衰减 → 更早判抖动；抖动命中 → 回升基线）
- [ ] 能说清反压代价两个系数的口径：`swap_cost_some_per_mb`（`round(swapped_kb × 系数 / 1024, 3)`，经 `add_some` 叠加并封顶 some_max、不动 full 与连续 direct 计数）与 `compress_ms_per_mb`（累计到 `backpressure_compress_ms`），以及为什么只对反压换出计代价、只回收文件页不计
- [ ] 能手算走查 E：基线 some 15.0 → 23.0（峰值 23.0）、计代价 2.56 / 5.12 时 some 16.0 → 25.0（峰值 25.0）、`backpressure_compress_ms=4.0`，且两组换出账本一致（7.9 节）
- [ ] 能解释 `add_some` 为什么用 `not (x >= 0.0)` 拦 NaN、为什么计代价必须放在 `decide` 之前（策略读到的 some 才是计代价后的值）
- [ ] 能说清 `SimConfig.swap_cost` 的两种 scope 口径（`all` = 常规 + 反压一起计费；`backpressure` = 等价旧 `PsiBackpressureConfig` 两系数）、设了 `swap_cost` 后旧系数不再生效、以及缺 `psi` 为什么报错（7.10 节）
- [ ] 能手算走查 F：`scope="all"` + 2.56 / 5.12 时 some 16.25 → 26.0、`swap_compress_ms=6.0`（常规 2.0 + 反压 4.0）、`backpressure_compress_ms=4.0`、`swap_cost_some=3.0`，且账本与走查 E 一致（7.10 节）
- [ ] 能手算走查 G 的 2×2 网格四行（`peak_some` 23 / 26 / 30 / 33、`bp_compress_ms` 4 / 4 / 2 / 2、`compress_ms` 恒 6.0），并解释默认帕累托前沿为什么只剩 `(6.0, 0.0)` 与 `(20.0, 0.0)`（7.10 节）
- [ ] 能说清 `sim.*` 轴只接受 `SimConfig` 的 11 个标量数值字段（嵌套配置 / bool / str 被拒），且无前提条件、非法取值由 `MemorySimulator` 校验后被包成 `参数组合 {...} 非法`（7.11 节）
- [ ] 能手算走查 H：`swapped_kb` [40, 40, 200, 400, 80, 80, 134, 267]、`zram_used_kb` [20, 20, 100, 200, 20, 20, 33, 66]、`min_free_kb` [420, 420, 500, 600, 460, 460, 501, 601]，并解释 `zram_limit_kb=20` 时提高 `low_watermark_kb` 为什么无效（7.11 节）
- [ ] 能手算走查 H 的 `score({"swapped_kb": 1.0, "zram_used_kb": 1.0})` 排名（0.0 / 0.111111 / 0.333333 / 0.886111 / 0.888889 / 2.0），并解释为什么评分第一的 `(2.0, 20, 500)` 不能直接当选（zram 满导致换出能力受限），以及 `maximize` 反向归一化与 `first_kill_step=None` 不能评分
- [ ] 能说清 `run_cost_benefit_scan` 三个新可选轴（`target_margin_kb` / `zram_limit_kb` / `compress_ratio`）的默认语义（`None` = 不扫、取 `base`、向后兼容）、轴顺序（前两轴最外、`compress_ratio` 最快）与空序列 / 非法取值报错口径（7.12 节）
- [ ] 能手算走查 I 的 4 行核心指标：`peak_some` 24.465 / 24.948 / 25.93 / 24.948、`swapped_kb` 600 / 798 / 1 200 / 798、`zram_peak_kb` 300 / 197 / 600 / 197、`compress_ms` 2.929 / 3.897 / 5.859 / 3.897，并解释为什么 `zram_limit_kb=300` 时 ratio 2.0 是硬瓶颈而 ratio 4.0 不设限（197 < 300）
- [ ] 能说清默认帕累托前沿为什么只剩 `(300, 2.0)`、加入 `zram_peak_kb` 后为什么变成 `[(300, 2.0), (300, 4.0)]`，以及 `target_margin_kb=0` 时为什么 zram 上限 2 000 不触发反压（`free=500 < low+0=500` 不成立）而上限 300 时第 2 步反压判定为真却换不出（`backpressure_steps=1`、`bp_swapped_kb=0`）
- [ ] 能手算走查 I 的 `score({"peak_some": 1.0, "zram_peak_kb": 1.0})` 排名（0.255583 / 0.329693 / 0.329693 / 2.0）与 `maximize=("zram_peak_kb",)` 后的反转（0.744417 / 1.0 / 1.329693 / 1.329693）
- [ ] 能说清 `SimConfig.swap_in` 的四个字段与校验（`page_kb > 0`、`fault_kb_per_step >= 0`、两系数非负非 NaN、`cost_some_per_mb > 0` 必须同时启用 `psi`；只有解压耗时不要求 `psi`）以及 `step()` 里的位置（alloc 与 refault 之后、水位判定之前；代价叠加在 observe / 换出代价之后、策略 decide 之前）
- [ ] 能手算走查 J 的三步：第 1 步 direct 换出 500（some 15.0）；第 2/3 步各换入 200（释放 100 → free 400）→ kswapd 再换出 200 → free 500，some 23.5 → 32.0，`swap_in_kb=400 / swap_in_pages=100 / swap_in_ms=2.0 / swap_in_cost_some=1.0`、`swapped_kb=900`、`zram_used_kb=250`
- [ ] 能手算一次性全量换入：`fault_kb_per_step=10_000` 时第 2 步 `x=500 / c=250` → free 250 < min → direct → 再换出 500，some `30.0 + 1.25 = 31.25`
- [ ] 能说清多进程换入顺序（adj 降序、pid 升序）与预算截断（`x < orig_backed` 用 `c = int(x / ratio)`，取完用 `c = zram_kb`），以及换入解压代价 `cost_some_per_mb=1024`、换入 300 把 some 封顶到 100 → CRITICAL → `psi_critical` 杀进程（relieve 后 40.0、峰值 100.0）
- [ ] 能解释为什么只看换出侧会低估 some（换入-换出抖动时解压 CPU 与 stall 同样触发 LMKD），以及为什么换入不是回收收益（`swapped_kb` 回退）
- [ ] 能说清 `swap_in.*` 轴的前提（`base.swap_in` 非 None，否则 `make_config` / `run_grid` 抛 `swap_in.* 轴需要 base 配置已设置 swap_in`）、4 个字段名（`page_kb / fault_kb_per_step / decompress_ms_per_mb / cost_some_per_mb`）与 `swap_in.cost_some_per_mb > 0` 需要 `psi` 的组合报错口径（7.14 节）
- [ ] 能手算走查 K 的 8 点：fault=0 四点 `swapped_kb=500 / swap_in_steps=0 / peak_some=15.0`；fault=200 四点 `swapped_kb=900 / swap_in_kb=400 / swap_in_pages=100 / swap_in_steps=2`，`decompress=5.12` 只把 `swap_in_ms` 记到 2.0、`cost_some=2.56` 只把峰值 31.0 抬到 32.0（`swap_in_cost_some=1.0`）；以及 `marginal` 与 `pivot3` 的对应数值
- [ ] 能手算走查 L 的有 / 无 `swap_in` 对比：换入 200 净吃 100 kB → 第 2 步 kswapd 变 direct，`peak_some` 25.93 → 33.418、`swapped_kb` 1 200 → 1 400、`compress_ms` 5.859 → 6.836、`total_reclaimed_kb` 1 400 → 1 600、`swap_in_kb=200 / swap_in_pages=50 / swap_in_ms=1.0 / swap_in_steps=1`；`cost_some_per_mb=2.56` 时 `swap_in_cost_some=0.5`、峰值 33.918
- [ ] 能说清 `CostBenefitReport.pareto / score` 已委托 `whatif_query.py`（四个结果类共用一份实现）、`pareto(maximize=())` 的校验（`maximize 含有不在 metrics 中的指标`）与空报告返回 `[]` 但先校验参数的顺序（7.15 补记）
- [ ] 能手算走查 I 的 `pareto(("peak_some", "zram_peak_kb"), maximize=("zram_peak_kb",))` 前沿 `[p1, p3]`、同指标 minimize 前沿 `[p1, p2]`，以及 `score({"total_reclaimed_kb": 1.0}, maximize=("total_reclaimed_kb",))` 排名 `[p3 0.0, p2 0.67, p4 0.67, p1 1.0]`（7.15 补记）
- [ ] 能手算合成 24 行权衡表（`peak_some = 20 + i`、`compress_ms = 24 − i`）：minimize 两指标 24 行全前沿、`maximize=("compress_ms",)` 只剩第 0 行、`score` 的 `2i/23`（首 0.0 / i=11 0.956522 / 末 2.0）与都 minimize 时每行 1.0 的稳定排序（7.15 补记）
- [ ] 能说清 `COST_METRICS` 追加了 `swap_in_ms / swap_in_cost_some`、`CostBenefitRow` 追加的 5 个 swap-in 字段默认值，以及为什么开启换入时要同时看收益侧与代价侧（用 `pareto(("peak_some", "swap_in_ms", "kills"))` 而不是只看 `total_reclaimed_kb`）
- [ ] 能手算 4 轴合成网格（`y = 1 + a + 10b + 100c + 1000d`）上 `pivot_n(["a"], "y") = {(0,): 556.0, (1,): 557.0}`、`pivot_n(["a","b"], "y")` 四格 `551 / 561 / 552 / 562`、`pivot_n(["d","c"], "y")` 四格 `6.5 / 106.5 / 1006.5 / 1106.5`，并解释 `pivot_n` 的 1 / 2 / 3 轴分别等价 `marginal` / `pivot` / `pivot3` 与四个校验（空 axes、单字符串、重复轴、未知轴）（7.15 节）
- [ ] 能手算合成网格 `pareto(("y", "k"), maximize=("k",))` 三档前沿 `(y, k) = (1,0)/(2,1)/(12,2)` 与 `score({"y": 1.0, "k": 1.0}, maximize=("k",))` 的最优 0.009901 / 最差 1.990099；并说出 `lmkd_whatif.WhatIfResult.pareto` 在走查 H 上的四个断言（双指标前沿只剩 `p0 (40,20)`、`maximize=("zram_used_kb",)` 四点 `[40/20, 200/100, 400/200, 134/33]`、`maximize=("swapped_kb",)` 只剩 `(2.0,1024,600)`（swapped 400）、`first_kill_step` 为 None 报错）（7.15 节）
- [ ] 能说清整机 `run_cost_benefit_scan` 的 4 个新可选换入轴（`swap_in_page_kb / swap_in_fault_kb_per_step / swap_in_decompress_ms_per_mb / swap_in_cost_some_per_mb`，`None` = 不扫、行快照取 `base.swap_in` 值、`base.swap_in is None` 取 `SwapInConfig()` 默认 4 / 0 / 0.0 / 0.0）、轴顺序（接在 `sim.compress_ratio` 之后，`swap_in.cost_some_per_mb` 最快，最多 9 轴）、空序列 / 需 `base.swap_in` / 非法取值报错口径，以及 `OPTIONAL_AXES` 与 `find` 的 4 个新关键字（7.16 节）
- [ ] 能手算网格 A（`fault ∈ {0, 200}` × `cost_some ∈ {0.0, 2.56}`）：p1 / p2 `peak_some=25.93 / swapped_kb=1 200 / compress_ms=5.859`，p3 `33.418 / 1 400 / 6.836 / swap_in_kb=200 / pages=50 / ms=1.0`，p4 `33.918 / swap_in_cost_some=0.5`；并解释 `fault=0` 时 `cost_some` 轴为什么无效、`pareto(("peak_some", "swapped_kb"), maximize=("swapped_kb",))` 为什么得 `[p1, p3]` 而默认 `pareto()` 只剩 `[p1]`（7.16 节）
- [ ] 能手算网格 B（`page_kb ∈ {4, 16}` × `decompress ∈ {0.0, 5.12}`）：`swap_in_pages` 50 / 50 / 13 / 13（`ceil(200 / page_kb)`）、`swap_in_ms` 0.0 / 1.0 / 0.0 / 1.0，峰值恒 33.418；并说出网格 C 16 点的行序（`page×8 + fault×4 + decompress×2 + cost_some`）与未扫轴快照回退 `base.swap_in` 的两条断言（7.16 节）
- [ ] 能说清 `swapin_heat.py` 三个对象的口径：`access_density = min(1.0, accessed/swapped)`、`next_heat = min(1.0, round(decay × prev + density, 6))`（无访问只衰减）、`fault_kb = min(orig_backed, accessed_kb, floor(orig_backed × fault_rate × heat + 1e-9))`，以及 `decay / fault_rate` 的 `(0, 1]` 校验与 NaN 拦截
- [ ] 能说清 `SimConfig.swap_in_heat` 的三条约定：必须同时设置 `swap_in`（否则构造报 `swap_in_heat 需要同时设置 SimConfig.swap_in`）；开了热度模式就忽略 `fault_kb_per_step`；`step(..., accesses=...)` 的负访问量与「未开热度模式却传非空事件」都在 alloc / 状态变更之前报错
- [ ] 能手算走查 M：heat 0.5 / 1.0 / 0.5 / 0.472222、换入 150 / 225 / 0 / 50、`free` 925 / 812 / 812 / 787、`zram_used` 225 / 113 / 113 / 88、`swap_in_pages` 38 / 95 / 95 / 108、汇总 `swap_in_kb=425 / ms=2.125 / steps=3 / heat_peak=1.0`，并解释第 4 步为什么被访问量 50 封顶（上限 53 > 50）以及第 2 步 `c = int(225/2) = 112` 的零头
- [ ] 能手算走查 N：第 1 步 direct 换出 500（some 15.0）；第 2 步访问 100 → 换入 50 又把 free 打到 low 以下 → 再换出 50（some 23.125）；第 3 步访问 450 → 换入 250 → 再换出 250（some 31.75）；汇总 `swapped_kb=800 / swap_in_kb=300 / pages=76 / ms=1.5 / cost_some=0.75 / heat_peak=1.0`，并解释多进程按访问事件分账为什么不同于固定预算的 adj 顺序
- [ ] 能说清 `heat_by_pid / heat_peak` 的维护（每步先对全部存活进程推进热度、active 不参与换入但照常衰减、kill 清除被杀进程热度、未知 pid 忽略）与 `summary()` 新增的 `swap_in_heat_mode / swap_in_heat_peak` 两键
- [ ] 能说清 `reclaim_sim.run()` 的三元组 steps 口径（`(ts_ms, alloc_kb, accesses)` 透传 `step(..., accesses=...)`、`accesses` 可为生成器 / 空事件、坏形状抛 `ValueError("steps 的每一步必须是 ...")` 且不消费任何步骤；二元组步骤在热度模式下只衰减不换入），以及 `run_grid` 把 `accesses` 物化成 `tuple((int(pid), int(kb)) ...)`、非热度模式传非空事件被包成 `参数组合 {...} 非法: accesses 事件需要同时设置 SimConfig.swap_in_heat`（7.18 节）
- [ ] 能说清 `swap_in_heat.*` 是第七种 what-if 轴写法：`SWAP_IN_HEAT_FIELDS == {"decay", "fault_rate"}`、`make_config` / `run_grid` 要求 `base.swap_in_heat` 非 None（否则 `swap_in_heat.* 轴需要 base 配置已设置 swap_in_heat（SwapInHeatConfig）`，且在 `processes_factory` 之前检查）、`base` 开热度却缺 `swap_in` 被包成 `非法: swap_in_heat 需要同时设置 SimConfig.swap_in`、未知字段报 `未知的 SwapInHeatConfig 字段`（7.18 节）
- [ ] 能手算走查 Z 的 4 点：`swap_in_kb [215, 412, 262, 450]`、`pages [55, 103, 66, 113]`、`ms [1.075, 2.06, 1.31, 2.25]`、`zram_used [193, 94, 169, 75]`、`min_free [892, 794, 869, 775]`、终态热度 `0.583333 / 0.75 / 1.0 / 1.0`，`marginal` 换入量 `decay 313.5 / 356.0`、`fault_rate 238.5 / 431.0`，以及 `pareto(("swap_in_kb", "swap_in_ms"))` 只剩 `[p1]`、`maximize=("swap_in_kb",)` 四点全前沿（7.18 节）
- [ ] 能手算走查 Z 的 `score({"swap_in_kb": 1.0, "swap_in_ms": 1.0})` 排名 `p1 0.0 → p3 0.4 → p2 1.676596 → p4 2.0`，并解释为什么加 `maximize=("swap_in_kb",)` 后四点并列 1.0（同一线性因子归一化互补，稳定排序保持网格顺序）（7.18 节）
- [ ] 能说清 `run_cost_benefit_scan` 的两个新热度轴（`swap_in_heat_decay / swap_in_heat_fault_rate`，`None` = 不扫、接在 `swap_in.cost_some_per_mb` 之后、空序列报 `不能为空`）、`CostBenefitRow` 新字段（`swap_in_heat_peak / swap_in_heat_decay / swap_in_heat_fault_rate`，未扫取 `base.swap_in_heat`、None 取默认 0.5 / 0.5）、`OPTIONAL_AXES` 9 项与 `find` 9 个可选关键字，以及走查 AA 未扫轴回退 `decay=0.75 / fault_rate=0.4` 时 `swap_in_kb=381` 的手算（步 1 换 240、步 3 heat 0.979167 换 141）（7.18 节）
- [ ] 能手算走查 AA 的 4 行：`swap_in_kb [215, 412, 262, 450]`、`swap_in_ms [1.075, 2.06, 1.31, 2.25]`、`zram_used_kb [193, 94, 169, 75]`、`swap_in_heat_peak` 全 1.0、其余收益-代价指标全 0，默认 `pareto()` 去重 `[rows[0]]`、`pareto(("swap_in_kb", "swap_in_ms"), maximize=("swap_in_kb",))` 四行全前沿、`score` 最小化 `[0.0, 0.4, 1.676596, 2.0]`、最大化四点并列 1.0（7.18 节）
- [ ] 能说清新增两项性能基准：`bench_whatif.bench_swap_in_heat_axis_grid`（300 轮 × 4 点 × 3 步，预算 1 500 ms）与 `bench_cost_benefit.bench_cost_benefit_swap_in_heat_axes`（300 轮 × 4 点 + 3 pareto + 2 score，预算 2 500 ms），每轮换入合计均断言 `1 339 kB`（7.18 节）
- [ ] 能说清 `zram_compress.py` 的四个系数口径：`compress_ms_per_mb`（可压缩页压缩 b）、`incompressible_ms_per_mb`（不可压缩页尝试压缩 h）、`decompress_ms_per_mb`（可压缩页解压 d）、`copy_ms_per_mb`（不可压缩页拷贝 k），以及 `order ∈ {"adj", "cost"}` 与 `validate_compressibility` 的 `(0, 1]` 校验（7.19 节）
- [ ] 能手算 `effective_ratio(3.0, c)` = 3.0 / 2.0 / 1.5（c=1.0 / 0.75 / 0.5）、`compress_ms(300, c)` = 1.5 / 1.875 / 2.25、`decompress_ms(200, c)` = 1.0 / 0.775 / 0.55、`cost_per_freed_kb(3.0, c)` = 0.0075 / 0.0125 / 0.0225（c=0.25 → 0.0525，双曲非线性：c 减半 ×3 而不是 ×2）（7.19 节）
- [ ] 能手算走查 AB（c=0.5）：步 1 换出 300（r=1.5、cost=200、free=500、compress 2.25）；步 2 换入 100（c=66、free 瞬时 466、decompress 0.275）→ kswapd 再换出 102（cost=68、free=500、compress 0.765）；汇总 `swapped_kb=402 / zram_used_kb=202 / zram_compress_ms=3.015 / zram_decompress_ms=0.275 / swap_in_kb=100 / swap_in_pages=25 / min_free_kb=500`，并解释 `min_free_kb` 为什么是 500 而不是 466（取步末最小值）（7.19 节）
- [ ] 能手算走查 AB 对照 c=1.0：`swapped_kb=251 / zram_used_kb=50 / zram_compress_ms=1.255 / zram_decompress_ms=0.5`（步 2 换入 c=33 → free 433 → `x_need=ceil(100.5)=101` → cost=33 → free 501），并说出 c 减半的每净释放 kB 代价 0.0075 → 0.0225（×3）（7.19 节）
- [ ] 能手算走查 AC：`order="adj"` 先换 costly（x=300、cost=200、compress 2.25）vs `order="cost"` 先换 cheap（x=150、cost=50、compress 0.75），两者 `free=500 / kills=0`；变体 costly anon=100 时 adj `swapped=199 / zram=99 / compress 1.245` vs cost `150 / 50 / 0.75`（7.19 节）
- [ ] 能说清容量边界（`zram_limit_kb=100`、c=0.5：`orig_capacity=int(100×1.5)=150`、compress 1.125、free 450 补不满）与排序回退（c 相同 / 系数全 0 → `(-adj, pid)`，与 `adj` 逐字段一致）（7.19 节）
- [ ] 能说清热度模式换入（`_swap_in_by_heat`）同样计 `zram_decompress_ms`：走查步 2 访问 300/300 → heat 1.0 → `x=floor(300×0.4)=120`（c=80、free 460、decompress 0.33）→ 再换出 120（compress 0.9），汇总 `swap_in_kb=120 / zram_compress_ms=3.15 / zram_decompress_ms=0.33`（7.19 节）
- [ ] 能说清回归口径：`zram_compress` + c=1.0 + `order="adj"` 与不设 `zram_compress` 的旧 sim 账本逐字段一致（仅多 `zram_*_ms`）；c != 1.0 未设 `zram_compress` 构造报错；`SIM_FIELDS` 自动排除 None 嵌套配置（无新 what-if 轴）（7.19 节）
- [ ] 能说清新增性能基准 `bench_zram_compress.py` 的 3 项：`zram_compress_model`（2000 轮 × 64 进程、每轮合计 309.85、预算 2 000 ms）、`zram_compress_sim`（200 轮 × 走查 AB 2 步、每轮换出 402、预算 2 500 ms）、`zram_cost_order_sim`（200 轮 × 走查 AC adj/cost、累计 300×200 vs 150×200、预算 2 000 ms）（7.19 节）
- [ ] 能说清 `zram_compress.*` 是第八种 what-if 轴写法：`ZRAM_COMPRESS_FIELDS == {"compress_ms_per_mb", "incompressible_ms_per_mb", "decompress_ms_per_mb", "copy_ms_per_mb", "order"}`、`make_config` / `run_grid` 要求 `base.zram_compress` 非 None（否则 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`）、未知字段报 `未知的 ZramCompressConfig 字段`、裸名字落进 `无法识别的轴名`（提示列 `zram_compress.<字段>`）、非法值包成 `参数组合 {...} 非法: order 必须是 'adj' 或 'cost' 之一` / `compress_ms_per_mb 不能为负`（7.20 节）
- [ ] 能手算走查 AD 的 4 点：`swapped_kb [300, 300, 150, 150]`、`zram_used_kb`/`zram_peak_kb [200, 200, 50, 50]`、`zram_compress_ms [1.5, 2.25, 0.0, 0.75]`、`min_free_kb` 恒 500、`zram_decompress_ms` 恒 0.0；`marginal(order, swapped_kb) = {adj: 300.0, cost: 150.0}`、`marginal(compress, zram_compress_ms) = {0.0: 0.75, 5.12: 1.5}`、`pivot` 四格 `1.5 / 2.25 / 0.0 / 0.75`、`best` 是 `("cost", 0.0)`、`pareto(("zram_compress_ms", "swapped_kb"))` 只剩 p3、`maximize=("swapped_kb",)` 得 `[p1, p3]`、`score` 排名 `0.0 / 0.333333 / 0.666667 / 1.0` 与双指标 `0.0 / 0.333333 / 1.666667 / 2.0`（7.20 节）
- [ ] 能手算 `incompressible_ms_per_mb` 单轴（0.0 / 10.24，order=adj、b=5.12）只把 `zram_compress_ms` 从 0.75 抬到 2.25、账本（swapped 300 / zram 200 / free 500）不动；并解释为什么 `cost` 块里 h 不起作用（先换的 cheap c=1.0 全是可压缩页）（7.20 节）
- [ ] 能手算走查 AE 的 `zram_decompress_ms = [0.0, 0.025, 0.25, 0.275]`（`(c·kb·d + (1−c)·kb·k)/1024`，kb=100、c=0.5），并说出 4 点账本与走查 AB 一致（swapped 402 / zram 202 / compress 3.015 / swap_in 100 / pages 25 / min_free 500 / kswapd_steps 2）（7.20 节）
- [ ] 能说清 `cost_benefit` 的 7.20 增量：`OPTIONAL_AXES` 14 项（末尾 5 个 zram 轴）、`find` 14 个可选关键字、`COST_METRICS` 8 项（末尾 `zram_compress_ms / zram_decompress_ms`）、`CostBenefitRow` 补 2 个耗时指标 + 5 个轴快照（未扫取 `base.zram_compress`、None 取 `ZramCompressConfig()` 默认 `"adj"` / 0.0 × 4）、`CostBenefitReport` 补 5 个轴元组、`run_cost_benefit_scan` 补 5 个可选参数（空序列报 `<名> 不能为空`，接在 `swap_in_heat.fault_rate` 之后，order 最外、copy 最快）（7.20 节）
- [ ] 能手算走查 AF 的 4 行：`zram_compress_ms [1.5, 2.25, 0.0, 0.75]`、`swapped_kb [300, 300, 150, 150]`、`zram_peak_kb [200, 200, 50, 50]`、`peak_some` 恒 8.0、`compress_ms` 恒 0.0（swap_cost 系数全 0）、`kills` 0；快照 `order [adj, adj, cost, cost]`、`b [0.0, 5.12, 0.0, 5.12]`、h 10.24 / d 5.12 / k 0.512；并解释 `score({"zram_compress_order": 1.0})` 为什么报 `不是数值`（7.20 节）
- [ ] 能手算走查 AG 的 8 点顺序（`order × compress × incompressible`）与 `zram_compress_ms = [0.0, 1.5, 0.75, 2.25, 0.0, 0.0, 0.75, 0.75]`、`swapped_kb = [300, 300, 300, 300, 300, 150, 300, 150]`、`pivot_n` 四格 `0.375 / 1.875 / 0.375 / 0.375`、`pareto(("zram_compress_ms", "swapped_kb")) == [rows[5]]`；能解释 `(cost, 0.0, 0.0)` 与 `(cost, 5.12, 0.0)` 为什么 swapped 仍是 300（前者 b=h=0 → 两进程代价同为 0；后者 h=0 → 代价 `b/(1024×(1−1/R))` 与 c 无关 → costly 0.0075 == cheap 0.0075 → 同价回退 `(-adj, pid)` 先换 costly；h=0 整列 cost 序退化成 adj 序）；并说出未扫 zram 轴的两条回退断言（无 base：默认 `"adj"` / 0.0 × 4、耗时 0.0、swapped 150；base order=cost：快照取 base、`zram_compress_ms = 0.75`、`report` 轴元组为 `()`）（7.20 节）
- [ ] 能说清新增性能基准 `bench_zram_compress_axes.py` 的 2 项：`zram_compress_axis_grid`（200 轮 × 走查 AD 4 点、每轮换出 900 kB / 压缩 4.5 ms、预算 3 000 ms）与 `zram_compress_cost_benefit`（100 轮 × 走查 AF 4 行、每轮 4.5 ms / 900 kB、预算 4 000 ms），ci.yml 微基准 19 → 20 个脚本（7.20 节）
- [ ] 能手算 `cost_some(compress_ms) = round(compress_ms × some_per_compress_ms, 3)`（≤ 0 或系数 0 → 0.0；负数 / NaN 报 `some_per_compress_ms 不能为负`），并说清系数 > 0 且 `psi=None` 报 `zram_compress.some_per_compress_ms > 0 需要同时启用 psi（压缩代价的 some 增量经 PsiDynamics.add_some 叠加）`、系数 0 不要求 psi（7.21 节）
- [ ] 能手算走查 BD（c=0.5、k=4.0）：步 1 compress 2.25 → 9.0、some 2.0 → 11.0；步 2 换入 100（解压 0.275）→ 换出 102（0.765 → 3.06）、some 13.0 → 16.06；汇总 `zram_compress_ms=3.015 / zram_compress_cost_some=12.06 / psi_peak_some_avg10=16.06 / psi_full=0.0 / swapped_kb=402 / zram_used_kb=202 / min_free_kb=500 / kills=0`，k=0 基线账本逐字段一致、some 2.0 → 4.0、峰值抬升 12.06 == 累计代价（7.21 节）
- [ ] 能手算走查 BE（c=1.0、k=4.0）：步 1 换出 150（compress 0.75 → 3.0、some 5.0）；步 2 换入 100（解压 0.5）→ 换出 101（0.505 → 2.02、some 9.02）；汇总 `zram_compress_ms=1.255 / cost_some=5.02 / psi_peak=9.02 / swapped_kb=251 / zram_used_kb=50`，并说出 BD / BE 的耗时与 some 代价都比约 2.4 倍（非线性）、换出量 402 vs 251（7.21 节）
- [ ] 能手算走查 BF（k=32、`mem_total_kb=4_000`）：some 74.0 ≥ `psi_critical=70` → `psi_level="critical"`、`psi_triggered=True` → 旧路径杀唯一进程 `freed=800 → free=1_300`、`relieve → 29.6`、峰值保留 74.0、`reason="psi_critical"`；k=0 对照 `none` 不杀（free 500、zram 200、峰值 2.0）（7.21 节）
- [ ] 能手算走查 BG 的 5 点（k=0/4/16/17/32、`mem_total_kb=4_000`）：`cost_some=[0.0, 9.0, 36.0, 38.25, 72.0]`、`psi_peak=[2.0, 11.0, 38.0, 40.25, 74.0]`、`psi_some=[2.0, 11.0, 38.0, 40.25, 29.6]`、`kills=[0, 0, 0, 0, 1]`、`kill_steps=[(), (), (), (), (1,)]`，并说清 `zram_compress.*` 轴集合 5 → 6 由 `fields()` 自动推导（7.21 节）
- [ ] 能手算走查 BH（`some_threshold=10.0`、余量 100、k=4.0）：步 1 `observe` 2.0 < 10 不反压、代价 9.0 抬到 11.0；步 2 `observe` 13.0 ≥ 10 → 反压再换出 300（free 600、zram 402）→ 本步 compress 3.015 → 代价 12.06 → some 25.06；汇总 `swapped_kb=702 / backpressure_steps=1 / zram_compress_ms=5.265 / cost_some=21.06 / psi_peak=25.06 / min_free_kb=500`；k=0 反压永不触发（swapped 402 / some 4.0 / min_free 500）（7.21 节）
- [ ] 能手算走查 BI（`swap_cost = 2.0 / 5.12 / scope=all` + k=4.0）：步 1 线性 `0.586` + 非线性 `9.0` → some 11.586（`swap_compress_ms=1.5`）；步 2 `0.199 + 3.06` → some 16.845（`swap_compress_ms=0.51`）；汇总 `swap_cost_some=0.785 / zram_compress_cost_some=12.06 / swap_compress_ms=2.01 / psi_peak=16.845`，只开线性时峰值 `4.0 + 0.785 = 4.785`（7.21 节）
- [ ] 能说清 ok 步（free 600、没换出）不调用 `add_some`（cost 0.0、峰值 0.0）、`run_grid` 把非法取值 / 缺 psi 包成 `参数组合 {zram_compress.some_per_compress_ms=-1.0} 非法: some_per_compress_ms 不能为负`、以及新增性能基准 `bench_zram_compress_some.py` 的 4 项（helper 2000 轮 × 64 进程每轮 478.5、BD 200 轮、BG 100 轮 × 5 点、BH 200 轮，预算 2 000 / 2 500 / 3 000 / 2 500 ms），ci.yml 微基准 23 → 24 个脚本（7.21 节）
- [ ] 能说清 `cost_benefit` 第 15 轴 `zram_compress.some_per_compress_ms` 的写法：`OPTIONAL_AXES` 15 项（末尾 6 个 zram 轴）、`COST_METRICS` 9 项（末尾 `zram_compress_cost_some`）、`find` 15 个可选关键字、新轴接在 `zram_compress.copy_ms_per_mb` 之后作最内层；空序列报 `zram_compress_some_per_compress_ms 不能为空`，缺 `base.zram_compress` 报 `zram_compress.* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）`，负值包成 `参数组合 {...} 非法: some_per_compress_ms 不能为负`（7.22 节）
- [ ] 能手算走查 BJ（k ∈ 0/4/16/17/32、mem 4 000、1 步）：`zram_compress_cost_some=[0.0, 9.0, 36.0, 38.25, 72.0]`、`peak_some=[2.0, 11.0, 38.0, 40.25, 74.0]`、`kills=[0, 0, 0, 0, 1]`、`zram_used_kb=[200, 200, 200, 200, 0]`、`zram_peak_kb=[200]×5`、`swapped_kb=[300]×5`、`zram_compress_ms=[2.25]×5`，并说出 k=32 是 `psi_critical` 杀进程清空 zram（7.22 节）
- [ ] 能手算走查 BK（BD 两步 k ∈ 0/4/17）：`zram_compress_cost_some=[0.0, 12.06, 51.255]`、`peak_some=[4.0, 16.06, 55.255]`，账本恒 `swapped_kb=402 / zram_used_kb=202 / zram_compress_ms=3.015 / zram_decompress_ms=0.275 / swap_in_kb=100 / swap_in_pages=25 / min_free_kb=500 / kills=0`（7.22 节）
- [ ] 能手算走查 BL（BH 反压回路，阈值 10.0 / 余量 100，k ∈ 0/4）：k=4 `peak_some=25.06 / swapped_kb=702 / backpressure_swapped_kb=300 / backpressure_steps=1 / zram_compress_ms=5.265 / zram_compress_cost_some=21.06 / zram_used_kb=zram_peak_kb=402`；k=0 反压不触发（`peak_some=4.0 / swapped_kb=402 / zram_used_kb=202 / backpressure_steps=0 / cost_some=0.0`）（7.22 节）
- [ ] 能说清 `pareto(("zram_compress_cost_some", "zram_used_kb")) == [rows[0], rows[4]]` 的假收益陷阱、加 `kills` 后收敛为 `[rows[0]]`，以及 `score({"zram_compress_cost_some": 1.0})` 的 `[0.0, 0.125, 0.5, 0.53125, 1.0]`、加 `kills` 末位 2.0、`maximize` 反转 `[0.0, 0.46875, 0.5, 0.875, 1.0]`（7.22 节）
- [ ] 能手算走查 BM（`zram_compress.compress_ms_per_mb ∈ {0.0, 5.12}` × `zram_compress.some_per_compress_ms ∈ {0.0, 4.0}`）：`zram_compress_ms=[1.5, 1.5, 2.25, 2.25]`、`zram_compress_cost_some=[0.0, 6.0, 0.0, 9.0]`、`peak_some=[2.0, 8.0, 2.0, 11.0]`、`marginal(some)={0.0: 0.0, 4.0: 7.5}`、`marginal(compress)={0.0: 3.0, 5.12: 4.5}`、`pareto` 默认 `[rows[0]]` / `maximize=("zram_compress_ms",)` → `[rows[2]]`（7.22 节）
- [ ] 能说清未扫该轴的回退：无 `base.zram_compress` 时快照与指标均 0.0（`swapped_kb=150 / zram_used_kb=50 / peak_some=2.0`）；base 系数 4.0 时快照 4.0、c=1.0 一步 `zram_compress_ms=0.75 / zram_compress_cost_some=3.0 / peak_some=5.0`、`report` 轴元组 `()`；`bench_cost_benefit_zram_some.py` 3 项（BJ 60 轮、BM 100 轮 2×2 + pivot/marginal、query 5000 轮，预算 4 000 / 3 000 / 2 500 ms），ci.yml 微基准 24 → 25 个脚本（7.22 节）
