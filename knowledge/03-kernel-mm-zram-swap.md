# 03 内核内存管理（mm）与 ZRAM / Swap

> JD 能力点：Framework + Linux 内核联合调优、ZRAM / Swap / 内存回收。
> 对应代码验证：`code/python/sysperf/zram.py`（mm_stat 解析与压缩收益估算）。

## 1. 内核内存管理的最小必备认知

### 1.1 物理内存的四类"去向"

| 类别 | 说明 | `/proc/meminfo` 相关字段 |
| --- | --- | --- |
| 匿名页（Anon） | 进程堆、栈、Java 堆等（无文件后备） | `Active(anon)`、`Inactive(anon)`、`AnonPages` |
| 文件页（File/Page cache） | 代码段、文件映射、读缓存 | `Cached`、`Active(file)` |
| Slab / Kernel | 内核对象、dentry、inode | `Slab`、`SReclaimable`、`SUnreclaim` |
| 预留 / 空闲 | buddy allocator 管理 | `MemFree`、`MemAvailable` |

**`MemAvailable` 比 `MemFree` 更有意义**：它是内核估算的"不触发 swap 就还能分配给新应用的内存"，包含了可回收的 page cache。所以判断内存健康度优先看 `MemAvailable / MemTotal`，不能只看 `MemFree`。

### 1.2 水位线与回收

- 每个 zone 有三个水位：`min` / `low` / `high`；
- 空闲低于 `low` → 唤醒 **kswapd** 后台回收；
- 低于 `min` → 进程分配内存时触发 **direct reclaim**（同步回收，会卡住分配者，是卡顿的重要来源）；
- 回收对象：LRU 链表上的文件页（可丢弃/回写）与匿名页（需要 swap / zram）。

相关源码：`mm/page_alloc.c`、`mm/vmscan.c`、`mm/swap_state.c`、`mm/psi.c`。

### 1.3 OOM Killer

- 当回收后仍无法满足分配 → 内核 OOM killer 选 `oom_score_adj` 最高的进程杀掉；
- 分数来自 `/proc/<pid>/oom_score_adj`（AMS 写入）与内核的内在评分（RSS、页表等）；
- 日志：`dmesg | grep -i "killed process"` / `Out of memory`。**内核 OOM 与 lmkd kill 要区分开**。

## 2. ZRAM 原理

ZRAM 是一个**内存里的块设备**，充当压缩 swap：

```
匿名页需要换出
  → 写入 /dev/zram0（swap）
  → 内核用 comp_algorithm 压缩后存在 RAM 里
  → 再次访问时解压回内存（page fault）
```

- 好处：等价于"用 CPU 换内存"，延迟比磁盘 swap 低得多；
- 代价：压缩/解压消耗 CPU，解压发生在 page fault 路径上，可能造成卡顿（jank）；压缩率低于某个程度时收益变差。

### 2.1 常用 sysfs 文件

```bash
/sys/block/zram0/comp_algorithm   # 如 lz4 / lzo-rle / zstd
/sys/block/zram0/disksize         # zram 设备大小
/sys/block/zram0/mm_stat          # 见下表
/sys/block/zram0/reset            # 写入 1 重置（Android 有 writeback 相关能力）
```

`mm_stat` 字段（以你的内核版本实际输出为准）：

| 字段 | 含义 |
| --- | --- |
| `orig_data_size` | 压缩前总大小（bytes） |
| `compr_data_size` | 压缩后总大小 |
| `mem_limit` | 内存上限 |
| `mem_used_total` | 当前实际占用物理内存 |
| `mem_limit_max`、`mem_used_max` | 历史峰值 |
| `same_pages` | 去重页数量 |
| `pages_compacted` | 压缩整理页数 |
| `huge_pages` | 新内核才有 |

压缩比 = `orig_data_size / compr_data_size`；内存节省 = `orig_data_size - mem_used_total`。

### 2.2 相关内核参数

| 参数 | 作用 |
| --- | --- |
| `vm.swappiness` | 换出匿名页的积极程度（Android 上通常调得较高，如 100~200） |
| `vm.extra_free_kbytes` | 额外空闲水位（老设备常用） |
| `vm.min_free_kbytes` | 最小保留空闲 |
| `vm.watermark_scale_factor` | 水位间距缩放 |
| `vm.page-cluster` | swap 预读页簇大小（对 zram 影响大，常调到 0/1 降低延迟） |
| `zram` 的 `disksize` | 决定 swap 总容量（常见为 RAM 的 1.5~2 倍） |

### 2.3 Android 的 swap 演进

- ZRAM（内存内压缩 swap）并不是 Android 11 才引入：早期 Android（Android 4.x~5.x 起，Nexus 系列就用 zram 做 swap）已普遍使用 ZRAM，只是当时容量与策略较保守；
- Android 11 前后的变化是**策略协同**：引入 PSI 驱动回收、`zram writeback`（把冷页写回闪存）、以及更积极的 swap 调参来提升多任务留存；
- Android 13/14+ 引入 memory offloading 等方向（把冷页/冷进程内存卸载到闪存或远端），具体以 AOSP 与厂商实现为准；
- Android 15 引入 16KB page size 设备，会改变页粒度相关的内存开销（见 `knowledge/07-android-14-16-memory-changes.md`）。

## 3. 从 App 视角理解 swap 与卡顿

- Java 堆里的对象如果被换出到 zram，再次访问会触发缺页 → 解压 → 恢复；
- 用户感知可能就是"切回后台应用时卡一下"；
- 所以**后台留存率↑ 和 卡顿↑ 存在 trade-off**，这是系统性能团队要做的核心平衡，不是越多 swap 越好。

## 4. 常用观测命令

```bash
adb shell cat /proc/meminfo | grep -E "MemTotal|MemFree|MemAvailable|Swap|Cached|AnonPages|Slab"
adb shell cat /proc/swaps
adb shell cat /sys/block/zram0/mm_stat
adb shell cat /sys/block/zram0/comp_algorithm
adb shell cat /proc/sys/vm/swappiness
adb shell cat /proc/vmstat | grep -E "pswpin|pswpout|pgmajfault|compact_stall"
adb shell dmesg | grep -iE "oom|killed process|zram"
```

## 5. 面试重点问题

1. `MemFree` 和 `MemAvailable` 的区别？为什么优化要以 `MemAvailable` 为准？
2. kswapd 和 direct reclaim 的区别？为什么 direct reclaim 会导致卡顿？
3. ZRAM 是怎么工作的？它和磁盘 swap 的延迟差异在哪？
4. 如何量化 ZRAM 参数调优的收益和代价？
5. 内核 OOM killer 和 LMKD 的关系，怎么区分现场是谁杀的？

## 6. 自查清单

- [ ] 能解释 `MemAvailable` 的计算含义
- [ ] 能读 `mm_stat` 并手算压缩比
- [ ] 能说出 3 个影响 swap 行为的内核参数
- [ ] 能分析一次 direct reclaim 造成的卡顿（配合 perfetto）
