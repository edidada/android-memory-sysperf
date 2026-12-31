# Lab01：内存基线采集与解读

## 目标
能在任意一台 Android 设备上，独立产出一份可复现的内存基线快照，并解释每个数值含义。

## 步骤
1. 连接设备：`adb devices` 确认在线
2. 运行 `scripts/mem_snapshot.sh <设备序列号>`，输出目录 `out/<时间戳>/`
3. 阅读 `meminfo.txt`、`pressure_memory.txt`、`procrank.txt`、`lmkd_events.txt`
4. 回答下列问题

## 验收问题
- MemTotal / MemFree / Cached / SwapCached 各代表什么？
- 系统当前可用内存大概是多少？计算口径是什么？
- PSI `some` / `full` 当前值是多少？是否处于压力状态？
- 后台应用数大约多少？谁是占用最大的进程？

## 产出
- `out/<时间戳>/` 快照目录
- 一份 `notes.md`：记录结论 + 疑问
