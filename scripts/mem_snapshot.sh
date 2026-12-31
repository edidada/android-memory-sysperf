#!/usr/bin/env bash
# 一键采集 Android 设备内存基线快照
# 用法: ./scripts/mem_snapshot.sh [设备序列号] [输出根目录]
set -u

SERIAL="${1:-}"
OUT_ROOT="${2:-out}"
TS="$(date +%Y%m%d_%H%M%S)"
DIR="${OUT_ROOT}/${TS}"

ADB=(adb)
if [ -n "$SERIAL" ]; then
  ADB+=( -s "$SERIAL" )
fi

if ! "${ADB[@]}" get-state >/dev/null 2>&1; then
  echo "[!] 设备未连接或未授权，请先执行 adb devices 检查" >&2
  exit 1
fi

mkdir -p "$DIR"

run() {
  local name="$1"; shift
  echo ">>> $name"
  "${ADB[@]}" shell "$@" > "${DIR}/${name}.txt" 2>&1 || echo "[!] ${name} 采集失败" >&2
}

echo ">>> 设备信息"
{
  "${ADB[@]}" shell getprop ro.product.model
  "${ADB[@]}" shell getprop ro.build.version.release
  "${ADB[@]}" shell getprop ro.build.version.sdk
  "${ADB[@]}" shell uname -a
  date
} > "${DIR}/device.txt" 2>&1

# --- 基础内存 / 压力 / swap（lab01、lab03） ---
run meminfo "cat /proc/meminfo"
run pressure_memory "cat /proc/pressure/memory"
run swaps "cat /proc/swaps"
run swappiness "cat /proc/sys/vm/swappiness"
run procrank "procrank"
run dumpsys_meminfo "dumpsys meminfo"
run dumpsys_processes "dumpsys activity processes"
run lmkd_props "getprop | grep -i lmk"

# --- zram 细节：压缩算法、mm_stat（orig_data_size/compr_data_size 等 9 列） ---
run zram_algo "cat /sys/block/zram0/comp_algorithm"
run zram_mm_stat "cat /sys/block/zram0/mm_stat"

# --- 内核换页 / 缺页统计（lab03：配合 PSI 判断 thrashing） ---
run vmstat "cat /proc/vmstat"
run vmstat_swap "grep -E '^(pswpin|pswpout|pgmajfault|pgscan|pgsteal|workingset_refault)' /proc/vmstat"

# --- cgroup 布局：v1/v2 控制器启用情况（lab02） ---
run proc_cgroups "cat /proc/cgroups"
run cgroup_mounts "mount | grep cgroup"

# --- 冻结状态：Cached App Freezer 是否开启（lab04） ---
run cached_apps_freezer "settings get global cached_apps_freezer"
run freezer_props "getprop | grep -iE 'freezer|freeze'"

# --- 事件日志与 lmkd 主日志 ---
echo ">>> lmkd 事件日志（近 2000 行）"
"${ADB[@]}" logcat -d -b events -t 2000 | grep -iE "lmkd|am_kill|am_proc_died" > "${DIR}/lmkd_events.txt" 2>&1 || true

echo ">>> lmkd 主日志（近 2000 行）"
"${ADB[@]}" logcat -d -s lmkd -t 2000 > "${DIR}/lmkd_main.txt" 2>&1 || true

echo ">>> 冻结相关日志（近 2000 行）"
"${ADB[@]}" logcat -d -t 2000 | grep -iE "cached app freezer|freezer|freeze" > "${DIR}/freezer_log.txt" 2>&1 || true

echo "[✓] 快照已保存到 ${DIR}"
ls -1 "${DIR}"
