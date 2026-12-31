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
