"""整机联动跨点视图的 JSON / CSV 导出（7.36，闭合 7.35 遗留「跨点视图无 JSON / CSV 导出」；7.39 追加阻断原因透视表导出）。

对应知识点：`knowledge/04-cgroup-v1-v2.md` 第 4.21 节（4.18 ~ 4.20 的 5 张跨点视图 + 7.34 的 `subset()` 子网格 / 子报告）。

`memcg_global_whatif` / `memcg_global_cost_benefit` 已经能把整机联动的 LMKD 击杀与阻断明细汇总成 5 张只读视图
（`kills_by_pid()` / `kill_timeline()` / `kill_attribution()` / `blocked_reasons()` / `blocked_reason_attribution()`），
但返回值里还夹着 `tuple`（`ts_ms` / `pids`）、`None`、`bool`、`float`，交付给下游（表格、CI artifact、排障复盘）
时还要再手写一遍序列化。本模块把「视图 → 文本」收成一层纯函数（只用标准库 `json` / `csv` / `io`，不碰模拟器、
不改视图对象、不做文件 I/O），并给两层结果对象补一个 `export(kind, *, fmt="json")` 便捷入口：

- 视图名（`VIEW_KINDS`，与结果对象 / 报告上的同名方法一致）：
  `kills_by_pid / kill_timeline / kill_attribution / blocked_reasons / blocked_reason_attribution`；
- 导出格式（`EXPORT_FORMATS`）：`json`（默认）/ `csv`；
- 规范化 `view_records(kind, view) -> List[Dict[str, Any]]`：五张视图先统一成「按原顺序的扁平记录列表」——
  `kills_by_pid` / `blocked_reasons` 是 `映射.values()` 的条目（外层键已包含在条目里：`pid` / `reason`），
  `kill_timeline` / `kill_attribution` / `blocked_reason_attribution` 直接是列表；每条记录元组 → 列表，
  `None / bool / int / float / str` 保留原生类型，键序保留（固定口径视图按常量键序重建记录，归属明细保留原键序）；
- JSON：`json.dumps(records, ensure_ascii=False, indent=indent) + "\\n"`，默认 `indent=2`（`indent=None` → 单行紧凑），
  数组元素就是 `view_records` 的记录（原生类型、键序保留）；空视图 → `"[]\\n"`；
- CSV：`export_csv(kind, view)` —— 首行表头 + 每条记录一行，行终止符 `\\n`，最少引号（`csv.writer` 默认
  `QUOTE_MINIMAL`，含逗号 / 引号 / 换行的单元格会加引号）；表头列序：
  - 三张固定口径视图用常量列序 `KILLS_BY_PID_COLUMNS / KILL_TIMELINE_COLUMNS / BLOCKED_REASON_COLUMNS`
    （分别等于 whatif 的 `KILLS_BY_PID_KEYS / KILL_TIMELINE_KEYS / BLOCKED_BY_REASON_KEYS`）；
  - 两张归属明细（`kill_attribution` / `blocked_reason_attribution`）按记录键的**首次出现顺序**推导列
    （点 / 行参数在前、归属键在后），空明细只剩归属尾键（`KILL_RECORD_COLUMNS` / `BLOCKED_ATTRIBUTION_COLUMNS`）；
- 单元格编码 `encode_cell(value)`：`None → ""`；`bool → "true" / "false"`（小写）；`int / float / str → str(value)`；
  `tuple / list →` 每个元素按同一规则编码后用 `|`（`LIST_JOIN`）连接（空元组 → `""`），例如
  `ts_ms (0, 0, 1000)` → `0|0|1000`、`pids (101, 102)` → `101|102`；记录缺某列（手工构造的键集合不一致）→ `""`；
- 校验（都是 `ValueError`）：
  - 未知视图：`未知视图 'x'（可选: kills_by_pid, kill_timeline, kill_attribution, blocked_reasons, blocked_reason_attribution）`；
  - 未知格式：`未知导出格式 'xml'（可选: 'json', 'csv'）`；
  - `indent` 必须是非负整数或 `None`（`bool` 不算整数）：`indent 必须是非负整数或 None，得到 ...`；
  - 映射类视图传入非映射：`kills_by_pid 视图必须是映射（键 → 条目）`；序列类视图不可迭代 / 传成字符串或映射：
    `<kind> 视图必须是条目序列`；
  - 条目不是映射：`<kind> 条目必须是映射，得到 ...`；条目缺必需键：`<kind> 条目缺少键 'x'（需要: ...）`；
- 约定：只读（不改视图对象、不改结果对象——视图方法本身返回副本）；每次调用都生成新字符串；不写文件
  （落盘由调用方决定，文本统一 `\\n` 换行、`ensure_ascii=False` 保留中文）；
  `export_all_views(result, fmt=...)` 一次导出 5 张视图（`{kind: text}`，键序 = `VIEW_KINDS`）；
  `export_result_view(result, kind, fmt=...)` 按同名方法取视图再导出（`MemcgGlobalWhatIfResult.export` /
  `MemcgGlobalCostBenefitReport.export` 委托它）。

- 7.39 阻断原因透视表导出（闭合 7.38 报告遗留「导出层不含本轮新增的透视」）——`blocked_reason_pivot(axes)` 的返回值是
  `原因 → {轴取值元组: 计数}` 的嵌套字典（键是元组，JSON 直接 dumps 会报 `TypeError`），本模块再补一层纯函数：
  - `pivot_columns(axes)`：透视表列序 `("reason", *axes, "count")`；
  - `pivot_records(axes, pivot)`：把透视表按「原因序（外层插入顺序）× 列序（内层插入顺序）」摊平成记录列表，
    每条记录 `{"reason": 原因, <轴名>: 取值, ..., "count": 计数}`（键序 = `pivot_columns(axes)`；元组取值经
    `_json_ready` 转 list，原生类型保留）；空透视表 → `[]`；不修改入参，每次返回全新列表与字典；
  - `export_pivot_json(axes, pivot, *, indent=2)`：先校验 `indent`，再导出 JSON 记录数组文本（`ensure_ascii=False`、
    末尾一个 `\n`、空透视表 `"[]\n"`）；
  - `export_pivot_csv(axes, pivot)`：首行表头 `reason,<轴 1>,...,<轴 n>,count` + 每条记录一行（`\n` 换行、
    最少引号；单元格编码沿用 `encode_cell`：`None → ""`、`bool → true|false`、tuple·list → `|` 连接），
    空透视表只剩表头一行；
  - `export_pivot(axes, pivot, *, fmt="json", indent=2)`：先校验 `fmt`（`EXPORT_FORMATS`，未知格式同 7.36 文案），
    `fmt="csv"` → `export_pivot_csv`（忽略 `indent`），其余 → `export_pivot_json`；
  - 校验（都是 `ValueError`）：
    - `axes` 是字符串 / 字节：`axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 ...`；
    - `axes` 是映射：`axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 ...`；
    - `axes` 不可迭代 / 为空：`axes 必须是轴名序列（如 ['link.lmkd.min_adj']），得到 ...` / `透视表导出至少需要一个轴名`；
    - 轴名不是非空字符串：`轴名必须是非空字符串，得到 ...`；轴名与保留列名冲突：`轴名 'reason' 与保留列名冲突（'reason' / 'count'）`；
      轴名重复：`axes 不能包含重复轴名: '...'`；
    - `pivot` 不是映射：`透视表必须是 原因 → {列: 计数} 映射，得到 ...`；某原因的行不是映射：
      `透视表原因 '...' 的行必须是 列 → 计数 映射，得到 ...`；
    - 列键不是元组：`透视表列键必须是元组（如 (800,) / (800, 0)），得到 ...`；列键长度与轴数不符：
      `透视表列键 (800,) 的长度 1 与轴数 2 不符（需要 2 个轴）`；计数不是非负整数（含 bool / float / 负数）：
      `透视表计数必须是非负整数，得到 ...`；
    - `indent` 校验沿用 7.36 `_check_indent` 文案；
  - 不写文件、不做文件 I/O（落盘由调用方决定）；`VIEW_KINDS / export_all_views` 不变（透视需要 `axes`，不进 5 视图清单）。

- 7.40 透视表导出支持占比口径（浮点单元格）——新增关键字 `allow_float`（默认 `False`，必须 bool，非法报
  `allow_float 必须是 bool，得到 ...`），贯穿 `pivot_records / export_pivot_json / export_pivot_csv / export_pivot`：
  - `allow_float=False`（默认）：`count` 仍只收非负整数，校验文案与 7.39 逐字一致（`透视表计数必须是非负整数，得到 ...`）；
  - `allow_float=True`（7.40 `metric="share"` 口径用）：`count` 收非负数值（非负 int 或有限 float，bool 不算），
    非法（负数 / NaN / inf / bool / str / None）报 `透视表占比必须是非负数值，得到 ...`；
  - 校验顺序：`pivot_records` 先校验 `allow_float` → 再校验 `axes` → 再校验透视表结构与单元格；`export_pivot_json`
    先校验 `indent` → 再走 `pivot_records`；`export_pivot_csv` 先校验 `axes` → 再走 `pivot_records`（不校验 `indent`）；
    `export_pivot` 先校验 `fmt` → 再按格式分派（`csv` 忽略 `indent`）；
  - 列名 / 记录键 / 表头 / 摊平顺序不变（仍是 `reason,<轴...>,count`）；占比单元格在 JSON 里保持 float（如 `0.666667`），
    CSV 里按 `encode_cell` → `str(float)`（如 `0.666667` / `1.0` / `0.0`）；空透视表仍 `"[]\n"` / 只剩表头。

所有数值都是教学模型的确定性回放结果，不是真机标定。
"""
from __future__ import annotations

import csv
import io
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# 支持的 5 张跨点视图（名字 == 结果对象 / 报告上的同名方法名）
VIEW_KINDS: Tuple[str, ...] = (
    "kills_by_pid",
    "kill_timeline",
    "kill_attribution",
    "blocked_reasons",
    "blocked_reason_attribution",
)
# 支持的导出格式
EXPORT_FORMATS: Tuple[str, ...] = ("json", "csv")

# 固定表头（列序与 `memcg_global_whatif` 的 KILLS_BY_PID_KEYS / KILL_TIMELINE_KEYS / BLOCKED_BY_REASON_KEYS
# 以及 KILL_RECORD_KEYS / BLOCKED_REASON_ROW_KEYS 一致；本模块不 import whatif，避免循环依赖，测试里逐项断言相等）
KILLS_BY_PID_COLUMNS = (
    "pid",
    "name",
    "group",
    "oom_score_adj",
    "kills",
    "freed_kb_total",
    "ts_ms",
)
KILL_TIMELINE_COLUMNS = ("ts_ms", "kills", "freed_kb_total", "pids", "points")
BLOCKED_REASON_COLUMNS = ("reason", "steps", "points", "max_per_point", "share")
KILL_RECORD_COLUMNS = (
    "ts_ms",
    "group",
    "pid",
    "name",
    "oom_score_adj",
    "freed_kb",
    "reason",
)
BLOCKED_ATTRIBUTION_COLUMNS = ("reason", "blocked_steps")

# CSV 里 list / tuple 单元格的分隔符（如 ts_ms "0|0|1000"、pids "101|102"）
LIST_JOIN = "|"

# 7.39：透视表导出的固定列名（首列原因、末列计数，中间是各轴取值列）
PIVOT_REASON_COLUMN = "reason"
PIVOT_COUNT_COLUMN = "count"
_PIVOT_RESERVED_COLUMNS: Tuple[str, ...] = (PIVOT_REASON_COLUMN, PIVOT_COUNT_COLUMN)

_FIXED_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "kills_by_pid": KILLS_BY_PID_COLUMNS,
    "kill_timeline": KILL_TIMELINE_COLUMNS,
    "blocked_reasons": BLOCKED_REASON_COLUMNS,
}
_TAIL_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "kill_attribution": KILL_RECORD_COLUMNS,
    "blocked_reason_attribution": BLOCKED_ATTRIBUTION_COLUMNS,
}


def _check_view_kind(kind: str) -> None:
    if kind not in VIEW_KINDS:
        raise ValueError(
            f"未知视图 {kind!r}（可选: {', '.join(VIEW_KINDS)}）"
        )


def _check_format(fmt: str) -> None:
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"未知导出格式 {fmt!r}（可选: 'json', 'csv'）")


def _check_indent(indent: Optional[int]) -> None:
    if indent is None:
        return
    if isinstance(indent, bool) or not isinstance(indent, int) or indent < 0:
        raise ValueError(f"indent 必须是非负整数或 None，得到 {indent!r}")


def _json_ready(value: Any) -> Any:
    """记录里的值转成 JSON 就绪：`tuple / list → list`（递归），其余原样（`None / bool / int / float / str`）。"""
    if isinstance(value, (tuple, list)):
        return [_json_ready(item) for item in value]
    return value


def _record_from_entry(kind: str, entry: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """固定口径视图的条目 → 记录：校验是映射且含全部列，按键序 = `columns` 重建。"""
    if not isinstance(entry, Mapping):
        raise ValueError(f"{kind} 条目必须是映射，得到 {type(entry).__name__}")
    for column in columns:
        if column not in entry:
            raise ValueError(
                f"{kind} 条目缺少键 {column!r}（需要: {', '.join(columns)}）"
            )
    return {column: _json_ready(entry[column]) for column in columns}


def _mapping_records(kind: str, view: Any, columns: Sequence[str]) -> List[Dict[str, Any]]:
    """映射类视图（`kills_by_pid` / `blocked_reasons`）→ 记录列表（按映射的条目插入顺序）。"""
    if not isinstance(view, Mapping):
        raise ValueError(f"{kind} 视图必须是映射（键 → 条目）")
    return [_record_from_entry(kind, entry, columns) for entry in view.values()]


def _sequence_entries(kind: str, view: Any) -> List[Any]:
    """序列类视图 → 条目列表（列表 / 元组 / 任意可迭代；字符串、字节、映射不算序列）。"""
    if isinstance(view, (str, bytes, Mapping)):
        raise ValueError(f"{kind} 视图必须是条目序列")
    try:
        return list(view)
    except TypeError:
        raise ValueError(f"{kind} 视图必须是条目序列") from None


def _rows_records(kind: str, view: Any, tail_columns: Sequence[str]) -> List[Dict[str, Any]]:
    """归属明细类视图（`kill_attribution` / `blocked_reason_attribution`）→ 记录列表：保留每行的原键序。"""
    records: List[Dict[str, Any]] = []
    for entry in _sequence_entries(kind, view):
        if not isinstance(entry, Mapping):
            raise ValueError(f"{kind} 条目必须是映射，得到 {type(entry).__name__}")
        for column in tail_columns:
            if column not in entry:
                raise ValueError(
                    f"{kind} 条目缺少键 {column!r}（需要: {', '.join(tail_columns)}）"
                )
        records.append({str(key): _json_ready(value) for key, value in entry.items()})
    return records


def view_records(kind: str, view: Any) -> List[Dict[str, Any]]:
    """把一张跨点视图规范成「按原顺序的扁平记录列表」（JSON 就绪：元组 → 列表，原生类型与键序保留）。

    - `kills_by_pid`：入参 `pid → 条目` 映射，逐条按 `KILLS_BY_PID_COLUMNS` 重建记录（按 pid 插入顺序）；
    - `kill_timeline`：入参条目序列，逐条按 `KILL_TIMELINE_COLUMNS` 重建记录（`pids` 元组 → 列表）；
    - `blocked_reasons`：入参 `原因 → 条目` 映射，逐条按 `BLOCKED_REASON_COLUMNS` 重建记录；
    - `kill_attribution` / `blocked_reason_attribution`：入参归属行序列，保留每行原键序（点 / 行参数 → 归属键）。

    校验与报错见模块 docstring（未知视图、非映射 / 不可迭代、条目非映射、缺必需键都是 `ValueError`）。
    不修改入参；每次返回全新列表与字典。
    """
    _check_view_kind(kind)
    fixed = _FIXED_COLUMNS.get(kind)
    if fixed is not None:
        if kind == "kill_timeline":
            return [_record_from_entry(kind, entry, fixed) for entry in _sequence_entries(kind, view)]
        return _mapping_records(kind, view, fixed)
    return _rows_records(kind, view, _TAIL_COLUMNS[kind])


def view_columns(kind: str, records: Sequence[Mapping[str, Any]]) -> Tuple[str, ...]:
    """CSV 表头（列序）：固定口径视图用常量列序；归属明细按记录键的首次出现顺序推导，空明细回退归属尾键。"""
    _check_view_kind(kind)
    fixed = _FIXED_COLUMNS.get(kind)
    if fixed is not None:
        return fixed
    columns: List[str] = []
    for record in records:
        for key in record.keys():
            if key not in columns:
                columns.append(key)
    if not columns:
        return _TAIL_COLUMNS[kind]
    return tuple(columns)


def encode_cell(value: Any) -> str:
    """CSV 单元格编码：`None → ""`；`bool → "true" / "false"`；`tuple / list → "|"` 连接；其余 `str(value)`。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (tuple, list)):
        return LIST_JOIN.join(encode_cell(item) for item in value)
    return str(value)


def export_json(kind: str, view: Any, *, indent: Optional[int] = 2) -> str:
    """把跨点视图导出为 JSON 数组文本（记录列表、原生类型、键序保留；末尾一个 `\\n`；空视图 `"[]\\n"`）。"""
    _check_view_kind(kind)
    _check_indent(indent)
    records = view_records(kind, view)
    return json.dumps(records, ensure_ascii=False, indent=indent) + "\n"


def export_csv(kind: str, view: Any) -> str:
    """把跨点视图导出为 CSV 文本（首行表头 + 每条记录一行、`\\n` 换行、最少引号；单元格编码见 `encode_cell`）。"""
    _check_view_kind(kind)
    records = view_records(kind, view)
    columns = view_columns(kind, records)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(list(columns))
    for record in records:
        writer.writerow([encode_cell(record.get(column)) for column in columns])
    return buffer.getvalue()


def export_view(kind: str, view: Any, *, fmt: str = "json", indent: Optional[int] = 2) -> str:
    """按格式导出跨点视图：`fmt="json"` → `export_json`；`fmt="csv"` → `export_csv`（忽略 `indent`）。"""
    _check_view_kind(kind)
    _check_format(fmt)
    if fmt == "csv":
        return export_csv(kind, view)
    return export_json(kind, view, indent=indent)


def result_view(result: Any, kind: str) -> Any:
    """按视图名从结果对象（what-if 结果 / 代价-收益报告）取视图：`kind` 即同名方法名；未知视图 → `ValueError`。"""
    _check_view_kind(kind)
    getter = getattr(result, kind, None)
    if not callable(getter):
        raise ValueError(f"{type(result).__name__} 不支持视图 {kind!r}")
    return getter()


def export_result_view(
    result: Any, kind: str, *, fmt: str = "json", indent: Optional[int] = 2
) -> str:
    """从结果对象取同名视图并导出（`MemcgGlobalWhatIfResult.export` / `MemcgGlobalCostBenefitReport.export` 委托）。"""
    _check_view_kind(kind)
    _check_format(fmt)
    return export_view(kind, result_view(result, kind), fmt=fmt, indent=indent)


def export_all_views(
    result: Any, *, fmt: str = "json", indent: Optional[int] = 2
) -> Dict[str, str]:
    """把结果对象的 5 张跨点视图一次全部导出：`{kind: text}`（键序 = `VIEW_KINDS`）。"""
    _check_format(fmt)
    return {
        kind: export_view(kind, result_view(result, kind), fmt=fmt, indent=indent)
        for kind in VIEW_KINDS
    }


# ---------------------------------------------------------------------------
# 7.39：阻断原因透视表（`blocked_reason_pivot(axes)` 的返回值）的 JSON / CSV 导出
# ---------------------------------------------------------------------------


def _pivot_axis_list(axes: Any) -> List[str]:
    """校验并物化透视表轴名序列：字符串 / 字节 / 映射 / 不可迭代 / 空序列 / 非空字符串 / 保留列名 / 重复都报 `ValueError`。"""
    if isinstance(axes, (str, bytes)):
        raise ValueError(
            f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 {axes!r}"
        )
    if isinstance(axes, Mapping):
        raise ValueError(
            f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {axes!r}"
        )
    try:
        axis_list = list(axes)
    except TypeError:
        raise ValueError(
            f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），得到 {axes!r}"
        ) from None
    if not axis_list:
        raise ValueError("透视表导出至少需要一个轴名")
    seen: List[str] = []
    for axis in axis_list:
        if not isinstance(axis, str) or not axis:
            raise ValueError(f"轴名必须是非空字符串，得到 {axis!r}")
        if axis in _PIVOT_RESERVED_COLUMNS:
            raise ValueError(
                f"轴名 {axis!r} 与保留列名冲突（{PIVOT_REASON_COLUMN!r} / {PIVOT_COUNT_COLUMN!r}）"
            )
        if axis in seen:
            raise ValueError(f"axes 不能包含重复轴名: {axis!r}")
        seen.append(axis)
    return axis_list


def _check_allow_float(allow_float: Any) -> None:
    """校验透视表导出的 `allow_float` 开关必须是 bool（7.40）。"""
    if not isinstance(allow_float, bool):
        raise ValueError(f"allow_float 必须是 bool，得到 {allow_float!r}")


def _check_pivot_value(value: Any, *, allow_float: bool) -> None:
    """校验透视表单元格取值（7.40）：默认只收非负整数（bool 不算）；`allow_float=True` 时收非负有限数值（int / float）。"""
    if allow_float:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError(f"透视表占比必须是非负数值，得到 {value!r}")
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"透视表计数必须是非负整数，得到 {value!r}")


def pivot_columns(axes: Sequence[str]) -> Tuple[str, ...]:
    """透视表 CSV 表头 / 记录列序：`("reason", *axes, "count")`（7.39；`axes` 校验同 `pivot_records`）。"""
    return (PIVOT_REASON_COLUMN, *_pivot_axis_list(axes), PIVOT_COUNT_COLUMN)


def pivot_records(
    axes: Sequence[str], pivot: Any, *, allow_float: bool = False
) -> List[Dict[str, Any]]:
    """把阻断原因透视表 `原因 → {轴取值元组: 计数}` 摊平成记录列表（7.39；7.40 加 `allow_float` 让占比口径的浮点单元格通过）。

    - 顺序 = 透视表外层（原因）插入顺序 × 内层（列键）插入顺序（对 `pivot_blocked_reasons` 的返回值就是
      「原因首次出现先后 × product 列序」）；
    - 每条记录键序 = `pivot_columns(axes)`：`reason → 各轴名 → count`，轴取值经 `_json_ready`（元组 → list）；
    - `allow_float`（7.40，关键字，默认 `False`，必须 bool）：`False` → `count` 只收非负整数（bool 不算，报
      `透视表计数必须是非负整数，得到 ...`）；`True` → 收非负数值（非负 int 或有限 float，bool / NaN / inf / 负数报
      `透视表占比必须是非负数值，得到 ...`）；先校验 `allow_float`、再校验 `axes`、再校验透视表结构与单元格；
    - 空透视表 → `[]`；不修改入参，每次返回全新列表与字典；
    - 校验与报错见模块 docstring（都是 `ValueError`）。
    """
    _check_allow_float(allow_float)
    axis_list = _pivot_axis_list(axes)
    if not isinstance(pivot, Mapping):
        raise ValueError(
            f"透视表必须是 原因 → {{列: 计数}} 映射，得到 {type(pivot).__name__}"
        )
    records: List[Dict[str, Any]] = []
    for reason, row in pivot.items():
        if not isinstance(row, Mapping):
            raise ValueError(
                f"透视表原因 {reason!r} 的行必须是 列 → 计数 映射，得到 {type(row).__name__}"
            )
        for combo, count in row.items():
            if not isinstance(combo, tuple):
                raise ValueError(
                    f"透视表列键必须是元组（如 (800,) / (800, 0)），得到 {combo!r}"
                )
            if len(combo) != len(axis_list):
                raise ValueError(
                    f"透视表列键 {combo!r} 的长度 {len(combo)} 与轴数 {len(axis_list)} 不符"
                    f"（需要 {len(axis_list)} 个轴）"
                )
            _check_pivot_value(count, allow_float=allow_float)
            record: Dict[str, Any] = {PIVOT_REASON_COLUMN: _json_ready(reason)}
            for axis, value in zip(axis_list, combo):
                record[axis] = _json_ready(value)
            record[PIVOT_COUNT_COLUMN] = count
            records.append(record)
    return records


def export_pivot_json(
    axes: Sequence[str],
    pivot: Any,
    *,
    indent: Optional[int] = 2,
    allow_float: bool = False,
) -> str:
    """把透视表导出为 JSON 记录数组文本（7.39：先校验 `indent`，`ensure_ascii=False`、末尾 `\\n`、空表 `"[]\\n"`；7.40 加 `allow_float`）。"""
    _check_indent(indent)
    records = pivot_records(axes, pivot, allow_float=allow_float)
    return json.dumps(records, ensure_ascii=False, indent=indent) + "\n"


def export_pivot_csv(
    axes: Sequence[str], pivot: Any, *, allow_float: bool = False
) -> str:
    """把透视表导出为 CSV 文本（7.39：表头 `reason,<轴...>,count` + 每条记录一行、`\\n` 换行、最少引号、空表只剩表头；7.40 加 `allow_float`）。"""
    axis_list = _pivot_axis_list(axes)
    records = pivot_records(axis_list, pivot, allow_float=allow_float)
    columns = (PIVOT_REASON_COLUMN, *axis_list, PIVOT_COUNT_COLUMN)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(list(columns))
    for record in records:
        writer.writerow([encode_cell(record.get(column)) for column in columns])
    return buffer.getvalue()


def export_pivot(
    axes: Sequence[str],
    pivot: Any,
    *,
    fmt: str = "json",
    indent: Optional[int] = 2,
    allow_float: bool = False,
) -> str:
    """按格式导出透视表（7.39）：先校验 `fmt`（`EXPORT_FORMATS`），`csv` → `export_pivot_csv`（忽略 `indent`），其余 → `export_pivot_json`；7.40 透传 `allow_float`。"""
    _check_format(fmt)
    if fmt == "csv":
        return export_pivot_csv(axes, pivot, allow_float=allow_float)
    return export_pivot_json(axes, pivot, indent=indent, allow_float=allow_float)
