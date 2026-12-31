# dumpsys meminfo 与 LMKD / am_kill 日志：真机采集解析实战

> 对应 JD 要求：LMKD / oom_adj / 内存剖析（perfetto、dumpsys、procrank、logcat）
> 对应代码：`code/python/sysperf/meminfo_diff.py`、`code/python/sysperf/lmkd_log.py`、`scripts/meminfo_diff.py`、`scripts/parse_lmkd.py`
> 对应审核问题：`docs/05-repo-audit.md` 的 P0-1（meminfo 段落重复累加）、P0-2（am_kill 5 元组不兼容）

## 1. 为什么 App 开发要懂这两样

只会 App 开发时，看内存问题通常靠 Android Studio Profiler + `onTrimMemory`。
而系统内存调优岗要求你**能从设备抓下来的原始文本里还原整条链路**：

```
dumpsys meminfo（当前谁占了内存、按进程/按 adj/按类别）
  + /proc/pressure/memory（系统是否已经卡在等内存）
  + lmkd / events 日志（谁被杀了、为什么杀、杀之前 adj 多少）
  + /proc/zoneinfo、zram mm_stat（内核回收与压缩收益）
  = 能回答「为什么这个进程被选中」「杀完之后内存降了多少」「下次怎么调」
```

`dumpsys meminfo` 和 `logcat -b events` / `logcat -s lmkd` 是安卓系统性能工程师每天都要看的"原始证据"。

## 2. `dumpsys meminfo` 输出结构

`adb shell dumpsys meminfo`（或指定包名 `dumpsys meminfo com.example.app`）典型输出：

```
Applications Memory Usage (in Kilobytes):
Uptime: 123456 Realtime: 123456

Total PSS by process:                 ← 每行一个进程：PSS 值 kB + 名称 + (pid / activities)
    120000 kB: com.example.app (pid 1234 / activities)
     45000 kB: com.example.app:remote (pid 5678)
     30000 kB: com.android.systemui (pid 901)

Total PSS by OOM adjustment:          ← 同样的行格式，但按 oom_adj 分组/汇总
    150000 kB: Native
    120000 kB: Foreground
     45000 kB: Cached

Total PSS by category:                ← 同样的行格式，但按内存类别
    180000 kB: Native
     60000 kB: Dalvik
     20000 kB: .so

Total RAM: 8,000,000 kB
Free RAM: 2,000,000 kB
...
```

### 2.1 指标含义（面试常问）

| 指标 | 含义 | 用途 |
| --- | --- | --- |
| PSS（Proportional Set Size） | 进程独占内存 + 共享内存按共享进程数平摊 | 系统按 PSS 计"谁占得多"，`by process` 段默认是 PSS |
| USS | 仅进程独占的内存 | 进程被杀能释放多少的近似上限 |
| RSS | 进程实际映射的物理页总和（含未平摊共享） | 对比 PSS 可看共享内存占比 |
| SwapPss | PSS 中被换出到 ZRAM/Swap 的部分 | 看"压缩/换出后实际占用" |

为什么系统按 PSS 排序：共享库/ashmem 被多个进程映射，用 RSS 会重复统计。
`dumpsys meminfo -s` 会按类别（Native / Dalvik / Gfx / GL / .so / .dex ...）展开，`-a` 输出全部进程。

### 2.2 解析的坑（本次修复的 P0-1）

三段 `Total PSS by ...` 的**行格式完全一样**：`<数值> kB: <名称>`。
如果用一个正则扫全文并累加：

1. 同一进程在 `by process` 与 `by OOM adjustment` 各出现一次 → PSS 翻倍；
2. `by category` 的 `Native`、`Dalvik`、`.so` 被当成进程名混入 Top 列表。

正确做法：**限定段落**——定位 `Total PSS by process:` 标题后逐行匹配，遇到第一个
非数据行（空行或下一个段落标题）就停止。仓库里 `sysperf/meminfo_diff.py` 就是这么做的：

- `parse_dumpsys_meminfo(text)`：只解析 `Total PSS by process:` 段，同名多进程累加
  （`com.foo` 主进程 + 子进程在快照里分行列出）；
- `diff_meminfo(before, after)`：按增量从大到小排序（同增量按名字升序，保证输出稳定），
  用于两次快照对比看"谁涨了、谁释放了"。

### 2.3 增量对比的典型场景

- 操作前后各抓一次（如冷启动、滑动 Feed、切后台），`meminfo_diff` 找增量最大的进程；
- 结合 `by OOM adjustment` 看增量落在 Cached 还是 Foreground：Cached 涨通常可被回收，
  Foreground 涨更多是真实业务内存增长/泄漏；
- 配合 `Total PSS by category` 判断是 Native 泄漏（so/malloc）还是 Java 堆增长。

## 3. LMKD 与 AMS 的 kill 日志

一次进程被杀，可能留下两条不同来源的记录：

### 3.1 events 日志里的 `am_kill`（AMS 上报）

`adb logcat -b events | grep am_kill`，现代 AOSP（`EventLogTags.logtags`）是 **5 元组**：

```
am_kill: [0,1234,com.example.app,900,empty]
          │  │    │                 │    └─ reason（kill 原因，如 empty / low memory）
          │  │    │                 └────── oom_score_adj
          │  │    └──────────────────────── 进程名 Process Name
          │  └───────────────────────────── pid
          └──────────────────────────────── user id
```

旧版/部分裁剪 ROM 是 **4 元组**：`am_kill: [0,1234,900,empty]`（没有进程名字段，第 3 项就是 adj）。

本次修复（P0-2）：旧解析正则只认 4 元组且要求第 3 项是整数，真机上 5 元组会**全部匹配失败**。
`sysperf/lmkd_log.py` 的 `parse_am_kill()` 先按 5 元组 `\[(\d+),(\d+),([^,]+),(-?\d+),(.*)\]` 匹配，
失败再按 4 元组匹配；`reason` 允许含空格（如 `low memory`）。

### 3.2 lmkd 主日志（native 守护进程直接输出）

`adb logcat -s lmkd`：

```
lmkd: Kill 'com.example.heavy' (3333), uid 10234, oom_adj 950 to free 51234kB
```

新版 lmkd 也可能输出 `oom_score_adj`，所以正则为 `oom_(?:score_)?adj (-?\d+)`。
`parse_lmkd_kill()` 解析出 name / pid / uid / adj，`source="lmkd"`。

### 3.3 两条记录的关系与去重注意

- lmkd 决定杀谁 → `kill(pid, SIGKILL)` → AMS 收到死亡通知，记 `am_kill`；
- 所以同一次杀进程，**events 日志和 lmkd 主日志可能各有一条**。
  只抓 events 或用 `parse_kill_log()` 同时解析混合日志时，统计"总 kill 次数"可能偏大；
  真要精确去重可用 `(pid, adj, 时间窗)` 近似合并，这是后续可扩展点。
- `summarize(records)` 给出：总数、按 reason、按 adj、按进程名（4 元组无名字时回退为 pid 字符串）。

## 4. 一条完整的排查链路（怎么把知识串起来）

1. `adb shell dumpsys meminfo` 抓前后两次 → `meminfo_diff` 找增量最大进程；
2. `adb logcat -b events | grep am_kill` / `adb logcat -s lmkd` 看它是否被杀、adj 多少、reason；
3. `adb shell cat /proc/pressure/memory` 看当时 some/full 是否飙高；
4. `adb shell cat /proc/zoneinfo` + `sysperf/watermark.py` 判断是 kswapd 还是 direct reclaim；
5. `adb shell cat /sys/block/zram0/mm_stat` + `sysperf/zram.py` 看压缩比与换出收益；
6. 结论：是"杀得太晚（PSI 长时间 critical）"、"杀错人（adj 给高了）"还是"内存涨在 Cached 可回收部分"。

## 5. 常见误区

- 把 `by OOM adjustment` / `by category` 当进程列表（本轮修复的 P0-1）；
- 以为 `am_kill` 第 3 项一定是 adj（现代是进程名，本轮修复的 P0-2）；
- 用 RSS 比较进程占用，得出"共享库占了几百 MB"的错误结论；
- 只看 lmkd 主日志不看 events：AMS 侧还有 `am_proc_died`、`am_proc_start` 可对照恢复行为；
- `Total RAM` / `Free RAM` 里的 `Free RAM` 包含 Cached，不等于"可用"——要看 `Free RAM` 与
  MemAvailable 的口径差异（见 `knowledge/03`）。

## 6. 面试题

1. PSS 和 RSS 的区别？为什么系统淘汰进程用 PSS 排序？
2. `dumpsys meminfo` 里 `Total PSS by process`、`by OOM adjustment`、`by category` 三段分别回答什么问题？
3. `am_kill` 日志 5 个字段各是什么？4 元组和 5 元组怎么兼容解析？
4. lmkd 杀进程后 AMS 做了什么？events 日志里能观察到哪些事件？
5. 给你两份 dumpsys meminfo 快照，如何判断是 Java 堆泄漏还是 Native 泄漏？

## 7. 自查清单

- [ ] 能用 adb 抓 `dumpsys meminfo`、`logcat -b events`、`logcat -s lmkd` 并保存成文件；
- [ ] 能说出 PSS/USS/RSS/SwapPss 区别；
- [ ] 知道 `Total PSS by ...` 多段落同构行会导致什么解析错误，以及如何按段落截断；
- [ ] 能写出同时兼容 `am_kill` 4/5 元组与 lmkd `oom_adj`/`oom_score_adj` 的正则；
- [ ] 能把 meminfo 增量、am_kill、PSI、zoneinfo、zram 串成一条证据链。
