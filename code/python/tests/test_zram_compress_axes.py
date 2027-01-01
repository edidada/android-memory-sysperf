"""`zram_compress.*` what-if 轴 + `cost_benefit` 的 zram 压缩轴 / 行指标自测（knowledge/12 第 7.20 节）。

覆盖（全部手算，无外部依赖）：
- `lmkd_whatif` 第八种轴写法 `zram_compress.<ZramCompressConfig 字段>`：`ZRAM_COMPRESS_FIELDS`（6 个字段，
  7.21 起含 `some_per_compress_ms`）、
  `normalize_axis` / `canonical_axis_name`，与 `swap_cost.compress_ms_per_mb` / `swap_in.decompress_ms_per_mb`
  等相似名字不冲突；未知字段报 `未知的 ZramCompressConfig 字段`，裸名字落进 `无法识别的轴名`；
- `make_config` / `run_grid` 要求 `base.zram_compress` 非 None（`zram_compress.* 轴需要 base 配置已设置
  zram_compress（ZramCompressConfig）`），有 base 时只改指定字段、`base` 不变；
- 非法取值由 `MemorySimulator` 校验后被包成 `参数组合 {...} 非法: order 必须是 'adj' 或 'cost' 之一` /
  `... compress_ms_per_mb 不能为负`；
- 走查 AD（`order × compress_ms_per_mb`，走查 AC 的 costly / cheap 两进程、free 500、alloc 100）：
  `swapped_kb = [300, 300, 150, 150]`、`zram_used_kb = [200, 200, 50, 50]`、
  `zram_compress_ms = [1.5, 2.25, 0.0, 0.75]`，`min_free_kb` 恒 500、`kills` 恒 0；`marginal` / `pivot` /
  `best` / `pareto` / `score`；
- 走查 AD 单轴 `incompressible_ms_per_mb`（0.0 / 10.24）：只动耗时（0.75 / 2.25），账本不动；
- 走查 AE（`decompress_ms_per_mb × copy_ms_per_mb`，走查 AB 单进程 c=0.5 + swap_in）：账本恒
  `swapped 402 / zram 202 / compress 3.015 / swap_in 100 / 25 页 / min_free 500`，`zram_decompress_ms =
  [0.0, 0.025, 0.25, 0.275]`；
- `cost_benefit`：`OPTIONAL_AXES` 15 项（末尾 6 个 zram 轴，7.22 起加 `zram_compress_some_per_compress_ms`）、
  `COST_METRICS` 9 项（末尾 `zram_compress_ms / zram_decompress_ms / zram_compress_cost_some`）、`CostBenefitRow` 新字段默认值；
- 走查 AF（cost_benefit `zram_compress_order × zram_compress_compress_ms_per_mb`）：4 行 `swapped_kb =
  [300, 300, 150, 150]`、`zram_peak_kb = [200, 200, 50, 50]`、`zram_compress_ms = [1.5, 2.25, 0.0, 0.75]`、
  `peak_some` 恒 8.0、`compress_ms` 恒 0.0（swap_cost 系数全 0）、轴快照与 `find`（唯一定位 / 歧义提示 /
  KeyError）、`pareto` / `score`（含 `zram_compress_order` 非数值报错）；
- 走查 AG（cost_benefit 三轴 `order × compress_ms_per_mb × incompressible_ms_per_mb` 8 点）：轴顺序
  （order 最外、incompressible 最快）与 `zram_compress_ms = [0.0, 1.5, 0.75, 2.25, 0.0, 0.0, 0.75, 0.75]`
  （不可压缩系数只在 c < 1 的 costly 换出里花钱）；cost 块里 `(cost, 0.0, 0.0)` 与 `(cost, 5.12, 0.0)` 是同价回退
  边界（b=h=0，或 h=0 时每净释放 kB 代价 `b/(1024×(1−1/R))` 与 c 无关 → costly 0.0075 == cheap 0.0075）
  → 回退 `(-adj, pid)` 先换 costly → swapped 300；`(cost, 0.0, 10.24)` 与 `(cost, 5.12, 10.24)` 才先换 cheap →
  swapped 150，两次扫描结果逐字段一致；
- 未扫 zram 轴时行快照取 `base.zram_compress` 的值、`base.zram_compress is None` 时取 `ZramCompressConfig()`
  默认值（`"adj"` / 0.0 × 4），且两个耗时键在未设 `zram_compress` 时恒 0.0。
"""
from dataclasses import fields, replace

import pytest

from sysperf.cost_benefit import (
    COST_METRICS,
    OPTIONAL_AXES,
    CostBenefitRow,
    run_cost_benefit_scan,
)
from sysperf.freezer_model import CACHED
from sysperf.lmkd_whatif import (
    SIM_FIELDS,
    ZRAM_COMPRESS_FIELDS,
    canonical_axis_name,
    make_config,
    normalize_axis,
    run_grid,
)
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import SimConfig, SimProcess
from sysperf.swap_cost import SCOPE_ALL, SwapCostConfig
from sysperf.swapin import SwapInConfig
from sysperf.zram_compress import ZramCompressConfig

# 典型系数（教学取值，同 7.19 节）：压缩 5.12 / 不可压缩 10.24 / 解压 5.12 / 拷贝 0.512 ms/MB
ZC = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)

ZRAM_AXES_TAIL = (
    "zram_compress_order",
    "zram_compress_compress_ms_per_mb",
    "zram_compress_incompressible_ms_per_mb",
    "zram_compress_decompress_ms_per_mb",
    "zram_compress_copy_ms_per_mb",
    # 7.22：压缩 CPU → some 反馈系数轴接在 zram 块末尾
    "zram_compress_some_per_compress_ms",
)


def _zc(**overrides) -> ZramCompressConfig:
    kwargs = dict(ZC)
    kwargs.update(overrides)
    return ZramCompressConfig(**kwargs)


def _cfg(zram: ZramCompressConfig | None = None, **overrides) -> SimConfig:
    """无 psi 的 what-if 底座：mem 20 000、low 500、min 300、zram 2 000、ratio 3.0。"""
    kwargs = dict(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=None,
        swap_total_kb=0,
        zram_compress=_zc(order="adj") if zram is None else zram,
    )
    kwargs.update(overrides)
    return SimConfig(**kwargs)


def _pair():
    """costly（adj 950、c=0.5）与 cheap（adj 900、c=1.0）各 600 kB 匿名页（走查 AC 的两个进程）。"""
    return [
        SimProcess(
            "com.example.costly", 100, 950, anon_kb=600, file_kb=0, state=CACHED, compressibility=0.5
        ),
        SimProcess(
            "com.example.cheap", 101, 900, anon_kb=600, file_kb=0, state=CACHED, compressibility=1.0
        ),
    ]


def _ab_cfg(zram: ZramCompressConfig | None = None) -> SimConfig:
    """走查 AB 底座：单进程 c=0.5、anon 900、free 400 + swap_in（每步 100 kB、页 4 kB）。"""
    return _cfg(
        zram=zram,
        swap_in=SwapInConfig(
            page_kb=4, fault_kb_per_step=100, decompress_ms_per_mb=0.0, cost_some_per_mb=0.0
        ),
    )


def _costly_only():
    """走查 AB 的单进程：pid 100、adj 900、anon 900、c=0.5。"""
    return [
        SimProcess(
            "com.example.mid", 100, 900, anon_kb=900, file_kb=0, state=CACHED, compressibility=0.5
        )
    ]


# ---------------------------------------------------------------------------
# 1. 轴名 / 字段集合
# ---------------------------------------------------------------------------


def test_zram_compress_fields_and_normalize_axis():
    assert ZRAM_COMPRESS_FIELDS == frozenset(
        {
            "compress_ms_per_mb",
            "incompressible_ms_per_mb",
            "decompress_ms_per_mb",
            "copy_ms_per_mb",
            "order",
            # 7.21：压缩 CPU 反馈到 some 的系数
            "some_per_compress_ms",
        }
    )
    assert ZRAM_COMPRESS_FIELDS == frozenset(f.name for f in fields(ZramCompressConfig))
    for field in (
        "compress_ms_per_mb",
        "incompressible_ms_per_mb",
        "decompress_ms_per_mb",
        "copy_ms_per_mb",
        "order",
        "some_per_compress_ms",
    ):
        assert normalize_axis(f"zram_compress.{field}") == ("zram_compress", field)
        assert canonical_axis_name(f"zram_compress.{field}") == f"zram_compress.{field}"
    # 形似前缀不冲突：`swap_cost.*` / `backpressure.*` / `swap_in.*` / `sim.*` 各归各家
    assert normalize_axis("swap_cost.compress_ms_per_mb") == ("swap_cost", "compress_ms_per_mb")
    assert normalize_axis("backpressure.compress_ms_per_mb") == (
        "backpressure",
        "compress_ms_per_mb",
    )
    assert normalize_axis("swap_in.decompress_ms_per_mb") == ("swap_in", "decompress_ms_per_mb")
    assert normalize_axis("sim.zram_limit_kb") == ("sim", "zram_limit_kb")


def test_zram_compress_unknown_axis_errors():
    with pytest.raises(ValueError, match="未知的 ZramCompressConfig 字段"):
        normalize_axis("zram_compress.nope")
    with pytest.raises(ValueError, match="未知的 ZramCompressConfig 字段"):
        normalize_axis("zram_compress.")
    # 不带点的裸名字不是轴：落进「无法识别的轴名」，提示里列出 zram_compress.<字段>
    with pytest.raises(ValueError, match=r"zram_compress\.<字段>"):
        normalize_axis("zram_compress")
    # 嵌套配置不进 `sim.*` 轴（SIM_FIELDS 只含标量数值字段）
    assert "zram_compress" not in SIM_FIELDS


# ---------------------------------------------------------------------------
# 2. 前提条件与非法取值
# ---------------------------------------------------------------------------


def test_make_config_and_run_grid_require_base_zram_compress():
    plain = replace(_cfg(), zram_compress=None)
    msg = r"zram_compress\.\* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）"
    with pytest.raises(ValueError, match=msg):
        make_config(plain, {"zram_compress.order": "cost"})
    with pytest.raises(ValueError, match=msg):
        run_grid(plain, _pair, [(0, 100)], {"zram_compress.order": ("adj", "cost")}, free_kb=500)

    # base 有 zram_compress：make_config 只改指定字段且返回新对象，base 不变
    base = _cfg()
    new = make_config(
        base, {"zram_compress.order": "cost", "zram_compress.compress_ms_per_mb": 0.0}
    )
    assert new.zram_compress is not base.zram_compress
    assert new.zram_compress.order == "cost"
    assert new.zram_compress.compress_ms_per_mb == 0.0
    assert new.zram_compress.incompressible_ms_per_mb == 10.24
    assert new.zram_compress.decompress_ms_per_mb == 5.12
    assert new.zram_compress.copy_ms_per_mb == 0.512
    assert base.zram_compress.order == "adj" and base.zram_compress.compress_ms_per_mb == 5.12


def test_zram_compress_axis_invalid_values_wrapped():
    base = _cfg()
    with pytest.raises(ValueError, match="非法: order 必须是 'adj' 或 'cost' 之一"):
        run_grid(base, _pair, [(0, 100)], {"zram_compress.order": ("adj", "lru")}, free_kb=500)
    with pytest.raises(ValueError, match="非法: compress_ms_per_mb 不能为负"):
        run_grid(
            base,
            _pair,
            [(0, 100)],
            {"zram_compress.compress_ms_per_mb": (5.12, -1.0)},
            free_kb=500,
        )
    with pytest.raises(ValueError, match="非法: copy_ms_per_mb 不能为负"):
        run_grid(
            base,
            _pair,
            [(0, 100)],
            {"zram_compress.copy_ms_per_mb": (0.512, -0.1)},
            free_kb=500,
        )


# ---------------------------------------------------------------------------
# 3. 走查 AD：what-if 网格（order × compress_ms_per_mb / incompressible 单轴）
# ---------------------------------------------------------------------------


def _run_ad():
    """走查 AD：order ∈ {adj, cost} × compress_ms_per_mb ∈ {0.0, 5.12}（costly / cheap、free 500、alloc 100）。"""
    return run_grid(
        _cfg(),
        _pair,
        [(0, 100)],
        {
            "zram_compress.order": ("adj", "cost"),
            "zram_compress.compress_ms_per_mb": (0.0, 5.12),
        },
        free_kb=500,
    )


def test_walkthrough_ad_order_x_compress_grid():
    grid = _run_ad()
    assert grid.axis_names == ("zram_compress.order", "zram_compress.compress_ms_per_mb")
    assert len(grid) == 4
    assert [p.params for p in grid.points] == [
        {"zram_compress.order": "adj", "zram_compress.compress_ms_per_mb": 0.0},
        {"zram_compress.order": "adj", "zram_compress.compress_ms_per_mb": 5.12},
        {"zram_compress.order": "cost", "zram_compress.compress_ms_per_mb": 0.0},
        {"zram_compress.order": "cost", "zram_compress.compress_ms_per_mb": 5.12},
    ]
    # 账本只由 order 决定：adj 先换 costly（c=0.5、r=1.5 → x=300、cost=200）→ swapped 300 / zram 200；
    # cost 先换 cheap（c=1.0、r=3.0 → x=150、cost=50）→ swapped 150 / zram 50；free 都在本步补回 500
    assert grid.values("swapped_kb") == [300, 300, 150, 150]
    assert grid.values("zram_used_kb") == [200, 200, 50, 50]
    assert grid.values("zram_peak_kb") == [200, 200, 50, 50]
    assert grid.values("min_free_kb") == [500, 500, 500, 500]
    assert grid.values("kswapd_steps") == [1, 1, 1, 1]
    assert grid.values("kills") == [0, 0, 0, 0]
    # 非线性压缩耗时：(c·kb·b + (1−c)·kb·h) / 1024
    #   adj b=0   → (0.5×300×0 + 0.5×300×10.24)/1024 = 1.5
    #   adj b=5.12→ (768 + 1536)/1024 = 2.25
    #   cost b=0  → cheap c=1.0 全是可压缩页、(1−c)=0 → 0.0
    #   cost b=5.12 → 150×5.12/1024 = 0.75
    assert grid.values("zram_compress_ms") == [1.5, 2.25, 0.0, 0.75]
    assert grid.values("zram_decompress_ms") == [0.0, 0.0, 0.0, 0.0]

    # 查询层：主效应 / 交叉表 / 最优 / 前沿 / 评分
    assert grid.marginal("zram_compress.order", "swapped_kb") == {"adj": 300.0, "cost": 150.0}
    assert grid.marginal("zram_compress.compress_ms_per_mb", "zram_compress_ms") == {
        0.0: 0.75,
        5.12: 1.5,
    }
    assert grid.pivot(
        "zram_compress.order", "zram_compress.compress_ms_per_mb", "zram_compress_ms"
    ) == {
        ("adj", 0.0): 1.5,
        ("adj", 5.12): 2.25,
        ("cost", 0.0): 0.0,
        ("cost", 5.12): 0.75,
    }
    assert grid.best("zram_compress_ms").params == {
        "zram_compress.order": "cost",
        "zram_compress.compress_ms_per_mb": 0.0,
    }
    assert grid.best("zram_compress_ms", minimize=False).params == {
        "zram_compress.order": "adj",
        "zram_compress.compress_ms_per_mb": 5.12,
    }
    # 收益-代价（默认都越小越好）：p3 (0.0, 150) 支配其余三点 → 前沿只剩 p3
    assert grid.pareto(("zram_compress_ms", "swapped_kb")) == [grid.points[2]]
    # 换出量改成越大越好：p1 (1.5, 300) 与 p3 (0.0, 150) 互不支配；p2 被 p1 支配、p4 被 p3 支配
    front = grid.pareto(("zram_compress_ms", "swapped_kb"), maximize=("swapped_kb",))
    assert [p.params for p in front] == [grid.points[0].params, grid.points[2].params]
    # 评分（zram_compress_ms：0.0 ~ 2.25）：p1 0.666667 / p2 1.0 / p3 0.0 / p4 0.333333
    scored = grid.score({"zram_compress_ms": 1.0})
    assert [(p.params["zram_compress.order"], p.params["zram_compress.compress_ms_per_mb"], s) for p, s in scored] == [
        ("cost", 0.0, 0.0),
        ("cost", 5.12, 0.333333),
        ("adj", 0.0, 0.666667),
        ("adj", 5.12, 1.0),
    ]
    # 两个指标一起加（swapped_kb：150 ~ 300）：p1 0.666667 + 1.0 = 1.666667、p4 0.333333 + 0.0
    scored2 = grid.score({"zram_compress_ms": 1.0, "swapped_kb": 1.0})
    assert [(p.params["zram_compress.order"], p.params["zram_compress.compress_ms_per_mb"], s) for p, s in scored2] == [
        ("cost", 0.0, 0.0),
        ("cost", 5.12, 0.333333),
        ("adj", 0.0, 1.666667),
        ("adj", 5.12, 2.0),
    ]
    # find：部分键要求唯一
    assert grid.find({"zram_compress.order": "cost", "zram_compress.compress_ms_per_mb": 5.12}) == grid.points[3]


def test_walkthrough_ad_incompressible_axis():
    # 单轴 incompressible_ms_per_mb ∈ {0.0, 10.24}（base：order=adj、compress=5.12）：
    # 300 kB、c=0.5 → b=5.12,h=0 → (768+0)/1024 = 0.75；h=10.24 → 2.25；账本完全不变
    grid = run_grid(
        _cfg(),
        _pair,
        [(0, 100)],
        {"zram_compress.incompressible_ms_per_mb": (0.0, 10.24)},
        free_kb=500,
    )
    assert grid.axis_names == ("zram_compress.incompressible_ms_per_mb",)
    assert grid.values("zram_compress_ms") == [0.75, 2.25]
    assert grid.values("swapped_kb") == [300, 300]
    assert grid.values("zram_used_kb") == [200, 200]
    assert grid.values("min_free_kb") == [500, 500]
    assert grid.values("kills") == [0, 0]
    assert grid.marginal("zram_compress.incompressible_ms_per_mb", "zram_compress_ms") == {
        0.0: 0.75,
        10.24: 2.25,
    }


# ---------------------------------------------------------------------------
# 4. 走查 AE：解压 / 拷贝系数轴（需要换入才能看到 zram_decompress_ms）
# ---------------------------------------------------------------------------


def _run_ae():
    """走查 AE：decompress_ms_per_mb ∈ {0.0, 5.12} × copy_ms_per_mb ∈ {0.0, 0.512}。"""
    return run_grid(
        _ab_cfg(zram=_zc(order="adj")),
        _costly_only,
        [(0, 0), (1_000, 0)],
        {
            "zram_compress.decompress_ms_per_mb": (0.0, 5.12),
            "zram_compress.copy_ms_per_mb": (0.0, 0.512),
        },
        free_kb=400,
    )


def test_walkthrough_ae_decompress_x_copy_grid_with_swap_in():
    grid = _run_ae()
    assert grid.axis_names == (
        "zram_compress.decompress_ms_per_mb",
        "zram_compress.copy_ms_per_mb",
    )
    assert len(grid) == 4
    # 账本与 7.19 走查 AB 一致（系数只改耗时、不改决策）：
    #   步 1 kswapd 换出 300（zram 200、compress 2.25）；步 2 换入 100（c=66、free 466、pages 25）
    #   → 再 kswapd 换出 102（cost 68、compress 0.765）→ swapped 402 / zram 202 / compress 3.015
    assert grid.values("swapped_kb") == [402, 402, 402, 402]
    assert grid.values("zram_used_kb") == [202, 202, 202, 202]
    assert grid.values("zram_peak_kb") == [202, 202, 202, 202]
    assert grid.values("zram_compress_ms") == [3.015, 3.015, 3.015, 3.015]
    assert grid.values("swap_in_kb") == [100, 100, 100, 100]
    assert grid.values("swap_in_pages") == [25, 25, 25, 25]
    assert grid.values("swap_in_ms") == [0.0, 0.0, 0.0, 0.0]
    assert grid.values("min_free_kb") == [500, 500, 500, 500]
    assert grid.values("kswapd_steps") == [2, 2, 2, 2]
    assert grid.values("kills") == [0, 0, 0, 0]
    # 解压 + 拷贝耗时：(c·kb·d + (1−c)·kb·k) / 1024，kb=100、c=0.5
    #   (0, 0) → 0.0；(0, 0.512) → 25.6/1024 = 0.025；(5.12, 0) → 256/1024 = 0.25；(5.12, 0.512) → 0.275
    assert grid.values("zram_decompress_ms") == [0.0, 0.025, 0.25, 0.275]
    assert grid.marginal("zram_compress.decompress_ms_per_mb", "zram_decompress_ms") == {
        0.0: 0.0125,
        5.12: 0.2625,
    }
    # 拷贝轴的平均：(0.025 + 0.275) / 2 = 0.15000000000000002（浮点），用 approx 比
    assert grid.marginal("zram_compress.copy_ms_per_mb", "zram_decompress_ms") == pytest.approx(
        {0.0: 0.125, 0.512: 0.15}
    )
    assert grid.best("zram_decompress_ms").params == {
        "zram_compress.decompress_ms_per_mb": 0.0,
        "zram_compress.copy_ms_per_mb": 0.0,
    }


# ---------------------------------------------------------------------------
# 5. cost_benefit：常量 / 行默认值 / 校验
# ---------------------------------------------------------------------------


def test_cost_benefit_constants_and_row_defaults():
    assert OPTIONAL_AXES == (
        "target_margin_kb",
        "zram_limit_kb",
        "compress_ratio",
        "swap_in_page_kb",
        "swap_in_fault_kb_per_step",
        "swap_in_decompress_ms_per_mb",
        "swap_in_cost_some_per_mb",
        "swap_in_heat_decay",
        "swap_in_heat_fault_rate",
    ) + ZRAM_AXES_TAIL
    assert len(OPTIONAL_AXES) == 15
    assert COST_METRICS == (
        "peak_some",
        "compress_ms",
        "backpressure_compress_ms",
        "swap_in_ms",
        "swap_in_cost_some",
        "kills",
        "zram_compress_ms",
        "zram_decompress_ms",
        "zram_compress_cost_some",
    )
    row_fields = {f.name for f in fields(CostBenefitRow)}
    assert set(OPTIONAL_AXES) <= row_fields
    assert {"zram_compress_ms", "zram_decompress_ms", "zram_compress_cost_some"} <= row_fields

    row = CostBenefitRow(
        some_threshold=100.0,
        swap_cost_some_per_mb=0.0,
        peak_some=0.0,
        swapped_kb=0,
        backpressure_swapped_kb=0,
        reclaimed_file_kb=0,
        compress_ms=0.0,
        backpressure_compress_ms=0.0,
        kills=0,
        backpressure_steps=0,
    )
    assert row.zram_compress_ms == 0.0
    assert row.zram_decompress_ms == 0.0
    assert row.zram_compress_order == "adj"
    assert row.zram_compress_compress_ms_per_mb == 0.0
    assert row.zram_compress_incompressible_ms_per_mb == 0.0
    assert row.zram_compress_decompress_ms_per_mb == 0.0
    assert row.zram_compress_copy_ms_per_mb == 0.0
    # 7.22：新增指标 / 轴快照默认值
    assert row.zram_compress_cost_some == 0.0
    assert row.zram_compress_some_per_compress_ms == 0.0


def _cb_cfg(**overrides) -> SimConfig:
    """cost_benefit 底座（走查 AF）：psi 每步 kswapd +8.0、反压阈值 100（不触发）、swap_cost 系数全 0。"""
    kwargs = dict(
        mem_total_kb=20_000,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig(
            some_gain_kswapd=8.0,
            some_gain_direct=15.0,
            full_gain_direct=0.0,
            full_after_consecutive_direct=2,
            decay_factor=0.5,
            relief_factor=0.4,
        ),
        psi_backpressure=PsiBackpressureConfig(
            some_threshold=100.0, full_threshold=100.0, target_margin_kb=0
        ),
        swap_cost=SwapCostConfig(
            swap_cost_some_per_mb=0.0, compress_ms_per_mb=0.0, scope=SCOPE_ALL
        ),
        swap_total_kb=0,
        zram_compress=_zc(order="adj"),
    )
    kwargs.update(overrides)
    return SimConfig(**kwargs)


CB_STEPS = [(0, 100)]
CB_COMMON = dict(some_thresholds=(100.0,), swap_cost_some_per_mb=(0.0,), free_kb=500)


def _run_af():
    """走查 AF：cost_benefit 内置 zram 轴 order ∈ {adj, cost} × compress_ms_per_mb ∈ {0.0, 5.12}。"""
    return run_cost_benefit_scan(
        _cb_cfg(),
        _pair,
        CB_STEPS,
        zram_compress_order=("adj", "cost"),
        zram_compress_compress_ms_per_mb=(0.0, 5.12),
        **CB_COMMON,
    )


def test_cost_benefit_zram_compress_scan_validation():
    cfg = _cb_cfg()
    for kwarg in (
        "zram_compress_order",
        "zram_compress_compress_ms_per_mb",
        "zram_compress_incompressible_ms_per_mb",
        "zram_compress_decompress_ms_per_mb",
        "zram_compress_copy_ms_per_mb",
    ):
        with pytest.raises(ValueError, match=f"{kwarg} 不能为空"):
            run_cost_benefit_scan(cfg, _pair, CB_STEPS, **{kwarg: ()}, **CB_COMMON)
    # base 没设 zram_compress → run_grid 抛前提错误
    plain = replace(cfg, zram_compress=None)
    with pytest.raises(
        ValueError,
        match=r"zram_compress\.\* 轴需要 base 配置已设置 zram_compress（ZramCompressConfig）",
    ):
        run_cost_benefit_scan(plain, _pair, CB_STEPS, zram_compress_order=("adj", "cost"), **CB_COMMON)
    # 非法 order → 包成 参数组合 {...} 非法
    with pytest.raises(ValueError, match="非法: order 必须是 'adj' 或 'cost' 之一"):
        run_cost_benefit_scan(cfg, _pair, CB_STEPS, zram_compress_order=("adj", "lru"), **CB_COMMON)


# ---------------------------------------------------------------------------
# 6. 走查 AF：cost_benefit 内置 zram 轴（4 点）+ find / pareto / score
# ---------------------------------------------------------------------------


def test_walkthrough_af_cost_benefit_order_x_compress():
    report = _run_af()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "zram_compress.order",
        "zram_compress.compress_ms_per_mb",
    )
    assert len(report.rows) == 4
    assert report.some_thresholds == (100.0,)
    assert report.swap_cost_some_per_mb == (0.0,)
    assert report.zram_compress_order == ("adj", "cost")
    assert report.zram_compress_compress_ms_per_mb == (0.0, 5.12)
    assert report.zram_compress_incompressible_ms_per_mb == ()
    assert report.zram_compress_decompress_ms_per_mb == ()
    assert report.zram_compress_copy_ms_per_mb == ()

    expected = [
        # (order, compress, swapped, zram_used, zram_peak, zram_compress_ms)
        ("adj", 0.0, 300, 200, 200, 1.5),
        ("adj", 5.12, 300, 200, 200, 2.25),
        ("cost", 0.0, 150, 50, 50, 0.0),
        ("cost", 5.12, 150, 50, 50, 0.75),
    ]
    for row, (order, compress, swapped, zram_used, zram_peak, cms) in zip(report.rows, expected):
        assert row.some_threshold == 100.0 and row.swap_cost_some_per_mb == 0.0
        # psi：每步 kswapd +8.0（阈值 100 不触发反压）、free 500 ≥ min 300 不杀进程
        assert row.peak_some == 8.0
        assert row.kills == 0 and row.backpressure_steps == 0
        assert row.backpressure_swapped_kb == 0 and row.reclaimed_file_kb == 0
        # swap_cost 系数全 0 → 线性口径 compress_ms 恒 0.0，只有非线性口径 zram_compress_ms 有值
        assert row.compress_ms == 0.0 and row.backpressure_compress_ms == 0.0
        assert row.target_margin_kb == 0
        assert row.zram_limit_kb == 2_000 and row.compress_ratio == 3.0
        assert row.swapped_kb == swapped
        assert row.zram_used_kb == zram_used and row.zram_peak_kb == zram_peak
        assert row.zram_compress_ms == cms and row.zram_decompress_ms == 0.0
        assert row.zram_compress_order == order
        assert row.zram_compress_compress_ms_per_mb == compress
        # 未扫的 zram 轴快照取 base（10.24 / 5.12 / 0.512）
        assert row.zram_compress_incompressible_ms_per_mb == 10.24
        assert row.zram_compress_decompress_ms_per_mb == 5.12
        assert row.zram_compress_copy_ms_per_mb == 0.512
        # 未开 swap_in / 热度模式：相关字段取默认值
        assert row.swap_in_kb == 0 and row.swap_in_pages == 0 and row.swap_in_ms == 0.0
        assert row.swap_in_cost_some == 0.0 and row.swap_in_steps == 0
        assert row.swap_in_page_kb == 4 and row.swap_in_fault_kb_per_step == 0
        assert row.swap_in_decompress_ms_per_mb == 0.0 and row.swap_in_cost_some_per_mb == 0.0
        assert row.swap_in_heat_peak == 0.0
        assert row.swap_in_heat_decay == 0.5 and row.swap_in_heat_fault_rate == 0.5

    # find：5 个 zram 轴关键字均可唯一定位
    r_cost_512 = report.find(
        100.0, 0.0, zram_compress_order="cost", zram_compress_compress_ms_per_mb=5.12
    )
    assert r_cost_512 == report.rows[3]
    r_adj_0 = report.find(
        100.0,
        0.0,
        zram_compress_order="adj",
        zram_compress_compress_ms_per_mb=0.0,
        zram_compress_incompressible_ms_per_mb=10.24,
        zram_compress_decompress_ms_per_mb=5.12,
        zram_compress_copy_ms_per_mb=0.512,
    )
    assert r_adj_0 == report.rows[0]
    # 只给 order → 2 个点，报歧义并提示补全（含 zram_compress_compress_ms_per_mb）
    with pytest.raises(ValueError, match="匹配到 2 个点") as exc:
        report.find(100.0, 0.0, zram_compress_order="adj")
    assert "zram_compress_compress_ms_per_mb" in str(exc.value)
    # 给全集但没匹配 → KeyError
    with pytest.raises(KeyError):
        report.find(100.0, 0.0, zram_compress_order="cost", zram_compress_compress_ms_per_mb=1.0)

    # 默认帕累托指标（peak_some / backpressure_compress_ms / kills）四行同向量 → 只留首行
    assert report.pareto() == [report.rows[0]]
    # 收益-代价（默认都越小越好）：p3 (0.0, 150) 支配全部 → 只剩 p3
    assert report.pareto(("zram_compress_ms", "swapped_kb")) == [report.rows[2]]
    # 换出量越大越好：p1 与 p3 互不支配（p2 被 p1 支配、p4 被 p3 支配）
    assert report.pareto(("zram_compress_ms", "swapped_kb"), maximize=("swapped_kb",)) == [
        report.rows[0],
        report.rows[2],
    ]
    scored = report.score({"zram_compress_ms": 1.0})
    assert [(r.zram_compress_order, r.zram_compress_compress_ms_per_mb, s) for r, s in scored] == [
        ("cost", 0.0, 0.0),
        ("cost", 5.12, 0.333333),
        ("adj", 0.0, 0.666667),
        ("adj", 5.12, 1.0),
    ]
    scored2 = report.score({"zram_compress_ms": 1.0, "swapped_kb": 1.0})
    assert [(r.zram_compress_order, r.zram_compress_compress_ms_per_mb, s) for r, s in scored2] == [
        ("cost", 0.0, 0.0),
        ("cost", 5.12, 0.333333),
        ("adj", 0.0, 1.666667),
        ("adj", 5.12, 2.0),
    ]
    # 排序字段是 str，不能当数值指标
    with pytest.raises(ValueError, match="不是数值"):
        report.score({"zram_compress_order": 1.0})
    with pytest.raises(ValueError, match="不是数值"):
        report.pareto(("zram_compress_order",))
    assert report == _run_af()  # 两次扫描逐字段一致（确定性）


# ---------------------------------------------------------------------------
# 7. 走查 AG：cost_benefit 三轴（order × compress × incompressible，8 点）
# ---------------------------------------------------------------------------


def _run_ag():
    return run_cost_benefit_scan(
        _cb_cfg(),
        _pair,
        CB_STEPS,
        zram_compress_order=("adj", "cost"),
        zram_compress_compress_ms_per_mb=(0.0, 5.12),
        zram_compress_incompressible_ms_per_mb=(0.0, 10.24),
        **CB_COMMON,
    )


def test_walkthrough_ag_cost_benefit_three_zram_axes():
    report = _run_ag()
    assert report.grid.axis_names == (
        "backpressure.some_threshold",
        "swap_cost.swap_cost_some_per_mb",
        "zram_compress.order",
        "zram_compress.compress_ms_per_mb",
        "zram_compress.incompressible_ms_per_mb",
    )
    assert len(report.rows) == 8
    assert report.zram_compress_order == ("adj", "cost")
    assert report.zram_compress_compress_ms_per_mb == (0.0, 5.12)
    assert report.zram_compress_incompressible_ms_per_mb == (0.0, 10.24)
    assert report.zram_compress_decompress_ms_per_mb == ()
    assert report.zram_compress_copy_ms_per_mb == ()

    # adj 块：先换 costly（c=0.5，x=300、cost=200）→ swapped 300 / zram 200；
    #   compress_ms = (0.5×300·b + 0.5×300·h)/1024 = (150b + 150h)/1024 → 0.0 / 1.5 / 0.75 / 2.25
    # cost 块（每净释放 kB 代价 = (c·b + (1−c)·h) / (1024·c·(1−1/R))，R=3）：
    #   (cost, 0.0, 0.0)：b=h=0 → 两进程代价都是 0.0 → 同价回退 (-adj, pid) → costly 先 → swapped 300、compress 0.0；
    #   (cost, 0.0, 10.24)：cheap 0.0 < costly (0.5×10.24)/(1024×0.5×2/3) = 0.015 → 先换 cheap → swapped 150、compress 0.0；
    #   (cost, 5.12, 0.0)：h=0 时代价 = b/(1024×(1−1/R)) = 0.0075，**与 c 无关** → costly 0.0075 == cheap 0.0075
    #     → 同价回退 (-adj, pid) → costly 先 → swapped 300、compress = (0.5×300×5.12)/1024 = 0.75（与 cheap 路径同值）；
    #   (cost, 5.12, 10.24)：cheap 0.0075 < costly 0.0225 → 先换 cheap → swapped 150、compress = 150×5.12/1024 = 0.75；
    # 即 cost 序下 h=0 的列全是「同价回退」边界：cost 函数对 c 退化时必须有稳定的二级排序 (-adj, pid)。
    assert report.grid.values("swapped_kb") == [300, 300, 300, 300, 300, 150, 300, 150]
    assert report.grid.values("zram_used_kb") == [200, 200, 200, 200, 200, 50, 200, 50]
    assert report.grid.values("zram_compress_ms") == [0.0, 1.5, 0.75, 2.25, 0.0, 0.0, 0.75, 0.75]
    assert report.grid.values("zram_decompress_ms") == [0.0] * 8
    assert report.grid.values("psi_peak_some_avg10") == [8.0] * 8
    assert report.grid.values("kills") == [0] * 8

    rows = report.rows
    assert [(r.zram_compress_order, r.zram_compress_compress_ms_per_mb, r.zram_compress_incompressible_ms_per_mb) for r in rows] == [
        ("adj", 0.0, 0.0),
        ("adj", 0.0, 10.24),
        ("adj", 5.12, 0.0),
        ("adj", 5.12, 10.24),
        ("cost", 0.0, 0.0),
        ("cost", 0.0, 10.24),
        ("cost", 5.12, 0.0),
        ("cost", 5.12, 10.24),
    ]
    # 交叉表：不可压缩系数只在 c < 1 的 costly 换出里花钱（cost 块两列都是 0.375）
    assert report.grid.pivot_n(
        ["zram_compress.order", "zram_compress.incompressible_ms_per_mb"], "zram_compress_ms"
    ) == {
        ("adj", 0.0): 0.375,
        ("adj", 10.24): 1.875,
        ("cost", 0.0): 0.375,
        ("cost", 10.24): 0.375,
    }
    # 4 个 zram 轴关键字组合唯一
    assert (
        report.find(
            100.0,
            0.0,
            zram_compress_order="adj",
            zram_compress_compress_ms_per_mb=5.12,
            zram_compress_incompressible_ms_per_mb=10.24,
        )
        == rows[3]
    )
    # 收益-代价（都越小越好）：rows[5] (cost, b=0.0, h=10.24) = (0.0, 150) 支配其余 7 点 → 只剩它
    assert report.pareto(("zram_compress_ms", "swapped_kb")) == [rows[5]]
    assert report == _run_ag()


# ---------------------------------------------------------------------------
# 8. 未扫 zram 轴：行快照取 base / 默认值
# ---------------------------------------------------------------------------


def _cheap_only():
    """单进程 c=1.0（不设 zram_compress 时合法的进程）：pid 100、adj 900、anon 600。"""
    return [
        SimProcess(
            "com.example.cheap", 100, 900, anon_kb=600, file_kb=0, state=CACHED, compressibility=1.0
        )
    ]


def test_cost_benefit_unscanned_zram_compress_axes_take_base_or_defaults():
    # (a) base 无 zram_compress：行快照取 ZramCompressConfig() 默认值，两个耗时键恒 0.0；
    #     账本：free 500 − 100 = 400 → kswapd，need=100 → x=ceil(100×3/2)=150 → cost=50 → free 500
    plain = replace(_cb_cfg(), zram_compress=None)
    rep = run_cost_benefit_scan(plain, _cheap_only, CB_STEPS, **CB_COMMON)
    assert len(rep.rows) == 1
    row = rep.rows[0]
    assert row.zram_compress_order == "adj"
    assert row.zram_compress_compress_ms_per_mb == 0.0
    assert row.zram_compress_incompressible_ms_per_mb == 0.0
    assert row.zram_compress_decompress_ms_per_mb == 0.0
    assert row.zram_compress_copy_ms_per_mb == 0.0
    assert row.zram_compress_ms == 0.0 and row.zram_decompress_ms == 0.0
    assert row.swapped_kb == 150 and row.zram_used_kb == 50 and row.zram_peak_kb == 50
    assert row.peak_some == 8.0 and row.kills == 0
    assert rep.zram_compress_order == ()
    assert rep.zram_compress_compress_ms_per_mb == ()
    assert rep.zram_compress_incompressible_ms_per_mb == ()
    assert rep.zram_compress_decompress_ms_per_mb == ()
    assert rep.zram_compress_copy_ms_per_mb == ()

    # (b) base 设了 zram_compress（order="cost"）但本轮不扫 zram 轴：快照取 base 的值，
    #     单进程 c=1.0 → 账本与 order 无关（swapped 150 / zram 50），compress = 150×5.12/1024 = 0.75
    with_base = replace(_cb_cfg(), zram_compress=_zc(order="cost"))
    rep2 = run_cost_benefit_scan(with_base, _cheap_only, CB_STEPS, **CB_COMMON)
    row2 = rep2.rows[0]
    assert row2.zram_compress_order == "cost"
    assert row2.zram_compress_compress_ms_per_mb == 5.12
    assert row2.zram_compress_incompressible_ms_per_mb == 10.24
    assert row2.zram_compress_decompress_ms_per_mb == 5.12
    assert row2.zram_compress_copy_ms_per_mb == 0.512
    assert row2.zram_compress_ms == 0.75 and row2.zram_decompress_ms == 0.0
    assert row2.swapped_kb == 150 and row2.zram_used_kb == 50
    assert rep2.zram_compress_order == ()
    # find 仍可按行快照定位这一行
    assert rep2.find(100.0, 0.0, zram_compress_order="cost") == row2
