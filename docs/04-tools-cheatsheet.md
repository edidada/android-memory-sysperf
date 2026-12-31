# 工具与命令速查

> 所有命令以 adb 连接真机/模拟器为前提；`-b events` 用于读取事件日志。

## 1. 内存总览

```bash
adb shell dumpsys meminfo                 # 系统级内存概览
adb shell dumpsys meminfo <pkg>           # 单应用内存明细
adb shell cat /proc/meminfo               # MemTotal/MemFree/SwapCached/ZSwap...
adb shell procrank | head -50             # 进程 PSS/USS 排行（部分 ROM 需 root）
adb shell cat /proc/pressure/memory       # PSI 内存压力（some/full）
```

## 2. 进程与优先级

```bash
adb shell dumpsys activity processes | grep -E "oom_adj|curAdj|ProcessRecord"
adb shell cat /proc/<pid>/oom_score_adj
adb shell dumpsys activity processes | grep -A3 "Cached"
```

## 3. LMKD

```bash
adb logcat -b events | grep -i lmkd       # lmkd kill 事件
adb logcat -s lmkd                        # lmkd 主日志
adb shell getprop | grep -i lmk           # lmkd 相关属性（ro.lmk.*）
adb shell cat /sys/module/lowmemorykiller/parameters/minfree   # 老版本水位参数
```

## 4. ZRAM / Swap

```bash
adb shell cat /proc/swaps
adb shell cat /sys/block/zram0/comp_algorithm
adb shell cat /sys/block/zram0/mm_stat
adb shell cat /proc/sys/vm/swappiness
```

## 5. Cgroup

```bash
adb shell cat /proc/<pid>/cgroup
adb shell ls /sys/fs/cgroup/memory/       # v1
adb shell cat /sys/fs/cgroup/memory.events  # v2 常见路径
```

## 6. 性能剖析

```bash
# perfetto 抓取（示例：内存 + 调度 + 冷启动）
adb shell perfetto -o /data/misc/perfetto-traces/trace.pftrace -t 10s \
  -b 32mb sched freq idle am wm gfx view binder_driver hal dalvik mm_event

adb pull /data/misc/perfetto-traces/trace.pftrace .
# 上传至 ui.perfetto.dev 分析

adb shell simpleperf record -p <pid> -g --duration 10
adb shell atrace --async_start -c -b 16384 am wm gfx view
```

## 7. 冻结与保活

```bash
adb shell dumpsys activity processes | grep -i frozen
adb shell device_config get activity_manager_native_boot freeze_debounce_timeout
adb shell settings get global cached_apps_freezer
```

## 8. 常用复盘字段

每次采集至少记录：机型、ROM 版本、Android 版本、内核版本、可用内存、后台应用数、采集时长。
