#!/usr/bin/env python3
"""`memcg_global_export` 的阻断原因透视表导出（7.39）微基准：由 GitHub Actions 运行。

覆盖 knowledge/04 4.24 节（7.39，走查 EQ ~ EV）：
- memcg_global_pivot_export_whatif：G3 9 点网格 `link.lmkd.min_adj [800, 850, 900] ×
  link.lmkd.kill_timeout_ms [0, 500, 1000]`（CI 底座：单组 app、v1 adj 900 / v2 adj 800 各 anon 100、top ACTIVE、
  zram 上限 0 / ratio 2.0、link min 200 / low 500 + lmkd min_adj 800 / timeout 1000 / heaviest True、free 200、
  3 步 ts 0 / 500 / 1000；9 点）；网格只构建一次，计时循环内每轮 4 次导出：
  两轴 JSON（默认 indent=2，`len(agg) × 9` 条记录）/ min_adj 单轴 CSV（`len(agg) × 3` 行）/ timeout 单轴 JSON
  （`indent=None` 紧凑单行，`len(agg) × 3` 条记录）/ 轴序颠倒两轴 CSV（`len(agg) × 9` 行）：断言记录数、键序
  （`reason → 轴 1 → 轴 2 → count`）、各条 count 之和 == 全网格被挡步数、表头 == `reason,<轴...>,count`、空行结尾
- memcg_global_pivot_export_scale：25 点放大网格 `link.lmkd.min_adj [800, 825, 850, 875, 900] ×
  link.lmkd.kill_timeout_ms [0, 250, 500, 750, 1000]`（CI 底座，25 点；子网格 `slice_grid(min_adj=[800, 850, 900])`
  只构建一次，15 点）：每轮 4 次导出（全网格两轴 JSON / 全网格两轴 CSV / 子网格两轴 JSON / 子网格两轴 CSV）：
  断言记录数 == `原因数 × 列数`、各条 count 之和 == 全网格 / 子网格被挡步数（与 `blocked_reasons()` 对账）、
  子网格记录数只含 15 列
- memcg_global_pivot_export_report：走查 DI 的 3 行代价-收益报告 `low_kb=(500,) × protect_low=(True,) ×
  lmkd_kill_timeout_ms [0, 1000, 2000]`（CI 底座；子报告 `slice_grid(lmkd_kill_timeout_ms=[0, 2000])` 2 行只构建一次）：
  每轮 4 次 `report.export_blocked_reason_pivot`（timeout 单轴 JSON 3 条 / low × protect × timeout 三轴 JSON 3 条 /
  timeout 单轴 CSV 3 行 / 子报告 timeout 单轴 CSV 2 行）：断言记录数、三轴键序、bool 单元格在 JSON 里保持 true、
  CSV 里是 `true`、各条 count 之和 == `report.blocked_reasons()` 的 `steps`

只断言结构不变量（记录数 / 键序 / 表头 / 合计对账 / 原对象不变），不手算模拟数值。

用法（在 code/python 目录下）:
    python benchmarks/bench_memcg_global_pivot_export.py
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
from sysperf.memcg_global_whatif import run_memcg_global_grid  # noqa: E402

# 预算故意宽松，只用于拦住数量级退化（CI runner 性能有波动）
WHATIF_BUDGET_MS = 3000.0  # 150 轮 × 4 次透视表导出（9 点网格）
SCALE_BUDGET_MS = 3000.0  # 100 轮 × 4 次透视表导出（25 点网格 + 15 点子网格）
REPORT_BUDGET_MS = 3000.0  # 120 轮 × 4 次 report.export_blocked_reason_pivot（DI 3 行报告）

WHATIF_ROUNDS = 150
SCALE_ROUNDS = 100
REPORT_ROUNDS = 120

MIN_ADJ = "link.lmkd.min_adj"
TIMEOUT = "link.lmkd.kill_timeout_ms"
LOW = "link.low_kb"
PROTECT = "link.protect_low"

WHATIF_TITLE = "min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000] (9-point G3 grid)"
SCALE_TITLE = "min_adj [800, 825, 850, 875, 900] × kill_timeout_ms [0, 250, 500, 750, 1000] (25-point grid)"
REPORT_TITLE = "low (500,) × protect (True,) × lmkd_kill_timeout_ms [0, 1000, 2000] (DI 3-row report)"

SCALE_MIN_ADJ_3 = [800, 850, 900]

failures: list[str] = []


def check_budget(name: str, elapsed_ms: float, budget_ms: float, detail: str) -> None:
    status = "PASS" if elapsed_ms <= budget_ms else "FAIL"
    print(
        f"BENCH {name}: {elapsed_ms:.3f} ms (budget {budget_ms:.1f} ms) [{status}] {detail}"
    )
    if elapsed_ms > budget_ms:
        failures.append(f"{name} {elapsed_ms:.3f} ms > {budget_ms:.1f} ms")


# ---------------------------------------------------------------------------
# CI 底座（7.29 走查 CI / 7.33 走查 DF ~ DI / 7.38 走查 EK ~ EP / 7.39 走查 EQ ~ EV）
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


def _grid_9():
    """G3 网格（走查 ED ~ EH / EK / EP）：min_adj [800, 850, 900] × kill_timeout_ms [0, 500, 1000]，9 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {MIN_ADJ: [800, 850, 900], TIMEOUT: [0, 500, 1000]},
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _grid_25():
    """放大网格（走查 EE / EF / EL 的规模版）：min_adj 5 档 × kill_timeout_ms 5 档，25 点。"""
    return run_memcg_global_grid(
        _ci_groups(),
        _ci_members,
        _ci_steps(),
        {
            MIN_ADJ: [800, 825, 850, 875, 900],
            TIMEOUT: [0, 250, 500, 750, 1000],
        },
        config=_ci_config(),
        link=_ci_link(),
        free_kb=200,
    )


def _report_di():
    """走查 DI / EN / ET：low_kb=(500,) × protect_low=(True,) × lmkd_kill_timeout_ms [0, 1000, 2000] 3 行。"""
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


def _blocked_steps_total(agg) -> int:
    return sum(entry["steps"] for entry in agg.values())


# ---------------------------------------------------------------------------
# 第 1 项：G3 9 点网格上的透视表 JSON / CSV 导出
# ---------------------------------------------------------------------------


def bench_pivot_export_whatif() -> None:
    """G3 网格 150 轮：每轮 4 次导出（两轴 JSON / 单轴 CSV / 单轴紧凑 JSON / 轴序颠倒两轴 CSV）。"""
    grid = _grid_9()
    assert len(grid) == 9
    assert grid.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 500, 1000)}
    agg = grid.blocked_reasons()
    reason_n = len(agg)
    total_blocked = _blocked_steps_total(agg)
    assert total_blocked == sum(grid.values("lmkd_blocked_steps"))
    # 记录数（按 pivot_blocked_reasons 的补零口径：每个原因对每一列都有一条记录）
    n_two = reason_n * 9
    n_one = reason_n * 3
    rec_per_round = n_two + n_one + n_one + n_two
    two_keys = ["reason", MIN_ADJ, TIMEOUT, "count"]
    rev_keys = ["reason", TIMEOUT, MIN_ADJ, "count"]
    two_header = "reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count"
    rev_header = "reason,link.lmkd.kill_timeout_ms,link.lmkd.min_adj,count"
    min_header = "reason,link.lmkd.min_adj,count"
    axis_values_snapshot = dict(grid.axis_values)
    axis_names_snapshot = tuple(grid.axis_names)

    start = time.perf_counter()
    exports_total = records_total = 0
    for _ in range(WHATIF_ROUNDS):
        # 1) 两轴 JSON（默认 indent=2）
        text = grid.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT])
        assert text.endswith("]\n")
        records = json.loads(text)
        assert len(records) == n_two
        assert list(records[0].keys()) == two_keys
        assert sum(r["count"] for r in records) == total_blocked
        # 记录按原因分块（原因序 == blocked_reasons() 键序，每原因 9 列）
        assert [r["reason"] for r in records] == [name for name in agg for _ in range(9)]

        # 2) min_adj 单轴 CSV：表头 + n_one 行
        csv_min = grid.export_blocked_reason_pivot([MIN_ADJ], fmt="csv")
        lines_min = csv_min.splitlines()
        assert lines_min[0] == min_header
        assert len(lines_min) == 1 + n_one
        assert csv_min.endswith("\n")
        assert sum(int(line.rsplit(",", 1)[1]) for line in lines_min[1:]) == total_blocked

        # 3) timeout 单轴 JSON（indent=None 紧凑单行）
        compact = grid.export_blocked_reason_pivot([TIMEOUT], indent=None)
        assert compact.count("\n") == 1
        one_records = json.loads(compact)
        assert len(one_records) == n_one
        assert list(one_records[0].keys()) == ["reason", TIMEOUT, "count"]
        assert sum(r["count"] for r in one_records) == total_blocked

        # 4) 轴序颠倒两轴 CSV：表头列序随 axes 顺序，行数不变
        csv_rev = grid.export_blocked_reason_pivot([TIMEOUT, MIN_ADJ], fmt="csv")
        lines_rev = csv_rev.splitlines()
        assert lines_rev[0] == rev_header
        assert len(lines_rev) == 1 + n_two
        assert sum(int(line.rsplit(",", 1)[1]) for line in lines_rev[1:]) == total_blocked
        assert list(json.loads(grid.export_blocked_reason_pivot([TIMEOUT, MIN_ADJ]))[0].keys()) == rev_keys

        exports_total += 4
        records_total += n_two + n_one + n_one + n_two

    elapsed = (time.perf_counter() - start) * 1000.0
    assert exports_total == 4 * WHATIF_ROUNDS == 600
    assert records_total == rec_per_round * WHATIF_ROUNDS
    # 原网格不变
    assert tuple(grid.axis_names) == axis_names_snapshot
    assert dict(grid.axis_values) == axis_values_snapshot
    assert grid.blocked_reasons() == agg
    detail = (
        f"{WHATIF_ROUNDS} iterations × {WHATIF_TITLE}, "
        f"avg {elapsed / WHATIF_ROUNDS:.4f} ms/round; "
        f"exports per round=4 records per round={rec_per_round} "
        f"({n_two}+{n_one}+{n_one}+{n_two}), "
        f"reasons={reason_n} blocked_steps={total_blocked}"
    )
    check_budget("memcg_global_pivot_export_whatif", elapsed, WHATIF_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 2 项：25 点放大网格 + 15 点子网格上的透视表导出
# ---------------------------------------------------------------------------


def bench_pivot_export_scale() -> None:
    """25 点网格 100 轮：每轮 4 次导出（全网格 JSON / CSV + 子网格 JSON / CSV）。"""
    grid = _grid_25()
    assert len(grid) == 25
    assert grid.axis_values == {
        MIN_ADJ: (800, 825, 850, 875, 900),
        TIMEOUT: (0, 250, 500, 750, 1000),
    }
    agg = grid.blocked_reasons()
    reason_n = len(agg)
    total_blocked = _blocked_steps_total(agg)
    assert total_blocked == sum(grid.values("lmkd_blocked_steps"))

    sub = grid.slice_grid({MIN_ADJ: SCALE_MIN_ADJ_3})
    assert len(sub) == 15
    sub_agg = sub.blocked_reasons()
    sub_reason_n = len(sub_agg)
    sub_total = _blocked_steps_total(sub_agg)
    assert sub_total == sum(sub.values("lmkd_blocked_steps"))

    n_full = reason_n * 25
    n_sub = sub_reason_n * 15
    rec_per_round = n_full + n_full + n_sub + n_sub
    two_keys = ["reason", MIN_ADJ, TIMEOUT, "count"]
    full_header = "reason,link.lmkd.min_adj,link.lmkd.kill_timeout_ms,count"
    sub_cols = [(m, t) for m in SCALE_MIN_ADJ_3 for t in (0, 250, 500, 750, 1000)]

    start = time.perf_counter()
    exports_total = records_total = 0
    for _ in range(SCALE_ROUNDS):
        # 1) 全网格两轴 JSON：原因数 × 25 列
        full_json = grid.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT])
        full_records = json.loads(full_json)
        assert len(full_records) == n_full
        assert list(full_records[0].keys()) == two_keys
        assert sum(r["count"] for r in full_records) == total_blocked
        # 列（去重后的 (min_adj, timeout) 组合）数 == 25，且顺序 == product
        seen_cols = []
        for r in full_records[:25]:
            col = (r[MIN_ADJ], r[TIMEOUT])
            if col not in seen_cols:
                seen_cols.append(col)
        assert seen_cols == [(m, t) for m in (800, 825, 850, 875, 900) for t in (0, 250, 500, 750, 1000)]

        # 2) 全网格两轴 CSV
        full_csv = grid.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], fmt="csv")
        full_lines = full_csv.splitlines()
        assert full_lines[0] == full_header
        assert len(full_lines) == 1 + n_full
        assert sum(int(line.rsplit(",", 1)[1]) for line in full_lines[1:]) == total_blocked

        # 3) 子网格（3 档 min_adj）两轴 JSON：只含 15 列与子网格的原因
        sub_json = sub.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT])
        sub_records = json.loads(sub_json)
        assert len(sub_records) == n_sub
        assert sum(r["count"] for r in sub_records) == sub_total
        sub_seen = []
        for r in sub_records[:15]:
            col = (r[MIN_ADJ], r[TIMEOUT])
            if col not in sub_seen:
                sub_seen.append(col)
        assert sub_seen == sub_cols

        # 4) 子网格两轴 CSV
        sub_csv = sub.export_blocked_reason_pivot([MIN_ADJ, TIMEOUT], fmt="csv")
        sub_lines = sub_csv.splitlines()
        assert sub_lines[0] == full_header
        assert len(sub_lines) == 1 + n_sub
        assert sum(int(line.rsplit(",", 1)[1]) for line in sub_lines[1:]) == sub_total

        exports_total += 4
        records_total += n_full + n_full + n_sub + n_sub

    elapsed = (time.perf_counter() - start) * 1000.0
    assert exports_total == 4 * SCALE_ROUNDS == 400
    assert records_total == rec_per_round * SCALE_ROUNDS
    # 原网格 / 子网格不变
    assert len(grid) == 25
    assert grid.blocked_reasons() == agg
    assert len(sub) == 15
    assert sub.axis_values == {MIN_ADJ: (800, 850, 900), TIMEOUT: (0, 250, 500, 750, 1000)}
    assert sub.blocked_reasons() == sub_agg
    detail = (
        f"{SCALE_ROUNDS} iterations × {SCALE_TITLE}, "
        f"avg {elapsed / SCALE_ROUNDS:.4f} ms/round; "
        f"exports per round=4 records per round={rec_per_round} "
        f"({n_full}+{n_full}+{n_sub}+{n_sub}), "
        f"reasons={reason_n} sub_reasons={sub_reason_n} blocked_steps={total_blocked}"
    )
    check_budget("memcg_global_pivot_export_scale", elapsed, SCALE_BUDGET_MS, detail)


# ---------------------------------------------------------------------------
# 第 3 项：DI 3 行代价-收益报告上的透视表导出
# ---------------------------------------------------------------------------


def bench_pivot_export_report() -> None:
    """DI 3 行报告 120 轮：每轮 4 次 report.export_blocked_reason_pivot（单轴 JSON / 三轴 JSON / 单轴 CSV / 子报告 CSV）。"""
    report = _report_di()
    assert len(report) == 3
    agg = report.blocked_reasons()
    reason_n = len(agg)
    total_blocked = _blocked_steps_total(agg)
    assert list(agg.keys()) == ["kill_timeout"]
    assert agg["kill_timeout"]["steps"] == total_blocked == 5

    sub = report.slice_grid(lmkd_kill_timeout_ms=[0, 2000])
    assert len(sub) == 2
    sub_agg = sub.blocked_reasons()
    sub_reason_n = len(sub_agg)
    sub_total = _blocked_steps_total(sub_agg)

    n_one = reason_n * 3
    n_three = reason_n * 3
    n_sub = sub_reason_n * 2
    rec_per_round = n_one + n_three + n_one + n_sub
    one_keys = ["reason", TIMEOUT, "count"]
    three_keys = ["reason", LOW, PROTECT, TIMEOUT, "count"]
    one_header = "reason,link.lmkd.kill_timeout_ms,count"
    three_header = "reason,link.low_kb,link.protect_low,link.lmkd.kill_timeout_ms,count"

    start = time.perf_counter()
    exports_total = records_total = 0
    for _ in range(REPORT_ROUNDS):
        # 1) timeout 单轴 JSON：3 条记录，键序 reason → timeout → count
        one_json = report.export_blocked_reason_pivot([TIMEOUT])
        one_records = json.loads(one_json)
        assert len(one_records) == n_one
        assert list(one_records[0].keys()) == one_keys
        assert [r[TIMEOUT] for r in one_records] == [0, 1000, 2000]
        assert sum(r["count"] for r in one_records) == total_blocked

        # 2) low × protect × timeout 三轴 JSON：bool 单元格保持 JSON true
        three_json = report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT])
        three_records = json.loads(three_json)
        assert len(three_records) == n_three
        assert list(three_records[0].keys()) == three_keys
        assert all(r[PROTECT] is True for r in three_records)
        assert all(r[LOW] == 500 for r in three_records)
        assert sum(r["count"] for r in three_records) == total_blocked

        # 3) timeout 单轴 CSV
        one_csv = report.export_blocked_reason_pivot([TIMEOUT], fmt="csv")
        one_lines = one_csv.splitlines()
        assert one_lines[0] == one_header
        assert len(one_lines) == 1 + n_one
        assert one_lines[1:] == ["kill_timeout,0,0", "kill_timeout,1000,2", "kill_timeout,2000,3"]

        # 4) 三轴 CSV（含 bool → true）+ 子报告 CSV（timeout 0 / 2000 两列）
        three_csv = report.export_blocked_reason_pivot([LOW, PROTECT, TIMEOUT], fmt="csv")
        three_lines = three_csv.splitlines()
        assert three_lines[0] == three_header
        assert len(three_lines) == 1 + n_three
        assert three_lines[1] == "kill_timeout,500,true,0,0"
        sub_csv = sub.export_blocked_reason_pivot([TIMEOUT], fmt="csv")
        sub_lines = sub_csv.splitlines()
        assert sub_lines[0] == one_header
        assert len(sub_lines) == 1 + n_sub
        assert sum(int(line.rsplit(",", 1)[1]) for line in sub_lines[1:]) == sub_total

        exports_total += 4
        records_total += n_one + n_three + n_one + n_sub

    elapsed = (time.perf_counter() - start) * 1000.0
    assert exports_total == 4 * REPORT_ROUNDS == 480
    assert records_total == rec_per_round * REPORT_ROUNDS
    # 原报告 / 子报告不变
    assert len(report.rows) == 3
    assert report.lmkd_kill_timeout_ms == (0, 1000, 2000)
    assert report.blocked_reasons() == agg
    assert len(sub) == 2
    assert sub.blocked_reasons() == sub_agg
    detail = (
        f"{REPORT_ROUNDS} iterations × {REPORT_TITLE}, "
        f"avg {elapsed / REPORT_ROUNDS:.4f} ms/round; "
        f"exports per round=4 records per round={rec_per_round} "
        f"({n_one}+{n_three}+{n_one}+{n_sub}), "
        f"reasons={reason_n} sub_reasons={sub_reason_n} blocked_steps={total_blocked}"
    )
    check_budget("memcg_global_pivot_export_report", elapsed, REPORT_BUDGET_MS, detail)


def main() -> int:
    bench_pivot_export_whatif()
    bench_pivot_export_scale()
    bench_pivot_export_report()
    if failures:
        print("BENCH MEMCG_GLOBAL_PIVOT_EXPORT FAILED: " + "; ".join(failures))
        return 1
    print("BENCH MEMCG_GLOBAL_PIVOT_EXPORT ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
