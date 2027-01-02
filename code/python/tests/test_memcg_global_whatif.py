"""整机水位 × cgroup 限额联动层的 what-if 扫描（`memcg_global_whatif.py`）测试（knowledge/04 第 4.9 节）。

覆盖：轴解析与规范名（`link.min_kb / link.low_kb / link.protect_low / link.compress_ms_per_mb /
link.swap_cost_some_per_mb / group.<组名>.low_kb`，7.27 起另有 `link.zram_compress.<字段>` 与
`group.<组名>.compressibility`，见 `test_memcg_global_zram_whatif.py`）与非法轴名报错、
`apply_global_axes` 替换与校验（不改原对象）、`flatten_global_link_summary` 的整机键（21 键，含整机换出代价 4 键
与 7.26 非线性 zram 压缩 2 键，7.30 起再追加 `lmkd_kills / lmkd_blocked_steps` 两键）/
供体计数 / 组内合计口径、
走查 AO（`link.protect_low` 轴 = 走查 AH 保护开 / 关两版）、走查 AP（`group.bg.low_kb` 轴 0 / 600 等价保护开关）、
走查 AQ（`link.low_kb` 轴 400 / 500 / 600）、走查 AR（两轴 4 点 + marginal + pivot + pivot_n）、走查 AS
（走查 AI 场景上 `group.gamma.low_kb` 改供体顺序与换出对象）、走查 AT（非法组合报错带 `参数组合 {...} 非法:` 与
`__cause__`）、网格校验报错、走查 AU（走查 AL 场景 `link.min_kb` 轴 → `under_min_steps / under_min_peak_kb /
first_under_min_step` 与整机 PSI）、走查 AV（`pareto` / `score` 含 `maximize`）、`rows / find / len`、
确定性与默认 link（0 / 0）透传。

数值全部由 `memcg.py` + `memcg_global.py` 的确定性规则手算（与走查 AH ~ AN 同口径），不依赖 pytest 以外任何库。
"""
import pytest

from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgSimulator,
)
from sysperf.memcg_global import GlobalLinkConfig, MemcgGlobalLink
from sysperf.memcg_global_whatif import (
    DERIVED_METRICS,
    GLOBAL_GROUP_FIELDS,
    GLOBAL_SUMMARY_KEYS,
    LINK_AXIS_FIELDS,
    MemcgGlobalWhatIfPoint,
    MemcgGlobalWhatIfResult,
    apply_global_axes,
    canonical_global_axis_name,
    flatten_global_link_summary,
    metric_value,
    parse_global_axis,
    run_memcg_global_grid,
)
from sysperf.memcg_whatif import flatten_memcg_summary
from sysperf.watermark import KSWAPD


# ---------------------------------------------------------------------------
# 走查 AH 的公共场景：bg 受 memory.low（600）保护、fg 可回收（含一个 ACTIVE 成员）
# ---------------------------------------------------------------------------


def _ah_groups():
    return [
        MemcgGroupConfig("bg", low_kb=600),
        MemcgGroupConfig("fg"),
    ]


def _ah_members():
    return [
        MemcgMember("bg_worker", 201, "bg", 900, anon_kb=600, state=CACHED),
        MemcgMember("fg_cached", 301, "fg", 500, anon_kb=300, state=CACHED),
        MemcgMember("fg_app", 302, "fg", 0, anon_kb=100, state=ACTIVE),
    ]


def _ah_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _ah_steps():
    # charge 302 anon 500 → fg usage 900（fg_cached 300 + fg_app 600）、bg usage 600、宿主 free 300
    return [(0, [MemcgCharge(302, anon_kb=500)])]


# 走查 AI 的公共场景：alpha / beta / gamma 三组，文件页在各组 cached 成员上
def _ai_groups():
    return [MemcgGroupConfig("alpha"), MemcgGroupConfig("beta"), MemcgGroupConfig("gamma")]


def _ai_members():
    return [
        MemcgMember("alpha_cache", 301, "alpha", 100, anon_kb=100, file_kb=100, state=CACHED),
        MemcgMember("beta_cache", 201, "beta", 800, anon_kb=400, file_kb=100, state=CACHED),
        MemcgMember("gamma_big", 101, "gamma", 300, anon_kb=300, state=CACHED),
    ]


def _ai_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _ai_steps():
    # charge 101 anon 400 → gamma usage 700、free 300
    return [(0, [MemcgCharge(101, anon_kb=400)])]


# 走查 AL 的公共场景：单组 app、zram 上限只有 100 kB
def _al_groups():
    return [MemcgGroupConfig("app")]


def _al_members():
    return [MemcgMember("app_cache", 101, "app", 500, anon_kb=1_000, state=CACHED)]


def _al_config():
    return MemcgConfig(zram_limit_kb=100, compress_ratio=2.0)


# ---------------------------------------------------------------------------
# 轴解析 / 替换 / 扁平化
# ---------------------------------------------------------------------------


def test_parse_global_axis_and_canonical_names():
    assert parse_global_axis("link.min_kb") == ("link", "", "min_kb")
    assert parse_global_axis("link.low_kb") == ("link", "", "low_kb")
    assert parse_global_axis("link.protect_low") == ("link", "", "protect_low")
    assert parse_global_axis("link.compress_ms_per_mb") == ("link", "", "compress_ms_per_mb")
    assert parse_global_axis("link.swap_cost_some_per_mb") == ("link", "", "swap_cost_some_per_mb")
    assert parse_global_axis("group.bg.low_kb") == ("group", "bg", "low_kb")
    assert canonical_global_axis_name("link.low_kb") == "link.low_kb"
    assert canonical_global_axis_name("link.compress_ms_per_mb") == "link.compress_ms_per_mb"
    assert canonical_global_axis_name("group.bg.low_kb") == "group.bg.low_kb"
    assert LINK_AXIS_FIELDS == {
        "min_kb",
        "low_kb",
        "protect_low",
        "compress_ms_per_mb",
        "swap_cost_some_per_mb",
    }
    assert GLOBAL_GROUP_FIELDS == {"low_kb", "compressibility"}
    assert DERIVED_METRICS == ("first_under_min_step",)
    assert set(GLOBAL_SUMMARY_KEYS) == {
        "global_reclaimed_file_kb",
        "global_swapped_kb",
        "global_ok_steps",
        "global_kswapd_steps",
        "global_direct_steps",
        "under_min_steps",
        "global_min_kb",
        "global_low_kb",
        "protect_low",
        "sys_psi_some_avg10",
        "sys_psi_full_avg10",
        "sys_psi_peak_some_avg10",
        "sys_psi_peak_full_avg10",
        "global_compress_ms",
        "global_swap_cost_some",
        "global_compress_ms_per_mb",
        "global_swap_cost_some_per_mb",
        "global_zram_compress_ms",
        "global_zram_compress_cost_some",
        "lmkd_kills",
        "lmkd_blocked_steps",
    }

    with pytest.raises(ValueError, match="轴名必须是非空字符串"):
        parse_global_axis("")
    with pytest.raises(ValueError, match="未知的 GlobalLinkConfig 轴字段"):
        parse_global_axis("link.psi")
    with pytest.raises(ValueError, match="未知的组轴"):
        parse_global_axis("group.bg.high_kb")
    with pytest.raises(ValueError, match="未知的组轴"):
        parse_global_axis("group.low_kb")
    with pytest.raises(ValueError, match="无法识别的轴名"):
        parse_global_axis("memcg.zram_limit_kb")


def test_apply_global_axes_and_validation():
    groups = [MemcgGroupConfig("bg", low_kb=600), MemcgGroupConfig("fg")]
    link = GlobalLinkConfig(min_kb=200, low_kb=500)

    g2, l2 = apply_global_axes(groups, link, {"link.min_kb": 100, "group.bg.low_kb": 300})
    assert [g.name for g in g2] == ["bg", "fg"]
    assert (g2[0].low_kb, g2[1].low_kb) == (300, 0)
    assert (l2.min_kb, l2.low_kb, l2.protect_low) == (100, 500, True)
    # frozen replace：原对象不被修改
    assert (groups[0].low_kb, link.min_kb) == (600, 200)

    g3, l3 = apply_global_axes(groups, link, {"link.protect_low": False})
    assert (l3.protect_low, l3.min_kb, l3.low_kb) == (False, 200, 500)
    assert [g.low_kb for g in g3] == [600, 0]

    # 整机换出代价系数也是轴：frozen replace 新对象，原 link 不变
    g4, l4 = apply_global_axes(
        groups, link, {"link.compress_ms_per_mb": 4.0, "link.swap_cost_some_per_mb": 8.0}
    )
    assert (l4.compress_ms_per_mb, l4.swap_cost_some_per_mb) == (4.0, 8.0)
    assert (l4.min_kb, l4.low_kb, l4.protect_low) == (200, 500, True)
    assert (link.compress_ms_per_mb, link.swap_cost_some_per_mb) == (0.0, 0.0)
    assert [g.low_kb for g in g4] == [600, 0]

    with pytest.raises(ValueError, match="未知的组"):
        apply_global_axes(groups, link, {"group.nope.low_kb": 0})
    with pytest.raises(ValueError, match="low_kb 不能小于 min_kb"):
        apply_global_axes(groups, link, {"link.min_kb": 600})
    with pytest.raises(ValueError, match="low_kb 不能为负"):
        apply_global_axes(groups, link, {"group.bg.low_kb": -1})
    with pytest.raises(ValueError, match="protect_low 必须是 bool"):
        apply_global_axes(groups, link, {"link.protect_low": 1})
    with pytest.raises(ValueError, match="compress_ms_per_mb 不能为负"):
        apply_global_axes(groups, link, {"link.compress_ms_per_mb": -1.0})
    with pytest.raises(ValueError, match="swap_cost_some_per_mb 不能为负"):
        apply_global_axes(groups, link, {"link.swap_cost_some_per_mb": -1.0})


def test_flatten_global_link_summary_on_ah_protect_on():
    """走查 AH（保护开）：整机键进扁平化指标；`*_total` 与 `group.*` 仍是组内口径（整机回收不算组内账）。"""
    link = MemcgGlobalLink(
        _ah_groups(),
        _ah_members(),
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    step = link.step(_ah_steps()[0][1], 0)
    assert (step.action, step.swapped_kb, step.free_kb) == (KSWAPD, 300, 450)
    flat = flatten_global_link_summary(link.summary())

    assert flat["steps"] == 1
    assert (flat["free_kb"], flat["zram_used_kb"], flat["zram_peak_kb"]) == (450, 150, 150)
    assert (flat["global_reclaimed_file_kb"], flat["global_swapped_kb"]) == (0, 300)
    assert (flat["global_ok_steps"], flat["global_kswapd_steps"], flat["global_direct_steps"]) == (0, 1, 0)
    assert flat["under_min_steps"] == 0
    assert (flat["global_min_kb"], flat["global_low_kb"], flat["protect_low"]) == (200, 500, True)
    assert (flat["sys_psi_some_avg10"], flat["sys_psi_full_avg10"]) == (2.0, 0.0)
    assert (flat["sys_psi_peak_some_avg10"], flat["sys_psi_peak_full_avg10"]) == (2.0, 0.0)
    # 整机换出代价 4 键（默认系数 0.0 = 不计代价）
    assert (flat["global_compress_ms"], flat["global_swap_cost_some"]) == (0.0, 0.0)
    assert (flat["global_compress_ms_per_mb"], flat["global_swap_cost_some_per_mb"]) == (0.0, 0.0)
    assert (flat["global_donor_steps.bg"], flat["global_donor_steps.fg"]) == (0, 1)
    assert flat["global_donor_steps_total"] == 1

    # 整机回收只改成员账本与宿主空闲 / zram：组内合计与组 PSI 不变，group.*.usage_kb 是整机回收后的时点
    assert flat["swapped_kb_total"] == 0
    assert flat["reclaimed_file_kb_total"] == 0
    assert flat["group.fg.swapped_kb"] == 0
    assert flat["group.fg.reclaimed_file_kb"] == 0
    assert flat["group.fg.psi_some_avg10"] == 0.0
    assert flat["group.bg.psi_some_avg10"] == 0.0
    assert (flat["group.bg.usage_kb"], flat["group.fg.usage_kb"]) == (600, 600)


# ---------------------------------------------------------------------------
# 网格扫描：走查 AO ~ AU
# ---------------------------------------------------------------------------


def test_grid_protect_low_axis_on_ah():
    """走查 AO：`link.protect_low` 单轴 [True, False] = 走查 AH 保护开（300 / 450）vs 保护关（399 / 500）。"""
    res = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"link.protect_low": [True, False]},
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    assert len(res) == 2
    assert res.axis_names == ("link.protect_low",)
    assert res.values("global_swapped_kb") == [300, 399]
    assert res.values("free_kb") == [450, 500]
    assert res.values("zram_used_kb") == [150, 199]
    assert res.values("global_donor_steps_total") == [1, 2]
    assert res.values("global_donor_steps.fg") == [1, 1]
    assert res.values("global_donor_steps.bg") == [0, 1]
    assert res.values("protected_steps_total") == [1, 0]
    assert res.values("under_min_steps") == [0, 0]
    assert res.values("under_min_peak_kb") == [0, 0]
    assert res.values("sys_psi_some_avg10") == [2.0, 2.0]
    assert res.values("free_floor_kb") == [450, 500]
    assert res.values("swapped_kb_total") == [0, 0]
    assert res.values("first_under_min_step") == [None, None]
    # 整机回收后的组用量：bg 保护开 600 不动；保护关被吃掉 99 → 501
    assert res.values("group.bg.usage_kb") == [600, 501]
    assert res.values("group.fg.usage_kb") == [600, 600]

    assert res.best("global_swapped_kb").params == {"link.protect_low": True}
    assert res.best("global_swapped_kb", minimize=False).params == {"link.protect_low": False}
    assert res.best("free_kb", minimize=False).params == {"link.protect_low": False}
    pt = res.find({"link.protect_low": False})
    assert pt.summary["global_donor_steps.bg"] == 1
    assert pt.summary["group.bg.usage_kb"] == 501


def test_grid_group_low_kb_axis_equals_protect_toggle_on_ah():
    """走查 AP：`group.bg.low_kb` [0, 600] → 0 等于不保护（399 / 500）、600 等于保护开（300 / 450）。"""
    res = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"group.bg.low_kb": [0, 600]},
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    assert res.axis_names == ("group.bg.low_kb",)
    assert res.values("global_swapped_kb") == [399, 300]
    assert res.values("free_kb") == [500, 450]
    assert res.values("zram_used_kb") == [199, 150]
    assert res.values("global_donor_steps.bg") == [1, 0]
    assert res.values("global_donor_steps_total") == [2, 1]
    assert res.values("protected_steps_total") == [0, 1]
    assert res.values("group.bg.usage_kb") == [501, 600]
    assert res.values("swapped_kb_total") == [0, 0]


def test_grid_link_low_kb_axis_on_ah():
    """走查 AQ：`link.low_kb` [400, 500, 600]（protect 开）：400 只换 199 到 low；500 / 600 受 fg 可回收上限 300 所限只到 450。"""
    res = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"link.low_kb": [400, 500, 600]},
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    assert res.values("global_swapped_kb") == [199, 300, 300]
    assert res.values("free_kb") == [400, 450, 450]
    assert res.values("zram_used_kb") == [99, 150, 150]
    assert res.values("global_kswapd_steps") == [1, 1, 1]
    assert res.values("global_ok_steps") == [0, 0, 0]
    assert res.values("protected_steps_total") == [1, 1, 1]
    assert res.values("global_donor_steps.fg") == [1, 1, 1]
    assert res.values("global_donor_steps.bg") == [0, 0, 0]
    assert res.values("under_min_steps") == [0, 0, 0]
    assert res.values("sys_psi_some_avg10") == [2.0, 2.0, 2.0]
    assert res.values("group.fg.usage_kb") == [701, 600, 600]
    # low=400 时 fg_cached 只被换出 199（剩 101）→ fg usage = 101 + 600 = 701
    assert res.best("global_swapped_kb").params == {"link.low_kb": 400}


def test_grid_two_axes_pivot_and_marginal_on_ah():
    """走查 AR：`link.low_kb` × `link.protect_low` 4 点 → marginal / pivot / pivot_n。"""
    res = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"link.low_kb": [400, 500], "link.protect_low": [True, False]},
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    assert len(res) == 4
    assert res.axis_names == ("link.low_kb", "link.protect_low")
    assert [p.params for p in res.points] == [
        {"link.low_kb": 400, "link.protect_low": True},
        {"link.low_kb": 400, "link.protect_low": False},
        {"link.low_kb": 500, "link.protect_low": True},
        {"link.low_kb": 500, "link.protect_low": False},
    ]
    assert res.values("global_swapped_kb") == [199, 199, 300, 399]
    assert res.values("free_kb") == [400, 400, 450, 500]
    # 400 这一列：保护开 / 关的换出量都是 199（fg 先补满），差别只在 bg 是否被「记为受保护」
    assert res.values("protected_steps_total") == [1, 0, 1, 0]
    assert res.values("global_donor_steps_total") == [1, 1, 1, 2]

    assert res.marginal("link.protect_low", "global_swapped_kb") == {True: 249.5, False: 299.0}
    assert res.marginal("link.low_kb", "global_swapped_kb") == {400: 199.0, 500: 349.5}
    assert res.marginal("link.protect_low", "free_kb") == {True: 425.0, False: 450.0}
    assert res.pivot("link.low_kb", "link.protect_low", "global_swapped_kb") == {
        (400, True): 199.0,
        (400, False): 199.0,
        (500, True): 300.0,
        (500, False): 399.0,
    }
    assert res.pivot("link.low_kb", "link.protect_low", "protected_steps_total") == {
        (400, True): 1.0,
        (400, False): 0.0,
        (500, True): 1.0,
        (500, False): 0.0,
    }
    assert res.pivot("link.low_kb", "link.protect_low", "free_kb") == {
        (400, True): 400.0,
        (400, False): 400.0,
        (500, True): 450.0,
        (500, False): 500.0,
    }
    # pivot_n 的键恒为元组：1 个轴时键是 1 元组，数值与 marginal("link.low_kb", "free_kb") 相同
    assert res.pivot_n(["link.low_kb"], "free_kb") == {(400,): 400.0, (500,): 475.0}
    assert res.marginal("link.low_kb", "free_kb") == {400: 400.0, 500: 475.0}
    assert res.pivot_n(["link.low_kb", "link.protect_low"], "free_kb") == res.pivot(
        "link.low_kb", "link.protect_low", "free_kb"
    )


def test_grid_group_low_kb_on_ai_changes_donor_order():
    """走查 AS：走查 AI 场景 `group.gamma.low_kb` [0, 400]：gamma 余量 700 → 300，供体序变 beta → gamma → alpha，
    换出对象从 gamma 变成 beta（gamma 一页不动）。"""
    res = run_memcg_global_grid(
        _ai_groups(),
        _ai_members,
        _ai_steps(),
        {"group.gamma.low_kb": [0, 400]},
        config=_ai_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=600),
        free_kb=700,
    )
    assert res.values("global_reclaimed_file_kb") == [200, 200]
    assert res.values("free_kb") == [600, 600]
    assert res.values("zram_used_kb") == [99, 99]
    # 换出量碰巧相同（199），差别在「谁被换出」与「谁被动过」
    assert res.values("global_swapped_kb") == [199, 199]
    assert res.values("global_donor_steps.alpha") == [1, 1]
    assert res.values("global_donor_steps.beta") == [1, 1]
    assert res.values("global_donor_steps.gamma") == [1, 0]
    assert res.values("global_donor_steps_total") == [3, 2]
    assert res.values("protected_steps_total") == [0, 0]
    # 整机回收后的组用量：gamma 501（被换出 199）vs 700（不动）；beta 400（只被收文件页）vs 201（被换出 199）
    assert res.values("group.gamma.usage_kb") == [501, 700]
    assert res.values("group.beta.usage_kb") == [400, 201]
    assert res.values("group.alpha.usage_kb") == [100, 100]
    assert res.values("swapped_kb_total") == [0, 0]

    pt = res.find({"group.gamma.low_kb": 400})
    assert pt.summary["global_donor_steps.gamma"] == 0
    assert pt.summary["global_donor_steps_total"] == 2


def test_grid_invalid_combo_raises_with_params():
    """走查 AT：`link.min_kb` × `link.low_kb` 里 `(500, 400)` 非法 → 报错带 `参数组合 {...} 非法:` 与 `__cause__`。"""
    with pytest.raises(ValueError) as ei:
        run_memcg_global_grid(
            _ah_groups(),
            _ah_members,
            _ah_steps(),
            {"link.min_kb": [200, 500], "link.low_kb": [400, 500]},
            config=_ah_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
    msg = str(ei.value)
    assert msg.startswith("参数组合 {link.min_kb=500, link.low_kb=400} 非法: ")
    assert "low_kb 不能小于 min_kb" in msg
    assert isinstance(ei.value.__cause__, ValueError)
    assert str(ei.value.__cause__) == "low_kb 不能小于 min_kb"

    with pytest.raises(ValueError, match="参数组合 .* 非法: low_kb 不能为负"):
        run_memcg_global_grid(
            _ah_groups(),
            _ah_members,
            _ah_steps(),
            {"group.bg.low_kb": [-1, 0]},
            config=_ah_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )
    with pytest.raises(ValueError, match="参数组合 .* 非法: protect_low 必须是 bool"):
        run_memcg_global_grid(
            _ah_groups(),
            _ah_members,
            _ah_steps(),
            {"link.protect_low": [1]},
            config=_ah_config(),
            link=GlobalLinkConfig(min_kb=200, low_kb=500),
            free_kb=800,
        )


def test_grid_validation_errors():
    with pytest.raises(ValueError, match="axes 不能为空"):
        run_memcg_global_grid(_ah_groups(), _ah_members, _ah_steps(), {})
    with pytest.raises(ValueError, match="max_points 必须 >= 1"):
        run_memcg_global_grid(
            _ah_groups(), _ah_members, _ah_steps(), {"link.low_kb": [500]}, max_points=0
        )
    with pytest.raises(ValueError, match="取值不能为空"):
        run_memcg_global_grid(_ah_groups(), _ah_members, _ah_steps(), {"link.low_kb": []})
    with pytest.raises(ValueError, match="未知的组"):
        run_memcg_global_grid(_ah_groups(), _ah_members, _ah_steps(), {"group.nope.low_kb": [0]})
    with pytest.raises(ValueError, match="未知的 GlobalLinkConfig 轴字段"):
        run_memcg_global_grid(_ah_groups(), _ah_members, _ah_steps(), {"link.psi": [1]})
    with pytest.raises(ValueError, match="参数网格共 6 个点，超过 max_points=4"):
        run_memcg_global_grid(
            _ah_groups(),
            _ah_members,
            _ah_steps(),
            {"link.low_kb": [400, 500, 600], "link.min_kb": [0, 100]},
            max_points=4,
        )


def test_under_min_metrics_on_al_min_kb_axis():
    """走查 AU：走查 AL 场景（zram 上限 100 kB，2 步）`link.min_kb` [200, 300]：
    min 300 → 两步都 direct、换不出去 → under_min 100 连续 2 步、full 12.0；min 200 → 第 2 步变 kswapd、无缺口。"""
    steps = [(0, [MemcgCharge(101, anon_kb=300)]), (1_000, [])]
    res = run_memcg_global_grid(
        _al_groups(),
        _al_members,
        steps,
        {"link.min_kb": [200, 300]},
        config=_al_config(),
        link=GlobalLinkConfig(min_kb=300, low_kb=500),
        free_kb=400,
    )
    assert res.values("under_min_steps") == [0, 2]
    assert res.values("under_min_peak_kb") == [0, 100]
    assert res.values("first_under_min_step") == [None, 1]
    assert res.values("sys_psi_some_avg10") == [17.0, 30.0]
    assert res.values("sys_psi_full_avg10") == [0.0, 12.0]
    assert res.values("sys_psi_peak_some_avg10") == [17.0, 30.0]
    assert res.values("sys_psi_peak_full_avg10") == [0.0, 12.0]
    assert res.values("global_swapped_kb") == [200, 200]
    assert res.values("free_kb") == [200, 200]
    assert res.values("zram_peak_kb") == [100, 100]
    assert res.values("global_direct_steps") == [1, 2]
    assert res.values("global_kswapd_steps") == [1, 0]
    assert res.values("global_donor_steps.app") == [1, 1]
    assert res.values("global_donor_steps_total") == [1, 1]
    assert res.values("free_floor_kb") == [200, 200]

    pt0, pt1 = res.points
    assert isinstance(pt0, MemcgGlobalWhatIfPoint)
    assert isinstance(res, MemcgGlobalWhatIfResult)
    assert pt0.under_min_steps == ()
    assert pt0.first_under_min_step is None
    assert pt1.under_min_steps == (1, 2)
    assert pt1.first_under_min_step == 1
    assert pt1.params == {"link.min_kb": 300}
    # first_under_min_step 在 min=200 点为 None → best 报错（与 first_oom_kill_step 同口径）
    with pytest.raises(ValueError, match="在该点为 None"):
        res.best("first_under_min_step")


def test_pareto_and_score_on_group_low_kb_grid():
    """走查 AV：`group.bg.low_kb` [0, 600]：保护开 (300, 450) 两项都小于保护关 (399, 500) → 支配；
    把 free_kb 标成越大越好 → 两点互不支配；score 归一化后 0.0 / 2.0（加 maximize 则并列 1.0）。"""
    res = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"group.bg.low_kb": [0, 600]},
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    front = res.pareto(["global_swapped_kb", "free_kb"])
    assert [p.params["group.bg.low_kb"] for p in front] == [600]

    front2 = res.pareto(["global_swapped_kb", "free_kb"], maximize=["free_kb"])
    assert [p.params["group.bg.low_kb"] for p in front2] == [0, 600]

    ranked = res.score({"global_swapped_kb": 1.0, "free_kb": 1.0})
    assert [(p.params["group.bg.low_kb"], s) for p, s in ranked] == [(600, 0.0), (0, 2.0)]

    tied = res.score({"global_swapped_kb": 1.0, "free_kb": 1.0}, maximize=["free_kb"])
    assert [(p.params["group.bg.low_kb"], s) for p, s in tied] == [(0, 1.0), (600, 1.0)]

    with pytest.raises(ValueError, match="未知指标"):
        res.pareto(["nope"])


def test_grid_rows_len_and_find_partial():
    res = run_memcg_global_grid(
        _ah_groups(),
        _ah_members,
        _ah_steps(),
        {"link.low_kb": [400, 500], "link.protect_low": [True, False]},
        config=_ah_config(),
        link=GlobalLinkConfig(min_kb=200, low_kb=500),
        free_kb=800,
    )
    assert len(res) == 4
    rows = res.rows(["global_swapped_kb", "protected_steps_total"])
    assert rows[0] == {
        "link.low_kb": 400,
        "link.protect_low": True,
        "global_swapped_kb": 199,
        "protected_steps_total": 1,
    }
    assert rows[3] == {
        "link.low_kb": 500,
        "link.protect_low": False,
        "global_swapped_kb": 399,
        "protected_steps_total": 0,
    }

    p = res.find({"link.low_kb": 500, "link.protect_low": True})
    assert (p.summary["global_swapped_kb"], p.summary["free_kb"]) == (300, 450)
    with pytest.raises(ValueError, match="匹配到 2 个点，请补全其余轴"):
        res.find({"link.low_kb": 400})
    with pytest.raises(KeyError, match="没有参数组合"):
        res.find({"link.low_kb": 999, "link.protect_low": True})
    with pytest.raises(ValueError, match="未知轴"):
        res.find({"group.bg.low_kb": 0})
    with pytest.raises(ValueError, match="未知指标"):
        res.values("nope")
    with pytest.raises(ValueError, match="不是数值"):
        res.best("protect_low")


def test_grid_determinism_and_default_link_passthrough():
    axes = {"link.low_kb": [400, 500], "link.protect_low": [True, False]}
    r1 = run_memcg_global_grid(
        _ah_groups(), _ah_members, _ah_steps(), axes,
        config=_ah_config(), link=GlobalLinkConfig(min_kb=200, low_kb=500), free_kb=800,
    )
    r2 = run_memcg_global_grid(
        _ah_groups(), _ah_members, _ah_steps(), axes,
        config=_ah_config(), link=GlobalLinkConfig(min_kb=200, low_kb=500), free_kb=800,
    )
    assert r1 == r2
    assert r1.axis_values == {"link.low_kb": (400, 500), "link.protect_low": (True, False)}

    # 默认 link（min 0 / low 0）= 不启用整机联动：组内指标与裸 MemcgSimulator 完全一致，整机键全 0
    sim = MemcgSimulator(_ah_groups(), _ah_members(), config=_ah_config(), free_kb=800)
    sim.run(_ah_steps())
    ref = flatten_memcg_summary(sim.summary())
    res = run_memcg_global_grid(
        _ah_groups(), _ah_members, _ah_steps(), {"link.min_kb": [0]}, config=_ah_config(), free_kb=800,
    )
    pt = res.points[0]
    assert pt.params == {"link.min_kb": 0}
    for key, value in ref.items():
        assert pt.summary[key] == value, key
    assert pt.summary["global_swapped_kb"] == 0
    assert pt.summary["global_reclaimed_file_kb"] == 0
    assert (
        pt.summary["global_ok_steps"],
        pt.summary["global_kswapd_steps"],
        pt.summary["global_direct_steps"],
    ) == (1, 0, 0)
    assert pt.summary["under_min_steps"] == 0
    assert (pt.summary["sys_psi_some_avg10"], pt.summary["sys_psi_full_avg10"]) == (0.0, 0.0)
    assert (pt.summary["global_compress_ms"], pt.summary["global_swap_cost_some"]) == (0.0, 0.0)
    assert (pt.summary["global_compress_ms_per_mb"], pt.summary["global_swap_cost_some_per_mb"]) == (0.0, 0.0)
    assert (pt.summary["global_donor_steps.bg"], pt.summary["global_donor_steps.fg"]) == (0, 0)
    assert pt.summary["global_donor_steps_total"] == 0
    assert pt.summary["protected_steps_total"] == 0
    assert pt.summary["under_min_peak_kb"] == 0
    assert pt.summary["free_floor_kb"] == 300
    assert pt.first_under_min_step is None
    assert metric_value(pt, "first_under_min_step") is None
    assert metric_value(pt, "free_floor_kb") == 300
