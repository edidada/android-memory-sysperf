# 10 内核内存水位线、kswapd 与 direct reclaim

> JD 能力点：Linux 内核内存回收机制（Framework + Kernel 联合调优的基础）。
> 对应代码验证：`code/python/sysperf/watermark.py`（解析 `/proc/zoneinfo`、计算水位、判定回收动作）
> 微基准：`code/python/benchmarks/bench_watermark.py`（GitHub Actions 运行，输出性能数据）。

## 1. 为什么系统性能工程师必须懂水位线

App 开发里遇到的是"我的进程被杀 / 卡了"；到了系统层，很多卡顿的直接原因是：

- 空闲内存跌破 **min 水位** → 分配内存的线程自己去做 **direct reclaim**（同步回收，线程被卡住）；
- 空闲内存在 **low 水位** 附近 → 唤醒 **kswapd** 后台回收，回收跟不上就继续掉到 min；
- PSI（`/proc/pressure/memory`）升高 → LMKD 开始杀进程（见 `knowledge/02-lmkd-psi.md`）。

所以"水位线"是把**内核回收**和**用户态 LMKD** 串起来的关键量。

## 2. zone 与 `/proc/zoneinfo`

Linux 把物理内存按用途分成 zone（常见 DMA / DMA32 / Normal / Movable），每个 zone 有独立的水位和空闲页计数：

```bash
adb shell cat /proc/zoneinfo | head -60
```

典型片段：

```
Node 0, zone   Normal
  pages free     2400
        min      2000
        low      2500
        high     3000
        spanned  262144
        present  262144
        managed  250000
        protection: (0, 1953, 1953, 1953)
```

字段含义：

| 字段 | 含义 |
| --- | --- |
| `pages free` | 当前真正空闲的页数（**按页计数，不是 kB**） |
| `min` / `low` / `high` | 三个水位（页） |
| `spanned` | 地址空间覆盖的页数 |
| `present` | 实际存在 RAM 的页数 |
| `managed` | 由内存管理子系统管理的页数（计算水位用） |
| `protection` | NUMA 内存保护区间的页数（可忽略） |

⚠️ 页大小不一定等于 4 KB：Android 15 引入 16 KB 页大小设备后，同样页数对应的字节数翻 4 倍。换算时要以 `getconf PAGESIZE` / 内核配置为准。

## 3. 水位线怎么算（经典比例 + scale factor）

经典近似（`vm.watermark_scale_factor = 0` 时）：

```
min : low : high = 1 : 1.25 : 1.5
```

也就是说：

- `min` 大致由 `vm.min_free_kbytes` 分摊到各 zone；
- `low = min * 5 / 4`（即 `min + min/4`）；
- `high = low + min/4`（即 `min * 3 / 2`）。

当 `vm.watermark_scale_factor` 非 0 时，水位间距会按 zone 的 `managed` 页数放大（降低大内存 zone 因比例过小导致回收不及时的风险）。真实计算在 `mm/page_alloc.c` 的 `__setup_per_zone_wmarks()` 中完成；本仓库 `watermark.py` 用的是教学简化模型：

```python
scaled = managed * scale_factor // 10000
min = max(min_free_kbytes, scaled)
gap = min // 4
low = min + gap
high = low + gap
```

> 面试时要说清：这是简化模型，真实内核还有高水位驱动 kswapd 停止回收、per-zone 边界、低内存设备 `min_free_kbytes` 放大等细节，去看 `mm/page_alloc.c` 核对。

## 4. 三个水位分别触发什么

```
分配内存（get_page_from_freelist）
   │
   ├─ free > high ────────────────► 正常分配
   │
   ├─ low <= free <= high ────────► 正常分配，但 kswapd 会被唤醒后台回收（异步）
   │
   ├─ min <= free < low ──────────► 分配走慢速路径：唤醒 kswapd 并等待回收
   │
   └─ free < min ─────────────────► 分配者线程进入 direct reclaim（同步回收）
                                         │
                                         ├─ 回收成功 → 继续分配
                                         └─ 回收失败 → 内核 OOM killer（按 oom_score_adj）
```

关键点：

1. **kswapd 是异步的**：平时在后台帮系统兜底，表现是"后台回收压力"（PSI some 轻微上升）；
2. **direct reclaim 是同步的**：发生在发起分配的那个线程上，如果这个线程是 UI 线程或主线程，表现出来就是掉帧/卡顿/ANR 诱因；
3. **内核 OOM killer 是最后一道防线**：它按 `oom_score_adj`（AMS 写入）挑进程，和 lmkd 是两套机制，日志里要区分（`dmesg` vs `logcat -b events` 的 `am_kill`）。

## 5. 与 Android 的关系

- **AMS** 通过 `/proc/<pid>/oom_score_adj` 把进程重要性告诉内核，这是两个杀手机制共享的"排序依据"；
- **LMKD** 主要看 PSI/水位/MemAvailable，在系统还没掉到内核 OOM 之前就先杀掉缓存进程（避免卡到 direct reclaim 再死机）；
- **ZRAM** 给 kswapd/direct reclaim 提供"换出匿名页"的去处（见 `knowledge/03-kernel-mm-zram-swap.md`）；
- **PSI** 把"direct reclaim 造成的 stall"暴露给用户态，是 lmkd 的触发信号（见 `knowledge/02-lmkd-psi.md`）。

## 6. 常用观测与调参

```bash
# 看各 zone 水位与空闲
adb shell cat /proc/zoneinfo

# 看全局水位相关参数
adb shell cat /proc/sys/vm/min_free_kbytes
adb shell cat /proc/sys/vm/watermark_scale_factor
adb shell cat /proc/sys/vm/swappiness
adb shell cat /proc/sys/vm/page-cluster

# 看内存压力
adb shell cat /proc/pressure/memory
adb shell cat /proc/vmstat | grep -E "pgscan|pgsteal|compact_stall|pgmajfault"
```

常见调参方向：

| 参数 | 作用 | 风险 |
| --- | --- | --- |
| `vm.min_free_kbytes` | 抬高 min 水位，更早触发回收 | 太高 → 可用内存变少、更容易杀进程；太低 → direct reclaim 卡顿 |
| `vm.watermark_scale_factor` | 放大水位间距（大内存 zone 更早回收） | 过大会让系统"提前紧张" |
| `vm.swappiness` | 换出匿名页倾向 | 过高 → swap/zram 抖动 |
| `vm.page-cluster` | swap 预读页簇 | 对 zram 场景常调小以降低延迟 |

> 调参必须配合 A/B 与量化指标（PSI、掉帧、冷启动 p95、被杀进程数），参考 `labs/lab03-psi-zram` 的方法。

## 7. 常见误区

1. 把 `/proc/zoneinfo` 里的页数直接当 kB 用（忘了乘页大小）；
2. 以为 `MemFree` 低就一定卡——`MemAvailable` 和 PSI 才是更好的判断依据；
3. 把内核 OOM 和 LMKD kill 混为一谈；
4. 只调 `min_free_kbytes` 不看 `low/high` 和 zone 分布。

## 8. 面试重点问题

1. `min / low / high` 三个水位分别对应内核的哪些行为？
2. kswapd 和 direct reclaim 的区别？为什么 direct reclaim 会导致卡顿？
3. `/proc/zoneinfo` 里 `pages free` 的单位是什么？16 KB 页大小设备有什么不同？
4. 如何判断一次卡顿是 direct reclaim 引起的？
5. 调整 `min_free_kbytes` 的收益和风险是什么？如何量化？

## 9. 自查清单

- [ ] 能在真机上读 `/proc/zoneinfo` 并说出各 zone 的 min/low/high 与 free
- [ ] 能解释 `pages free`、`managed` 的单位与用途
- [ ] 能画出"空闲内存下降 → kswapd → direct reclaim → OOM/lmkd"的流程图
- [ ] 能说出至少 3 个相关内核参数的作用与风险
- [ ] 能区分内核 OOM 日志与 lmkd 日志
