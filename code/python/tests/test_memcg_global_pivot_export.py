"""整机联动跨点视图的阻断原因透视表导出（knowledge/04 第 4.24 节，7.39）。

覆盖 `memcg_global_export` 的 7.39 新增纯函数（`pivot_columns / pivot_records / export_pivot_json / export_pivot_csv /
export_pivot`）、`MemcgGlobalWhatIfResult.export_blocked_reason_pivot(axes, *, fmt, indent)` 与
`MemcgGlobalCostBenefitReport.export_blocked_reason_pivot(axes, *, fmt, indent)`：

- 走查 EQ：what-if CP 2×2 网格（`min_adj [800, 850] × kill_timeout_ms [0, 1000]`）透视表导出——两轴 JSON（默认
  indent=2 逐字等于 `json.dumps(records, indent=2) + "\\n"`、键序 `reason → 轴 1 → 轴 2 → count`、记录序 = 原因首次
  出现序 × product 列序）、indent=None 紧凑单行、indent=4、CSV 精确文本、单轴 min_adj 的 JSON / CSV、轴序颠倒
  （列序随 axes 顺序变化、键序随 axes 顺序变化）、与 `blocked_reasons()` 对账（每原因合计 == `steps`、记录数 ==
  原因数 × 列数）、与模块级 `export_pivot` 逐字符一致、重复调用幂等；
- 走查 ER：what-if CM 单轴网格 `min_adj [750, 800, 850]` 的 JSON / CSV；子网格 `subset(min_adj=850)`、
  `slice_grid(min_adj=[750, 850])`、`slice_grid(min_adj=[750])`（只剩 kill_timeout 一行）上的导出——列随子网格收窄、
  原网格导出不变；
- 走查 ES：零阻断基线（CN bool 轴底座 `kill_heaviest [True, False]`、其 `subset(kill_heaviest=True)`、`lmkd=None`
  的 1 点网格）→ JSON `"[]\\n"`（indent 0 / None 同）、CSV 只剩表头一行；
- 走查 ET：代价-收益报告的 `export_blocked_reason_pivot`（DI 3 行报告 `low (500,) × protect (True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`）：单轴 timeout / low / protect（JSON bool → true、CSV `true`）、两轴
  timeout × low、三轴 low × protect × timeout（JSON / CSV 精确文本）、与 `grid.export_blocked_reason_pivot` 逐字符一致、
  与 `report.blocked_reasons()` 对账、子报告 `subset(1000)` / `subset(0)` / `slice_grid([0, 2000])`、`lmkd=None` 基线报告；
- 走查 EU：校验与报错文案——what-if 方法侧沿用 `blocked_reason_pivot` 的 8 类 axes 报错 + `fmt` / `indent` 报错 +
  CSV 忽略 `indent` + 生成器 axes；模块级纯函数的 15 类报错（字符串 / bytes / 映射 / 不可迭代 / 空 / 非字符串 / 保留列名
  reason·count / 重复轴名 / 非映射透视表 / 行不是映射 / 列键不是元组 / 列键长度不符 / 负整数·bool·float·str 计数 /
  未知格式 / 非法 indent）；报告侧报错透传；报错不修改原结果；
- 走查 EV：纯函数 `pivot_columns / pivot_records / export_pivot_json / export_pivot_csv / export_pivot`——键序与记录序
  （含非笛卡尔 / 稀疏行、原因插入序与行内插入序不重排）、入参只读、空透视表、生成器 axes、CSV 引号（含逗号 / 双引号
  的原因与轴取值）、元组取值（JSON list / CSV `|` 连接）、`None` 轴取值（JSON null / CSV 空串）、`bool` / `float` 取值。

数值全部由 `memcg_global_reason_pivot.py` 的确定性规则给出（与 7.29 走查 CI / 7.30 走查 CN / 7.35 走查 CM·CP·DI·CN、
7.38 走查 EK ~ EN 同底座）；断言只看记录序 / 键序 / 合计对账 / 精确文本 / 副本隔离等结构不变量。
"""
import json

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
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan
from sysperf.memcg_global_export import (
    PIVOT_COUNT_COLUMN,
    PIVOT_REASON_COLUMN,
    export_pivot,
    export_pivot_csv,
    export_pivot_json,
    pivot_columns,
    pivot_records,
)
from sysperf.memcg_global_whatif import run_memcg_global_grid

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
HEAVIEST = "link.lmkd.kill_heaviest"
LOW = "link.low_kb"
PROTECT = "link.protect_low"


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


def _run(axes, *, link=None, free_kb=200):
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        axes,
        config=_ci_config(),
        link=link if link is not None else _ci_link(),
        free_kb=free_kb,
    )


def _cp_scan():
    """走查 CP 的 2×2 网格：min_adj [800, 850] × kill_timeout_ms [0, 1000]（点序 (800,0)(800,1000)(850,0)(850,1000)）。"""
    return _run({MIN_ADJ: [800, 850], TIMEOUT: [0, 1000]})


def _cm_scan():
    """走查 CM 的单轴网格：min_adj [750, 800, 850]（kill_timeout_ms 取底座 1000）。"""
    return _run({MIN_ADJ: [750, 800, 850]})


# ---------------------------------------------------------------------------
# CN 底座（7.30 走查 CN）：三个 adj 900 的候选，体重 100 / 100 / 400，0 阻断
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
        {HEAVIEST: [True, False]},
        config=_ci_config(),
        link=_cn_link(),
        free_kb=500,
    )


# ---------------------------------------------------------------------------
# 代价-收益报告底座（7.35 走查 DI）
# ---------------------------------------------------------------------------


def _ct_report():
    """DI 报告：low (500,) × protect (True,) × lmkd_kill_timeout_ms (0, 1000, 2000) 3 行。"""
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
    """lmkd=None 基线报告：只有 low (500,) × protect (True,) 1 行。"""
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
# 走查 EQ：what-if CP 2×2 网格透视表的 JSON / CSV 导出
# ---------------------------------------------------------------------------


def test_export_blocked_reason_pivot_whatif_cp_grid():
    """走查 EQ：CP 2×2 网格透视表导出——两轴 JSON / CSV 精确文本、单轴、轴序颠倒、对账、幂等。"""
    res = _cp_scan()
    assert res.axis_names == (MIN_ADJ, TIMEOUT)
    assert len(res) == 4
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    agg = res.blocked_reasons()
    assert agg["kill_timeout"]["steps"] == 4
    assert agg["no_victim"]["steps"] == 4

    # 两轴（min_adj 外层、timeout 内层）：记录序 = 原因首次出现序 × product 列序，每原因每列一条（含 0）
    two_expected = [
        {"reason": "kill_timeout", MIN_ADJ: 800, TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", MIN_ADJ: 800, TIMEOUT: 1000, "count": 2},
        {"reason": "kill_timeout", MIN_ADJ: 850, TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", MIN_ADJ: 850, TIMEOUT: 1000, "count": 2},
        {"reason": "no_victim", MIN_ADJ: 800, TIMEOUT: 0, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 800, TIMEOUT: 1000, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 850, TIMEOUT: 0, "count": 3},
        {"reason": "no_victim", MIN_ADJ: 850, TIMEOUT: 1000, "count": 1},
    ]
    text = res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT])
    records = json.loads(text)
    assert records == two_expected
    assert list(records[0].keys()) == ["reason", MIN_ADJ, TIMEOUT, "count"]
    assert text == json.dumps(two_expected, ensure_ascii=False, indent=2) + "\n"
    assert text.endswith("]\n") and not text.endswith("\n\n")

    # 与模块级纯函数逐字符一致（拿 blocked_reason_pivot 的原表直接导出）
    table = res.blocked_reason_pivot([MIN_ADJ, TIMEOUT])
    assert text == export_pivot([MIN_ADJ, TIMEOUT], table)
    assert text == export_pivot_json([MIN_ADJ, TIMEOUT], table)

    # indent=None 紧凑单行；indent=4；CSV 忽略 indent
    expected_compact = json.dumps(two_expected, ensure_ascii=False, indent=None) + "\n"
    compact = res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], indent=None)
    assert compact == expected_compact
    assert compact.count("\n") == 1
    assert json.loads(compact) == two_expected
    assert compact == export_pivot_json([MIN_ADJ, TIMEOUT], table, indent=None)
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], fmt="json", indent=4) == (
        json.dumps(two_expected, ensure_ascii=False, indent=4) + "\n"
    )

    # CSV 精确文本：表头 reason,<轴 1>,<轴 2>,count + 每条记录一行
    expected_csv = (
        "reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,800,0,0\n"
        "kill_timeout,800,1000,2\n"
        "kill_timeout,850,0,0\n"
        "kill_timeout,850,1000,2\n"
        "no_victim,800,0,0\n"
        "no_victim,800,1000,0\n"
        "no_victim,850,0,3\n"
        "no_victim,850,1000,1\n"
    )
    csv_text = res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], fmt="csv")
    assert csv_text == expected_csv
    assert csv_text == export_pivot([MIN_ADJ, TIMEOUT], table, fmt="csv")
    assert csv_text == export_pivot_csv([MIN_ADJ, TIMEOUT], table)
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], fmt="csv", indent=None) == expected_csv

    # 单轴 min_adj：kill_timeout {(800,): 2, (850,): 2}、no_victim {(800,): 0, (850,): 4}
    by_min = json.loads(res.export_blocked_reason_pivot([MIN_ADJ]))
    assert by_min == [
        {"reason": "kill_timeout", MIN_ADJ: 800, "count": 2},
        {"reason": "kill_timeout", MIN_ADJ: 850, "count": 2},
        {"reason": "no_victim", MIN_ADJ: 800, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 850, "count": 4},
    ]
    assert list(by_min[0].keys()) == ["reason", MIN_ADJ, "count"]
    assert res.export_blocked_reason_pivot([MIN_ADJ], fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,800,2\n"
        "kill_timeout,850,2\n"
        "no_victim,800,0\n"
        "no_victim,850,4\n"
    )

    # 轴序颠倒（timeout 外层）：列序与键序都随 axes 顺序变化，数值不变（转置）
    rev = json.loads(res.export_blocked_reason_pivot([TIMEOUT, MIN_ADJ]))
    assert list(rev[0].keys()) == ["reason", TIMEOUT, MIN_ADJ, "count"]
    assert rev[:4] == [
        {"reason": "kill_timeout", TIMEOUT: 0, MIN_ADJ: 800, "count": 0},
        {"reason": "kill_timeout", TIMEOUT: 0, MIN_ADJ: 850, "count": 0},
        {"reason": "kill_timeout", TIMEOUT: 1000, MIN_ADJ: 800, "count": 2},
        {"reason": "kill_timeout", TIMEOUT: 1000, MIN_ADJ: 850, "count": 2},
    ]
    assert rev[4:] == [
        {"reason": "no_victim", TIMEOUT: 0, MIN_ADJ: 800, "count": 0},
        {"reason": "no_victim", TIMEOUT: 0, MIN_ADJ: 850, "count": 3},
        {"reason": "no_victim", TIMEOUT: 1000, MIN_ADJ: 800, "count": 0},
        {"reason": "no_victim", TIMEOUT: 1000, MIN_ADJ: 850, "count": 1},
    ]

    # 对账：记录数 == 原因数 × 列数；每原因各条 count 之和 == blocked_reasons()[原因]["steps"]
    assert len(records) == len(agg) * 4 == 8
    by_reason = {}
    for record in records:
        by_reason.setdefault(record["reason"], 0)
        by_reason[record["reason"]] += record["count"]
    assert by_reason == {"kill_timeout": agg["kill_timeout"]["steps"], "no_victim": agg["no_victim"]["steps"]}
    assert list(by_reason.keys()) == list(agg.keys()) == ["kill_timeout", "no_victim"]
    # 每个原因都出现 4 条（列数），顺序为先全部 kill_timeout 再全部 no_victim
    assert [r["reason"] for r in records] == ["kill_timeout"] * 4 + ["no_victim"] * 4
    # 两轴转置不变量：rev 的 (t, m) 记录 == two 的 (m, t) 记录的 count
    two_counts = {(r["reason"], r[MIN_ADJ], r[TIMEOUT]): r["count"] for r in records}
    rev_counts = {(r["reason"], r[MIN_ADJ], r[TIMEOUT]): r["count"] for r in rev}
    assert rev_counts == two_counts

    # 幂等 / 只读：再调一次相同，原网格与透视表不变
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT]) == text
    assert res.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT]) is not text
    assert res.blocked_reason_pivot([MIN_ADJ, TIMEOUT]) == table
    assert res.values("lmkd_blocked_steps") == [0, 2, 3, 3]
    assert [dict(p.lmkd_blocked_reason_counts) for p in res.points] == [
        {},
        {"kill_timeout": 2},
        {"no_victim": 3},
        {"kill_timeout": 2, "no_victim": 1},
    ]


# ---------------------------------------------------------------------------
# 走查 ER：单轴网格与子网格（subset / slice_grid）上的透视表导出
# ---------------------------------------------------------------------------


def test_export_blocked_reason_pivot_min_adj_subgrid():
    """走查 ER：CM 单轴网格（min_adj 3 档）导出；subset / slice_grid 子网格列收窄、只含子网格的原因行。"""
    res = _cm_scan()
    assert res.axis_names == (MIN_ADJ,)
    assert len(res) == 3
    assert res.values("lmkd_blocked_steps") == [2, 2, 3]

    full_records = [
        {"reason": "kill_timeout", MIN_ADJ: 750, "count": 2},
        {"reason": "kill_timeout", MIN_ADJ: 800, "count": 2},
        {"reason": "kill_timeout", MIN_ADJ: 850, "count": 2},
        {"reason": "no_victim", MIN_ADJ: 750, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 800, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 850, "count": 1},
    ]
    assert json.loads(res.export_blocked_reason_pivot([MIN_ADJ])) == full_records
    assert res.export_blocked_reason_pivot([MIN_ADJ], fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,750,2\n"
        "kill_timeout,800,2\n"
        "kill_timeout,850,2\n"
        "no_victim,750,0\n"
        "no_victim,800,0\n"
        "no_victim,850,1\n"
    )

    # 子网格 subset(min_adj=850)：只剩 (850,) 列，原因行仍按首次出现序（kill_timeout → no_victim）
    sub850 = res.subset({MIN_ADJ: 850})
    assert sub850.axis_values == {MIN_ADJ: (850,)}
    assert json.loads(sub850.export_blocked_reason_pivot([MIN_ADJ])) == [
        {"reason": "kill_timeout", MIN_ADJ: 850, "count": 2},
        {"reason": "no_victim", MIN_ADJ: 850, "count": 1},
    ]
    assert sub850.export_blocked_reason_pivot([MIN_ADJ], fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,850,2\n"
        "no_victim,850,1\n"
    )

    # 切片 slice_grid(min_adj=[750, 850])：800 列消失，保留列序 750 → 850
    sliced = res.slice_grid({MIN_ADJ: [750, 850]})
    assert sliced.axis_values == {MIN_ADJ: (750, 850)}
    assert json.loads(sliced.export_blocked_reason_pivot([MIN_ADJ])) == [
        {"reason": "kill_timeout", MIN_ADJ: 750, "count": 2},
        {"reason": "kill_timeout", MIN_ADJ: 850, "count": 2},
        {"reason": "no_victim", MIN_ADJ: 750, "count": 0},
        {"reason": "no_victim", MIN_ADJ: 850, "count": 1},
    ]
    assert sliced.export_blocked_reason_pivot([MIN_ADJ], fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,750,2\n"
        "kill_timeout,850,2\n"
        "no_victim,750,0\n"
        "no_victim,850,1\n"
    )

    # 切片到 750 一档：子网格里 no_victim 不出现 → 不产生它的记录行
    low_only = res.slice_grid({MIN_ADJ: [750]})
    assert json.loads(low_only.export_blocked_reason_pivot([MIN_ADJ])) == [
        {"reason": "kill_timeout", MIN_ADJ: 750, "count": 2},
    ]
    assert low_only.export_blocked_reason_pivot([MIN_ADJ], fmt="csv") == (
        "reason,link.lmkd.min_adj,count\n"
        "kill_timeout,750,2\n"
    )

    # 原网格导出不变
    assert json.loads(res.export_blocked_reason_pivot([MIN_ADJ])) == full_records


# ---------------------------------------------------------------------------
# 走查 ES：零阻断基线
# ---------------------------------------------------------------------------


def test_export_blocked_reason_pivot_zero_baseline():
    """走查 ES：CN bool 轴底座 / 其 subset / lmkd=None 的 1 点网格 → 空透视表文本（JSON `[]\\n`、CSV 只剩表头）。"""
    cn = _cn_scan()
    assert len(cn) == 2
    assert cn.blocked_reasons() == {}
    assert cn.export_blocked_reason_pivot([HEAVIEST]) == "[]\n"
    assert cn.export_blocked_reason_pivot([HEAVIEST], indent=0) == "[]\n"
    assert cn.export_blocked_reason_pivot([HEAVIEST], indent=None) == "[]\n"
    assert cn.export_blocked_reason_pivot([HEAVIEST], fmt="json") == "[]\n"
    assert cn.export_blocked_reason_pivot([HEAVIEST], fmt="csv") == (
        "reason,link.lmkd.kill_heaviest,count\n"
    )

    sub_heavy = cn.subset({HEAVIEST: True})
    assert len(sub_heavy) == 1
    assert sub_heavy.export_blocked_reason_pivot([HEAVIEST]) == "[]\n"
    assert sub_heavy.export_blocked_reason_pivot([HEAVIEST], fmt="csv") == (
        "reason,link.lmkd.kill_heaviest,count\n"
    )

    plain = _run({LOW: [500]}, link=GlobalLinkConfig(min_kb=200, low_kb=500))
    assert len(plain) == 1
    assert plain.export_blocked_reason_pivot([LOW]) == "[]\n"
    assert plain.export_blocked_reason_pivot([LOW], fmt="csv") == "reason,link.low_kb,count\n"


# ---------------------------------------------------------------------------
# 走查 ET：代价-收益报告侧的透视表导出
# ---------------------------------------------------------------------------


def test_export_blocked_reason_pivot_cost_benefit_report():
    """走查 ET：DI 3 行报告的 export_blocked_reason_pivot——单 / 两 / 三轴、bool 单元格、子报告、与 grid 一致。"""
    report = _ct_report()
    assert len(report) == 3
    assert report.axis_names == (LOW, PROTECT, TIMEOUT)
    assert [r.lmkd_blocked_reason_counts for r in report.rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]

    # 单轴 kill_timeout_ms（3 条记录，含 count 0）
    timeout_expected = [
        {"reason": "kill_timeout", TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", TIMEOUT: 1000, "count": 2},
        {"reason": "kill_timeout", TIMEOUT: 2000, "count": 3},
    ]
    timeout_text = report.export_blocked_reason_pivot([TIMEOUT])
    assert json.loads(timeout_text) == timeout_expected
    assert timeout_text == json.dumps(timeout_expected, ensure_ascii=False, indent=2) + "\n"
    assert report.export_blocked_reason_pivot([TIMEOUT], fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,0,0\n"
        "kill_timeout,1000,2\n"
        "kill_timeout,2000,3\n"
    )

    # 与 grid 层同名导出逐字符一致（不同对象）
    grid_timeout = report.grid.export_blocked_reason_pivot([TIMEOUT])
    assert timeout_text == grid_timeout
    assert timeout_text is not grid_timeout

    # 单列轴 low / protect：JSON bool 保持 true（不是 "true"），CSV 编码为 true
    assert report.export_blocked_reason_pivot([LOW], fmt="csv") == (
        "reason,link.low_kb,count\n"
        "kill_timeout,500,5\n"
    )
    protect_records = json.loads(report.export_blocked_reason_pivot([PROTECT]))
    assert protect_records == [{"reason": "kill_timeout", PROTECT: True, "count": 5}]
    assert protect_records[0][PROTECT] is True
    assert report.export_blocked_reason_pivot([PROTECT], fmt="csv") == (
        "reason,link.protect_low,count\n"
        "kill_timeout,true,5\n"
    )

    # 两轴 timeout × low（timeout 外层）
    assert json.loads(report.export_blocked_reason_pivot([TIMEOUT, LOW])) == [
        {"reason": "kill_timeout", TIMEOUT: 0, LOW: 500, "count": 0},
        {"reason": "kill_timeout", TIMEOUT: 1000, LOW: 500, "count": 2},
        {"reason": "kill_timeout", TIMEOUT: 2000, LOW: 500, "count": 3},
    ]

    # 三轴 low × protect × timeout：JSON 记录键序 = reason → low → protect → timeout → count
    three = json.loads(report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT]))
    assert three == [
        {"reason": "kill_timeout", LOW: 500, PROTECT: True, TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", LOW: 500, PROTECT: True, TIMEOUT: 1000, "count": 2},
        {"reason": "kill_timeout", LOW: 500, PROTECT: True, TIMEOUT: 2000, "count": 3},
    ]
    assert list(three[0].keys()) == ["reason", LOW, PROTECT, TIMEOUT, "count"]
    assert report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT], fmt="csv") == (
        "reason,link.low_kb,link.protect_low,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,500,true,0,0\n"
        "kill_timeout,500,true,1000,2\n"
        "kill_timeout,500,true,2000,3\n"
    )
    assert (
        report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT])
        == report.grid.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT])
    )

    # 对账：三轴导出各条 count 之和 == report.blocked_reasons()["kill_timeout"]["steps"] == 5
    agg = report.blocked_reasons()
    assert list(agg.keys()) == ["kill_timeout"]
    assert sum(r["count"] for r in three) == agg["kill_timeout"]["steps"] == 5

    # 子报告 subset：列收窄为 (1000,)
    sub1000 = report.subset(lmkd_kill_timeout_ms=1000)
    assert len(sub1000) == 1
    assert sub1000.grid.axis_values[TIMEOUT] == (1000,)
    assert json.loads(sub1000.export_blocked_reason_pivot([TIMEOUT])) == [
        {"reason": "kill_timeout", TIMEOUT: 1000, "count": 2},
    ]
    assert sub1000.export_blocked_reason_pivot([TIMEOUT], fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
        "kill_timeout,1000,2\n"
    )
    # 子报告 subset 到 0 冷却（无阻断）→ 空透视表
    sub0 = report.subset(lmkd_kill_timeout_ms=0)
    assert sub0.export_blocked_reason_pivot([TIMEOUT]) == "[]\n"
    assert sub0.export_blocked_reason_pivot([TIMEOUT], fmt="csv") == (
        "reason,link.lmkd.kill_timeout_ms,count\n"
    )
    # 子报告 slice_grid：多取值列 (0, 2000)
    sliced = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    assert len(sliced) == 2
    assert json.loads(sliced.export_blocked_reason_pivot([TIMEOUT])) == [
        {"reason": "kill_timeout", TIMEOUT: 0, "count": 0},
        {"reason": "kill_timeout", TIMEOUT: 2000, "count": 3},
    ]

    # 原报告与网格不变
    assert json.loads(report.export_blocked_reason_pivot([TIMEOUT])) == timeout_expected
    assert [r.lmkd_blocked_reason_counts for r in report.rows] == [
        {},
        {"kill_timeout": 2},
        {"kill_timeout": 3},
    ]

    # lmkd=None 基线报告（1 行）→ 空透视表
    plain = _plain_report()
    assert len(plain) == 1
    assert plain.export_blocked_reason_pivot([LOW]) == "[]\n"
    assert plain.export_blocked_reason_pivot([LOW], fmt="csv") == "reason,link.low_kb,count\n"


# ---------------------------------------------------------------------------
# 走查 EU：校验与报错文案
# ---------------------------------------------------------------------------


def test_export_blocked_reason_pivot_validation():
    """走查 EU：axes 报错沿用 blocked_reason_pivot；fmt / indent 报错；模块级纯函数 15 类校验；CSV 忽略 indent。"""
    res = _cp_scan()
    report = _ct_report()
    baseline = res.export_blocked_reason_pivot([MIN_ADJ])
    baseline_csv = res.export_blocked_reason_pivot([MIN_ADJ], fmt="csv")

    # what-if 方法侧：axes 报错沿用 blocked_reason_pivot（单个字符串 / bytes / 映射 / 空 / 未知轴 / 无法解析 / 重复）
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot(MIN_ADJ)
    assert str(excinfo.value) == (
        f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 {MIN_ADJ!r}"
    )

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot(b"x")
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 b'x'"
    )

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot({MIN_ADJ: 1})
    assert str(excinfo.value) == (
        f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {{{MIN_ADJ!r}: 1}}"
    )

    for empty in ([], (), set()):
        with pytest.raises(ValueError) as excinfo:
            res.export_blocked_reason_pivot(empty)
        assert str(excinfo.value) == "blocked_reason_pivot 至少需要一个轴"

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([LOW])
    assert str(excinfo.value) == (
        "未知轴 'link.low_kb'（本网格的轴: link.lmkd.min_adj, link.lmkd.kill_timeout_ms）"
    )

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot(["link.lmkd.nope"])
    assert str(excinfo.value) == (
        "未知的 LinkLmkdConfig 轴字段: link.lmkd.nope（支持 link.lmkd.min_adj、kill_timeout_ms 或 kill_heaviest）"
    )

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ, MIN_ADJ])
    assert str(excinfo.value) == (
        f"blocked_reason_pivot 需要 2 个不同的轴（{MIN_ADJ!r} 重复）"
    )

    # fmt / indent 报错
    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], fmt="xml")
    assert str(excinfo.value) == "未知导出格式 'xml'（可选: 'json', 'csv'）"

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], indent=-1)
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 -1"

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], indent=True)
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 True"

    with pytest.raises(ValueError) as excinfo:
        res.export_blocked_reason_pivot([MIN_ADJ], fmt="json", indent="2")
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 '2'"

    # CSV 忽略 indent（不校验）：indent=-1 也照常导出
    assert res.export_blocked_reason_pivot([MIN_ADJ], fmt="csv", indent=-1) == baseline_csv

    # 生成器 axes 与列表等价
    assert res.export_blocked_reason_pivot(axis for axis in [MIN_ADJ]) == baseline

    # 报告侧：报错透传网格的文案（DI 报告没扫 min_adj）
    with pytest.raises(ValueError) as excinfo:
        report.export_blocked_reason_pivot(MIN_ADJ)
    assert str(excinfo.value) == (
        f"axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 {MIN_ADJ!r}"
    )

    with pytest.raises(ValueError) as excinfo:
        report.export_blocked_reason_pivot([MIN_ADJ])
    assert str(excinfo.value) == (
        "未知轴 'link.lmkd.min_adj'（本网格的轴: link.low_kb, link.protect_low, link.lmkd.kill_timeout_ms）"
    )

    with pytest.raises(ValueError) as excinfo:
        report.export_blocked_reason_pivot([TIMEOUT], fmt="tsv")
    assert str(excinfo.value) == "未知导出格式 'tsv'（可选: 'json', 'csv'）"

    # 模块级纯函数：axes 校验
    with pytest.raises(ValueError) as excinfo:
        pivot_records("a", {})
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 'a'"
    )

    with pytest.raises(ValueError) as excinfo:
        pivot_records(b"a", {})
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 b'a'"
    )

    with pytest.raises(ValueError) as excinfo:
        pivot_records({"a": 1}, {})
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能传映射 {'a': 1}"
    )

    with pytest.raises(ValueError) as excinfo:
        pivot_records(123, {})
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），得到 123"
    )

    for empty in ([], (), set()):
        with pytest.raises(ValueError) as excinfo:
            pivot_records(empty, {})
        assert str(excinfo.value) == "透视表导出至少需要一个轴名"

    with pytest.raises(ValueError) as excinfo:
        pivot_records([""], {})
    assert str(excinfo.value) == "轴名必须是非空字符串，得到 ''"

    with pytest.raises(ValueError) as excinfo:
        pivot_records([1], {})
    assert str(excinfo.value) == "轴名必须是非空字符串，得到 1"

    with pytest.raises(ValueError) as excinfo:
        pivot_records([PIVOT_REASON_COLUMN], {})
    assert str(excinfo.value) == "轴名 'reason' 与保留列名冲突（'reason' / 'count'）"

    with pytest.raises(ValueError) as excinfo:
        pivot_records([PIVOT_COUNT_COLUMN], {})
    assert str(excinfo.value) == "轴名 'count' 与保留列名冲突（'reason' / 'count'）"

    with pytest.raises(ValueError) as excinfo:
        pivot_records(["a", "b", "a"], {})
    assert str(excinfo.value) == "axes 不能包含重复轴名: 'a'"

    # 模块级纯函数：透视表结构校验
    with pytest.raises(ValueError) as excinfo:
        pivot_records(["a"], ["not", "mapping"])
    assert str(excinfo.value) == "透视表必须是 原因 → {列: 计数} 映射，得到 list"

    with pytest.raises(ValueError) as excinfo:
        pivot_records(["a"], {"r": 5})
    assert str(excinfo.value) == "透视表原因 'r' 的行必须是 列 → 计数 映射，得到 int"

    with pytest.raises(ValueError) as excinfo:
        pivot_records(["a"], {"r": {"x": 1}})
    assert str(excinfo.value) == "透视表列键必须是元组（如 (800,) / (800, 0)），得到 'x'"

    with pytest.raises(ValueError) as excinfo:
        pivot_records(["a"], {"r": {(1, 2): 1}})
    assert str(excinfo.value) == "透视表列键 (1, 2) 的长度 2 与轴数 1 不符（需要 1 个轴）"

    with pytest.raises(ValueError) as excinfo:
        pivot_records(["a", "b"], {"r": {(1,): 1}})
    assert str(excinfo.value) == "透视表列键 (1,) 的长度 1 与轴数 2 不符（需要 2 个轴）"

    for bad_count in (-1, True, 1.0, "3", None):
        with pytest.raises(ValueError) as excinfo:
            pivot_records(["a"], {"r": {(1,): bad_count}})
        assert str(excinfo.value) == f"透视表计数必须是非负整数，得到 {bad_count!r}"

    # export_pivot / export_pivot_json / export_pivot_csv / pivot_columns 的校验顺序与文案
    with pytest.raises(ValueError) as excinfo:
        export_pivot(MIN_ADJ, {}, fmt="xml")
    assert str(excinfo.value) == "未知导出格式 'xml'（可选: 'json', 'csv'）"

    with pytest.raises(ValueError) as excinfo:
        export_pivot(["a"], {}, fmt="xml")
    assert str(excinfo.value) == "未知导出格式 'xml'（可选: 'json', 'csv'）"

    with pytest.raises(ValueError) as excinfo:
        export_pivot_json([MIN_ADJ], {}, indent=-1)
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 -1"

    with pytest.raises(ValueError) as excinfo:
        export_pivot_json(MIN_ADJ, {}, indent=-1)
    assert str(excinfo.value) == "indent 必须是非负整数或 None，得到 -1"

    with pytest.raises(ValueError) as excinfo:
        pivot_columns("a")
    assert str(excinfo.value) == (
        "axes 必须是轴名序列（如 ['link.lmkd.min_adj']），不能只传一个字符串 'a'"
    )

    with pytest.raises(ValueError) as excinfo:
        pivot_columns([])
    assert str(excinfo.value) == "透视表导出至少需要一个轴名"

    # 报错不修改原结果
    assert res.export_blocked_reason_pivot([MIN_ADJ]) == baseline
    assert report.export_blocked_reason_pivot([TIMEOUT]) == report.grid.export_blocked_reason_pivot([TIMEOUT])


# ---------------------------------------------------------------------------
# 走查 EV：模块级纯函数（pivot_columns / pivot_records / export_pivot_*）
# ---------------------------------------------------------------------------


def test_pivot_export_pure_functions():
    """走查 EV：列名、记录序与键序、稀疏行不重排、入参只读、空表、生成器 axes、CSV 引号与各类取值编码。"""
    table = {
        "kill_timeout": {(800, 0): 0, (800, 1000): 2, (850, 0): 0, (850, 1000): 2},
        "no_victim": {(800, 0): 0, (800, 1000): 0, (850, 0): 3, (850, 1000): 1},
    }

    # 列名：("reason", *axes, "count")
    assert pivot_columns(["m", "t"]) == ("reason", "m", "t", "count")
    assert pivot_columns(("m",)) == ("reason", "m", "count")
    assert pivot_columns(axis for axis in ["m", "t"]) == ("reason", "m", "t", "count")
    assert PIVOT_REASON_COLUMN == "reason" and PIVOT_COUNT_COLUMN == "count"

    # 记录序 = 原因插入序 × 行内插入序；每条键序 = reason → 轴 1 → 轴 2 → count
    expected = [
        {"reason": "kill_timeout", "m": 800, "t": 0, "count": 0},
        {"reason": "kill_timeout", "m": 800, "t": 1000, "count": 2},
        {"reason": "kill_timeout", "m": 850, "t": 0, "count": 0},
        {"reason": "kill_timeout", "m": 850, "t": 1000, "count": 2},
        {"reason": "no_victim", "m": 800, "t": 0, "count": 0},
        {"reason": "no_victim", "m": 800, "t": 1000, "count": 0},
        {"reason": "no_victim", "m": 850, "t": 0, "count": 3},
        {"reason": "no_victim", "m": 850, "t": 1000, "count": 1},
    ]
    recs = pivot_records(["m", "t"], table)
    assert recs == expected
    assert [list(r.keys()) for r in recs] == [["reason", "m", "t", "count"]] * 8

    # 每次新对象、入参只读
    again = pivot_records(["m", "t"], table)
    assert again == expected
    assert again is not recs
    assert again[0] is not recs[0]
    recs[0]["count"] = 99
    recs[0]["m"] = 1
    recs.clear()
    assert table["kill_timeout"][(800, 0)] == 0
    assert len(table) == 2 and len(table["kill_timeout"]) == 4
    assert pivot_records(["m", "t"], table) == expected

    # 稀疏 / 顺序不重排：记录序就是外层插入序 × 行内插入序（不按原因名 / 取值重排）
    sparse = {
        "b_reason": {(2,): 5},
        "a_reason": {(1,): 0, (2,): 7},
    }
    assert pivot_records(["k"], sparse) == [
        {"reason": "b_reason", "k": 2, "count": 5},
        {"reason": "a_reason", "k": 1, "count": 0},
        {"reason": "a_reason", "k": 2, "count": 7},
    ]

    # 空透视表
    assert pivot_records(["k"], {}) == []
    assert export_pivot_json(["k"], {}) == "[]\n"
    assert export_pivot_csv(["k"], {}) == "reason,k,count\n"
    assert export_pivot(["k"], {}, fmt="json") == "[]\n"
    assert export_pivot(["k"], {}, fmt="csv") == "reason,k,count\n"

    # 生成器 axes 与列表等价
    assert export_pivot_json((a for a in ["m", "t"]), table) == export_pivot_json(["m", "t"], table)
    assert export_pivot_csv((a for a in ["m", "t"]), table) == export_pivot_csv(["m", "t"], table)

    # export_pivot 按 fmt 分派
    assert export_pivot(["m", "t"], table, fmt="json", indent=None) == export_pivot_json(
        ["m", "t"], table, indent=None
    )
    assert export_pivot(["m", "t"], table, fmt="csv", indent=4) == export_pivot_csv(["m", "t"], table)

    # CSV 引号：原因含逗号与双引号、轴取值含逗号 → 最少引号 + 双引号翻倍
    odd = {'r,with"quote': {("a,b",): 1}}
    assert pivot_records(["k"], odd) == [{"reason": 'r,with"quote', "k": "a,b", "count": 1}]
    assert export_pivot_csv(["k"], odd) == 'reason,k,count\n"r,with""quote","a,b",1\n'
    assert json.loads(export_pivot_json(["k"], odd)) == [
        {"reason": 'r,with"quote', "k": "a,b", "count": 1}
    ]

    # 元组轴取值：列键元组长度 1、元素本身是元组 → JSON → list，CSV → "|" 连接
    tuple_axis = {"r": {(("x", "y"),): 2}}
    assert pivot_records(["k"], tuple_axis) == [{"reason": "r", "k": ["x", "y"], "count": 2}]
    assert export_pivot_csv(["k"], tuple_axis) == "reason,k,count\nr,x|y,2\n"

    # None / bool / float 轴取值编码
    assert pivot_records(["k"], {"r": {(None,): 0}}) == [{"reason": "r", "k": None, "count": 0}]
    assert export_pivot_csv(["k"], {"r": {(None,): 0}}) == "reason,k,count\nr,,0\n"
    assert export_pivot_csv(["k"], {"r": {(True,): 1, (False,): 2}}) == (
        "reason,k,count\nr,true,1\nr,false,2\n"
    )
    assert export_pivot_csv(["k"], {"r": {(2.5,): 4}}) == "reason,k,count\nr,2.5,4\n"

    # JSON indent 变体
    one = {"r": {(1,): 2}}
    assert export_pivot_json(["k"], one) == (
        '[\n  {\n    "reason": "r",\n    "k": 1,\n    "count": 2\n  }\n]\n'
    )
    assert export_pivot_json(["k"], one, indent=0) == (
        '[\n{\n"reason": "r",\n"k": 1,\n"count": 2\n}\n]\n'
    )
    assert export_pivot_json(["k"], one, indent=None) == (
        '[{"reason": "r", "k": 1, "count": 2}]\n'
    )
