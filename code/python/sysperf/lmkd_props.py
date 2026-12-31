"""`ro.lmk.*` 系统属性解析、校验与 `LmkdConfig` 双向映射（对应 knowledge/02 第 4.4 节）。

工业场景：同一台机器调参前后各抓一份 `adb shell getprop`（或只抓 `ro.lmk.*`），
1) 解析成 `LmkdConfig` 喂给 `lmkd_policy.LmkdStrategy` / `reclaim_sim` 策略模式做 what-if；
2) 对非法值给出可读诊断（先整体校验，失败再逐字段相对 base 试探，只丢弃真正非法的字段，
   不因一个坏属性丢弃整份配置；两个字段单独合法但互相冲突时记 `invalid_config`、`config=None`）；
3) 对两组属性做 diff（A/B 调参前后的属性增删改 + 对 `LmkdConfig` 生效字段的变化）；
4) `render_getprop(LmkdConfig)` 反向渲染为 `getprop` 文本，与 `parse_lmkd_props` 往返一致。

覆盖范围（与 `lmkd_policy.LmkdConfig` 一一对应）：lmkd README 列出且模型已建模的 18 个属性全覆盖
（原 6 个未建模属性 `ro.lmk.low`、`ro.lmk.use_minfree_levels`、`ro.lmk.direct_reclaim_threshold_ms`、
`ro.lmk.pressure_after_kill_min_score`、`ro.lmk.swap_compression_ratio`、`ro.lmk.lowmem_min_oom_score`
已建模，见 knowledge/02 第 4.5 节）。`UNMAPPED_PROPERTIES` 保留用于登记“真实 lmkd 认识、模型暂未建模”
的属性（当前为空）；其余不认识的 `ro.lmk.*`（如真机上的 `ro.lmk.use_psi`、`ro.lmk.debug`、
`ro.lmk.use_new_strategy`）归入 `unknown`。二者都不算错误（不影响 `ok`），只在诊断里透明列出。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, fields, replace
from typing import Any, Dict, Optional, Tuple

from .lmkd_policy import LmkdConfig

# 属性名 → (LmkdConfig 字段名, 解析类型 int / float / bool)
PROPERTY_SPECS: Dict[str, Tuple[str, str]] = {
    "ro.lmk.psi_partial_stall_ms": ("psi_partial_stall_ms", "float"),
    "ro.lmk.psi_complete_stall_ms": ("psi_complete_stall_ms", "float"),
    "ro.lmk.critical_upgrade": ("critical_upgrade", "bool"),
    "ro.lmk.upgrade_pressure": ("upgrade_pressure", "float"),
    "ro.lmk.downgrade_pressure": ("downgrade_pressure", "float"),
    "ro.lmk.swap_free_low_percentage": ("swap_free_low_percentage", "float"),
    "ro.lmk.thrashing_limit": ("thrashing_limit", "float"),
    "ro.lmk.thrashing_limit_decay": ("thrashing_limit_decay", "float"),
    "ro.lmk.kill_timeout_ms": ("kill_timeout_ms", "int"),
    "ro.lmk.medium": ("medium_adj", "int"),
    "ro.lmk.critical": ("critical_adj", "int"),
    "ro.lmk.kill_heaviest_task": ("kill_heaviest_task", "bool"),
    "ro.lmk.low": ("low_adj", "int"),
    "ro.lmk.use_minfree_levels": ("use_minfree_levels", "bool"),
    "ro.lmk.direct_reclaim_threshold_ms": ("direct_reclaim_threshold_ms", "int"),
    "ro.lmk.pressure_after_kill_min_score": ("pressure_after_kill_min_score", "int"),
    "ro.lmk.swap_compression_ratio": ("swap_compression_ratio", "float"),
    "ro.lmk.lowmem_min_oom_score": ("lowmem_min_oom_score", "int"),
}

FIELD_TO_PROPERTY: Dict[str, str] = {v[0]: k for k, v in PROPERTY_SPECS.items()}

# 真实 lmkd 认识、但模型暂未建模的属性（解析时保留原值并注明原因）。
# lmkd README 的属性已全部建模（原 6 个未建模属性见 knowledge/02 第 4.5 节），当前为空；
# 保留该表用于登记后续发现的新属性。
UNMAPPED_PROPERTIES: Dict[str, str] = {}

LMKD_PREFIX = "ro.lmk."

_GETPROP_RE = re.compile(r"^\[(?P<key>[^\]]+)\]:\s*\[(?P<value>.*)\]\s*$")
_KEYVALUE_RE = re.compile(r"^(?P<key>[A-Za-z0-9_.@-]+)\s*[=:]\s*(?P<value>.*)$")

_TRUE_WORDS = {"true", "1"}
_FALSE_WORDS = {"false", "0"}


def parse_getprop(text: str) -> Dict[str, str]:
    """解析 `getprop` 文本。

    支持两种行格式：
    - `[key]: [value]`（`adb shell getprop` 全量输出格式，value 内可含 `]`）；
    - `key=value` / `key: value`（手写配置或 `setprop` 清单）。
    忽略空行、`#` 注释行与无法识别的行；重复 key 后者覆盖前者；按出现顺序返回全部 key（不限于 `ro.lmk.*`）。
    """
    props: Dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _GETPROP_RE.match(line)
        if m is None:
            m = _KEYVALUE_RE.match(line)
        if m is None:
            continue
        key = m.group("key").strip()
        value = m.group("value").strip()
        if key:
            props[key] = value
    return props


def parse_prop_value(raw: str, kind: str) -> Any:
    """按 kind（int / float / bool）解析单个属性值；非法（空串、非数字、nan/inf、非布尔词）返回 None。"""
    v = raw.strip()
    if not v:
        return None
    if kind == "bool":
        low = v.lower()
        if low in _TRUE_WORDS:
            return True
        if low in _FALSE_WORDS:
            return False
        return None
    if "_" in v:
        # Python int()/float() 接受 "1_000" 这类下划线写法，系统属性里不接受
        return None
    if kind == "int":
        try:
            return int(v, 10)
        except ValueError:
            return None
    if kind == "float":
        try:
            f = float(v)
        except ValueError:
            return None
        if not math.isfinite(f):
            return None
        return f
    raise ValueError(f"未知属性类型: {kind}")


def format_prop_value(value: Any) -> str:
    """把 `LmkdConfig` 字段值渲染成 getprop 字符串（bool → true/false；整数值的 float 去掉 `.0`）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    return str(value)


@dataclass(frozen=True)
class PropDiagnostic:
    """一条属性诊断：`invalid_value`（单个属性无法解析或未通过 LmkdConfig 单字段校验）；
    `invalid_config`（各字段单独合法，但合并后跨字段冲突，此时 `LmkdProps.config is None`）。"""

    key: str
    value: str
    kind: str
    message: str

    def __str__(self) -> str:
        return f"{self.kind} {self.key}={self.value!r}: {self.message}"


@dataclass(frozen=True)
class LmkdProps:
    """一份 `ro.lmk.*` 属性的解析结果。

    - `props`：全部 `ro.lmk.*` 原始键值（含非法值、未建模、未知）；
    - `overrides`：解析成功且生效的 `LmkdConfig` 字段覆盖（非法字段已被丢弃）；
    - `unmapped`：真实 lmkd 有、模型未建模的属性；
    - `unknown`：不认识的 `ro.lmk.*` 属性；
    - `diagnostics`：非法值 / 配置冲突诊断；
    - `config`：以 base（默认 `LmkdConfig()`）为底合并 `overrides` 后的配置；跨字段冲突时为 None。
    """

    props: Dict[str, str]
    overrides: Dict[str, Any]
    unmapped: Dict[str, str]
    unknown: Dict[str, str]
    diagnostics: Tuple[PropDiagnostic, ...]
    config: Optional[LmkdConfig]

    @property
    def ok(self) -> bool:
        """没有诊断且配置构建成功（`unknown` / `unmapped` 不算错误）。"""
        return self.config is not None and not self.diagnostics


def parse_lmkd_props(text: str, *, base: Optional[LmkdConfig] = None) -> LmkdProps:
    """解析 `getprop` 文本中的 `ro.lmk.*` 属性，生成诊断并尽量构建 `LmkdConfig`。"""
    base_cfg = base or LmkdConfig()
    all_props = parse_getprop(text)
    props = {k: v for k, v in all_props.items() if k.startswith(LMKD_PREFIX)}

    overrides: Dict[str, Any] = {}
    unmapped: Dict[str, str] = {}
    unknown: Dict[str, str] = {}
    diagnostics: list[PropDiagnostic] = []

    for key in sorted(props):
        raw = props[key]
        if key in UNMAPPED_PROPERTIES:
            unmapped[key] = raw
            continue
        spec = PROPERTY_SPECS.get(key)
        if spec is None:
            unknown[key] = raw
            continue
        field_name, kind = spec
        parsed = parse_prop_value(raw, kind)
        if parsed is None:
            diagnostics.append(
                PropDiagnostic(key, raw, "invalid_value", f"无法解析为 {kind}，已忽略该属性")
            )
            continue
        overrides[field_name] = parsed

    # 先整体合并校验：两个字段（如 psi_partial / psi_complete 同时上调）单独看可能“越界”，
    # 合在一起却合法，所以整体优先。
    config: Optional[LmkdConfig]
    try:
        config = replace(base_cfg, **overrides)
    except ValueError:
        # 整体冲突：逐字段相对 base 试探，只丢弃真正非法的字段，再用剩余字段重建
        kept: Dict[str, Any] = {}
        for field_name, parsed in overrides.items():
            try:
                replace(base_cfg, **{field_name: parsed})
            except ValueError as exc:
                prop = FIELD_TO_PROPERTY[field_name]
                diagnostics.append(
                    PropDiagnostic(
                        prop,
                        props[prop],
                        "invalid_value",
                        f"{field_name}={parsed!r} 未通过配置校验: {exc}",
                    )
                )
            else:
                kept[field_name] = parsed
        overrides = kept
        try:
            config = replace(base_cfg, **overrides)
        except ValueError as exc:
            config = None
            diagnostics.append(
                PropDiagnostic("*", "", "invalid_config", f"属性组合未通过配置校验: {exc}")
            )

    return LmkdProps(
        props=props,
        overrides=overrides,
        unmapped=unmapped,
        unknown=unknown,
        diagnostics=tuple(diagnostics),
        config=config,
    )


def render_getprop(config: LmkdConfig) -> str:
    """把 `LmkdConfig` 反向渲染成 `getprop` 格式文本（18 行 `[ro.lmk.*]: [value]`），可被 `parse_lmkd_props` 原样读回。"""
    lines = []
    for prop, (field_name, _kind) in PROPERTY_SPECS.items():
        lines.append(f"[{prop}]: [{format_prop_value(getattr(config, field_name))}]")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class PropsDiff:
    """两份属性快照的 A/B 差异。

    - `added` / `removed`：只在 a / 只在 b 出现的 `ro.lmk.*` 属性；
    - `changed`：两边都有但原始值不同的属性 `key -> (a 值, b 值)`；
    - `config_changes`：两侧 config 都构建成功时，生效的 `LmkdConfig` 字段差异 `字段 -> (a 值, b 值)`
      （非法属性被丢弃，不体现在这里；任一侧 config 为 None 时为空字典，原因见 `a` / `b` 的 diagnostics）。
    """

    a: LmkdProps
    b: LmkdProps
    added: Dict[str, str]
    removed: Dict[str, str]
    changed: Dict[str, Tuple[str, str]]
    config_changes: Dict[str, Tuple[Any, Any]]

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed)


def diff_lmkd_props(
    a_text: str, b_text: str, *, base: Optional[LmkdConfig] = None
) -> PropsDiff:
    """对比两份 `getprop` 文本中 `ro.lmk.*` 属性的差异与对 `LmkdConfig` 的生效差异。"""
    a = parse_lmkd_props(a_text, base=base)
    b = parse_lmkd_props(b_text, base=base)
    a_keys = set(a.props)
    b_keys = set(b.props)
    added = {k: b.props[k] for k in sorted(b_keys - a_keys)}
    removed = {k: a.props[k] for k in sorted(a_keys - b_keys)}
    changed: Dict[str, Tuple[str, str]] = {
        k: (a.props[k], b.props[k])
        for k in sorted(a_keys & b_keys)
        if a.props[k] != b.props[k]
    }
    config_changes: Dict[str, Tuple[Any, Any]] = {}
    if a.config is not None and b.config is not None:
        for f in fields(LmkdConfig):
            va = getattr(a.config, f.name)
            vb = getattr(b.config, f.name)
            if va != vb:
                config_changes[f.name] = (va, vb)
    return PropsDiff(
        a=a,
        b=b,
        added=added,
        removed=removed,
        changed=changed,
        config_changes=config_changes,
    )
