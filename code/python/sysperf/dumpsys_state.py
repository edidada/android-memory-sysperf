"""dumpsys 真机状态解析与回放校验：`dumpsys activity processes` / `dumpsys jobscheduler` → `keepalive_policy`。

对应知识点：`knowledge/05-freezer-cached-keepalive.md`（2.6 节）。

上一轮 `keepalive_policy.py` 的输入靠手工登记（start_foreground_service / add_binding / job_started）。
本模块补上"真机输出 → 模型输入 → 回放校验"这一段：

1. `parse_activity_processes(text)`：解析 `dumpsys activity processes` 的 `Proc # N:` 块→进程记录列表
   （kind 前缀、pid/进程名/uid、`oom:` 当前/设置 adj、`isFrozen=`、`thawCount=`、保活来源）；
2. `parse_jobscheduler(text)`：解析 `dumpsys jobscheduler` 的键值子集→待机分桶、前台标志、
   常规/加急已用配额、运行中作业、深度 Doze 与维护窗口；
3. `replay_activity(snapshots, config)`：把多份按时间排序的 dumpsys 快照回放进 `KeepAliveProcess`，
   比较"模型判定状态"与"真机观测状态"，产出不一致清单、冻结一致率与 `thaw_count` 对照；
4. `reconcile_jobscheduler(snapshot, policy, fgs_running=...)`：用真实分桶/前台/配额用量复算
   `JobQuotaTracker.quota_for`，标出 `over_quota` 与"配额刚好用尽但还有作业在跑"的包。

关于 fixture 字段的说明（教学取舍，不是源码复刻）：
- 真实 `dumpsys activity processes` 的 `Proc #` 块给出 kind 前缀（`cch` / `svc` / `fg` / `prc` …）、
  `oom: max=.. curRaw=.. setRaw=.. cur=.. set=..`、`isFrozen=` 与 per-process 的 thaw 统计；
  而"谁在保活"（前台服务类型、绑定标志、运行中作业）分散在 `dumpsys activity services` /
  `dumpsys activity connections` / `dumpsys jobscheduler` 里。本模块把这些保活来源合并为进程块内的
  汇总行 `fgServices=[...]` / `bindings=[...]` / `runningJobs=[...]`（fixture 为合成样本，
  真机上需跨 dump 交叉提取）；
- 真实 `dumpsys jobscheduler` 的配额/历史/待机分桶是多段文本，本模块只解析键值子集：
  `Package <pkg>` 块内的 `standbyBucket=` / `inForeground=` / `regularUsedMs=` /
  `expeditedUsedMs=` / `activeJobs=[...]`（也接受 `Standby bucket: 30 (FREQUENT)` 写法），
  以及全局的 `inDeepDoze=` / `nextMaintenanceWindowMs=`。

解析器对未知行与缺字段宽容处理：不认识的直接跳过，缺失字段取保守默认值
（adj 缺失记 None、frozen 缺失记 False、thawCount 缺失记 0、保活列表缺失记空、
作业分桶缺失记 active、前台标志缺失记 True）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace as dc_replace
from typing import Iterable

from .freezer_model import ACTIVE, CACHED, FROZEN
from .keepalive_policy import (
    JOB_KIND_EXPEDITED,
    JOB_KIND_REGULAR,
    JobQuotaPolicy,
    JobQuotaTracker,
    KeepAliveConfig,
    KeepAliveProcess,
)

# Proc # 行里被模型视为"前台/持久层"（对应 KeepAliveProcess.top）的 kind 前缀
TOP_KINDS = frozenset({"fg", "top"})

# Android AppStandby 待机分桶编号 ↔ 名称（对应 AppStandbyController 常量）
STANDBY_BUCKET_BY_NUMBER = {
    5: "exempted",
    10: "active",
    20: "working_set",
    30: "frequent",
    40: "rare",
    45: "restricted",
    50: "never",
}

_PROC_HEADER_RE = re.compile(
    r"^\s*Proc #\s*(\d+):\s*(\S+)\s+(.*?)\s+trm:\s*\d+\s+"
    r"(\d+):([^\s/]+)/([^\s()]+)(?:\s+\(([^)]*)\))?\s*$"
)
_OOM_CUR_RE = re.compile(r"\bcur=(-?\d+)")
_OOM_CURRAW_RE = re.compile(r"\bcurRaw=(-?\d+)")
_OOM_SET_RE = re.compile(r"\bset=(-?\d+)")
_OOM_SETRAW_RE = re.compile(r"\bsetRaw=(-?\d+)")
_FROZEN_RE = re.compile(r"^(?:isFrozen|frozen)\s*[:=]\s*(true|false)\b", re.IGNORECASE)
_THAW_RE = re.compile(r"^thawCount\s*[:=]\s*(\d+)\b")
_LIST_RE = re.compile(r"^(fgServices|bindings|runningJobs)\s*[:=]\s*\[(.*?)\]\s*$")
_PACKAGE_RE = re.compile(r"^\s*Package\s+([A-Za-z][\w]*(?:\.[\w]+)*)\b")
_KV_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_ ]*?)\s*[:=]\s*(.*?)\s*$")


# ---------------------------------------------------------------------------
# dumpsys activity processes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActivityProcessRecord:
    """一个 `Proc # N:` 块的观测结果。

    - kind：AMS 的进程分类前缀（`fg` 前台、`top` 顶层、`svc` 服务、`prc` 常驻、`vis` 可见、
      `rec` 最近、`cch` 缓存 …），`cch` 才是缓存区间（adj 900~999）；
    - adj / set_adj：`oom:` 行的 `cur=`（当前生效的 oom_score_adj）与 `set=`（AMS 设置值）；
    - frozen：`isFrozen=true`（或 `frozen=true`）表示设备上该进程处于 App Freezer 冻结态；
    - thaw_count：设备侧累计解冻次数（模型只统计回放窗口内的解冻，见 `replay_activity` 的对照口径）；
    - fg_services / bindings / running_jobs：跨 dump 汇总的保活来源（见模块 docstring）。
    """

    slot: int
    kind: str
    pid: int
    name: str
    uid: str
    adj: int | None
    set_adj: int | None
    frozen: bool
    thaw_count: int
    fg_services: tuple[str, ...] = ()
    bindings: tuple[str, ...] = ()
    running_jobs: tuple[int, ...] = ()

    def has_keepalive(self) -> bool:
        return bool(self.fg_services or self.bindings or self.running_jobs)

    def keepalive_reasons(self) -> tuple[str, ...]:
        """与 `KeepAliveProcess.keepalive_reasons` 同序：前台服务类型 → 绑定标志 → 作业 id。"""
        return tuple(
            [f"foregroundService:{kind}" for kind in sorted(self.fg_services)]
            + [f"binding:{flag}" for flag in sorted(self.bindings)]
            + [f"job:{job_id}" for job_id in sorted(self.running_jobs)]
        )

    def is_foreground(self) -> bool:
        """对应模型里的 `top` 标志：`fg`/`top` 前缀，或 adj ≤ 0 的持久/系统进程。"""
        if self.kind in TOP_KINDS:
            return True
        return self.adj is not None and self.adj <= 0

    @property
    def observed_state(self) -> str:
        """观测状态：frozen 优先；否则 `cch` 记 cached，其余 kind 记 active。"""
        if self.frozen:
            return FROZEN
        if self.kind == "cch":
            return CACHED
        return ACTIVE


def _split_names(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _split_ints(raw: str) -> tuple[int, ...]:
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            continue
    return tuple(out)


def parse_activity_processes(text: str) -> tuple[ActivityProcessRecord, ...]:
    """解析 `dumpsys activity processes` 文本，按出现顺序返回进程记录。"""
    records: list[ActivityProcessRecord] = []
    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur is not None:
            records.append(ActivityProcessRecord(**cur))
            cur = None

    for line in text.splitlines():
        header = _PROC_HEADER_RE.match(line)
        if header:
            flush()
            cur = {
                "slot": int(header.group(1)),
                "kind": header.group(2),
                "pid": int(header.group(4)),
                "name": header.group(5),
                "uid": header.group(6),
                "adj": None,
                "set_adj": None,
                "frozen": False,
                "thaw_count": 0,
            }
            continue
        if cur is None:
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("oom:"):
            if cur["adj"] is None:
                m = _OOM_CUR_RE.search(stripped) or _OOM_CURRAW_RE.search(stripped)
                if m:
                    cur["adj"] = int(m.group(1))
            m_set = _OOM_SET_RE.search(stripped) or _OOM_SETRAW_RE.search(stripped)
            if m_set:
                cur["set_adj"] = int(m_set.group(1))
            continue
        m_frozen = _FROZEN_RE.match(stripped)
        if m_frozen:
            cur["frozen"] = m_frozen.group(1).lower() == "true"
            continue
        m_thaw = _THAW_RE.match(stripped)
        if m_thaw:
            cur["thaw_count"] = int(m_thaw.group(1))
            continue
        m_list = _LIST_RE.match(stripped)
        if m_list:
            key = {
                "fgServices": "fg_services",
                "bindings": "bindings",
                "runningJobs": "running_jobs",
            }[m_list.group(1)]
            raw = m_list.group(2)
            cur[key] = _split_ints(raw) if key == "running_jobs" else _split_names(raw)
            continue
    flush()
    return tuple(records)


# ---------------------------------------------------------------------------
# dumpsys jobscheduler（键值子集）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PackageJobState:
    package: str
    standby_bucket: str = "active"
    in_foreground: bool = True
    regular_used_ms: int = 0
    expedited_used_ms: int = 0
    active_jobs: tuple[int, ...] = ()


@dataclass(frozen=True)
class SchedulerSnapshot:
    packages: tuple[PackageJobState, ...]
    in_deep_doze: bool = False
    next_maintenance_ms: int | None = None


def normalize_standby_bucket(raw: str) -> str:
    """把 `30 (FREQUENT)` / `30` / `FREQUENT` / `working_set` 统一成小写名称。"""
    text = raw.strip().lower()
    if not text:
        return "active"
    token = text.split()[0].strip("()")
    if token.isdigit():
        number = int(token)
        return STANDBY_BUCKET_BY_NUMBER.get(number, f"bucket_{number}")
    return token


def _parse_bool(raw: str, default: bool) -> bool:
    value = raw.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    return default


def _parse_int(raw: str, default: int) -> int:
    try:
        return int(raw.strip())
    except ValueError:
        return default


def parse_jobscheduler(text: str) -> SchedulerSnapshot:
    """解析 `dumpsys jobscheduler` 的键值子集；同包再次出现时后者覆盖前者。"""
    in_deep_doze = False
    next_maintenance_ms: int | None = None
    packages: dict[str, PackageJobState] = {}
    current: str | None = None

    def update(**changes: object) -> None:
        if current is None:
            return
        packages[current] = dc_replace(packages[current], **changes)

    for line in text.splitlines():
        m_pkg = _PACKAGE_RE.match(line)
        if m_pkg:
            current = m_pkg.group(1)
            packages[current] = PackageJobState(package=current)
            continue
        m_kv = _KV_RE.match(line)
        if not m_kv:
            continue
        key = m_kv.group(1).strip().lower().replace(" ", "")
        value = m_kv.group(2).strip()
        if key == "indeepdoze":
            in_deep_doze = _parse_bool(value, in_deep_doze)
            continue
        if key in ("nextmaintenancewindowms", "nextmaintenancems"):
            parsed = _parse_int(value, -1)
            if parsed >= 0:
                next_maintenance_ms = parsed
            continue
        if current is None:
            continue
        if key == "standbybucket":
            update(standby_bucket=normalize_standby_bucket(value))
        elif key == "inforeground":
            update(in_foreground=_parse_bool(value, True))
        elif key == "regularusedms":
            update(regular_used_ms=_parse_int(value, 0))
        elif key == "expeditedusedms":
            update(expedited_used_ms=_parse_int(value, 0))
        elif key == "activejobs":
            raw = value
            if raw.startswith("[") and raw.endswith("]"):
                raw = raw[1:-1]
            update(active_jobs=_split_ints(raw))
    return SchedulerSnapshot(
        packages=tuple(packages.values()),
        in_deep_doze=in_deep_doze,
        next_maintenance_ms=next_maintenance_ms,
    )


# ---------------------------------------------------------------------------
# 回放校验：dumpsys 快照 → KeepAliveProcess 模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActivitySnapshot:
    ts_ms: int
    processes: tuple[ActivityProcessRecord, ...]


@dataclass(frozen=True)
class ReplayMismatch:
    ts_ms: int
    name: str
    kind: str  # "model_<模型状态>_observed_<观测状态>"，如 model_cached_observed_frozen
    detail: str


@dataclass(frozen=True)
class ReplayReport:
    snapshots: int
    processes: int
    evaluations: int
    matched: int
    mismatches: tuple[ReplayMismatch, ...]
    model_thaw_count: int
    observed_thaw_delta: int

    @property
    def agreement(self) -> float:
        if self.evaluations == 0:
            return 1.0
        return self.matched / self.evaluations


def _seed_process(
    rec: ActivityProcessRecord, ts_ms: int, config: KeepAliveConfig
) -> KeepAliveProcess:
    """按观测状态给模型做基线定种：不算一次解冻、不参与本轮判定。"""
    proc = KeepAliveProcess(rec.name, config)
    proc.top = rec.is_foreground()
    for kind in rec.fg_services:
        proc.fg_services[kind] = ts_ms
    for flag in rec.bindings:
        proc.bindings[flag] = ts_ms
    for job_id in rec.running_jobs:
        proc.running_jobs[job_id] = ts_ms
    # 快照回放需要直接落到观测状态与 cached_since 估计（KeepAliveProcess 没有"从快照恢复"的公开 API）
    if rec.frozen:
        proc.state = FROZEN
        proc._cached_since_ms = ts_ms - max(0, config.debounce_ms)
    elif rec.kind == "cch":
        proc.state = CACHED
        proc._cached_since_ms = ts_ms
    else:
        proc.state = ACTIVE
        proc._cached_since_ms = None
    return proc


def _sync_process(proc: KeepAliveProcess, rec: ActivityProcessRecord, ts_ms: int) -> None:
    """把本快照观测到的 top 标志与保活集合增量同步进模型（会触发解冻 / 重新计时）。

    顺序：先同步 top（`on_foreground` / `on_background`），再按差集增删保活来源。
    """
    foreground = rec.is_foreground()
    if foreground and not proc.top:
        proc.on_foreground(ts_ms)
    elif not foreground and proc.top:
        proc.on_background(ts_ms)
    for kind in rec.fg_services:
        if kind not in proc.fg_services:
            proc.start_foreground_service(kind, ts_ms)
    for kind in list(proc.fg_services):
        if kind not in rec.fg_services:
            proc.stop_foreground_service(kind, ts_ms)
    for flag in rec.bindings:
        if flag not in proc.bindings:
            proc.add_binding(flag, ts_ms)
    for flag in list(proc.bindings):
        if flag not in rec.bindings:
            proc.remove_binding(flag, ts_ms)
    for job_id in rec.running_jobs:
        if job_id not in proc.running_jobs:
            proc.job_started(job_id, ts_ms)
    for job_id in list(proc.running_jobs):
        if job_id not in rec.running_jobs:
            proc.job_finished(job_id, ts_ms)


def replay_activity(
    snapshots: Iterable[ActivitySnapshot],
    config: KeepAliveConfig | None = None,
) -> ReplayReport:
    """把按时间排序的 dumpsys activity processes 快照回放进 `KeepAliveProcess`。

    - 每个进程第一次出现的快照只做基线定种（不判定，避免把"回放窗口之前就冻结"误报成偏差）；
    - 之后的每份快照：同步 top/保活差集 → `tick(ts)` → 比较模型状态与观测状态
      （frozen / cached / active），不一致按 `model_<模型>_observed_<观测>` 记录；
    - `thaw_count` 口径：`model_thaw_count` 是回放窗口内模型解冻次数之和，
      `observed_thaw_delta` 是各进程最后观测 `thawCount` 减首次观测 `thawCount` 之和；
    - 快照间隔应小于 `debounce_ms`（默认 10s），否则"进缓存→冻结"的瞬间会被采样粒度错过。
    """
    config = config or KeepAliveConfig()
    snap_list: list[ActivitySnapshot] = list(snapshots)
    procs: dict[str, KeepAliveProcess] = {}
    thaw_first: dict[str, int] = {}
    thaw_last: dict[str, int] = {}
    mismatches: list[ReplayMismatch] = []
    evaluations = 0
    matched = 0
    for snap in snap_list:
        ts = snap.ts_ms
        for rec in snap.processes:
            if rec.name not in thaw_first:
                thaw_first[rec.name] = rec.thaw_count
            thaw_last[rec.name] = rec.thaw_count
            proc = procs.get(rec.name)
            if proc is None:
                procs[rec.name] = _seed_process(rec, ts, config)
                continue
            _sync_process(proc, rec, ts)
            proc.tick(ts)
            evaluations += 1
            observed = rec.observed_state
            if proc.state == observed:
                matched += 1
                continue
            mismatches.append(
                ReplayMismatch(
                    ts_ms=ts,
                    name=rec.name,
                    kind=f"model_{proc.state}_observed_{observed}",
                    detail=(
                        f"kind={rec.kind} adj={rec.adj} "
                        f"keepalive={','.join(rec.keepalive_reasons()) or '-'} "
                        f"block={proc.freeze_block_reason() or '-'}"
                    ),
                )
            )
    model_thaw = sum(p.thaw_count for p in procs.values())
    observed_delta = sum(thaw_last[name] - thaw_first[name] for name in thaw_first)
    return ReplayReport(
        snapshots=len(snap_list),
        processes=len(procs),
        evaluations=evaluations,
        matched=matched,
        mismatches=tuple(mismatches),
        model_thaw_count=model_thaw,
        observed_thaw_delta=observed_delta,
    )


# ---------------------------------------------------------------------------
# 回放校验：dumpsys jobscheduler → JobQuotaTracker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobQuotaFinding:
    package: str
    kind: str
    quota_ms: int
    used_ms: int
    remaining_ms: int
    over_quota: bool
    standby_bucket: str
    active_jobs: tuple[int, ...] = ()

    @property
    def exhausted_with_active_jobs(self) -> bool:
        """配额刚好用尽（remaining=0）但设备上仍有作业在跑。"""
        return self.remaining_ms == 0 and bool(self.active_jobs)


def reconcile_jobscheduler(
    snapshot: SchedulerSnapshot,
    policy: JobQuotaPolicy | None = None,
    *,
    fgs_running: dict[str, bool] | None = None,
) -> tuple[JobQuotaFinding, ...]:
    """用真机分桶/前台/已用时长复算模型配额，产出每包每通道一条核对结果。

    - `over_quota=True`：设备上报的已用时长超过模型在该上下文下的配额
      （说明教学倍率比真机策略更紧，或真机确实在超配运行——回放核对的价值就在于暴露这类差异）；
    - `exhausted_with_active_jobs=True`：已用刚好等于配额而设备仍有作业在跑。
    """
    tracker = JobQuotaTracker(policy)
    fgs_map = fgs_running or {}
    findings: list[JobQuotaFinding] = []
    for pkg in snapshot.packages:
        fgs_run = bool(fgs_map.get(pkg.package, False))
        for kind, used in (
            (JOB_KIND_REGULAR, pkg.regular_used_ms),
            (JOB_KIND_EXPEDITED, pkg.expedited_used_ms),
        ):
            quota = tracker.quota_for(
                kind,
                standby_bucket=pkg.standby_bucket,
                in_foreground=pkg.in_foreground,
                fgs_running=fgs_run,
            )
            findings.append(
                JobQuotaFinding(
                    package=pkg.package,
                    kind=kind,
                    quota_ms=quota,
                    used_ms=used,
                    remaining_ms=max(0, quota - used),
                    over_quota=used > quota,
                    standby_bucket=pkg.standby_bucket,
                    active_jobs=pkg.active_jobs,
                )
            )
    return tuple(findings)
