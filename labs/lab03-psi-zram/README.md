# Lab03：PSI 与 ZRAM 调优

## 目标
掌握 PSI 内存压力感知与 ZRAM/Swap 调参，产出可量化的 A/B 对比。

## 步骤
1. 记录当前 `swappiness`、`zram comp_algorithm`、zram 大小（`cat /proc/swaps`）
2. 基线：连续 3 次采集 `procrank` + `meminfo` + PSI（脚本可复用 lab01）
3. 调整参数（如 swappiness 60 → 100 / zram 算法 lz4 → zstd），重启/重新触发后台压力
4. 同样方式 3 次采集，对比可用内存、被杀进程数、卡顿情况

## 验收问题
- ZRAM 提升可用内存的代价是什么？在低端机上为什么可能适得其反？
- 如何判断卡顿来自 ZRAM 压缩/解压而不是 CPU 调度？
- PSI 的 `avg10/avg60/avg300` 怎么读？

## 产出
- `ab-table.md`：参数矩阵 + 内存/杀进程/卡顿指标对比
- 结论：给出适合低内存设备的推荐参数组合及理由
