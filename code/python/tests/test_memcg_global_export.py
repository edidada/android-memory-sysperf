"""整机联动跨点视图的 JSON / CSV 导出（knowledge/04 第 4.21 节，7.36）。

覆盖：新模块 `memcg_global_export` 的纯函数（`view_records / view_columns / encode_cell / export_json / export_csv /
export_view / result_view / export_result_view / export_all_views` 与常量 `VIEW_KINDS / EXPORT_FORMATS / LIST_JOIN /
KILLS_BY_PID_COLUMNS / KILL_TIMELINE_COLUMNS / BLOCKED_REASON_COLUMNS / KILL_RECORD_COLUMNS /
BLOCKED_ATTRIBUTION_COLUMNS`），以及 `MemcgGlobalWhatIfResult.export(kind, *, fmt="json", indent=2)` 与
`MemcgGlobalCostBenefitReport.export(kind, *, fmt="json", indent=2)`：

- 走查 DX：what-if DF 网格（`min_adj [800, 850]`）5 张视图的 JSON 导出——记录结构 / 键序 / 元组 → 列表 /
  原生 bool / 末尾换行 / `indent=None` 紧凑单行 / `view_records` 与 `json.loads` 互相对账；列常量 == whatif 键序常量；
- 走查 DY：同网格 5 张视图的 CSV 精确文本（表头 + 行；`|` 连接元组列、bool 小写、float 文本）与
  `res.export(kind, fmt="csv") == export_view(kind, res.<kind>(), fmt="csv")`；
- 走查 DZ：空视图 + bool 单元格——CN 底座（`kill_heaviest [True, False]`）的阻断空视图 `"[]\\n"` / 仅表头、
  `kill_attribution` CSV 的 `true/false` 列；`lmkd=None` 单点 5 张视图全空（JSON `"[]\\n"` / CSV 仅表头，归属明细回退尾键）；
- 走查 EA：代价-收益报告（DI 3 行）5 张视图 JSON + CSV——11 个行参数快照在前、归属键在后；`None → ""`、
  `bool → true/false`、`ts_ms` 多值 `0|0|0`；18 键击杀归属行 / 13 键阻断归属行；
- 走查 EB：校验与报错文案（未知视图 / 未知格式 / indent 负数·bool·float / 缺键 / 条目非映射 / 视图类型错 /
  结果对象不支持视图）、`encode_cell` 细项、列推导与 csv 引号、生成器入参、只读（导出不改结果与点级明细）、
  `export_all_views` 键序 = `VIEW_KINDS`；
- 走查 EC：子网格 / 子报告导出（DF `subset(min_adj=850)`、DI `subset(timeout=1000 / 0)`、`lmkd=None` 报告）。

数值全部由 `memcg_global_whatif.py` / `memcg_global_cost_benefit.py` 的确定性规则手算（与 7.29 走查 CI / 7.30 走查 CM ~ CP /
7.31 走查 CT ~ CU / 7.33 走查 DF ~ DI / 7.35 走查 DR ~ DW 同底座），不依赖 pytest 以外任何库。
"""
import json
import re

import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
)
from sysperf.memcg_global import (
    GlobalLinkConfig,
    LinkLmkdConfig,
)
from sysperf.memcg_global_cost_benefit import (
    run_memcg_global_cost_benefit_scan,
)
from sysperf.memcg_global_export import (
    BLOCKED_ATTRIBUTION_COLUMNS,
    BLOCKED_REASON_COLUMNS,
    EXPORT_FORMATS,
    KILL_RECORD_COLUMNS,
    KILL_TIMELINE_COLUMNS,
    KILLS_BY_PID_COLUMNS,
    LIST_JOIN,
    VIEW_KINDS,
    encode_cell,
    export_all_views,
    export_csv,
    export_json,
    export_result_view,
    export_view,
    result_view,
    view_columns,
    view_records,
)
from sysperf.memcg_global_whatif import (
    BLOCKED_BY_REASON_KEYS,
    BLOCKED_REASON_ROW_KEYS,
    KILL_RECORD_KEYS,
    KILL_TIMELINE_KEYS,
    KILLS_BY_PID_KEYS,
    run_memcg_global_grid,
)


# ---------------------------------------------------------------------------
# 公共底座：7.29 走查 CI（单组 app；v1 adj 900 / v2 adj 800 各 anon 100；top ACTIVE 0 kB）
# ---------------------------------------------------------------------------


def _ci_groups():
    return [MemcgGroupConfig("app")]


def _ci_members():
    return [
        MemcgMember("v1", 101, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("v2", 102, "app", 800, anon_kb=100, state=CACHED),
        MemcgMember("top", 103, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _ci_steps():
    # ts 0：top 涨 anon 200 → 宿主 free 200 → 0；ts 500 / 1000 不再涨
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config():
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True):
    """CI 底座 link：min 200 / low 500，lmkd 默认 min_adj 800 / timeout 1000 / 重的先杀。"""
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


def _run(axes, *, link=None, groups=None, members_factory=None, steps=None, free_kb=200, max_points=256):
    return run_memcg_global_grid(
        groups if groups is not None else _ci_groups(),
        members_factory if members_factory is not None else _ci_members,
        steps if steps is not None else _ci_steps(),
        axes,
        config=_ci_config(),
        link=link if link is not None else _ci_link(),
        free_kb=free_kb,
        max_points=max_points,
    )


def _df_scan():
    """走查 DF / DX / DY / EC 的单轴网格：`link.lmkd.min_adj [800, 850]`（800 点杀 101@0 + 102@1000，850 点杀 101@0）。"""
    return _run({"link.lmkd.min_adj": [800, 850]})


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN / 7.32 走查 CZ / 7.33 走查 DH / 本轮 DZ）：三个 adj 900 的候选，体重 100 / 100 / 400
# ---------------------------------------------------------------------------


def _cn_members():
    return [
        MemcgMember("l1", 301, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("l2", 302, "app", 900, anon_kb=100, state=CACHED),
        MemcgMember("h", 303, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("top", 304, "app", 0, anon_kb=0, state=ACTIVE),
    ]


def _cn_steps():
    # ts 0：top 涨 anon 500 → 宿主 free 500 → 0，组用量 1100
    return [(0, [MemcgCharge(304, anon_kb=500)])]


def _cn_link(kill_heaviest=True, kill_timeout_ms=0, min_adj=900):
    return GlobalLinkConfig(
        min_kb=300,
        low_kb=500,
        lmkd=LinkLmkdConfig(
            min_adj=min_adj,
            kill_timeout_ms=kill_timeout_ms,
            kill_heaviest=kill_heaviest,
        ),
    )


def _cn_scan():
    return run_memcg_global_grid(
        _ci_groups(),
        _cn_members,
        _cn_steps(),
        {"link.lmkd.kill_heaviest": [True, False]},
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )


# ---------------------------------------------------------------------------
# 代价-收益报告底座（走查 CT / DI / DC / DU / EA / EC）：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000)
# ---------------------------------------------------------------------------


def _ct_report():
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        lmkd_kill_timeout_ms=(0, 1000, 2000),
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _plain_report():
    """走查 DJ / DV / EC 的 lmkd=None 基线报告：只有 low (500,) × protect (True,) 两轴 1 行。"""
    return run_memcg_global_cost_benefit_scan(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        low_kb=(500,),
        protect_low=(True,),
        config=_ci_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=200,
    )


# ---------------------------------------------------------------------------
# 期望值构造器
# ---------------------------------------------------------------------------

_REPORT_PARAM_KEYS = (
    "low_kb",
    "protect_low",
    "compress_ms_per_mb",
    "swap_cost_some_per_mb",
    "zram_compress_ms_per_mb",
    "zram_compress_incompressible_ms_per_mb",
    "zram_compress_some_per_compress_ms",
    "group_compressibility",
    "lmkd_min_adj",
    "lmkd_kill_timeout_ms",
    "lmkd_kill_heaviest",
)


def _pid_entry(pid, name, adj, kills, freed_total, ts_ms, group="app"):
    """与 `aggregate_kills_by_pid` 条目同键序（`KILLS_BY_PID_KEYS`）的期望字典；JSON 里 `ts_ms` 是列表。"""
    return {
        "pid": pid,
        "name": name,
        "group": group,
        "oom_score_adj": adj,
        "kills": kills,
        "freed_kb_total": freed_total,
        "ts_ms": ts_ms,
    }


def _tl_entry(ts_ms, kills, freed_total, pids, points):
    """与 `aggregate_kill_timeline` 每条同键序（`KILL_TIMELINE_KEYS`）的期望字典；JSON 里 `pids` 是列表。"""
    return {
        "ts_ms": ts_ms,
        "kills": kills,
        "freed_kb_total": freed_total,
        "pids": pids,
        "points": points,
    }


def _reason_entry(reason, steps, points, max_per_point, share):
    """与 `aggregate_blocked_reasons` 条目同键序（`BLOCKED_BY_REASON_KEYS`）的期望字典。"""
    return {
        "reason": reason,
        "steps": steps,
        "points": points,
        "max_per_point": max_per_point,
        "share": share,
    }


def _ci_kill_row(ts_ms, pid, name, adj, freed_kb, **point_params):
    """what-if `kill_attribution()` 的期望行：点参数在前、`KILL_RECORD_KEYS` 7 键在后。"""
    row = dict(point_params)
    row.update(
        {
            "ts_ms": ts_ms,
            "group": "app",
            "pid": pid,
            "name": name,
            "oom_score_adj": adj,
            "freed_kb": freed_kb,
            "reason": "lmkd_under_min",
        }
    )
    return row


def _report_kill_row(timeout_ms, ts_ms, pid, name, adj, freed_kb):
    """代价-收益报告 `kill_attribution()` 的期望行：11 个行参数快照 + 7 个击杀键（18 键）。"""
    row = {
        "low_kb": 500,
        "protect_low": True,
        "compress_ms_per_mb": 0.0,
        "swap_cost_some_per_mb": 0.0,
        "zram_compress_ms_per_mb": None,
        "zram_compress_incompressible_ms_per_mb": None,
        "zram_compress_some_per_compress_ms": None,
        "group_compressibility": None,
        "lmkd_min_adj": 800,
        "lmkd_kill_timeout_ms": timeout_ms,
        "lmkd_kill_heaviest": True,
    }
    row.update(
        {
            "ts_ms": ts_ms,
            "group": "app",
            "pid": pid,
            "name": name,
            "oom_score_adj": adj,
            "freed_kb": freed_kb,
            "reason": "lmkd_under_min",
        }
    )
    return row


def _report_blocked_row(kill_timeout_ms, reason, blocked_steps):
    """代价-收益报告 `blocked_reason_attribution()` 的期望行：11 个行参数快照 + 归属 2 键（13 键）。"""
    row = {
        "low_kb": 500,
        "protect_low": True,
        "compress_ms_per_mb": 0.0,
        "swap_cost_some_per_mb": 0.0,
        "zram_compress_ms_per_mb": None,
        "zram_compress_incompressible_ms_per_mb": None,
        "zram_compress_some_per_compress_ms": None,
        "group_compressibility": None,
        "lmkd_min_adj": 800,
        "lmkd_kill_timeout_ms": kill_timeout_ms,
        "lmkd_kill_heaviest": True,
    }
    row["reason"] = reason
    row["blocked_steps"] = blocked_steps
    return row


def _whatif_blocked_row(reason, blocked_steps, **point_params):
    """what-if `blocked_reason_attribution()` 的期望行：点参数在前、`BLOCKED_REASON_ROW_KEYS` 2 键在后。"""
    row = dict(point_params)
    row["reason"] = reason
    row["blocked_steps"] = blocked_steps
    return row


# ---------------------------------------------------------------------------
# 走查 DX：what-if DF 网格 5 张视图的 JSON 导出
# ---------------------------------------------------------------------------


def test_export_whatif_df_grid_json():
    """走查 DX：DF 网格（`min_adj [800, 850]`）5 张视图的 JSON 导出——结构 / 键序 / 类型 / 换行 / 列常量别名。"""
    # 常量口径：5 张视图名、2 种格式、`|` 连接符；列常量 == whatif 键序常量（不 import whatif 也保持一致）
    assert VIEW_KINDS == (
        "kills_by_pid",
        "kill_timeline",
        "kill_attribution",
        "blocked_reasons",
        "blocked_reason_attribution",
    )
    assert EXPORT_FORMATS == ("json", "csv")
    assert LIST_JOIN == "|"
    assert KILLS_BY_PID_COLUMNS == KILLS_BY_PID_KEYS
    assert KILL_TIMELINE_COLUMNS == KILL_TIMELINE_KEYS
    assert BLOCKED_REASON_COLUMNS == BLOCKED_BY_REASON_KEYS
    assert KILL_RECORD_COLUMNS == KILL_RECORD_KEYS
    assert BLOCKED_ATTRIBUTION_COLUMNS == BLOCKED_REASON_ROW_KEYS

    res = _df_scan()
    assert len(res) == 2
    assert res.values("lmkd_kills") == [2, 1]
    assert res.values("lmkd_blocked_steps") == [2, 3]

    # ---- kills_by_pid ----
    pid_json = res.export("kills_by_pid")
    assert pid_json == export_result_view(res, "kills_by_pid")
    assert pid_json == export_view("kills_by_pid", res.kills_by_pid())
    assert pid_json.endswith("\n") and not pid_json.endswith("\n\n")
    assert pid_json.startswith('[\n  {\n    "pid": 101,')
    assert json.loads(pid_json) == [
        _pid_entry(101, "v1", 900, 2, 200, [0, 0]),
        _pid_entry(102, "v2", 800, 1, 100, [1000]),
    ]
    # 记录键序 = KILLS_BY_PID_COLUMNS，元组已转成列表（tuple → list 递归），与 JSON 回读完全一致
    recs = view_records("kills_by_pid", res.kills_by_pid())
    assert [list(r.keys()) for r in recs] == [list(KILLS_BY_PID_COLUMNS)] * 2
    assert [r["ts_ms"] for r in recs] == [[0, 0], [1000]]
    assert json.loads(pid_json) == recs
    # indent=None → 紧凑单行；indent=0 仍可回读同一结构
    compact = res.export("kills_by_pid", indent=None)
    assert compact.endswith("\n") and "\n" not in compact[:-1]
    assert json.loads(compact) == recs
    assert json.loads(res.export("kills_by_pid", indent=0)) == recs

    # ---- kill_timeline ----
    tl_json = res.export("kill_timeline")
    assert tl_json == export_result_view(res, "kill_timeline")
    assert tl_json.endswith("\n") and not tl_json.endswith("\n\n")
    assert json.loads(tl_json) == [
        _tl_entry(0, 2, 200, [101], 2),
        _tl_entry(1000, 1, 100, [102], 1),
    ]
    tl_recs = view_records("kill_timeline", res.kill_timeline())
    assert [list(r.keys()) for r in tl_recs] == [list(KILL_TIMELINE_COLUMNS)] * 2
    assert [r["pids"] for r in tl_recs] == [[101], [102]]
    assert json.loads(tl_json) == tl_recs

    # ---- kill_attribution（点序 + 击杀序 3 行；键序 = 点参数 → 7 个击杀键）----
    attr_json = res.export("kill_attribution")
    assert attr_json == export_result_view(res, "kill_attribution")
    attr = json.loads(attr_json)
    assert attr == [
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 800}),
        _ci_kill_row(1000, 102, "v2", 800, 100, **{"link.lmkd.min_adj": 800}),
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 850}),
    ]
    assert [list(r.keys()) for r in attr] == [["link.lmkd.min_adj", *KILL_RECORD_KEYS]] * 3
    assert [r["link.lmkd.min_adj"] for r in attr] == [800, 800, 850]
    assert [r["pid"] for r in attr] == [101, 102, 101]
    assert [r["ts_ms"] for r in attr] == [0, 1000, 0]
    assert [r["reason"] for r in attr] == ["lmkd_under_min"] * 3
    assert json.loads(attr_json) == view_records("kill_attribution", res.kill_attribution())

    # ---- blocked_reasons（原因首次出现顺序：kill_timeout 先、no_victim 后）----
    blocked_json = res.export("blocked_reasons")
    assert blocked_json == export_result_view(res, "blocked_reasons")
    blocked = json.loads(blocked_json)
    assert blocked == [
        _reason_entry("kill_timeout", 4, 2, 2, 0.8),
        _reason_entry("no_victim", 1, 1, 1, 0.2),
    ]
    assert [list(r.keys()) for r in blocked] == [list(BLOCKED_REASON_COLUMNS)] * 2
    assert json.loads(blocked_json) == view_records("blocked_reasons", res.blocked_reasons())

    # ---- blocked_reason_attribution（3 行：800/kt、850/kt、850/nv）----
    barred_json = res.export("blocked_reason_attribution")
    assert barred_json == export_result_view(res, "blocked_reason_attribution")
    barred = json.loads(barred_json)
    assert barred == [
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 800}),
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 850}),
        _whatif_blocked_row("no_victim", 1, **{"link.lmkd.min_adj": 850}),
    ]
    assert [list(r.keys()) for r in barred] == [["link.lmkd.min_adj", *BLOCKED_REASON_ROW_KEYS]] * 3
    assert json.loads(barred_json) == view_records(
        "blocked_reason_attribution", res.blocked_reason_attribution()
    )


# ---------------------------------------------------------------------------
# 走查 DY：what-if DF 网格 5 张视图的 CSV 精确文本
# ---------------------------------------------------------------------------


def test_export_whatif_df_grid_csv():
    """走查 DY：DF 网格 5 张视图 CSV 的表头 + 行文本（`|` 连接元组列）；`res.export(fmt="csv")` 与 `export_view` 一致。"""
    res = _df_scan()

    pid_csv = (
        "pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms\n"
        "101,v1,app,900,2,200,0|0\n"
        "102,v2,app,800,1,100,1000\n"
    )
    tl_csv = (
        "ts_ms,kills,freed_kb_total,pids,points\n"
        "0,2,200,101,2\n"
        "1000,1,100,102,1\n"
    )
    attr_csv = (
        "link.lmkd.min_adj,ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n"
        "800,0,app,101,v1,900,100,lmkd_under_min\n"
        "800,1000,app,102,v2,800,100,lmkd_under_min\n"
        "850,0,app,101,v1,900,100,lmkd_under_min\n"
    )
    blocked_csv = (
        "reason,steps,points,max_per_point,share\n"
        "kill_timeout,4,2,2,0.8\n"
        "no_victim,1,1,1,0.2\n"
    )
    barred_csv = (
        "link.lmkd.min_adj,reason,blocked_steps\n"
        "800,kill_timeout,2\n"
        "850,kill_timeout,2\n"
        "850,no_victim,1\n"
    )
    assert res.export("kills_by_pid", fmt="csv") == pid_csv
    assert res.export("kill_timeline", fmt="csv") == tl_csv
    assert res.export("kill_attribution", fmt="csv") == attr_csv
    assert res.export("blocked_reasons", fmt="csv") == blocked_csv
    assert res.export("blocked_reason_attribution", fmt="csv") == barred_csv

    # `res.export(kind, fmt="csv") == export_view(kind, res.<kind>(), fmt="csv")`，与 `export_csv` 同源
    for kind, text in (
        ("kills_by_pid", pid_csv),
        ("kill_timeline", tl_csv),
        ("kill_attribution", attr_csv),
        ("blocked_reasons", blocked_csv),
        ("blocked_reason_attribution", barred_csv),
    ):
        assert res.export(kind, fmt="csv") == export_view(kind, getattr(res, kind)(), fmt="csv") == text
        assert export_csv(kind, getattr(res, kind)()) == text
        assert export_result_view(res, kind, fmt="csv") == text
        # CSV 忽略 indent（传 0 / None 都是同一份文本）
        assert res.export(kind, fmt="csv", indent=0) == text
        assert res.export(kind, fmt="csv", indent=None) == text

    # 表头列序：固定口径视图直接回常量；归属明细按记录键首次出现顺序推导
    assert view_columns("kills_by_pid", view_records("kills_by_pid", res.kills_by_pid())) == KILLS_BY_PID_COLUMNS
    assert view_columns("kill_timeline", view_records("kill_timeline", res.kill_timeline())) == KILL_TIMELINE_COLUMNS
    assert view_columns("blocked_reasons", view_records("blocked_reasons", res.blocked_reasons())) == BLOCKED_REASON_COLUMNS
    assert view_columns(
        "kill_attribution", view_records("kill_attribution", res.kill_attribution())
    ) == ("link.lmkd.min_adj", *KILL_RECORD_COLUMNS)
    assert view_columns(
        "blocked_reason_attribution", view_records("blocked_reason_attribution", res.blocked_reason_attribution())
    ) == ("link.lmkd.min_adj", *BLOCKED_ATTRIBUTION_COLUMNS)
    # 文本形态：末尾恰好一个换行、无 \r\n 混入
    for text in (pid_csv, tl_csv, attr_csv, blocked_csv, barred_csv):
        assert text.endswith("\n") and not text.endswith("\n\n") and "\r" not in text


# ---------------------------------------------------------------------------
# 走查 DZ：空视图 + bool 单元格（CN 底座 / lmkd=None）
# ---------------------------------------------------------------------------


def test_export_empty_views_and_bool_cells():
    """走查 DZ：CN 底座（无阻断、bool 列 true/false）与 lmkd=None 单点（5 张视图全空）的 JSON / CSV 文本。"""
    # ---- CN 底座 `kill_heaviest [True, False]`：无阻断、击杀 4 刀 ----
    cn = _cn_scan()
    assert len(cn) == 2
    assert cn.values("lmkd_kills") == [1, 3]
    assert cn.blocked_reasons() == {}
    assert cn.blocked_reason_attribution() == []
    assert cn.export("blocked_reasons") == "[]\n"
    assert cn.export("blocked_reasons", fmt="csv") == "reason,steps,points,max_per_point,share\n"
    assert cn.export("blocked_reason_attribution") == "[]\n"
    assert cn.export("blocked_reason_attribution", fmt="csv") == "reason,blocked_steps\n"

    # kill_attribution CSV：bool → true/false 小写；列序 = link.lmkd.kill_heaviest + 7 个击杀键
    cn_attr_csv = cn.export("kill_attribution", fmt="csv")
    assert cn_attr_csv == (
        "link.lmkd.kill_heaviest,ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n"
        "true,0,app,303,h,900,400,lmkd_under_min\n"
        "false,0,app,301,l1,900,100,lmkd_under_min\n"
        "false,0,app,302,l2,900,100,lmkd_under_min\n"
        "false,0,app,303,h,900,400,lmkd_under_min\n"
    )
    assert "True" not in cn_attr_csv and "False" not in cn_attr_csv
    # JSON 里 bool 保留原生 true / false（不是字符串 "true"）
    cn_json = cn.export("kill_attribution")
    cn_rows = json.loads(cn_json)
    assert [row["link.lmkd.kill_heaviest"] for row in cn_rows] == [True, False, False, False]
    assert [row["pid"] for row in cn_rows] == [303, 301, 302, 303]
    assert [row["name"] for row in cn_rows] == ["h", "l1", "l2", "h"]
    assert [row["freed_kb"] for row in cn_rows] == [400, 100, 100, 400]
    assert all(isinstance(row["link.lmkd.kill_heaviest"], bool) for row in cn_rows)
    # CN 的击杀视图：303 跨两点 2 刀、301 / 302 各 1 刀；pids 去重保序
    assert json.loads(cn.export("kills_by_pid")) == [
        _pid_entry(303, "h", 900, 2, 800, [0, 0]),
        _pid_entry(301, "l1", 900, 1, 100, [0]),
        _pid_entry(302, "l2", 900, 1, 100, [0]),
    ]
    assert json.loads(cn.export("kill_timeline")) == [
        _tl_entry(0, 4, 1000, [303, 301, 302], 2),
    ]

    # ---- lmkd=None 单点（link.low_kb [500]）：5 张视图全空 ----
    plain = _run({"link.low_kb": [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert len(plain) == 1
    empty_headers = {
        "kills_by_pid": "pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms\n",
        "kill_timeline": "ts_ms,kills,freed_kb_total,pids,points\n",
        "kill_attribution": "ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n",
        "blocked_reasons": "reason,steps,points,max_per_point,share\n",
        "blocked_reason_attribution": "reason,blocked_steps\n",
    }
    empty_views = {
        "kills_by_pid": {},
        "kill_timeline": [],
        "kill_attribution": [],
        "blocked_reasons": {},
        "blocked_reason_attribution": [],
    }
    for kind in VIEW_KINDS:
        assert plain.export(kind) == "[]\n"
        assert plain.export(kind, fmt="csv") == empty_headers[kind]
        assert export_json(kind, empty_views[kind]) == "[]\n"
        assert export_csv(kind, empty_views[kind]) == empty_headers[kind]
        assert export_all_views(plain)[kind] == "[]\n"
        assert export_all_views(plain, fmt="csv")[kind] == empty_headers[kind]
    # 空 rows 回退：固定视图 → 常量列；归属明细 → 只剩归属尾键
    assert view_columns("kills_by_pid", []) == KILLS_BY_PID_COLUMNS
    assert view_columns("kill_timeline", []) == KILL_TIMELINE_COLUMNS
    assert view_columns("blocked_reasons", []) == BLOCKED_REASON_COLUMNS
    assert view_columns("kill_attribution", []) == KILL_RECORD_COLUMNS
    assert view_columns("blocked_reason_attribution", []) == BLOCKED_ATTRIBUTION_COLUMNS
    # 子网格同样空
    plain_sub = plain.subset({"link.low_kb": 500})
    for kind in VIEW_KINDS:
        assert plain_sub.export(kind) == "[]\n"
        assert plain_sub.export(kind, fmt="csv") == empty_headers[kind]


# ---------------------------------------------------------------------------
# 走查 EA：代价-收益报告（DI 3 行）5 张视图 JSON + CSV
# ---------------------------------------------------------------------------


def test_export_cost_benefit_report_json_and_csv():
    """走查 EA：DI 3 行报告 5 张视图导出——18 键击杀归属行 / 13 键阻断归属行；None → 空串、bool → true/false。"""
    report = _ct_report()
    rows = report.rows
    assert len(rows) == 3
    assert [r.lmkd_kills for r in rows] == [2, 2, 1]

    # ---- JSON ----
    assert json.loads(report.export("kills_by_pid")) == [
        _pid_entry(101, "v1", 900, 3, 300, [0, 0, 0]),
        _pid_entry(102, "v2", 800, 2, 200, [0, 1000]),
    ]
    assert json.loads(report.export("kill_timeline")) == [
        _tl_entry(0, 4, 400, [101, 102], 3),
        _tl_entry(1000, 1, 100, [102], 1),
    ]
    attr = json.loads(report.export("kill_attribution"))
    assert attr == [
        _report_kill_row(0, 0, 101, "v1", 900, 100),
        _report_kill_row(0, 0, 102, "v2", 800, 100),
        _report_kill_row(1000, 0, 101, "v1", 900, 100),
        _report_kill_row(1000, 1000, 102, "v2", 800, 100),
        _report_kill_row(2000, 0, 101, "v1", 900, 100),
    ]
    assert [list(r.keys()) for r in attr] == [[*_REPORT_PARAM_KEYS, *KILL_RECORD_KEYS]] * 5
    assert all(len(r) == 18 for r in attr)
    assert [r["lmkd_kill_timeout_ms"] for r in attr] == [0, 0, 1000, 1000, 2000]
    assert [r["pid"] for r in attr] == [101, 102, 101, 102, 101]
    assert [r["ts_ms"] for r in attr] == [0, 0, 0, 1000, 0]
    assert json.loads(report.export("blocked_reasons")) == [
        _reason_entry("kill_timeout", 5, 2, 3, 1.0),
    ]
    barred = json.loads(report.export("blocked_reason_attribution"))
    assert barred == [
        _report_blocked_row(1000, "kill_timeout", 2),
        _report_blocked_row(2000, "kill_timeout", 3),
    ]
    assert [list(r.keys()) for r in barred] == [[*_REPORT_PARAM_KEYS, "reason", "blocked_steps"]] * 2
    assert all(len(r) == 13 for r in barred)

    # ---- CSV：11 个行参数快照在前（None → 空串、True → true、0.0 → 0.0）、归属键 / 击杀键在后 ----
    param_header = ",".join(_REPORT_PARAM_KEYS)
    assert report.export("kills_by_pid", fmt="csv") == (
        "pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms\n"
        "101,v1,app,900,3,300,0|0|0\n"
        "102,v2,app,800,2,200,0|1000\n"
    )
    assert report.export("kill_timeline", fmt="csv") == (
        "ts_ms,kills,freed_kb_total,pids,points\n"
        "0,4,400,101|102,3\n"
        "1000,1,100,102,1\n"
    )
    attr_csv = report.export("kill_attribution", fmt="csv")
    assert attr_csv == (
        param_header + ",ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n"
        "500,true,0.0,0.0,,,,,800,0,true,0,app,101,v1,900,100,lmkd_under_min\n"
        "500,true,0.0,0.0,,,,,800,0,true,0,app,102,v2,800,100,lmkd_under_min\n"
        "500,true,0.0,0.0,,,,,800,1000,true,0,app,101,v1,900,100,lmkd_under_min\n"
        "500,true,0.0,0.0,,,,,800,1000,true,1000,app,102,v2,800,100,lmkd_under_min\n"
        "500,true,0.0,0.0,,,,,800,2000,true,0,app,101,v1,900,100,lmkd_under_min\n"
    )
    # 每行字段数 = 18；None 快照列（第 5 ~ 8 列）编成空串，不含 "None"
    lines = attr_csv.splitlines()
    assert len(lines) == 6
    assert lines[0] == ",".join([*_REPORT_PARAM_KEYS, *KILL_RECORD_KEYS])
    assert all(len(line.split(",")) == 18 for line in lines[1:])
    assert "None" not in attr_csv and "True" not in attr_csv and "False" not in attr_csv
    assert report.export("blocked_reasons", fmt="csv") == (
        "reason,steps,points,max_per_point,share\n"
        "kill_timeout,5,2,3,1.0\n"
    )
    assert report.export("blocked_reason_attribution", fmt="csv") == (
        param_header + ",reason,blocked_steps\n"
        "500,true,0.0,0.0,,,,,800,1000,true,kill_timeout,2\n"
        "500,true,0.0,0.0,,,,,800,2000,true,kill_timeout,3\n"
    )
    # 与 grid 导出对照：kills_by_pid CSV 完全一致（固定表头、无参数列）；kill_attribution 表头不同
    # （报告 = 11 个行参数快照，grid = 3 个规范轴名），行数一致
    assert report.export("kills_by_pid", fmt="csv") == report.grid.export("kills_by_pid", fmt="csv")
    assert report.export("kill_timeline", fmt="csv") == report.grid.export("kill_timeline", fmt="csv")
    assert report.export("kill_attribution", fmt="csv") != report.grid.export("kill_attribution", fmt="csv")
    assert len(report.export("kill_attribution", fmt="csv").splitlines()) == len(
        report.grid.export("kill_attribution", fmt="csv").splitlines()
    ) == 6
    # JSON 同理：击杀视图与 grid 逐项一致；归属明细只差参数键集合
    assert json.loads(report.export("kills_by_pid")) == json.loads(report.grid.export("kills_by_pid"))
    assert json.loads(report.export("kill_timeline")) == json.loads(report.grid.export("kill_timeline"))
    assert json.loads(report.export("blocked_reasons")) == json.loads(report.grid.export("blocked_reasons"))
    grid_rows = json.loads(report.grid.export("kill_attribution"))
    assert len(grid_rows) == 5
    assert [{k: r[k] for k in KILL_RECORD_KEYS} for r in attr] == [
        {k: r[k] for k in KILL_RECORD_KEYS} for r in grid_rows
    ]
    # export_all_views：键序 = VIEW_KINDS，与单视图导出逐项一致
    assert list(export_all_views(report)) == list(VIEW_KINDS)
    assert export_all_views(report) == {kind: report.export(kind) for kind in VIEW_KINDS}
    assert export_all_views(report, fmt="csv") == {
        kind: report.export(kind, fmt="csv") for kind in VIEW_KINDS
    }


# ---------------------------------------------------------------------------
# 走查 EB：校验与报错、单元格编码、列推导 / 引号、只读性
# ---------------------------------------------------------------------------


def test_export_validation_and_purity():
    """走查 EB：未知视图 / 未知格式 / indent / 缺键 / 类型错的 ValueError 文案；encode_cell；只读；列推导。"""
    res = _df_scan()
    report = _ct_report()

    # ---- encode_cell 细项 ----
    assert encode_cell(None) == ""
    assert encode_cell(True) == "true"
    assert encode_cell(False) == "false"
    assert encode_cell(0) == "0"
    assert encode_cell(1) == "1"
    assert encode_cell(0.8) == "0.8"
    assert encode_cell(1.0) == "1.0"
    assert encode_cell("app") == "app"
    assert encode_cell("a,b") == "a,b"  # 编码本身不加引号，引号交给 csv.writer
    assert encode_cell(()) == ""
    assert encode_cell((0, 0, 1000)) == "0|0|1000"
    assert encode_cell((101, 102)) == "101|102"
    assert encode_cell([True, None, 2]) == "true||2"

    # ---- 未知视图（先校验 kind）----
    kind_msg = "未知视图 'nope'（可选: kills_by_pid, kill_timeline, kill_attribution, blocked_reasons, blocked_reason_attribution）"
    for bad_call in (
        lambda: export_view("nope", {}),
        lambda: export_json("nope", {}),
        lambda: export_csv("nope", {}),
        lambda: export_result_view(res, "nope"),
        lambda: result_view(res, "nope"),
        lambda: res.export("nope"),
        lambda: res.export("nope", fmt="csv"),
        lambda: report.export("nope"),
        lambda: report.export("nope", fmt="csv"),
    ):
        with pytest.raises(ValueError, match=re.escape(kind_msg)):
            bad_call()

    # ---- 未知格式 ----
    fmt_msg = "未知导出格式 'yaml'（可选: 'json', 'csv'）"
    for bad_call in (
        lambda: export_view("kills_by_pid", {}, fmt="yaml"),
        lambda: export_result_view(res, "kills_by_pid", fmt="yaml"),
        lambda: export_all_views(res, fmt="yaml"),
        lambda: res.export("kills_by_pid", fmt="yaml"),
        lambda: report.export("blocked_reasons", fmt="yaml"),
    ):
        with pytest.raises(ValueError, match=re.escape(fmt_msg)):
            bad_call()

    # ---- indent 校验（非 None、bool、负 int、float 都不行）----
    with pytest.raises(ValueError, match=re.escape("indent 必须是非负整数或 None，得到 -1")):
        export_json("kills_by_pid", {}, indent=-1)
    with pytest.raises(ValueError, match=re.escape("indent 必须是非负整数或 None，得到 True")):
        res.export("kills_by_pid", indent=True)
    with pytest.raises(ValueError, match=re.escape("indent 必须是非负整数或 None，得到 1.5")):
        res.export("kills_by_pid", indent=1.5)
    with pytest.raises(ValueError, match=re.escape("indent 必须是非负整数或 None，得到 -3")):
        export_result_view(res, "kills_by_pid", indent=-3)
    # indent=0 / None 合法
    assert json.loads(res.export("kills_by_pid", indent=0)) == json.loads(res.export("kills_by_pid", indent=None))

    # ---- 缺键 / 条目不是映射 / 视图类型错 ----
    with pytest.raises(
        ValueError,
        match=re.escape(
            "kills_by_pid 条目缺少键 'name'（需要: pid, name, group, oom_score_adj, kills, freed_kb_total, ts_ms）"
        ),
    ):
        export_json("kills_by_pid", {101: {"pid": 101}})
    with pytest.raises(ValueError, match=re.escape("kills_by_pid 条目必须是映射，得到 str")):
        export_json("kills_by_pid", {101: "v1"})
    with pytest.raises(ValueError, match=re.escape("kills_by_pid 视图必须是映射（键 → 条目）")):
        export_csv("kills_by_pid", [])
    with pytest.raises(ValueError, match=re.escape("blocked_reasons 视图必须是映射（键 → 条目）")):
        export_csv("blocked_reasons", [])
    for bad_seq in (123, "abc", {}):
        with pytest.raises(ValueError, match=re.escape("kill_timeline 视图必须是条目序列")):
            export_json("kill_timeline", bad_seq)
    with pytest.raises(ValueError, match=re.escape("kill_timeline 条目必须是映射，得到 int")):
        export_json("kill_timeline", [123])
    with pytest.raises(ValueError, match=re.escape("kill_attribution 条目必须是映射，得到 int")):
        export_json("kill_attribution", [1])
    with pytest.raises(
        ValueError,
        match=re.escape(
            "kill_attribution 条目缺少键 'group'（需要: ts_ms, group, pid, name, oom_score_adj, freed_kb, reason）"
        ),
    ):
        export_json("kill_attribution", [{"ts_ms": 0}])
    with pytest.raises(
        ValueError,
        match=re.escape("blocked_reason_attribution 条目缺少键 'reason'（需要: reason, blocked_steps）"),
    ):
        export_json("blocked_reason_attribution", [{"link.lmkd.min_adj": 800}])
    # 映射类视图传成序列但条目本身合法 → 仍报视图类型错；反之序列类视图传成映射也报错
    with pytest.raises(ValueError, match=re.escape("blocked_reason_attribution 视图必须是条目序列")):
        export_csv("blocked_reason_attribution", {"reason": "kill_timeout", "blocked_steps": 2})

    # ---- result_view：按同名方法取视图；对象没有该方法 → 明确报错 ----
    assert result_view(res, "kills_by_pid") == res.kills_by_pid()
    assert result_view(report, "blocked_reasons") == report.blocked_reasons()
    with pytest.raises(ValueError, match=re.escape("object 不支持视图 'kills_by_pid'")):
        result_view(object(), "kills_by_pid")

    # ---- 列推导 / 缺列补空 / csv 引号 / 生成器入参 ----
    derived = view_columns(
        "blocked_reason_attribution",
        [
            {"a": 1, "reason": "r", "blocked_steps": 1},
            {"b": 2, "a": 3, "reason": "r2", "blocked_steps": 2},
        ],
    )
    assert derived == ("a", "reason", "blocked_steps", "b")
    quoted = export_csv(
        "blocked_reason_attribution",
        [{"reason": "a,b", "blocked_steps": 1, "extra": "x"}],
    )
    assert quoted == 'reason,blocked_steps,extra\n"a,b",1,x\n'
    assert export_csv("kill_timeline", (e for e in res.kill_timeline())) == res.export("kill_timeline", fmt="csv")
    assert export_json("kill_timeline", tuple(e for e in res.kill_timeline())) == res.export("kill_timeline")

    # ---- 只读：导出不改结果对象（视图快照前后相等、点级明细不变）----
    pid_snapshot = res.kills_by_pid()
    attr_snapshot = res.kill_attribution()
    blocked_snapshot = res.blocked_reasons()
    before = {kind: res.export(kind) for kind in VIEW_KINDS}
    assert res.export("kills_by_pid", fmt="csv")
    assert res.export("kill_attribution", indent=None)
    assert export_all_views(res, fmt="csv")
    assert res.kills_by_pid() == pid_snapshot
    assert res.kill_attribution() == attr_snapshot
    assert res.blocked_reasons() == blocked_snapshot
    assert {kind: res.export(kind) for kind in VIEW_KINDS} == before
    assert res.points[0].lmkd_killed_pids == (101, 102)
    assert res.points[0].lmkd_blocked_reason_counts == {"kill_timeout": 2}
    assert res.points[1].lmkd_blocked_reason_counts == {"kill_timeout": 2, "no_victim": 1}
    # 报告侧同理：导出不改 rows / 行级明细
    report_kills = [r.lmkd_kill_records for r in report.rows]
    assert report.export("kill_attribution", fmt="csv")
    assert [r.lmkd_kill_records for r in report.rows] == report_kills
    assert [len(r.lmkd_kill_records) for r in report.rows] == [2, 2, 1]
    # export_all_views：键序 = VIEW_KINDS，与逐视图导出逐项一致；indent 透传
    all_json = export_all_views(res)
    assert list(all_json.keys()) == list(VIEW_KINDS)
    assert all_json == {kind: res.export(kind) for kind in VIEW_KINDS}
    assert export_all_views(res, indent=None) == {kind: res.export(kind, indent=None) for kind in VIEW_KINDS}
    all_csv = export_all_views(res, fmt="csv")
    assert list(all_csv.keys()) == list(VIEW_KINDS)
    assert all_csv == {kind: res.export(kind, fmt="csv") for kind in VIEW_KINDS}
    assert list(export_all_views(report).keys()) == list(VIEW_KINDS)


# ---------------------------------------------------------------------------
# 走查 EC：子网格 / 子报告导出
# ---------------------------------------------------------------------------


def test_export_subgrid_and_subreport():
    """走查 EC：子网格 / 子报告上的导出只含子集；零阻断子报告导出 `"[]\\n"` + 仅表头；lmkd=None 报告全空。"""
    param_header = ",".join(_REPORT_PARAM_KEYS)

    # ---- what-if：DF 网格 subset(min_adj=850) → 单点 101@0、阻断 kill_timeout 2 + no_victim 1 ----
    full = _df_scan()
    sub = full.subset({"link.lmkd.min_adj": 850})
    assert len(sub) == 1
    assert json.loads(sub.export("kills_by_pid")) == [_pid_entry(101, "v1", 900, 1, 100, [0])]
    assert sub.export("kills_by_pid", fmt="csv") == (
        "pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms\n"
        "101,v1,app,900,1,100,0\n"
    )
    assert json.loads(sub.export("kill_timeline")) == [_tl_entry(0, 1, 100, [101], 1)]
    assert sub.export("kill_timeline", fmt="csv") == (
        "ts_ms,kills,freed_kb_total,pids,points\n"
        "0,1,100,101,1\n"
    )
    assert json.loads(sub.export("kill_attribution")) == [
        _ci_kill_row(0, 101, "v1", 900, 100, **{"link.lmkd.min_adj": 850})
    ]
    assert sub.export("kill_attribution", fmt="csv") == (
        "link.lmkd.min_adj,ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n"
        "850,0,app,101,v1,900,100,lmkd_under_min\n"
    )
    assert json.loads(sub.export("blocked_reasons")) == [
        _reason_entry("kill_timeout", 2, 1, 2, 0.666667),
        _reason_entry("no_victim", 1, 1, 1, 0.333333),
    ]
    assert sub.export("blocked_reasons", fmt="csv") == (
        "reason,steps,points,max_per_point,share\n"
        "kill_timeout,2,1,2,0.666667\n"
        "no_victim,1,1,1,0.333333\n"
    )
    assert json.loads(sub.export("blocked_reason_attribution")) == [
        _whatif_blocked_row("kill_timeout", 2, **{"link.lmkd.min_adj": 850}),
        _whatif_blocked_row("no_victim", 1, **{"link.lmkd.min_adj": 850}),
    ]
    assert sub.export("blocked_reason_attribution", fmt="csv") == (
        "link.lmkd.min_adj,reason,blocked_steps\n"
        "850,kill_timeout,2\n"
        "850,no_victim,1\n"
    )
    # 原网格导出不受子网格影响：3 行击杀归属 / 3 行阻断归属
    assert len(json.loads(full.export("kill_attribution"))) == 3
    assert len(json.loads(full.export("blocked_reason_attribution"))) == 3
    assert len(json.loads(full.export("kills_by_pid"))) == 2

    # ---- 代价-收益子报告：DI 报告 subset(lmkd_kill_timeout_ms=1000) → 单行（101@0 + 102@1000，阻断 kt 2）----
    report = _ct_report()
    sub1000 = report.subset(lmkd_kill_timeout_ms=1000)
    assert len(sub1000) == 1
    assert json.loads(sub1000.export("kills_by_pid")) == [
        _pid_entry(101, "v1", 900, 1, 100, [0]),
        _pid_entry(102, "v2", 800, 1, 100, [1000]),
    ]
    assert sub1000.export("kills_by_pid", fmt="csv") == (
        "pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms\n"
        "101,v1,app,900,1,100,0\n"
        "102,v2,app,800,1,100,1000\n"
    )
    assert json.loads(sub1000.export("kill_timeline")) == [
        _tl_entry(0, 1, 100, [101], 1),
        _tl_entry(1000, 1, 100, [102], 1),
    ]
    assert sub1000.export("kill_timeline", fmt="csv") == (
        "ts_ms,kills,freed_kb_total,pids,points\n"
        "0,1,100,101,1\n"
        "1000,1,100,102,1\n"
    )
    assert json.loads(sub1000.export("kill_attribution")) == [
        _report_kill_row(1000, 0, 101, "v1", 900, 100),
        _report_kill_row(1000, 1000, 102, "v2", 800, 100),
    ]
    assert sub1000.export("kill_attribution", fmt="csv") == (
        param_header + ",ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n"
        "500,true,0.0,0.0,,,,,800,1000,true,0,app,101,v1,900,100,lmkd_under_min\n"
        "500,true,0.0,0.0,,,,,800,1000,true,1000,app,102,v2,800,100,lmkd_under_min\n"
    )
    assert json.loads(sub1000.export("blocked_reasons")) == [
        _reason_entry("kill_timeout", 2, 1, 2, 1.0),
    ]
    assert sub1000.export("blocked_reasons", fmt="csv") == (
        "reason,steps,points,max_per_point,share\n"
        "kill_timeout,2,1,2,1.0\n"
    )
    assert json.loads(sub1000.export("blocked_reason_attribution")) == [
        _report_blocked_row(1000, "kill_timeout", 2),
    ]
    assert sub1000.export("blocked_reason_attribution", fmt="csv") == (
        param_header + ",reason,blocked_steps\n"
        "500,true,0.0,0.0,,,,,800,1000,true,kill_timeout,2\n"
    )

    # ---- 零阻断子报告：subset(lmkd_kill_timeout_ms=0) → 阻断视图空、击杀视图照常（一步连杀 101→102）----
    sub0 = report.subset(lmkd_kill_timeout_ms=0)
    assert len(sub0) == 1
    assert sub0.export("blocked_reasons") == "[]\n"
    assert sub0.export("blocked_reasons", fmt="csv") == "reason,steps,points,max_per_point,share\n"
    assert sub0.export("blocked_reason_attribution") == "[]\n"
    assert sub0.export("blocked_reason_attribution", fmt="csv") == "reason,blocked_steps\n"
    assert json.loads(sub0.export("kills_by_pid")) == [
        _pid_entry(101, "v1", 900, 1, 100, [0]),
        _pid_entry(102, "v2", 800, 1, 100, [0]),
    ]
    assert json.loads(sub0.export("kill_timeline")) == [_tl_entry(0, 2, 200, [101, 102], 1)]
    assert len(json.loads(sub0.export("kill_attribution"))) == 2
    # 原报告导出仍是 3 行 / 5 刀 / 2 条阻断
    assert len(json.loads(report.export("kill_attribution"))) == 5
    assert len(json.loads(report.export("blocked_reason_attribution"))) == 2

    # ---- lmkd=None 报告：5 张视图全空（JSON `"[]\n"` / CSV 仅表头，归属明细回退尾键）----
    plain = _plain_report()
    for kind in VIEW_KINDS:
        assert plain.export(kind) == "[]\n"
        assert export_all_views(plain)[kind] == "[]\n"
    assert plain.export("kills_by_pid", fmt="csv") == (
        "pid,name,group,oom_score_adj,kills,freed_kb_total,ts_ms\n"
    )
    assert plain.export("kill_timeline", fmt="csv") == (
        "ts_ms,kills,freed_kb_total,pids,points\n"
    )
    assert plain.export("kill_attribution", fmt="csv") == (
        "ts_ms,group,pid,name,oom_score_adj,freed_kb,reason\n"
    )
    assert plain.export("blocked_reasons", fmt="csv") == (
        "reason,steps,points,max_per_point,share\n"
    )
    assert plain.export("blocked_reason_attribution", fmt="csv") == "reason,blocked_steps\n"
    assert plain.subset(low_kb=500).export("kills_by_pid") == "[]\n"
    assert plain.subset(low_kb=500).export("blocked_reason_attribution", fmt="csv") == "reason,blocked_steps\n"
