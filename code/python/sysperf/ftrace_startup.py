"""解析 ftrace 文本 trace（`/sys/kernel/tracing/trace` 或 systrace/perfetto 导出的 ftrace 文本），
把 atrace 标记（`tracing_mark_write`）还原成 slice，拆解冷启动各阶段耗时，并统计某个线程的等 CPU 时长
（runnable delay）。对应 knowledge/06-perfetto-trace.md。

ftrace 文本典型行格式（kernel 4.x~6.x 的 tracing/trace 输出）：

    <task>-<pid> [<cpu>] <flags> <sec>.<usec>: <event>: <body>

例如：

    app_process-1234    [001] d..2 1000.030000: tracing_mark_write: B|1234|bindApplication
    app_process-1234    [001] .... 1000.040000: tracing_mark_write: E|1234
    app_process-1234    [001] d..2 1000.040000: sched_switch: prev_comm=app_process prev_pid=1234 prev_prio=100 prev_state=R ==> next_comm=surfaceflinger next_pid=500 next_prio=97

约定与局限（教学模型，不依赖 perfetto 二进制）：
- **时间戳**统一转成整数微秒（`ts_us`），避免浮点累积误差；秒后的小数位不足 6 位时右侧补 0。
- `#` 开头的注释行、空行、无法匹配的行（例如环形 buffer 截断的残留）直接跳过，不抛异常。
- atrace 标记体格式：`B|pid|name[|value]`（begin）、`E|pid[|name]`（end）、`S|pid|name[|value]` /
  `F|pid[|name]`（async begin/end）、`C|pid|name|value`（counter）。这里的 `pid` 字段是写标记的线程 id
  （atrace 用 gettid）——切片按该 id 分栈、LIFO 配对；嵌套切片内层先结束。
- 没有配对 `E` 的 `B`（trace 结束时仍未闭合）被丢弃，不输出半截切片。
- `sched_switch` 的 `prev_state`：新版内核打印 `R`/`S`/`D` 等字母（`R+` 表示可抢占的运行态），
  老内核打印数字位掩码（`0` 表示 runnable）；本模块把 "以 R 开头" 或 "等于 0" 视为 runnable。
- 启动阶段名取自 AOSP 常见的 `Trace.traceBegin` 标签（`startProcess`、`bindApplication`、`activityStart`、
  `activityResume`、`Choreographer#doFrame` 等），不同 Android 版本可能有增删或带后缀（如帧号），
  因此匹配规则是「完全相同，或以 `标签 + 空格/冒号` 开头」；调用方可传入自定义 stages 覆盖默认表。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

_FTRACE_LINE = re.compile(
    r"^(?P<task>.+?)-(?P<pid>\d+)\s+\[(?P<cpu>\d+)\]\s+(?P<flags>\S+)\s+"
    r"(?P<sec>\d+)\.(?P<frac>\d+):\s+(?P<event>[A-Za-z_][A-Za-z0-9_.]*):\s?(?P<body>.*)$"
)
_SWITCH_LEFT = re.compile(
    r"prev_comm=(?P<comm>.*?) prev_pid=(?P<pid>\d+) prev_prio=-?\d+ prev_state=(?P<state>\S+)"
)
_SWITCH_RIGHT = re.compile(
    r"next_comm=(?P<comm>.*?) next_pid=(?P<pid>\d+) next_prio=-?\d+"
)
_WAKEUP_PID = re.compile(r"\bpid=(\d+)")


@dataclass(frozen=True)
class FtraceEvent:
    """ftrace 文本中的一行事件。`ts_us` 为整数微秒，`task` 是打印该行的线程名（comm）。"""

    ts_us: int
    cpu: int
    pid: int
    task: str
    name: str
    body: str


def parse_ftrace_line(line: str) -> Optional[FtraceEvent]:
    """解析一行 ftrace 文本；注释行/空行/不匹配的行返回 None。"""
    text = line.rstrip("\r\n")
    stripped = text.strip()
    if not stripped or stripped.startswith("#"):
        return None
    m = _FTRACE_LINE.match(text)
    if m is None:
        return None
    frac = m.group("frac")
    ts_us = int(m.group("sec")) * 1_000_000 + int((frac + "000000")[:6])
    return FtraceEvent(
        ts_us=ts_us,
        cpu=int(m.group("cpu")),
        pid=int(m.group("pid")),
        task=m.group("task").strip(),
        name=m.group("event"),
        body=m.group("body").rstrip(),
    )


def parse_ftrace_text(text: str) -> List[FtraceEvent]:
    """逐行解析整段 ftrace 文本，返回事件列表（跳过注释/空行/无法解析的行）。"""
    events: List[FtraceEvent] = []
    for line in text.splitlines():
        ev = parse_ftrace_line(line)
        if ev is not None:
            events.append(ev)
    return events


@dataclass(frozen=True)
class TracingMark:
    """atrace 标记（`tracing_mark_write` 事件体）。kind 为 B/E/S/F/C。"""

    ts_us: int
    pid: int
    kind: str
    name: str
    value: Optional[int] = None


def _to_int(raw: str) -> Optional[int]:
    try:
        return int(raw.strip())
    except (ValueError, AttributeError):
        return None


def parse_tracing_mark(event: FtraceEvent) -> Optional[TracingMark]:
    """把 `tracing_mark_write` 事件解析为 TracingMark；其他事件或无法解析返回 None。"""
    if event.name != "tracing_mark_write":
        return None
    body = event.body.strip()
    if not body:
        return None
    parts = body.split("|")
    if len(parts) < 2:
        return None
    kind = parts[0].strip()
    pid = _to_int(parts[1])
    if pid is None:
        return None

    if kind in ("B", "S"):
        name = parts[2].strip() if len(parts) > 2 else ""
        value = _to_int(parts[3]) if len(parts) > 3 else None
        return TracingMark(event.ts_us, pid, kind, name, value)
    if kind in ("E", "F"):
        # 常见写法 E|pid；个别版本带 E|pid|name 或 E|pid|value
        name = ""
        value = None
        if len(parts) > 2 and parts[2].strip():
            maybe_int = _to_int(parts[2])
            if maybe_int is None:
                name = parts[2].strip()
            else:
                value = maybe_int
        return TracingMark(event.ts_us, pid, kind, name, value)
    if kind == "C":
        name = parts[2].strip() if len(parts) > 2 else ""
        value = _to_int(parts[3]) if len(parts) > 3 else None
        return TracingMark(event.ts_us, pid, kind, name, value)
    return None


@dataclass(frozen=True)
class TraceSlice:
    """由 B/E 标记配对得到的一个完整切片，时间单位微秒。"""

    name: str
    pid: int
    start_us: int
    end_us: int
    value: Optional[int] = None

    @property
    def duration_us(self) -> int:
        return self.end_us - self.start_us


def build_slices(events: Iterable[FtraceEvent]) -> List[TraceSlice]:
    """把事件流里的 atrace B/E（含 S/F）标记按线程 id 分栈 LIFO 配对成切片。

    - `E`/`F` 找不到对应未闭合 `B`/`S` 时忽略；
    - trace 结束时仍未闭合的 `B` 丢弃；
    - 返回按 `(start_us, pid)` 升序排列的切片列表。
    """
    stacks: Dict[int, List[TracingMark]] = {}
    slices: List[TraceSlice] = []
    for ev in events:
        mark = parse_tracing_mark(ev)
        if mark is None:
            continue
        if mark.kind in ("B", "S"):
            stacks.setdefault(mark.pid, []).append(mark)
            continue
        if mark.kind not in ("E", "F"):
            continue  # C（counter）等标记不参与切片配对
        stack = stacks.get(mark.pid)
        if not stack:
            continue
        open_mark = stack.pop()
        slices.append(
            TraceSlice(
                name=open_mark.name or mark.name,
                pid=mark.pid,
                start_us=open_mark.ts_us,
                end_us=mark.ts_us,
                value=open_mark.value,
            )
        )
    slices.sort(key=lambda s: (s.start_us, s.pid))
    return slices


@dataclass(frozen=True)
class SchedSwitch:
    """`sched_switch` 事件：prev（让出 CPU 的线程）→ next（下一个上 CPU 的线程）。"""

    ts_us: int
    cpu: int
    prev_comm: str
    prev_pid: int
    prev_state: str
    next_comm: str
    next_pid: int


def parse_sched_switch(event: FtraceEvent) -> Optional[SchedSwitch]:
    """解析 `sched_switch` 事件；非 sched_switch 或格式不符返回 None。"""
    if event.name != "sched_switch":
        return None
    body = event.body
    if "==>" not in body:
        return None
    left, right = body.split("==>", 1)
    m1 = _SWITCH_LEFT.search(left)
    m2 = _SWITCH_RIGHT.search(right)
    if m1 is None or m2 is None:
        return None
    return SchedSwitch(
        ts_us=event.ts_us,
        cpu=event.cpu,
        prev_comm=m1.group("comm").strip(),
        prev_pid=int(m1.group("pid")),
        prev_state=m1.group("state").strip(),
        next_comm=m2.group("comm").strip(),
        next_pid=int(m2.group("pid")),
    )


def _is_runnable(state: str) -> bool:
    """prev_state 是否表示「仍可运行、只是被抢占」（R / R+ / 老内核位掩码 0）。"""
    return state.startswith("R") or state == "0"


@dataclass(frozen=True)
class RunnableDelay:
    """某个线程等 CPU（runnable，未在运行）时长统计，单位微秒。"""

    count: int
    total_us: int
    max_us: int

    @property
    def avg_us(self) -> float:
        return self.total_us / self.count if self.count else 0.0


def compute_runnable_delay(events: Iterable[FtraceEvent], pid: int) -> RunnableDelay:
    """统计 `pid` 的等 CPU 时长：从被唤醒（sched_wakeup/sched_wakeup_new）或被可抢占式让出
    （sched_switch 的 prev_pid == pid 且 prev_state 为 runnable）开始，到下一次
    `sched_switch` 的 next_pid == pid 为止。

    已被唤醒但到 trace 结束都没再上 CPU 的那一段不统计（避免把 trace 尾部截断算成长延迟）。
    """
    pending_since: Optional[int] = None
    durations: List[int] = []
    for ev in events:
        if ev.name in ("sched_wakeup", "sched_wakeup_new"):
            m = _WAKEUP_PID.search(ev.body)
            if m is not None and int(m.group(1)) == pid and pending_since is None:
                pending_since = ev.ts_us
            continue
        if ev.name != "sched_switch":
            continue
        sw = parse_sched_switch(ev)
        if sw is None:
            continue
        if sw.next_pid == pid:
            if pending_since is not None and sw.ts_us >= pending_since:
                durations.append(sw.ts_us - pending_since)
            pending_since = None
        elif sw.prev_pid == pid and pending_since is None and _is_runnable(sw.prev_state):
            pending_since = sw.ts_us
    return RunnableDelay(
        count=len(durations),
        total_us=sum(durations),
        max_us=max(durations) if durations else 0,
    )


# 典型 AOSP 冷启动阶段（AM/ATMS 侧 startProcess → 应用侧 bindApplication → activityStart →
# activityResume → 首帧 Choreographer#doFrame）。不同 Android 版本标签可能不同，调用方可覆盖。
DEFAULT_STAGES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("start_process", ("startProcess",)),
    ("bind_application", ("bindApplication",)),
    ("activity_start", ("activityStart", "activityRestart")),
    ("activity_resume", ("activityResume",)),
    ("first_frame", ("Choreographer#doFrame",)),
)


def _slice_matches(slice_name: str, candidates: Sequence[str]) -> bool:
    for cand in candidates:
        if slice_name == cand or slice_name.startswith(cand + " ") or slice_name.startswith(cand + ":"):
            return True
    return False


@dataclass(frozen=True)
class StageResult:
    """某个启动阶段的统计结果；未找到匹配切片时 `start_us/end_us/slice_name` 为 None、count 为 0。"""

    name: str
    slice_name: Optional[str]
    start_us: Optional[int]
    end_us: Optional[int]
    count: int

    @property
    def found(self) -> bool:
        return self.start_us is not None and self.end_us is not None

    @property
    def duration_us(self) -> int:
        if not self.found:
            return 0
        assert self.start_us is not None and self.end_us is not None
        return self.end_us - self.start_us


@dataclass(frozen=True)
class StartupBreakdown:
    """冷启动阶段拆解结果。`total_us` = 所有已找到阶段里最早 start 到最晚 end 的跨度。"""

    stages: Tuple[StageResult, ...]

    @property
    def found_stages(self) -> Tuple[StageResult, ...]:
        return tuple(s for s in self.stages if s.found)

    @property
    def total_us(self) -> Optional[int]:
        found = self.found_stages
        if not found:
            return None
        return max(s.end_us for s in found if s.end_us is not None) - min(
            s.start_us for s in found if s.start_us is not None
        )

    def stage(self, name: str) -> StageResult:
        for s in self.stages:
            if s.name == name:
                return s
        raise KeyError(name)

    def to_text(self) -> str:
        total = self.total_us
        header = (
            f"startup breakdown: total={total / 1000.0:.3f}ms"
            if total is not None
            else "startup breakdown: total=n/a"
        )
        lines = [header]
        first_start = min(
            (s.start_us for s in self.found_stages if s.start_us is not None), default=None
        )
        for s in self.stages:
            if not s.found:
                lines.append(f"  {s.name:<18s} (未找到)")
                continue
            assert s.start_us is not None and s.end_us is not None and first_start is not None
            offset_ms = (s.start_us - first_start) / 1000.0
            lines.append(
                f"  {s.name:<18s} slice={s.slice_name!r} start=+{offset_ms:.3f}ms "
                f"dur={s.duration_us / 1000.0:.3f}ms count={s.count}"
            )
        return "\n".join(lines)


def summarize_startup(
    slices: Iterable[TraceSlice],
    stages: Sequence[Tuple[str, Sequence[str]]] = DEFAULT_STAGES,
    pid: Optional[int] = None,
) -> StartupBreakdown:
    """按阶段归并切片，输出 StartupBreakdown。

    - `pid` 非空时只统计该线程（通常是目标 App 的进程/主线程 tid）的切片；
    - 每个阶段取「最早开始」的匹配切片作为该阶段代表（count 记录全部匹配切片数）。
    """
    candidates = [s for s in slices if pid is None or s.pid == pid]
    results: List[StageResult] = []
    for stage_name, names in stages:
        matches = sorted(
            (s for s in candidates if _slice_matches(s.name, names)),
            key=lambda s: (s.start_us, s.end_us),
        )
        if not matches:
            results.append(StageResult(stage_name, None, None, None, 0))
            continue
        first = matches[0]
        results.append(
            StageResult(stage_name, first.name, first.start_us, first.end_us, len(matches))
        )
    return StartupBreakdown(tuple(results))
