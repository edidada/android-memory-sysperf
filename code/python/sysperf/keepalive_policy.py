"""前台服务 / 绑定 / 作业保活约束下的冻结资格，与 JobScheduler 配额/唤醒模型（教学模型）。

对应知识点：`knowledge/05-freezer-cached-keepalive.md`（App Freezer 与后台保活）、
`knowledge/07-android-14-16-memory-changes.md`（Android 14~16 后台策略收紧）。

与 AOSP 真实实现的对应关系（本模块是简化教学模型，不是源码复刻）：
- 现实里由 AMS 的 `OomAdjuster` / `ProcessServiceRecord` / `CachedAppOptimizer` 决定进程的
  adj 与是否允许冻结：
  1) 带前台服务（adj=200，PERCEPTIBLE_APP_ADJ）、或来自前台服务/顶层/可见组件的绑定时，
     进程不是 cached，不进入冻结候选；等这些保活全部解除后，才是 cached 并重新走防抖；
  2) 执行 JobScheduler / WorkManager 作业（JobService 绑定）期间进程同样不是 cached，不冻结；
  3) 冻结中的进程一旦收到绑定 / 作业 / 前台服务，会先被解冻（thaw），这也是"冻结-唤醒抖动"的来源。
- 现实里 JobScheduler 是否放行作业由 `JobSchedulerService` 与各控制器（配额、待机分桶、
  Doze/维护窗口、加急作业通道）共同决定；本模块只保留与内存性能调优最相关的三条：
  1) 按包、按窗口统计的作业运行时长配额（常规 / 加急两条独立通道）；
  2) 待机分桶（非 active）、后台启动、与前台服务并发时配额收紧（方向性建模，倍率是可配置的教学值）；
  3) 深度 Doze 中非加急作业延后到下一个维护窗口，且**延后期间不解冻进程、不扣配额**；
     配额耗尽的作业延后到配额窗口重置时刻，同样不解冻。

所有默认数值（防抖 10s、长前台服务解除后 30s 再入 cached、常规 10min/窗口等）均为教学默认值，
具体以 AOSP 源码与 Android 官方行为变更文档为准。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .freezer_model import ACTIVE, CACHED, FROZEN

# 与 adj 相关的绑定语义（精简命名，对应 ProcessServiceRecord 里"有前台服务/顶层/可见绑定"的情形）
BIND_FOREGROUND_SERVICE = "foregroundService"
BIND_TOP = "top"
BIND_VISIBLE = "visible"

# JobScheduler 作业通道
JOB_KIND_REGULAR = "regular"
JOB_KIND_EXPEDITED = "expedited"
VALID_JOB_KINDS = (JOB_KIND_REGULAR, JOB_KIND_EXPEDITED)


@dataclass(frozen=True)
class KeepAliveConfig:
    """冻结相关配置（教学默认值）。

    - debounce_ms：进入 cached 后等待多久才允许冻结（对应 freeze_debounce_timeout，默认 10s）；
    - reenter_defer_ms：前台服务/绑定/作业等保活全部解除后，额外等待多久才重新进入 cached 并开始防抖；
    - freeze_enabled：对应 global `cached_apps_freezer` 总开关；
    - allow_freeze_with_keepalive：激进策略开关。默认 False（带保活不冻结）；
      置 True 仅用于对比实验/厂商激进冻结策略，表达"即使有保活也在 cached 之后冻结"。
    """

    debounce_ms: int = 10_000
    reenter_defer_ms: int = 30_000
    freeze_enabled: bool = True
    allow_freeze_with_keepalive: bool = False


class KeepAliveProcess:
    """单个进程在"前台服务 / 绑定 / 运行中作业"约束下的缓存-冻结状态模型。

    状态：active -> cached -> frozen（状态常量复用 `freezer_model`）。
    保活（has_keepalive）存在时进程保持 active（adj 高于 cached），不参与冻结，但依然
    可以被 LMKD 在 cached/frozen 时回收（is_killable_by_lmkd）。
    """

    def __init__(self, name: str, config: KeepAliveConfig | None = None) -> None:
        self.name = name
        self.config = config or KeepAliveConfig()
        self.state = ACTIVE
        self.top = False
        self.fg_services: dict[str, int] = {}
        self.bindings: dict[str, int] = {}
        self.running_jobs: dict[int, int] = {}
        self.thaw_count = 0
        self._cached_since_ms: int | None = None

    # ---------- 查询 ----------
    def has_keepalive(self) -> bool:
        return bool(self.fg_services or self.bindings or self.running_jobs)

    def keepalive_reasons(self) -> list[str]:
        """按前台服务类型 → 绑定标志 → 作业 id 的顺序返回保活来源，便于日志/测试。"""
        reasons: list[str] = []
        for svc in sorted(self.fg_services):
            reasons.append(f"foregroundService:{svc}")
        for flag in sorted(self.bindings):
            reasons.append(f"binding:{flag}")
        for job_id in sorted(self.running_jobs):
            reasons.append(f"job:{job_id}")
        return reasons

    def can_freeze(self) -> bool:
        """当前策略下是否允许冻结（不考虑防抖时间）；只看全局开关与保活约束。"""
        if not self.config.freeze_enabled:
            return False
        if self.has_keepalive() and not self.config.allow_freeze_with_keepalive:
            return False
        return True

    def freeze_block_reason(self) -> str | None:
        """返回阻止冻结的原因字符串；可冻结时返回 None。"""
        if not self.config.freeze_enabled:
            return "freeze_disabled"
        if self.has_keepalive() and not self.config.allow_freeze_with_keepalive:
            return "keepalive:" + ",".join(self.keepalive_reasons())
        return None

    def is_frozen(self) -> bool:
        return self.state == FROZEN

    def is_killable_by_lmkd(self) -> bool:
        """缓存/冻结进程都可被 LMKD 回收；active（含带保活的进程）不按缓存回收。"""
        return self.state in (CACHED, FROZEN)

    # ---------- 内部状态迁移 ----------
    def _thaw_if_frozen(self) -> bool:
        if self.state != FROZEN:
            return False
        self.state = ACTIVE
        self._cached_since_ms = None
        self.thaw_count += 1
        return True

    def _hold_active(self) -> None:
        self.state = ACTIVE
        self._cached_since_ms = None

    def _on_keepalive_released(self, now_ms: int) -> None:
        """保活全部解除：从 active 回到 cached，并把防抖起点推迟 reenter_defer_ms。"""
        if self.has_keepalive():
            return
        if self.top:
            return
        if self.state != ACTIVE:
            return
        self.state = CACHED
        self._cached_since_ms = now_ms + max(0, self.config.reenter_defer_ms)

    # ---------- 生命周期 / 保活事件 ----------
    def on_foreground(self, now_ms: int) -> None:
        self.top = True
        self._hold_active()

    def on_background(self, now_ms: int) -> None:
        self.top = False
        if self.has_keepalive() and not self.config.allow_freeze_with_keepalive:
            # 仍有前台服务/绑定/作业：adj 高于 cached，保持 active
            return
        self.state = CACHED
        self._cached_since_ms = now_ms

    def start_foreground_service(self, kind: str, now_ms: int) -> None:
        if kind not in self.fg_services:
            self.fg_services[kind] = now_ms
        self._thaw_if_frozen()
        self._hold_active()

    def stop_foreground_service(self, kind: str, now_ms: int) -> bool:
        if self.fg_services.pop(kind, None) is None:
            return False
        self._on_keepalive_released(now_ms)
        return True

    def add_binding(self, flag: str, now_ms: int) -> None:
        self.bindings[flag] = now_ms
        self._thaw_if_frozen()
        self._hold_active()

    def remove_binding(self, flag: str, now_ms: int) -> bool:
        if self.bindings.pop(flag, None) is None:
            return False
        self._on_keepalive_released(now_ms)
        return True

    def job_started(self, job_id: int, now_ms: int) -> None:
        self.running_jobs[job_id] = now_ms
        self._thaw_if_frozen()
        self._hold_active()

    def job_finished(self, job_id: int, now_ms: int) -> bool:
        if self.running_jobs.pop(job_id, None) is None:
            return False
        self._on_keepalive_released(now_ms)
        return True

    def tick(self, now_ms: int) -> None:
        """推进时间：cached 且可冻结、且超过防抖后进入 frozen。"""
        if self.state != CACHED or self._cached_since_ms is None:
            return
        if not self.can_freeze():
            return
        if now_ms - self._cached_since_ms >= self.config.debounce_ms:
            self.state = FROZEN


def advance_all(
    processes: Iterable[KeepAliveProcess], now_ms: int
) -> tuple[list[str], list[str]]:
    """把一批进程推进到 now_ms，返回 (已冻结名单, 未冻结但存在冻结阻碍的名单)。

    - frozen：tick 之后处于 frozen 的进程；
    - blocked：未冻结但 freeze_block_reason() 非 None（带保活，或全局关闭冻结）。
    """
    frozen: list[str] = []
    blocked: list[str] = []
    for proc in processes:
        proc.tick(now_ms)
        if proc.is_frozen():
            frozen.append(proc.name)
        elif proc.freeze_block_reason() is not None:
            blocked.append(proc.name)
    return frozen, blocked


# ---------------------------------------------------------------------------
# JobScheduler 配额与冻结进程唤醒约束
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobQuotaPolicy:
    """作业运行时长配额（按包、按窗口统计；数值为教学默认值）。

    - window_ms：配额窗口长度，默认 24 小时；
    - regular_quota_ms：常规作业在"活跃分桶 + 前台调度 + 未与 FGS 并发"时的窗口配额；
    - regular_quota_background_ratio：非 active 待机分桶（working_set/frequent/rare/restricted）的倍率；
    - fgs_regular_ratio：后台启动（not in_foreground）或与 FGS 并发时的常规作业倍率
      （方向性近似 Android 16 "按待机分桶、是否前台启动、是否与 FGS 同时运行调整配额"）；
    - expedited_quota_ms：加急作业通道配额；
    - min_quota_ms：收紧后的配额下限，避免倍率叠乘后趋近 0。
    """

    window_ms: int = 24 * 60 * 60 * 1000
    regular_quota_ms: int = 600_000
    regular_quota_background_ratio: float = 0.5
    fgs_regular_ratio: float = 0.5
    expedited_quota_ms: int = 120_000
    min_quota_ms: int = 60_000


@dataclass(frozen=True)
class JobRequest:
    job_id: int
    package: str
    runtime_ms: int
    kind: str = JOB_KIND_REGULAR


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    kind: str
    remaining_ms: int
    quota_ms: int
    reason: str  # "ok" / "quota_exhausted" / "unknown_kind"
    used_ms: int


@dataclass
class _QuotaWindow:
    window_start_ms: int
    used_regular_ms: int = 0
    used_expedited_ms: int = 0


class JobQuotaTracker:
    """按包、按配额窗口统计常规/加急作业已用运行时长并做预留判定。"""

    def __init__(self, policy: JobQuotaPolicy | None = None) -> None:
        self.policy = policy or JobQuotaPolicy()
        self._windows: dict[str, _QuotaWindow] = {}

    def _window(self, package: str, now_ms: int) -> _QuotaWindow:
        win = self._windows.get(package)
        if win is None or now_ms - win.window_start_ms >= self.policy.window_ms:
            win = _QuotaWindow(window_start_ms=now_ms)
            self._windows[package] = win
        return win

    def quota_for(
        self,
        kind: str,
        *,
        standby_bucket: str = "active",
        in_foreground: bool = True,
        fgs_running: bool = False,
    ) -> int:
        """计算某类作业在当前上下文下的窗口配额。"""
        p = self.policy
        if kind == JOB_KIND_REGULAR:
            quota = float(p.regular_quota_ms)
            if not in_foreground or fgs_running:
                quota *= p.fgs_regular_ratio
            if standby_bucket != "active":
                quota *= p.regular_quota_background_ratio
        elif kind == JOB_KIND_EXPEDITED:
            quota = float(p.expedited_quota_ms)
            if standby_bucket != "active":
                quota *= p.regular_quota_background_ratio
        else:
            raise ValueError(f"unknown job kind: {kind!r}")
        return max(p.min_quota_ms, int(quota))

    def remaining_ms(
        self,
        package: str,
        kind: str,
        now_ms: int,
        *,
        standby_bucket: str = "active",
        in_foreground: bool = True,
        fgs_running: bool = False,
    ) -> int:
        quota = self.quota_for(
            kind,
            standby_bucket=standby_bucket,
            in_foreground=in_foreground,
            fgs_running=fgs_running,
        )
        win = self._window(package, now_ms)
        if kind == JOB_KIND_REGULAR:
            used = win.used_regular_ms
        elif kind == JOB_KIND_EXPEDITED:
            used = win.used_expedited_ms
        else:
            raise ValueError(f"unknown job kind: {kind!r}")
        return max(0, quota - used)

    def next_reset_ms(self, package: str, now_ms: int) -> int:
        """配额窗口重置时刻；该包还没有窗口记录时返回 now_ms。"""
        win = self._windows.get(package)
        if win is None:
            return now_ms
        reset_at = win.window_start_ms + self.policy.window_ms
        return reset_at if reset_at > now_ms else now_ms

    def reserve(
        self,
        job: JobRequest,
        now_ms: int,
        *,
        standby_bucket: str = "active",
        in_foreground: bool = True,
        fgs_running: bool = False,
    ) -> QuotaDecision:
        """尝试为一次作业执行预留 runtime_ms 配额；允许时立即计入已用时长。"""
        if job.runtime_ms < 0:
            raise ValueError("runtime_ms must be >= 0")
        if job.kind not in VALID_JOB_KINDS:
            return QuotaDecision(
                allowed=False,
                kind=job.kind,
                remaining_ms=0,
                quota_ms=0,
                reason="unknown_kind",
                used_ms=0,
            )
        quota = self.quota_for(
            job.kind,
            standby_bucket=standby_bucket,
            in_foreground=in_foreground,
            fgs_running=fgs_running,
        )
        win = self._window(job.package, now_ms)
        if job.kind == JOB_KIND_REGULAR:
            used = win.used_regular_ms
        else:
            used = win.used_expedited_ms
        remaining = quota - used
        if job.runtime_ms > remaining:
            return QuotaDecision(
                allowed=False,
                kind=job.kind,
                remaining_ms=max(0, remaining),
                quota_ms=quota,
                reason="quota_exhausted",
                used_ms=used,
            )
        new_used = used + job.runtime_ms
        if job.kind == JOB_KIND_REGULAR:
            win.used_regular_ms = new_used
        else:
            win.used_expedited_ms = new_used
        return QuotaDecision(
            allowed=True,
            kind=job.kind,
            remaining_ms=quota - new_used,
            quota_ms=quota,
            reason="ok",
            used_ms=new_used,
        )


@dataclass(frozen=True)
class WakeDecision:
    accepted: bool
    deferred: bool
    run_at_ms: int
    thawed: bool
    reason: str  # "ok" / "doze_deferred" / "quota_exhausted" / "unknown_kind"


class JobWakeScheduler:
    """把 JobScheduler 触发请求落到进程状态上（冻结进程唤醒约束）。

    判定顺序：
    1. 深度 Doze 中且不是加急作业、当前时刻还在维护窗口之前 → 延后到维护窗口，**不解冻、不扣配额**；
    2. 配额预留失败 → 延后到配额窗口重置时刻，**不解冻**；
    3. 否则接受：冻结进程先解冻（thaw_count+1，run_at = now + thaw_latency_ms），
       把作业登记为进程 running job（执行期间阻止冻结），实际完成时调用 `complete_job` 释放。
    """

    def __init__(
        self, tracker: JobQuotaTracker | None = None, *, thaw_latency_ms: int = 50
    ) -> None:
        self.tracker = tracker or JobQuotaTracker()
        self.thaw_latency_ms = thaw_latency_ms

    def request(
        self,
        proc: KeepAliveProcess,
        job: JobRequest,
        now_ms: int,
        *,
        standby_bucket: str = "active",
        in_foreground: bool = True,
        fgs_running: bool = False,
        in_deep_doze: bool = False,
        next_maintenance_ms: int | None = None,
    ) -> WakeDecision:
        if job.runtime_ms < 0:
            raise ValueError("runtime_ms must be >= 0")
        if job.kind not in VALID_JOB_KINDS:
            return WakeDecision(False, True, now_ms, False, "unknown_kind")
        if (
            in_deep_doze
            and job.kind != JOB_KIND_EXPEDITED
            and next_maintenance_ms is not None
            and next_maintenance_ms > now_ms
        ):
            return WakeDecision(False, True, next_maintenance_ms, False, "doze_deferred")
        decision = self.tracker.reserve(
            job,
            now_ms,
            standby_bucket=standby_bucket,
            in_foreground=in_foreground,
            fgs_running=fgs_running,
        )
        if not decision.allowed:
            return WakeDecision(
                False,
                True,
                self.tracker.next_reset_ms(job.package, now_ms),
                False,
                decision.reason,
            )
        was_frozen = proc.is_frozen()
        proc.job_started(job.job_id, now_ms)
        run_at = now_ms + (self.thaw_latency_ms if was_frozen else 0)
        return WakeDecision(True, False, run_at, was_frozen, "ok")

    def complete_job(self, proc: KeepAliveProcess, job_id: int, now_ms: int) -> bool:
        return proc.job_finished(job_id, now_ms)
