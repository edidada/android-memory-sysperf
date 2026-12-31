from dataclasses import fields
from pathlib import Path

import pytest

from sysperf.lmkd import CRITICAL, MEDIUM
from sysperf.lmkd_policy import LmkdConfig, LmkdStrategy, MemorySample
from sysperf.lmkd_props import (
    FIELD_TO_PROPERTY,
    PROPERTY_SPECS,
    UNMAPPED_PROPERTIES,
    diff_lmkd_props,
    format_prop_value,
    parse_getprop,
    parse_lmkd_props,
    parse_prop_value,
    render_getprop,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_getprop_formats():
    text = (
        "[ro.lmk.medium]: [800]\r\n"
        "[ro.lmk.thrashing_limit]: []\n"
        "ro.lmk.kill_timeout_ms=250\n"
        "ro.lmk.critical: 0\n"
        "[ro.lmk.kill_timeout_ms]: [300]\n"
        "[ro.lmk.weird]: [a]b]\n"
        "# comment [ro.lmk.ignored]: [1]\n"
        "\n"
        "not a property line\n"
    )
    props = parse_getprop(text)
    assert props == {
        "ro.lmk.medium": "800",
        "ro.lmk.thrashing_limit": "",
        "ro.lmk.kill_timeout_ms": "300",
        "ro.lmk.critical": "0",
        "ro.lmk.weird": "a]b",
    }


def test_parse_prop_value_types():
    assert parse_prop_value("100", "int") == 100
    assert parse_prop_value(" -5 ", "int") == -5
    assert parse_prop_value("1.5", "int") is None
    assert parse_prop_value("abc", "int") is None
    assert parse_prop_value("1_000", "int") is None
    assert parse_prop_value("0x10", "int") is None

    assert parse_prop_value("70.5", "float") == 70.5
    assert parse_prop_value("70", "float") == 70.0
    assert parse_prop_value("nan", "float") is None
    assert parse_prop_value("inf", "float") is None
    assert parse_prop_value("1_0", "float") is None
    assert parse_prop_value("abc", "float") is None

    assert parse_prop_value("true", "bool") is True
    assert parse_prop_value("TRUE", "bool") is True
    assert parse_prop_value("1", "bool") is True
    assert parse_prop_value("False", "bool") is False
    assert parse_prop_value("0", "bool") is False
    assert parse_prop_value("yes", "bool") is None
    assert parse_prop_value("2", "bool") is None

    for kind in ("int", "float", "bool"):
        assert parse_prop_value("", kind) is None
        assert parse_prop_value("   ", kind) is None

    with pytest.raises(ValueError):
        parse_prop_value("1", "complex")


def test_property_specs_cover_all_lmkd_config_fields():
    cfg_fields = {f.name for f in fields(LmkdConfig)}
    mapped = {field for field, _ in PROPERTY_SPECS.values()}
    assert mapped == cfg_fields
    assert FIELD_TO_PROPERTY == {v[0]: k for k, v in PROPERTY_SPECS.items()}
    assert len(PROPERTY_SPECS) == 18
    # lmkd README 的属性已全部建模（knowledge/02 第 4.5 节），不再有 unmapped 属性
    assert UNMAPPED_PROPERTIES == {}
    assert set(PROPERTY_SPECS) & set(UNMAPPED_PROPERTIES) == set()
    for kind in (k for _, k in PROPERTY_SPECS.values()):
        assert kind in ("int", "float", "bool")


def test_empty_or_garbage_text_gives_default_config():
    for text in ("", "\n  \n# only comment\nnot a property line\n"):
        p = parse_lmkd_props(text)
        assert p.ok and p.diagnostics == ()
        assert p.props == {} and p.overrides == {}
        assert p.unmapped == {} and p.unknown == {}
        assert p.config == LmkdConfig()


def test_fixture_a_low_ram_props_map_to_preset():
    p = parse_lmkd_props(_load("getprop_lmkd_a.txt"))
    assert p.ok and p.diagnostics == ()
    assert len(p.props) == 18
    assert len(p.overrides) == 18
    assert p.config == LmkdConfig.for_low_ram()
    assert p.config.psi_partial_stall_ms == 200.0
    assert p.config.thrashing_limit == 30.0
    assert p.config.thrashing_limit_decay == 50.0
    # lmkd README 的属性已全部建模：原 6 个 unmapped 属性现在都进 overrides
    assert p.unmapped == {}
    assert p.props["ro.lmk.low"] == "1001"
    assert p.config.low_adj == 1001
    assert p.config.use_minfree_levels is False
    assert p.config.direct_reclaim_threshold_ms == 0
    assert p.config.pressure_after_kill_min_score == 0
    assert p.config.swap_compression_ratio == 1.0
    assert p.config.lowmem_min_oom_score == 701
    assert p.unknown == {}
    assert "ro.build.version.release" not in p.props
    assert "ro.build.version.release" not in p.overrides


def test_fixture_b_reports_invalid_value_and_unknown_prop():
    p = parse_lmkd_props(_load("getprop_lmkd_b.txt"))
    assert not p.ok
    assert p.config is not None
    assert len(p.diagnostics) == 1
    d = p.diagnostics[0]
    assert (d.key, d.value, d.kind) == ("ro.lmk.downgrade_pressure", "150", "invalid_value")
    assert "downgrade_pressure" in d.message
    assert str(d) == f"invalid_value ro.lmk.downgrade_pressure='150': {d.message}"
    assert len(p.overrides) == 17
    assert "downgrade_pressure" not in p.overrides
    assert p.unmapped == {}
    assert p.unknown == {"ro.lmk.experimental_psi_window": "500"}
    cfg = p.config
    assert cfg.downgrade_pressure == 100.0  # 非法值不生效，回落默认
    assert cfg.critical_upgrade is True
    assert cfg.upgrade_pressure == 80.0
    assert cfg.kill_heaviest_task is True
    assert cfg.kill_timeout_ms == 250
    assert cfg.medium_adj == 700
    assert cfg.thrashing_limit == 60.0
    assert cfg.thrashing_limit_decay == 20.0
    assert cfg.psi_partial_stall_ms == 200.0
    assert cfg.psi_complete_stall_ms == 700.0
    assert cfg.low_adj == 1001
    assert cfg.use_minfree_levels is False
    assert cfg.direct_reclaim_threshold_ms == 0
    assert cfg.pressure_after_kill_min_score == 0
    assert cfg.swap_compression_ratio == 1.0
    assert cfg.lowmem_min_oom_score == 701


def test_invalid_string_values_are_all_dropped():
    text = (
        "ro.lmk.kill_timeout_ms=abc\n"
        "ro.lmk.critical_upgrade=yes\n"
        "ro.lmk.swap_free_low_percentage=nan\n"
        "ro.lmk.medium=8.5\n"
        "ro.lmk.critical=1_0\n"
        "ro.lmk.thrashing_limit=true\n"
    )
    p = parse_lmkd_props(text)
    assert not p.ok
    assert p.overrides == {}
    assert p.config == LmkdConfig()
    assert [(d.key, d.kind) for d in p.diagnostics] == [
        ("ro.lmk.critical", "invalid_value"),
        ("ro.lmk.critical_upgrade", "invalid_value"),
        ("ro.lmk.kill_timeout_ms", "invalid_value"),
        ("ro.lmk.medium", "invalid_value"),
        ("ro.lmk.swap_free_low_percentage", "invalid_value"),
        ("ro.lmk.thrashing_limit", "invalid_value"),
    ]
    assert len(p.props) == 6


def test_out_of_range_single_field_dropped_but_others_kept():
    text = (
        "[ro.lmk.kill_timeout_ms]: [-5]\n"
        "[ro.lmk.upgrade_pressure]: [150]\n"
        "[ro.lmk.swap_free_low_percentage]: [101]\n"
        "[ro.lmk.psi_partial_stall_ms]: [0]\n"
        "[ro.lmk.kill_heaviest_task]: [true]\n"
    )
    p = parse_lmkd_props(text)
    assert not p.ok and p.config is not None
    assert p.overrides == {"kill_heaviest_task": True}
    assert p.config.kill_heaviest_task is True
    assert p.config.kill_timeout_ms == 100
    assert p.config.upgrade_pressure == 100.0
    assert p.config.swap_free_low_percentage == 10.0
    assert p.config.psi_partial_stall_ms == 70.0
    assert [d.key for d in p.diagnostics] == [
        "ro.lmk.kill_timeout_ms",
        "ro.lmk.psi_partial_stall_ms",
        "ro.lmk.swap_free_low_percentage",
        "ro.lmk.upgrade_pressure",
    ]
    assert all(d.kind == "invalid_value" for d in p.diagnostics)
    assert "未通过配置校验" in p.diagnostics[0].message


def test_coupled_fields_valid_when_raised_together():
    p = parse_lmkd_props(
        "[ro.lmk.psi_partial_stall_ms]: [800]\n[ro.lmk.psi_complete_stall_ms]: [900]\n"
    )
    assert p.ok and p.diagnostics == ()
    assert p.overrides == {
        "psi_partial_stall_ms": 800.0,
        "psi_complete_stall_ms": 900.0,
    }
    assert p.config.psi_partial_stall_ms == 800.0
    assert p.config.psi_complete_stall_ms == 900.0


def test_coupled_partial_conflict_drops_only_offender():
    p = parse_lmkd_props(
        "[ro.lmk.psi_partial_stall_ms]: [800]\n[ro.lmk.psi_complete_stall_ms]: [700]\n"
    )
    assert not p.ok and p.config is not None
    assert p.overrides == {"psi_complete_stall_ms": 700.0}
    assert p.config.psi_partial_stall_ms == 70.0
    assert p.config.psi_complete_stall_ms == 700.0
    assert [(d.key, d.kind) for d in p.diagnostics] == [
        ("ro.lmk.psi_partial_stall_ms", "invalid_value")
    ]
    assert "psi_complete_stall_ms 不能小于 psi_partial_stall_ms" in p.diagnostics[0].message


def test_coupled_fields_conflict_yields_invalid_config():
    p = parse_lmkd_props("[ro.lmk.medium]: [500]\n[ro.lmk.critical]: [600]\n")
    assert not p.ok
    assert p.config is None
    # 两个字段各自相对 base 都合法，所以都保留在 overrides 里，交由诊断说明冲突
    assert p.overrides == {"medium_adj": 500, "critical_adj": 600}
    assert [(d.key, d.value, d.kind) for d in p.diagnostics] == [
        ("*", "", "invalid_config")
    ]
    assert "medium_adj 必须大于 critical_adj" in p.diagnostics[0].message
    assert str(p.diagnostics[0]).startswith("invalid_config *=''")


def test_base_config_is_respected_and_used_as_fallback():
    base = LmkdConfig.for_low_ram()
    p = parse_lmkd_props(
        "ro.lmk.kill_timeout_ms=500\nro.lmk.thrashing_limit=-1\n", base=base
    )
    assert not p.ok and p.config is not None
    assert p.overrides == {"kill_timeout_ms": 500}
    assert p.config.kill_timeout_ms == 500
    assert p.config.psi_partial_stall_ms == 200.0  # 未被属性覆盖，沿用 base
    assert p.config.thrashing_limit == 30.0  # 非法覆盖被丢弃，回落到 base
    assert [d.key for d in p.diagnostics] == ["ro.lmk.thrashing_limit"]


def test_bool_spellings_in_props():
    p = parse_lmkd_props(
        "[ro.lmk.critical_upgrade]: [TRUE]\n[ro.lmk.kill_heaviest_task]: [0]\n"
    )
    assert p.ok
    assert p.overrides == {"critical_upgrade": True, "kill_heaviest_task": False}
    assert p.config.critical_upgrade is True
    # 显式写 false/0 也会记录在 overrides 里（即使与默认值相同）
    assert p.config.kill_heaviest_task is False


def test_unknown_props_are_not_errors_and_former_unmapped_are_now_mapped():
    p = parse_lmkd_props(
        "[ro.lmk.low]: [1001]\n"
        "[ro.lmk.use_minfree_levels]: [true]\n"
        "[ro.lmk.use_new_strategy]: [true]\n"
        "[ro.lmk.future_knob]: [42]\n"
        "[ro.other.prop]: [x]\n"
    )
    assert p.ok and p.diagnostics == ()
    # 原 unmapped 的 ro.lmk.low / use_minfree_levels 已建模并生效
    assert p.overrides == {"low_adj": 1001, "use_minfree_levels": True}
    assert p.unmapped == {}
    # 真机上存在但模型不认识的 ro.lmk.* 仍归 unknown（不影响 ok）
    assert p.unknown == {"ro.lmk.future_knob": "42", "ro.lmk.use_new_strategy": "true"}
    assert p.config.low_adj == 1001 and p.config.use_minfree_levels is True
    assert "ro.other.prop" not in p.props


def test_format_prop_value():
    assert format_prop_value(True) == "true"
    assert format_prop_value(False) == "false"
    assert format_prop_value(100.0) == "100"
    assert format_prop_value(0.0) == "0"
    assert format_prop_value(70.5) == "70.5"
    assert format_prop_value(250) == "250"


def test_render_getprop_roundtrip():
    configs = [
        LmkdConfig(),
        LmkdConfig.for_low_ram(),
        LmkdConfig(
            psi_partial_stall_ms=70.5,
            psi_complete_stall_ms=612.5,
            critical_upgrade=True,
            upgrade_pressure=66.7,
            downgrade_pressure=50.0,
            swap_free_low_percentage=12.5,
            thrashing_limit=45.0,
            thrashing_limit_decay=15.0,
            kill_timeout_ms=350,
            medium_adj=760,
            critical_adj=120,
            kill_heaviest_task=True,
            low_adj=950,
            use_minfree_levels=True,
            direct_reclaim_threshold_ms=40,
            pressure_after_kill_min_score=600,
            swap_compression_ratio=2.5,
            lowmem_min_oom_score=900,
        ),
    ]
    for cfg in configs:
        text = render_getprop(cfg)
        assert len(text.strip().splitlines()) == 18
        raw = parse_getprop(text)
        assert list(raw) == list(PROPERTY_SPECS)
        back = parse_lmkd_props(text)
        assert back.ok and back.diagnostics == ()
        assert len(back.overrides) == 18
        assert back.props == raw
        assert back.config == cfg

    default_text = render_getprop(LmkdConfig())
    assert "[ro.lmk.critical_upgrade]: [false]" in default_text
    assert "[ro.lmk.kill_timeout_ms]: [100]" in default_text
    assert "[ro.lmk.psi_partial_stall_ms]: [70]" in default_text
    assert "[ro.lmk.kill_heaviest_task]: [false]" in default_text
    assert "[ro.lmk.low]: [1001]" in default_text
    assert "[ro.lmk.use_minfree_levels]: [false]" in default_text
    assert "[ro.lmk.direct_reclaim_threshold_ms]: [0]" in default_text
    assert "[ro.lmk.pressure_after_kill_min_score]: [0]" in default_text
    assert "[ro.lmk.swap_compression_ratio]: [1]" in default_text
    assert "[ro.lmk.lowmem_min_oom_score]: [701]" in default_text


def test_diff_identical_is_empty():
    text = _load("getprop_lmkd_a.txt")
    d = diff_lmkd_props(text, text)
    assert d.is_empty
    assert d.added == {} and d.removed == {} and d.changed == {}
    assert d.config_changes == {}
    assert d.a.ok and d.b.ok


def test_diff_fixture_a_to_b():
    d = diff_lmkd_props(_load("getprop_lmkd_a.txt"), _load("getprop_lmkd_b.txt"))
    assert not d.is_empty
    assert d.added == {"ro.lmk.experimental_psi_window": "500"}
    assert d.removed == {}
    assert d.changed == {
        "ro.lmk.medium": ("800", "700"),
        "ro.lmk.critical_upgrade": ("false", "true"),
        "ro.lmk.upgrade_pressure": ("100", "80"),
        "ro.lmk.downgrade_pressure": ("100", "150"),
        "ro.lmk.kill_heaviest_task": ("false", "true"),
        "ro.lmk.kill_timeout_ms": ("100", "250"),
        "ro.lmk.thrashing_limit": ("30", "60"),
        "ro.lmk.thrashing_limit_decay": ("50", "20"),
    }
    # downgrade_pressure=150 非法被丢弃，所以“生效配置”里它没有变化
    assert d.config_changes == {
        "critical_upgrade": (False, True),
        "upgrade_pressure": (100.0, 80.0),
        "thrashing_limit": (30.0, 60.0),
        "thrashing_limit_decay": (50.0, 20.0),
        "kill_timeout_ms": (100, 250),
        "medium_adj": (800, 700),
        "kill_heaviest_task": (False, True),
    }
    assert d.a.ok and not d.b.ok
    assert [x.key for x in d.b.diagnostics] == ["ro.lmk.downgrade_pressure"]


def test_diff_reports_removed_and_skips_config_changes_when_side_invalid():
    a_text = (
        "[ro.lmk.medium]: [800]\n[ro.lmk.critical]: [0]\n[ro.lmk.kill_timeout_ms]: [100]\n"
    )
    b_text = "[ro.lmk.medium]: [500]\n[ro.lmk.critical]: [600]\n"
    d = diff_lmkd_props(a_text, b_text)
    assert d.a.ok
    assert d.b.config is None
    assert d.removed == {"ro.lmk.kill_timeout_ms": "100"}
    assert d.added == {}
    assert d.changed == {
        "ro.lmk.medium": ("800", "500"),
        "ro.lmk.critical": ("0", "600"),
    }
    assert d.config_changes == {}
    assert [x.kind for x in d.b.diagnostics] == ["invalid_config"]
    assert not d.is_empty


def test_diff_uses_base_for_fallback():
    a_text = "[ro.lmk.thrashing_limit]: [30]\n"
    b_text = "[ro.lmk.thrashing_limit]: [60]\n"
    d = diff_lmkd_props(a_text, b_text, base=LmkdConfig.for_low_ram())
    assert d.changed == {"ro.lmk.thrashing_limit": ("30", "60")}
    assert d.config_changes == {"thrashing_limit": (30.0, 60.0)}
    assert d.a.config.psi_partial_stall_ms == 200.0


def test_parsed_props_drive_lmkd_strategy():
    a = parse_lmkd_props(_load("getprop_lmkd_a.txt"))
    b = parse_lmkd_props(_load("getprop_lmkd_b.txt"))
    assert a.config is not None and b.config is not None

    # A（低内存默认：partial=200ms、critical_upgrade=false）：some avg10=60（600ms）只能到 MEDIUM，
    # 不抖动且 swap 不紧张 → reclaim_effective，不杀
    sa = LmkdStrategy(a.config)
    da = sa.decide(MemorySample(now_ms=0, psi_some_avg10=60.0), ())
    assert da.level == MEDIUM and da.level_name == "medium"
    assert da.reason == "reclaim_effective"

    # B（critical_upgrade=true、upgrade_pressure=80 → some 门槛 700×0.8=560ms）：同样的输入直接升 CRITICAL，
    # 跳过 thrashing/swap 门槛进入杀进程分支（无进程 → no_victim）
    sb = LmkdStrategy(b.config)
    db = sb.decide(MemorySample(now_ms=0, psi_some_avg10=60.0), ())
    assert db.level == CRITICAL and db.level_name == "critical"
    assert db.kill_allowed is True
    assert db.reason == "no_victim"
