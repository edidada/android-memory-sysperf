#!/usr/bin/env python3
"""`memcg_global_export` 的跨点视图 JSON / CSV 导出微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.21 节（7.36，走查 DX ~ EC）：
- memcg_global_export_whatif：走查 DF / DX / DY 的网格 `link.lmkd.min_adj [800, 850]`（CI 底座：单组 app、
  v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd
  min_adj 800 / timeout 1000 / heaviest True、free 200、3 步 ts 0 / 500 / 1000（步 1 charge top anon 200）；
  点序 (800)/(850)）；每轮经 `res.export(kind, fmt=...)` 导出 5 张跨点视图 JSON + 5 张 CSV = 10 次导出：
  JSON 记录数 2 / 2 / 3 / 2 / 3（`json.loads` 回读校验：101 {kills 2, freed 200, ts [0, 0]}、102 {1, 100, [1000]}；
  时间轴 ts 0 {kills 2, freed 200, pids [101], points 2}、ts 1000 {1, 100, [102], 1}；击杀归属 3 行 min_adj
  [800, 800, 850] / pids [101, 102, 101]；阻断原因 kill_timeout {4, 2, 2, 0.8} + no_victim {1, 1, 1, 0.2}；
  阻断归属 3 行 reasons [kill_timeout, kill_timeout, no_victim] / steps [2, 2, 1]），CSV 行数（含表头）
  3 / 3 / 4 / 3 / 4 且首行 == 固定表头 / 推导表头；每轮 10 次导出 / 12 条记录（2+2+3+2+3）
- memcg_global_export_cost_benefit：走查 DI / EA 的 3 行报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座，行序 timeout 0 / 1000 / 2000）；每轮 10 次导出：
  JSON 记录数 2 / 2 / 5 / 1 / 2（101 {kills 3, freed 300, ts [0, 0, 0]}、102 {2, 200, [0, 1000]}；时间轴
  ts 0 {kills 4, freed 400, pids [101, 102], points 3}、ts 1000 {1, 100, [102], 1}；击杀归属 5 行 timeout
  [0, 0, 1000, 1000, 2000] / pids [101, 102, 101, 102, 101]；阻断原因 kill_timeout {5, 2, 3, 1.0}；
  阻断归属 2 行 timeout [1000, 2000] / steps [2, 3]），CSV 行数（含表头）3 / 3 / 6 / 2 / 3，且击杀归属表头 =
  11 个行参数快照 + 7 个击杀键、首条数据行 `500,true,0.0,0.0,,,,,800,0,true,0,app,101,v1,900,100,lmkd_under_min`
  （None → 空串、bool → true/false）；每轮 10 次导出 / 12 条记录（2+2+5+1+2）
- memcg_global_export_scale：放大网格 `link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms [0, 1000]`
  （CI 底座，6 点：点序 (800,0)/(800,1000)/(850,0)/(850,1000)/(950,0)/(950,1000)）；每轮 10 次导出：
  JSON 记录数 2 / 2 / 6 / 2 / 6（`values("lmkd_kills") == [2, 2, 1, 1, 0, 0]`；101 {4, 400, [0, 0, 0, 0]}、
  102 {2, 200, [0, 1000]}；时间轴 ts 0 {5, 500, [101, 102], 4}、ts 1000 {1, 100, [102], 1}；击杀归属 6 行
  pids [101, 102, 101, 102, 101, 101] / min_adj [800, 800, 800, 800, 850, 850] / timeout [0, 0, 1000, 1000, 0, 1000]、
  Σ freed 600；阻断原因 kill_timeout {4, 2, 2, 0.285714} + no_victim {10, 4, 3, 0.714286}；阻断归属 6 行
  reasons [kill_timeout, no_victim, kill_timeout, no_victim, no_victim, no_victim] / steps [2, 3, 2, 1, 3, 3] /
  min_adj [800, 850, 850, 850, 950, 950] / timeout [1000, 0, 1000, 1000, 0, 1000]），CSV 行数（含表头）
  3 / 3 / 7 / 3 / 7；每轮 10 次导出 / 18 条记录（2+2+6+2+6）

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_export.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysperf.freezer_model import ACTIVE, CACHED  # noqa: E402
from sysperf.memcg import MemcgCharge, MemcgConfig, MemcgGroupConfig, MemcgMember  # noqa: E402
from sysperf.memcg_global import GlobalLinkConfig, LinkLmkdConfig  # noqa: E402
from sysperf.memcg_global_cost_benefit import run_memcg_global_cost_benefit_scan  # noqa: E402
from sysperf.memcg_global_export import (  # noqa: E402
    BLOCKED_ATTRIBUTION_COLUMNS,
    BLOCKED_REASON_COLUMNS,
    KILL_RECORD_COLUMNS,
    KILL_TIMELINE_COLUMNS,
    KILLS_BY_PID_COLUMNS,
)
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 120 轮 × 10 次导出（5 JSON + 5 CSV）/ 12 条记录
COST_BENEFIT_BUDGET_MS = 3000.0  # 100 轮 × 10 次导出 / 12 条记录
SCALE_BUDGET_MS = 3000.0  # 80 轮 × 10 次导出 / 18 条记录

WHATIF_ROUNDS = 120
COST_BENEFIT_ROUNDS = 100
SCALE_ROUNDS = 80

WHATIF_TITLE = "min_adj [800, 850] (DF grid)"
COST_BENEFIT_TITLE = "low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000] (DI report)"
SCALE_TITLE = "min_adj [800, 850, 950] × kill_timeout_ms [0, 1000] (6-point grid)"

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

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.33 走查 DF ~ DI / 7.35 走查 DR ~ DW / 7.36 走查 DX ~ EC）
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
    return [
        (0, [MemcgCharge(103, anon_kb=200)]),
        (500, []),
        (1000, []),
    ]


def _ci_config() -> MemcgConfig:
    return MemcgConfig(zram_limit_kb=0, compress_ratio=2.0)


def _ci_link() -> GlobalLinkConfig:
    return GlobalLinkConfig(
        min_kb=200,
        low_kb=500,
        lmkd=LinkLmkdConfig(min_adj=800, kill_timeout_ms=1000, kill_heaviest=True),
    )


def _df_scan():
    """走查 DF / DX / DY：link.lmkd.min_adj [800, 850] 单轴 2 点网格。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _cost_benefit_scan():
    """走查 DI / EA：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


def _scale_scan():
    """放大网格：link.lmkd.min_adj [800, 850, 950] × link.lmkd.kill_timeout_ms [0, 1000] 6 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {"link.lmkd.min_adj": [800, 850, 950], "link.lmkd.kill_timeout_ms": [0, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _csv_headers() -> dict[str, str]:
    """5 张视图的表头：固定口径用 `,`.join(固定列常量)，归属明细只给尾键表头（调用方拼参数前缀）。"""
    return {
        "kills_by_pid": ",".join(KILLS_BY_PID_COLUMNS),
        "kill_timeline": ",".join(KILL_TIMELINE_COLUMNS),
        "blocked_reasons": ",".join(BLOCKED_REASON_COLUMNS),
        "kill_attribution_tail": ",".join(KILL_RECORD_COLUMNS),
        "blocked_reason_attribution_tail": ",".join(BLOCKED_ATTRIBUTION_COLUMNS),
    }


# ---------------------------------------------------------------------------
# 第 1 项：what-if DF 网格（2 点）5 张视图的 JSON / CSV 导出
# ---------------------------------------------------------------------------


def bench_export_whatif() -> None:
    """DF 网格 120 轮：每轮 5 JSON + 5 CSV = 10 次导出、12 条记录（2+2+3+2+3）。"""
    start = time.perf_counter()
    exports_total = records_total = 0
    headers = _csv_headers()
    attr_header = "link.lmkd.min_adj," + headers["kill_attribution_tail"]
    barred_header = "link.lmkd.min_adj," + headers["blocked_reason_attribution_tail"]

    for _ in range(WHATIF_ROUNDS):
        res = _df_scan()
        assert len(res) == 2
        assert res.values("lmkd_kills") == [2, 1]

        # ---- JSON：5 张视图内容抽检（元组 → 列表、键序、原生类型）----
        pid = json.loads(res.export("kills_by_pid"))
        assert [r["pid"] for r in pid] == [101, 102]
        assert pid[0] == {
            "pid": 101,
            "name": "v1",
            "group": "app",
            "oom_score_adj": 900,
            "kills": 2,
            "freed_kb_total": 200,
            "ts_ms": [0, 0],
        }
        assert pid[1] == {
            "pid": 102,
            "name": "v2",
            "group": "app",
            "oom_score_adj": 800,
            "kills": 1,
            "freed_kb_total": 100,
            "ts_ms": [1000],
        }
        assert list(pid[0].keys()) == list(KILLS_BY_PID_COLUMNS)

        timeline = json.loads(res.export("kill_timeline"))
        assert timeline == [
            {"ts_ms": 0, "kills": 2, "freed_kb_total": 200, "pids": [101], "points": 2},
            {"ts_ms": 1000, "kills": 1, "freed_kb_total": 100, "pids": [102], "points": 1},
        ]
        assert list(timeline[0].keys()) == list(KILL_TIMELINE_COLUMNS)

        attr = json.loads(res.export("kill_attribution"))
        assert [r["link.lmkd.min_adj"] for r in attr] == [800, 800, 850]
        assert [r["pid"] for r in attr] == [101, 102, 101]
        assert [r["ts_ms"] for r in attr] == [0, 1000, 0]
        assert all(r["reason"] == "lmkd_under_min" and r["freed_kb"] == 100 for r in attr)
        assert list(attr[0].keys()) == ["link.lmkd.min_adj", *KILL_RECORD_COLUMNS]

        blocked = json.loads(res.export("blocked_reasons"))
        assert blocked == [
            {"reason": "kill_timeout", "steps": 4, "points": 2, "max_per_point": 2, "share": 0.8},
            {"reason": "no_victim", "steps": 1, "points": 1, "max_per_point": 1, "share": 0.2},
        ]
        assert list(blocked[0].keys()) == list(BLOCKED_REASON_COLUMNS)

        barred = json.loads(res.export("blocked_reason_attribution"))
        assert [r["reason"] for r in barred] == ["kill_timeout", "kill_timeout", "no_victim"]
        assert [r["blocked_steps"] for r in barred] == [2, 2, 1]
        assert [r["link.lmkd.min_adj"] for r in barred] == [800, 850, 850]
        assert list(barred[0].keys()) == ["link.lmkd.min_adj", *BLOCKED_ATTRIBUTION_COLUMNS]

        # ---- CSV：表头 + 行文本精确校验 ----
        pid_csv = res.export("kills_by_pid", fmt="csv")
        assert pid_csv == (
            headers["kills_by_pid"] + "\n"
            "101,v1,app,900,2,200,0|0\n"
            "102,v2,app,800,1,100,1000\n"
        )
        timeline_csv = res.export("kill_timeline", fmt="csv")
        assert timeline_csv == (
            headers["kill_timeline"] + "\n"
            "0,2,200,101,2\n"
            "1000,1,100,102,1\n"
        )
        attr_csv = res.export("kill_attribution", fmt="csv")
        assert attr_csv == (
            attr_header + "\n"
            "800,0,app,101,v1,900,100,lmkd_under_min\n"
            "800,1000,app,102,v2,800,100,lmkd_under_min\n"
            "850,0,app,101,v1,900,100,lmkd_under_min\n"
        )
        blocked_csv = res.export("blocked_reasons", fmt="csv")
        assert blocked_csv == (
            headers["blocked_reasons"] + "\n"
            "kill_timeout,4,2,2,0.8\n"
            "no_victim,1,1,1,0.2\n"
        )
        barred_csv = res.export("blocked_reason_attribution", fmt="csv")
        assert barred_csv == (
            barred_header + "\n"
            "800,kill_timeout,2\n"
            "850,kill_timeout,2\n"
            "850,no_victim,1\n"
        )
        # CSV 行数（含表头）：3 / 3 / 4 / 3 / 4；与 JSON 记录数一致 + 1
        for text, count in (
            (pid_csv, 2),
            (timeline_csv, 2),
            (attr_csv, 3),
            (blocked_csv, 2),
            (barred_csv, 3),
        ):
            lines = text.splitlines()
            assert len(lines) == count + 1
        assert pid_csv.endswith("\n") and "\r" not in pid_csv
        assert barred_csv.startswith(barred_header + "\n")
        assert attr_csv.startswith(attr_header + "\n")

        # 形态快检：每轮 10 次导出（5 JSON + 5 CSV）/ 12 条记录（2+2+3+2+3）
        exports_total += 10
        records_total += 2 + 2 + 3 + 2 + 3
    elapsed = (time.perf_counter() - start) * 1000.0

    assert exports_total == 10 * WHATIF_ROUNDS == 1200
    assert records_total == 12 * WHATIF_ROUNDS == 1440
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"exports per round=10 (5 JSON + 5 CSV) records per round=12 "
        f"csv lines per round=17 (3+3+4+3+4)"
    )
    check_budget("memcg_global_export_whatif", elapsed, WHATIF_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：代价-收益报告（DI 3 行）5 张视图的 JSON / CSV 导出
# ---------------------------------------------------------------------------


def bench_export_cost_benefit() -> None:
    """DI 报告 100 轮：每轮 5 JSON + 5 CSV = 10 次导出、12 条记录（2+2+5+1+2）。"""
    start = time.perf_counter()
    exports_total = records_total = 0
    headers = _csv_headers()
    # 击杀归属表头 = 11 个行参数快照 + 7 个击杀键；阻断归属表头 = 11 个行参数快照 + 2 个归属键
    param_header = ",".join(_REPORT_PARAM_KEYS)
    attr_header = param_header + "," + headers["kill_attribution_tail"]
    barred_header = param_header + "," + headers["blocked_reason_attribution_tail"]

    for _ in range(COST_BENEFIT_ROUNDS):
        report = _cost_benefit_scan()
        assert len(report.rows) == 3
        assert [r.lmkd_kills for r in report.rows] == [2, 2, 1]

        # ---- JSON ----
        pid = json.loads(report.export("kills_by_pid"))
        assert pid == [
            {
                "pid": 101,
                "name": "v1",
                "group": "app",
                "oom_score_adj": 900,
                "kills": 3,
                "freed_kb_total": 300,
                "ts_ms": [0, 0, 0],
            },
            {
                "pid": 102,
                "name": "v2",
                "group": "app",
                "oom_score_adj": 800,
                "kills": 2,
                "freed_kb_total": 200,
                "ts_ms": [0, 1000],
            },
        ]
        timeline = json.loads(report.export("kill_timeline"))
        assert timeline == [
            {"ts_ms": 0, "kills": 4, "freed_kb_total": 400, "pids": [101, 102], "points": 3},
            {"ts_ms": 1000, "kills": 1, "freed_kb_total": 100, "pids": [102], "points": 1},
        ]
        attr = json.loads(report.export("kill_attribution"))
        assert len(attr) == 5
        assert all(len(row) == 18 for row in attr)
        assert list(attr[0].keys()) == [*_REPORT_PARAM_KEYS, *KILL_RECORD_COLUMNS]
        assert [r["lmkd_kill_timeout_ms"] for r in attr] == [0, 0, 1000, 1000, 2000]
        assert [r["pid"] for r in attr] == [101, 102, 101, 102, 101]
        assert [r["ts_ms"] for r in attr] == [0, 0, 0, 1000, 0]
        assert all(
            r["low_kb"] == 500
            and r["protect_low"] is True
            and r["compress_ms_per_mb"] == 0.0
            and r["zram_compress_ms_per_mb"] is None
            and r["group_compressibility"] is None
            and r["lmkd_min_adj"] == 800
            and r["lmkd_kill_heaviest"] is True
            and r["reason"] == "lmkd_under_min"
            for r in attr
        )
        blocked = json.loads(report.export("blocked_reasons"))
        assert blocked == [
            {"reason": "kill_timeout", "steps": 5, "points": 2, "max_per_point": 3, "share": 1.0},
        ]
        barred = json.loads(report.export("blocked_reason_attribution"))
        assert len(barred) == 2
        assert all(len(row) == 13 for row in barred)
        assert list(barred[0].keys()) == [*_REPORT_PARAM_KEYS, *BLOCKED_ATTRIBUTION_COLUMNS]
        assert [r["lmkd_kill_timeout_ms"] for r in barred] == [1000, 2000]
        assert [r["blocked_steps"] for r in barred] == [2, 3]
        assert all(r["reason"] == "kill_timeout" for r in barred)

        # ---- CSV ----
        pid_csv = report.export("kills_by_pid", fmt="csv")
        assert pid_csv == (
            headers["kills_by_pid"] + "\n"
            "101,v1,app,900,3,300,0|0|0\n"
            "102,v2,app,800,2,200,0|1000\n"
        )
        timeline_csv = report.export("kill_timeline", fmt="csv")
        assert timeline_csv == (
            headers["kill_timeline"] + "\n"
            "0,4,400,101|102,3\n"
            "1000,1,100,102,1\n"
        )
        attr_csv = report.export("kill_attribution", fmt="csv")
        assert attr_csv == (
            attr_header + "\n"
            "500,true,0.0,0.0,,,,,800,0,true,0,app,101,v1,900,100,lmkd_under_min\n"
            "500,true,0.0,0.0,,,,,800,0,true,0,app,102,v2,800,100,lmkd_under_min\n"
            "500,true,0.0,0.0,,,,,800,1000,true,0,app,101,v1,900,100,lmkd_under_min\n"
            "500,true,0.0,0.0,,,,,800,1000,true,1000,app,102,v2,800,100,lmkd_under_min\n"
            "500,true,0.0,0.0,,,,,800,2000,true,0,app,101,v1,900,100,lmkd_under_min\n"
        )
        assert "None" not in attr_csv and "True" not in attr_csv and "False" not in attr_csv
        blocked_csv = report.export("blocked_reasons", fmt="csv")
        assert blocked_csv == headers["blocked_reasons"] + "\nkill_timeout,5,2,3,1.0\n"
        barred_csv = report.export("blocked_reason_attribution", fmt="csv")
        assert barred_csv == (
            barred_header + "\n"
            "500,true,0.0,0.0,,,,,800,1000,true,kill_timeout,2\n"
            "500,true,0.0,0.0,,,,,800,2000,true,kill_timeout,3\n"
        )
        # CSV 行数（含表头）：3 / 3 / 6 / 2 / 3
        counts = ((pid_csv, 2), (timeline_csv, 2), (attr_csv, 5), (blocked_csv, 1), (barred_csv, 2))
        for text, count in counts:
            lines = text.splitlines()
            assert len(lines) == count + 1
        assert len(attr_csv.splitlines()[1].split(",")) == 18
        assert len(barred_csv.splitlines()[1].split(",")) == 13

        exports_total += 10
        records_total += 2 + 2 + 5 + 1 + 2
    elapsed = (time.perf_counter() - start) * 1000.0

    assert exports_total == 10 * COST_BENEFIT_ROUNDS == 1000
    assert records_total == 12 * COST_BENEFIT_ROUNDS == 1200
    detail = (
        f"{COST_BENEFIT_ROUNDS} iterations × {COST_BENEFIT_TITLE}, "
        f"avg {elapsed / COST_BENEFIT_ROUNDS:.4f} ms/round; "
        f"exports per round=10 (5 JSON + 5 CSV) records per round=12 "
        f"csv lines per round=17 (3+3+6+2+3)"
    )
    check_budget("memcg_global_export_cost_benefit", elapsed, COST_BENEFIT_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：6 点放大网格（2 轴）5 张视图的 JSON / CSV 导出
# ---------------------------------------------------------------------------


def bench_export_scale() -> None:
    """放大网格 6 点 80 轮：每轮 5 JSON + 5 CSV = 10 次导出、18 条记录（2+2+6+2+6）。"""
    start = time.perf_counter()
    exports_total = records_total = 0
    headers = _csv_headers()
    attr_header = (
        "link.lmkd.min_adj,link.lmkd.kill_timeout_ms," + headers["kill_attribution_tail"]
    )
    barred_header = (
        "link.lmkd.min_adj,link.lmkd.kill_timeout_ms," + headers["blocked_reason_attribution_tail"]
    )

    for _ in range(SCALE_ROUNDS):
        res = _scale_scan()
        assert len(res) == 6
        assert res.values("lmkd_kills") == [2, 2, 1, 1, 0, 0]

        # ---- JSON ----
        pid = json.loads(res.export("kills_by_pid"))
        assert pid == [
            {
                "pid": 101,
                "name": "v1",
                "group": "app",
                "oom_score_adj": 900,
                "kills": 4,
                "freed_kb_total": 400,
                "ts_ms": [0, 0, 0, 0],
            },
            {
                "pid": 102,
                "name": "v2",
                "group": "app",
                "oom_score_adj": 800,
                "kills": 2,
                "freed_kb_total": 200,
                "ts_ms": [0, 1000],
            },
        ]
        timeline = json.loads(res.export("kill_timeline"))
        assert timeline == [
            {"ts_ms": 0, "kills": 5, "freed_kb_total": 500, "pids": [101, 102], "points": 4},
            {"ts_ms": 1000, "kills": 1, "freed_kb_total": 100, "pids": [102], "points": 1},
        ]
        attr = json.loads(res.export("kill_attribution"))
        assert len(attr) == 6
        assert [r["pid"] for r in attr] == [101, 102, 101, 102, 101, 101]
        assert [r["link.lmkd.min_adj"] for r in attr] == [800, 800, 800, 800, 850, 850]
        assert [r["link.lmkd.kill_timeout_ms"] for r in attr] == [0, 0, 1000, 1000, 0, 1000]
        assert all(r["freed_kb"] == 100 and r["reason"] == "lmkd_under_min" for r in attr)
        assert sum(r["freed_kb"] for r in attr) == 600
        assert list(attr[0].keys()) == [
            "link.lmkd.min_adj",
            "link.lmkd.kill_timeout_ms",
            *KILL_RECORD_COLUMNS,
        ]

        blocked = json.loads(res.export("blocked_reasons"))
        assert blocked == [
            {"reason": "kill_timeout", "steps": 4, "points": 2, "max_per_point": 2, "share": 0.285714},
            {"reason": "no_victim", "steps": 10, "points": 4, "max_per_point": 3, "share": 0.714286},
        ]
        barred = json.loads(res.export("blocked_reason_attribution"))
        assert len(barred) == 6
        assert [r["reason"] for r in barred] == [
            "kill_timeout",
            "no_victim",
            "kill_timeout",
            "no_victim",
            "no_victim",
            "no_victim",
        ]
        assert [r["blocked_steps"] for r in barred] == [2, 3, 2, 1, 3, 3]
        assert [r["link.lmkd.min_adj"] for r in barred] == [800, 850, 850, 850, 950, 950]
        assert [r["link.lmkd.kill_timeout_ms"] for r in barred] == [1000, 0, 1000, 1000, 0, 1000]
        assert list(barred[0].keys()) == [
            "link.lmkd.min_adj",
            "link.lmkd.kill_timeout_ms",
            *BLOCKED_ATTRIBUTION_COLUMNS,
        ]

        # ---- CSV：表头 + 行数（3 / 3 / 7 / 3 / 7）+ 关键行抽检 ----
        pid_csv = res.export("kills_by_pid", fmt="csv")
        assert pid_csv == (
            headers["kills_by_pid"] + "\n"
            "101,v1,app,900,4,400,0|0|0|0\n"
            "102,v2,app,800,2,200,0|1000\n"
        )
        timeline_csv = res.export("kill_timeline", fmt="csv")
        assert timeline_csv == (
            headers["kill_timeline"] + "\n"
            "0,5,500,101|102,4\n"
            "1000,1,100,102,1\n"
        )
        attr_csv = res.export("kill_attribution", fmt="csv")
        assert attr_csv == (
            attr_header + "\n"
            "800,0,0,app,101,v1,900,100,lmkd_under_min\n"
            "800,0,0,app,102,v2,800,100,lmkd_under_min\n"
            "800,1000,0,app,101,v1,900,100,lmkd_under_min\n"
            "800,1000,1000,app,102,v2,800,100,lmkd_under_min\n"
            "850,0,0,app,101,v1,900,100,lmkd_under_min\n"
            "850,1000,0,app,101,v1,900,100,lmkd_under_min\n"
        )
        blocked_csv = res.export("blocked_reasons", fmt="csv")
        assert blocked_csv == (
            headers["blocked_reasons"] + "\n"
            "kill_timeout,4,2,2,0.285714\n"
            "no_victim,10,4,3,0.714286\n"
        )
        barred_csv = res.export("blocked_reason_attribution", fmt="csv")
        assert barred_csv == (
            barred_header + "\n"
            "800,1000,kill_timeout,2\n"
            "850,0,no_victim,3\n"
            "850,1000,kill_timeout,2\n"
            "850,1000,no_victim,1\n"
            "950,0,no_victim,3\n"
            "950,1000,no_victim,3\n"
        )
        counts = ((pid_csv, 2), (timeline_csv, 2), (attr_csv, 6), (blocked_csv, 2), (barred_csv, 6))
        for text, count in counts:
            lines = text.splitlines()
            assert len(lines) == count + 1

        exports_total += 10
        records_total += 2 + 2 + 6 + 2 + 6
    elapsed = (time.perf_counter() - start) * 1000.0

    assert exports_total == 10 * SCALE_ROUNDS == 800
    assert records_total == 18 * SCALE_ROUNDS == 1440
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"exports per round=10 (5 JSON + 5 CSV) records per round=18 "
        f"csv lines per round=23 (3+3+7+3+7)"
    )
    check_budget("memcg_global_export_scale", elapsed, SCALE_BUDGET_MS, detail)


def main() -> int:
    bench_export_whatif()
    bench_export_cost_benefit()
    bench_export_scale()
    if failures:
        print("BENCH MEMCG_GLOBAL_EXPORT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_EXPORT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
