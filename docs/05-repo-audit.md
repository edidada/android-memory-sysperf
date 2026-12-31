# 仓库全面审核报告（Code & Docs Audit）

> 审核范围：`edidada/android-memory-sysperf`（`main` 分支，基线 commit `6b070c2f0e76c87fe1e2671f6c8556cd5b53183e`）
> 审核时间：2026-12-31
> 审核环境：阿里云 ECS（Ubuntu Linux，Python 3.14.4、gcc 15.2.0、OpenJDK 25.0.5.1；未安装 `pytest` 与 `javac`）

---

## 1. 总体结论

仓库整体定位清晰、结构完整，围绕「Android 系统内存性能调优专家」JD 形成了 **JD 拆解（`docs/`）→ 原理知识（`knowledge/`）→ 实操实验（`labs/`）→ 采集脚本（`scripts/`）→ 最小验证代码与 CI（`code/` + `.github/workflows/ci.yml`）** 的闭环，且各模块均坦诚标注了“教学/验证模型 vs AOSP 真实实现”的边界，适合技术积累与面试准备。

本次审核共覆盖仓库全部 47 个非 `.git` 文件，发现 **2 个高优先级脚本解析 Bug（真机环境下会导致统计失真或匹配失败）**、**若干中等优先级代码边界与文档勘误**，以及 **CI 覆盖盲区**。

---

## 2. 本机验证实测结果

在 ECS 上对仓库代码与脚本进行了不修改源码的验证（仅编译产物输出至 `/tmp` 并清理）：

| 检查项 | 执行命令 | 实测结果 | 说明 |
| --- | --- | --- | --- |
| Shell 语法 | `bash -n scripts/mem_snapshot.sh` | 通过 | 仅做语法检查，未连真机执行 |
| Python 编译 | `python3 -m py_compile scripts/*.py code/python/sysperf/*.py code/python/tests/*.py` | 通过 | 全量 `.py` 无语法错误 |
| Python 单测 | `python3 -m pytest -q tests` / `unittest discover` | 未完成（缺 `pytest`） | ECS 未装 `pytest`，7 个导入 `pytest` 的测试文件报错；未在无 `pytest` 环境下运行 |
| C 编译与自测 | `gcc -std=c11 -Wall -Wextra -Werror -O2` 编译 `test_psi_parse.c` 与 `psi_monitor.c` | 通过 | `ALL C PSI TESTS PASSED (13 checks)`；`psi_monitor` 运行 `fixtures/psi_memory.txt` 与 `--help` 正常 |
| Java 自测 | `java code/java/OomAdjSimulator.java` | 通过 | `ALL JAVA TESTS PASSED (13 checks)`；ECS 无 `javac`，使用 OpenJDK 25 单文件模式运行 |

---

## 3. 重点问题清单（按优先级排序）

### P0（高优先级：真机采集与解析会直接出错）

1. **`scripts/meminfo_diff.py` 会重复累加段落并误把内存分类当成进程**
   - **位置**：`scripts/meminfo_diff.py` 第 14、18-28 行
   - **原因**：`dumpsys meminfo` 输出包含 `Total PSS by process:`、`Total PSS by OOM adjustment:` 和 `Total PSS by category:` 多个段落，行格式均为 `<数值> kB: <名称>`。当前 `ROW = re.compile(r"^\s*([\d,]+)\s+kB:\s+(\S+)")` 未限制只解析 `Total PSS by process:` 段落，导致：
     1. 同一进程在 `by process` 和 `by OOM adjustment` 中被重复累加（PSS 翻倍）；
     2. `by category` 中的 `Native`、`Dalvik`、`.so` 等分类被当成进程名混入 Top 列表。
   - **建议**：在进入 `Total PSS by process:` 后开始解析，遇到空行或下一个 `Total PSS by ...:` 标题即停止；同时清理未使用的 `defaultdict`（第 9 行）和 `TOTAL_ROW`（第 15 行），并对 `--top` 缺少参数或非数字做好校验。

2. **`scripts/parse_lmkd.py` 的 `am_kill` 正则与现代 AOSP 日志格式不匹配**
   - **位置**：`scripts/parse_lmkd.py` 第 12-15 行；配套文档 `knowledge/02-lmkd-psi.md` 第 79 行
   - **原因**：现代 AOSP（`EventLogTags`）中 `am_kill` 标准格式为 5 元组 `[User,PID,Process Name,OOM Adj,Reason]`（第 3 个字段是进程名字符串，不是整数 adj），而当前正则 `r"am_kill.*?:\s*\[(\d+),(\d+),(-?\d+),([^\]]+)\]"` 写死了 4 元组且第 3 项为整数，真机抓取的 `am_kill` 会匹配失败；此外新版 `lmkd` 主日志可能输出 `oom_score_adj` 而非 `oom_adj`。
   - **建议**：同时兼容 4 元组与 5 元组 `am_kill`（并能从 5 元组中提取 `Process Name`），以及 `lmkd` 主日志中的 `oom_adj` / `oom_score_adj` 两种写法，并补充单元测试样例。

---

### P1（中优先级：模型边界与工具链完备性）

3. **`code/python/sysperf/cgroup.py` 在 hybrid cgroup 模式下可能选错路径**
   - **位置**：`code/python/sysperf/cgroup.py` 第 38-44 行 `find_memory_cgroup()`
   - **原因**：在同时存在 cgroup v1（`5:memory:/...`）和 v2 统一挂载（`0::/...`）的 hybrid 环境（部分 Android 设备常见）中，函数返回遍历到的第一条命中项；若 `0::` 在前，会误返回统一层级路径而非 `memory` 控制器路径。
   - **建议**：优先查找 `controllers` 显式包含 `"memory"` 的条目，找不到时再回退到 `hierarchy == "0"` 的 v2 统一条目。

4. **`code/python/sysperf/lmkd.py` 缺省字段处理与文档细节不一致**
   - **位置**：`code/python/sysperf/lmkd.py` 第 66、70-74 行
   - **原因**：
     1. `p.get("oom_score_adj", 0) >= 0` 在字典缺失 `oom_score_adj` 时会默认当 `0`（可杀），在防御性上不如跳过或显式校验；
     2. `kill_heaviest=True` 时 key 为 `(adj, rss_kb, pid)`（同 RSS 取大 pid），`False` 时为 `(adj, -pid)`（取小 pid），与 docstring 只说明后者略不一致；
     3. `decide_kill_level` 仅参考了 `psi_some_avg10`，未区分 `full`（而真实 `lmkd` 的 critical 判定主要关注 complete stall）。

5. **`code/c/psi_parse.c` 与 `psi_monitor.c` 的输入健壮性**
   - **位置**：`code/c/psi_parse.c` 第 13、36、43-49 行；`code/c/psi_monitor.c` 第 26、54 行
   - **原因**：
     1. `parse_psi_text` 未对 `out` 判空且未自动 `memset(out, 0, sizeof(*out))`，依赖调用方初始化；
     2. `sscanf` 无法拦截数字后粘连尾部垃圾字符（如 `total=100abc` 仍返回 `matched == 5`）；
     3. `psi_monitor.c` 用 `atof` 解析阈值无法识别非法参数，且 `threshold > 0.0` 限制无法传入 `0.0` 阈值。

6. **`scripts/mem_snapshot.sh` 缺少 Lab02/03/04 所需的内核与冻结状态采集**
   - **位置**：`scripts/mem_snapshot.sh` 第 38-50 行
   - **建议补充**：`/sys/block/zram0/mm_stat`、`/proc/vmstat`（或过滤 `pswpin`/`pswpout`/`pgmajfault`）、`/proc/cgroups`、`settings get global cached_apps_freezer` 以及 `logcat -d -s lmkd`，以便直接支撑 `labs/lab01~lab04` 的数据闭环。

7. **`.github/workflows/ci.yml` 尚未覆盖 `scripts/` 与全部文档检查**
   - **位置**：`.github/workflows/ci.yml` 第 59-80 行
   - **原因**：`shell-check` 未检查 `scripts/meminfo_diff.py` 和 `scripts/parse_lmkd.py`（两个脚本目前均无自动化测试）；`docs-check` 只检查了 4 个文件存在性，未覆盖 `knowledge/01~08`、`docs/02~04`、`labs/lab01~05`。

---

### P2（低优先级：文档勘误与易混细节）

| 文件 | 位置 | 问题描述 | 修改建议 |
| --- | --- | --- | --- |
| `knowledge/01-ams-process-priority.md` | 第 21 行、第 54 行 | 第 54 行 `adjs 上限` 笔误；新版本 AOSP 中 `setAdj` 等多已拆入 `ProcessStateRecord.java` | 改为 `adj 上限`；补充 `ProcessStateRecord` 说明 |
| `knowledge/02-lmkd-psi.md` | 第 52 行、第 79 行 | 第 52 行 `low（MEDIUM）` 表述易混淆；第 79 行 `am_kill` 缺进程名字段 | 明确 `psi_partial_stall_ms` 对应 `MEDIUM`；更新为 5 元组 `[user,pid,proc,adj,reason]` |
| `knowledge/03-kernel-mm-zram-swap.md` | 第 85 行 | “Android 11 前后开始用 ZRAM + swap”偏保守 | 修正为早期 Android 即已引入 ZRAM，Android 11+ 侧重与 PSI/writeback 协同 |
| `knowledge/06-perfetto-trace.md` | 第 42 行 | 表格保留了草稿字符 `java_heap? 视版本` | 改为 `android.java_hprof`（配合配置说明） |
| `knowledge/09-interview-qa.md` | 第 88 行 | `STARD 结构` 笔误 | 改为 `STAR 结构`（对应 `docs/03`） |
| `code/python/sysperf/zram.py` | 第 7-17 行 | `MM_STAT_FIELDS` 前 6 项单位为 bytes，后 3 项（`same_pages` 等）为 pages | 在注释/docstring 补充单位说明避免误用 |
| `code/python/sysperf/perfetto_config.py` | 第 30-47 行 | 配置草稿缺少 `target_buffer: 0` | 可补充 `target_buffer: 0` 使生成的 `pbtxt` 更接近直接可用配置 |
| `code/java/OomAdjSimulator.java` | 第 16、90 行 | 定义了 `BACKUP_APP_ADJ = 300` 未使用；`pickVictim` 未过滤 `adj < 0` | 补充备份条件或标注保留常量，并加 `adj < 0` 保护 |

---

## 4. 后续建议动作

1. **优先修复 `scripts/meminfo_diff.py` 与 `scripts/parse_lmkd.py`**，并为两者补齐 fixture 测试接入 `.github/workflows/ci.yml`。
2. **修正 `cgroup.py` hybrid 查找优先级**，以及 `knowledge/` 中的 5 处笔误/格式对齐。
3. 本文件仅作审核报告新增，尚未提交与推送；确认内容后可根据需要决定是否将本次审核报告纳入版本控制或按清单逐项修复后再统一提交。

---

## 5. 修复追踪（截至 `7a8d8cb`，2026-12-31）

> 本节在审核报告入库（`ea5ad85`）后由主开发环境（Win11 工作副本）补充，用于对照第 3 节清单的落地情况。第 1~4 节保持审核时原貌不改；上文第 4 节末尾「尚未提交与推送」一句已被 `ea5ad85` 取代。审核基线 `6b070c2` 之后仓库又推进了 7 个能力点，详见 5.3。

### 5.1 第 3 节清单逐项状态

| 编号 | 问题摘要 | 状态 | 修复 commit | 关键改动 | 验证 / 回归依据 |
| --- | --- | --- | --- | --- | --- |
| P0-1 | `meminfo_diff.py` 未限定 `Total PSS by process:` 段，重复累加 + 分类混入 | ✅ 已修复 | `7b49cb2`（微基准预算调整 `f71f86f`） | 解析逻辑下沉到 `code/python/sysperf/meminfo_diff.py`，只在 `Total PSS by process:` 段内解析，遇到下一个 `Total PSS by ...:` 标题或空行即停；清理未用的 `defaultdict` / `TOTAL_ROW`；`scripts/meminfo_diff.py` 改为薄 CLI，`--top` 缺参数或非正整数报错 | `tests/test_meminfo_diff.py` 6 例（含 A/B fixture 对比）；`benchmarks/bench_parsers.py`：`diff_meminfo` 200 进程 ×1000 次 143.710 ms（预算 400 ms）；CI `scripts-check` 用 fixture 实跑脚本 |
| P0-2 | `parse_lmkd.py` `am_kill` 只认 4 元组、第 3 项写死整数 | ✅ 已修复 | `7b49cb2`（fixture 期望修正 `96bd193`） | 新增 `code/python/sysperf/lmkd_log.py`：`parse_kill_log` 同时兼容 5 元组 `[user,pid,proc,adj,reason]` 与旧 4 元组、同时识别 `oom_adj` / `oom_score_adj` 写法，`KillRecord` 保留进程名；脚本改薄 CLI | `tests/test_lmkd_log.py` 7 例，fixture `tests/fixtures/lmkd_events.txt`；`bench_parsers.py::parse_kill_log` |
| P1-3 | `cgroup.py` hybrid 模式下可能选错 memory 路径 | ✅ 已修复 | `d6d58fb` | `find_memory_cgroup()` 优先返回 `controllers` 显式含 `memory` 的 v1 条目，其次回退 `hierarchy == "0"` 的 v2 统一条目，都没有抛 `ValueError` | `tests/test_cgroup.py` 9 例；`bench_policy.py::find_memory_cgroup_hybrid` 29.319 ms（预算 300 ms） |
| P1-4 | `lmkd.py` 缺省 adj 当 0、同分规则与 docstring 不一致、未区分 PSI full | ✅ 已修复 | `d6d58fb` | ① 缺 `oom_score_adj` 的条目直接跳过；② 过滤 `adj < 0` 的系统关键进程；③ 同分规则写入 docstring：`kill_heaviest=True` 按 `(adj, rss_kb, pid)` 取大，`False` 按 `(adj, -pid)` 取小；④ `decide_kill_level` 新增 keyword-only `psi_full_avg10`、`psi_full_critical=40.0`：full ≥ 40 → CRITICAL，full ≥ `psi_medium` → 至少 MEDIUM | `tests/test_lmkd.py` 12 例；`bench_policy.py::decide_kill_level` 55.356 ms（预算 400 ms） |
| P1-5 | `psi_parse.c` 判空/清零/尾部垃圾；`psi_monitor.c` `atof` 且不能传 0 阈值 | ✅ 已修复 | `d6d58fb` | `psi_parse.c`：`out == NULL` 返回错误码 + 自动 `memset(out, 0, sizeof(*out))`；`sscanf` 追加 `%n` 校验数字后粘连垃圾（`total=100abc` 拒收）；`psi_monitor.c`：`strtod` + `endptr` 严格解析阈值，允许 `0.0`，非法/超参返回退出码 2 | C job：`ALL C PSI TESTS PASSED (23 checks)`（原 13）+ `psi_monitor CLI robustness OK` |
| P1-6 | `mem_snapshot.sh` 缺 Lab02~04 所需采集 | ✅ 已修复 | `d6d58fb` | 补采 `/sys/block/zram0/mm_stat`、`/proc/vmstat`、过滤后的 `vmstat_swap`（pswpin/pswpout/pgmajfault/pgscan/pgsteal/workingset_refault）、`/proc/cgroups`、`settings get global cached_apps_freezer`，以及 `logcat -b events` 过滤的 `lmkd_events.txt` 与 `logcat -s lmkd` 的 `lmkd_main.txt` | CI `scripts-check`：`bash -n scripts/mem_snapshot.sh`（真机采集待 lab 验证） |
| P1-7 | CI 未覆盖 `scripts/` 与全部文档 | ✅ 已修复 | `7b49cb2`（scripts-check）、`d6d58fb` 起 docs-check 扩为全量清单 | `shell-check` 升级为 `scripts-check`：`bash -n` + `py_compile` + 三个脚本 CLI 实跑 fixture；`docs-check` 改为循环 `test -f`，覆盖 knowledge 00~12、docs 01~05、labs 5 份、全部测试报告 | CI run `52911239602`（HEAD `7a8d8cb`）：5 个 job 全 success（pytest 150 passed、C 23 checks、Java 20 checks、scripts-check OK、docs-check OK） |

### 5.2 P2 逐条状态（均在 `19192f3` 修复）

| 文件 | 问题 | 状态与改动 |
| --- | --- | --- |
| `knowledge/01-ams-process-priority.md` | `adjs 上限` 笔误、缺 `ProcessStateRecord` 说明 | ✅ 改为 `adj 上限`，补充新版本 AOSP 中 `setAdj` 等拆入 `ProcessStateRecord.java` 的说明 |
| `knowledge/02-lmkd-psi.md` | `low（MEDIUM）` 易混、`am_kill` 缺进程名 | ✅ 明确 `psi_partial_stall_ms` 对应 `MEDIUM`；`am_kill` 更新为 5 元组 `[0,1234,com.example,950,empty]` |
| `knowledge/03-kernel-mm-zram-swap.md` | 「Android 11 前后开始用 ZRAM + swap」偏保守 | ✅ 改为早期 Android 已引入 ZRAM、Android 11 前后变化在 PSI 驱动回收 / zram writeback 等策略协同 |
| `knowledge/06-perfetto-trace.md` | 草稿字符 `java_heap? 视版本` | ✅ 改为 `android.java_hprof`（配合 heapprofd 配置） |
| `knowledge/09-interview-qa.md` | `STARD 结构` 笔误 | ✅ 改为 `STAR 结构` |
| `code/python/sysperf/zram.py` | `mm_stat` 前 6 项 bytes、后 3 项 pages 未注明 | ✅ docstring + 注释补齐单位说明，新增 `PAGE_UNIT_FIELDS` 常量 |
| `code/python/sysperf/perfetto_config.py` | 配置草稿缺 `target_buffer: 0` | ✅ 两种配置的每个 `data_sources` 项均写入 `target_buffer: 0`；`tests/test_perfetto_config.py` 9 例 + `bench_config.py::build_trace_config` ×3000 总 2.132 ms（预算 500 ms） |
| `code/java/OomAdjSimulator.java` | `BACKUP_APP_ADJ` 未使用、`pickVictim` 未过滤 `adj < 0` | ✅ 新增 `SYSTEM_ADJ = -900` 与 `backupAgent()`（映射到 `BACKUP_APP_ADJ`），`pickVictim` 过滤 `adj < 0`；自测 13 → 20 checks |

### 5.3 审核未覆盖的新增能力点（基线 `6b070c2` 之后）

| commit | 新增内容 |
| --- | --- |
| `589a249` | `watermark.py`：内核水位线（min/low/high 1:1.25:1.5、`scale_factor` 抬升）、`reclaim_action`（OK/KSWAPD/DIRECT_RECLAIM）、`parse_zoneinfo`；`knowledge/10` |
| `9479390` | `ftrace_startup.py`：atrace 切片 / 冷启动阶段 / `sched_switch` runnable 延迟；`perfetto_config.build_memory_trace_config`（ftrace/atrace/meminfo/vmstat 数据源与计数器清单）；`knowledge/06` 扩写 |
| `e28d793` | `keepalive_policy.py`：前台服务/绑定/作业保活下的冻结资格、JobScheduler 24h 配额与深度 Doze 唤醒约束；`knowledge/05`、`knowledge/07` 扩写 |
| `cc238d2` | `reclaim_sim.py`：端到端内存回收仿真（水位 → 文件页 → zram 换出 → LMKD 杀进程）；`knowledge/12`；CI actions 升级 `checkout@v5` / `setup-python@v6` / `setup-java@v5` |
| `ed7f796` | `psi_dynamics.py`：PSI some/full 教学动态模型；`reclaim_sim` 接入 PSI 触发路径（`psi_kill_level`、`psi_critical` 杀进程、`relieve` 折扣）；`knowledge/12` 新增第 7 节 |
| `61ecb54` 等 | `tests-reports/` 8 份测试报告（11:26、11:43、12:08、12:27、12:47、13:07、13:27、13:48）与 `PROGRESS.md` 进度记录 |

### 5.4 结论与遗留

- 截至 `7a8d8cb`，本报告第 3 节列出的 P0（2 项）、P1（5 项）、P2（8 条）**已全部修复并纳入 CI 回归**，最新 CI run `52911239602` 5 个 job 全 success。
- 尚未处理：本报告仅审核到基线 `6b070c2`，5.3 列出的 5 个新模块与新文档**尚未经过第二轮独立审核**（`PROGRESS.md` 候选清单第 1 项「外部审核报告补审」）。
- 已知保留项（非审核要求，来自各轮报告遗留）：`lmkd.py` 高级策略（swap 余量、thrashing、refault、upgrade/downgrade pressure）未补齐；`psi_dynamics.py` 为线性近似（真实内核为 10s/60s/300s 窗口）；`mem_snapshot.sh` 新增采集项仅过 `bash -n`、未真机验证。
