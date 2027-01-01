"""cgroup v2 per-group 内存控制（`memcg.py`）测试（knowledge/04 第 4.2 节）。

覆盖：`MemcgGroupConfig` / `MemcgCharge` / `MemcgConfig` 校验、`MemcgSimulator` 构造校验、走查 M
（`memory.high` 节流 + 组间隔离 + 无限额基线对比）、走查 N（`memory.max` → 组内 OOM kill → 无可杀候选只记 oom）、
`memory.events` 与 `memory.pressure` 文本 ↔ `cgroup.parse_memory_events` / `psi.parse_psi` 对账、
只有 max 的组、zram 容量对组内回收的约束、`kill_adj` 与 `kill_heaviest` 选 victim、空 charge 为空操作、确定性。
"""
import pytest

from sysperf.cgroup import parse_memory_events
from sysperf.freezer_model import ACTIVE, CACHED
from sysperf.memcg import (
    MEMCG_EVENT_KEYS,
    MemcgCharge,
    MemcgConfig,
    MemcgGroupConfig,
    MemcgMember,
    MemcgOomKill,
    MemcgSimulator,
)
from sysperf.psi import parse_psi


# ---------------------------------------------------------------------------
# 公共场景：走查 M（high 节流 + 组间隔离）与无限额基线
# ---------------------------------------------------------------------------


def _m_groups(high_kb=1_000, max_kb=0):
    return [MemcgGroupConfig("bg", high_kb=high_kb, max_kb=max_kb), MemcgGroupConfig("fg")]


def _m_members():
    return [
        MemcgMember("bg_ui", 101, "bg", 500, anon_kb=300, state=ACTIVE),
        MemcgMember("bg_worker", 102, "bg", 900, anon_kb=400, file_kb=200, state=CACHED),
        MemcgMember("fg_app", 201, "fg", 0, anon_kb=500, state=ACTIVE),
    ]


M_STEPS = [
    (0, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (1_000, [MemcgCharge(102, anon_kb=500), MemcgCharge(201, anon_kb=300)]),
    (2_000, [MemcgCharge(101, anon_kb=300), MemcgCharge(201, anon_kb=200)]),
    (3_000, [MemcgCharge(101, anon_kb=400), MemcgCharge(201, anon_kb=100)]),
    (4_000, []),
]


def _m_config():
    return MemcgConfig(zram_limit_kb=1_000, compress_ratio=2.0)


def _pool(sim):
    """台账不变量：free + Σ存活成员(anon+file) + zram_used 全程守恒。"""
    resident = sum(m.anon_kb + m.file_kb for m in sim.members if not m.killed)
    return sim.free_kb + resident + sim.zram_used_kb


# ---------------------------------------------------------------------------
# 配置 / 构造校验
# ---------------------------------------------------------------------------


def test_group_config_and_charge_validation():
    g = MemcgGroupConfig("bg")
    assert (g.high_kb, g.max_kb, g.oom_group) == (0, 0, False)
    assert MemcgGroupConfig("app", oom_group=True).oom_group is True
    MemcgCharge(101)  # 全 0 合法
    with pytest.raises(ValueError, match="组名"):
        MemcgGroupConfig("")
    with pytest.raises(ValueError, match="high_kb"):
        MemcgGroupConfig("bg", high_kb=-1)
    with pytest.raises(ValueError, match="max_kb"):
        MemcgGroupConfig("bg", max_kb=-1)
    with pytest.raises(ValueError, match="oom_group"):
        MemcgGroupConfig("bg", oom_group=1)
    with pytest.raises(ValueError, match="anon_kb"):
        MemcgCharge(101, anon_kb=-1)
    with pytest.raises(ValueError, match="file_kb"):
        MemcgCharge(101, file_kb=-1)

    cfg = MemcgConfig()
    assert (cfg.zram_limit_kb, cfg.compress_ratio, cfg.kill_adj) == (0, 2.0, 900)
    assert cfg.kill_heaviest is True
    with pytest.raises(ValueError, match="zram_limit_kb"):
        MemcgConfig(zram_limit_kb=-1)
    with pytest.raises(ValueError, match="compress_ratio"):
        MemcgConfig(compress_ratio=1.0)
    with pytest.raises(ValueError, match="compress_ratio"):
        MemcgConfig(compress_ratio=float("nan"))
    with pytest.raises(ValueError, match="kill_adj"):
        MemcgConfig(kill_adj=-1)
    with pytest.raises(ValueError, match="kill_adj"):
        MemcgConfig(kill_adj=1001)


def test_simulator_validation():
    with pytest.raises(ValueError, match="groups 不能为空"):
        MemcgSimulator([], [])
    with pytest.raises(ValueError, match="重复的组名"):
        MemcgSimulator(
            [MemcgGroupConfig("g"), MemcgGroupConfig("g")], [], free_kb=0
        )
    with pytest.raises(ValueError, match="未在 groups 中定义"):
        MemcgSimulator(
            [MemcgGroupConfig("g")],
            [MemcgMember("p", 1, "other", 900, anon_kb=10)],
            free_kb=0,
        )
    with pytest.raises(ValueError, match="重复的 pid"):
        MemcgSimulator(
            [MemcgGroupConfig("g")],
            [
                MemcgMember("a", 1, "g", 900, anon_kb=10),
                MemcgMember("b", 1, "g", 800, anon_kb=20),
            ],
            free_kb=0,
        )
    with pytest.raises(ValueError, match="账本不能为负"):
        MemcgSimulator(
            [MemcgGroupConfig("g")],
            [MemcgMember("a", 1, "g", 900, anon_kb=-1)],
            free_kb=0,
        )
    with pytest.raises(ValueError, match="未知的进程状态"):
        MemcgSimulator(
            [MemcgGroupConfig("g")],
            [MemcgMember("a", 1, "g", 900, anon_kb=10, state="zombie")],
            free_kb=0,
        )
    with pytest.raises(ValueError, match="free_kb"):
        MemcgSimulator([MemcgGroupConfig("g")], [], free_kb=-1)


# ---------------------------------------------------------------------------
# 走查 M：memory.high 节流 + 组间隔离 + 无限额基线
# ---------------------------------------------------------------------------


def test_walkthrough_m_high_throttle_and_isolation():
    sim = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    assert sim.usage_kb("bg") == 900 and sim.usage_kb("fg") == 500
    results = sim.run(M_STEPS)
    assert len(results) == 5 and len(sim.history) == 5

    # 步 1：bg 入口 1 200 > high 1 000 → 回收文件页 200（bg_worker 200→0），usage 回到 1 000
    r0 = results[0]
    assert [g.group for g in r0.groups] == ["bg", "fg"]
    bg0, fg0 = r0.groups
    assert (bg0.usage_kb, bg0.high_hit, bg0.high_throttled, bg0.max_hit) == (
        1_000,
        True,
        False,
        False,
    )
    assert (bg0.reclaimed_file_kb, bg0.swapped_kb, bg0.oom_killed) == (200, 0, None)
    assert (bg0.psi_some_avg10, bg0.psi_full_avg10) == (15.0, 0.0)
    assert (fg0.usage_kb, fg0.high_hit, fg0.reclaimed_file_kb, fg0.swapped_kb) == (
        700,
        False,
        0,
        0,
    )
    assert (fg0.psi_some_avg10, fg0.psi_full_avg10) == (0.0, 0.0)
    assert (r0.free_kb, r0.zram_used_kb) == (4_700, 0)

    # 步 2：bg 入口 1 500 → 回收文件页无（已为 0）→ 换出 500（cost 250）→ usage 1 000；PSI 连续两步 direct → full 12.0
    r1 = results[1]
    bg1, fg1 = r1.groups
    assert (bg1.usage_kb, bg1.high_hit, bg1.high_throttled) == (1_000, True, False)
    assert (bg1.reclaimed_file_kb, bg1.swapped_kb) == (0, 500)
    assert (bg1.psi_some_avg10, bg1.psi_full_avg10) == (30.0, 12.0)
    assert (fg1.usage_kb, fg1.psi_some_avg10, fg1.psi_full_avg10) == (1_000, 0.0, 0.0)
    assert (r1.free_kb, r1.zram_used_kb) == (4_150, 250)

    # 步 3：bg 入口 1 300 → 换出 300（cost 150）→ usage 1 000
    r2 = results[2]
    bg2, fg2 = r2.groups
    assert (bg2.usage_kb, bg2.high_hit, bg2.high_throttled) == (1_000, True, False)
    assert (bg2.reclaimed_file_kb, bg2.swapped_kb) == (0, 300)
    assert (bg2.psi_some_avg10, bg2.psi_full_avg10) == (45.0, 24.0)
    assert fg2.usage_kb == 1_200
    assert (r2.free_kb, r2.zram_used_kb) == (3_800, 400)

    # 步 4：bg 入口 1 400 → 只能换出 bg_worker 剩余 100（cost 50），剩 300 超额全是 active 的 bg_ui → 节流
    r3 = results[3]
    bg3, fg3 = r3.groups
    assert (bg3.usage_kb, bg3.high_hit, bg3.high_throttled, bg3.max_hit) == (
        1_300,
        True,
        True,
        False,
    )
    assert (bg3.reclaimed_file_kb, bg3.swapped_kb) == (0, 100)
    assert (bg3.psi_some_avg10, bg3.psi_full_avg10) == (60.0, 36.0)
    assert fg3.usage_kb == 1_300
    assert (r3.free_kb, r3.zram_used_kb) == (3_350, 450)

    # 步 5：空 charge → 两组都不做限额检查，PSI 按 ok 步衰减（60×0.5=30.0 / 36×0.5=18.0）
    r4 = results[4]
    bg4, fg4 = r4.groups
    assert (bg4.usage_kb, bg4.high_hit, bg4.high_throttled, bg4.max_hit) == (
        1_300,
        False,
        False,
        False,
    )
    assert (bg4.reclaimed_file_kb, bg4.swapped_kb, bg4.oom_killed) == (0, 0, None)
    assert (bg4.psi_some_avg10, bg4.psi_full_avg10) == (30.0, 18.0)
    assert (fg4.usage_kb, fg4.psi_some_avg10, fg4.psi_full_avg10) == (1_300, 0.0, 0.0)
    assert (r4.free_kb, r4.zram_used_kb) == (3_350, 450)

    # 末尾成员账本：bg_ui 1 300 anon（active 不可回收）；bg_worker 全在 zram（swapped 900 / zram_kb 450）
    bg_ui, bg_worker, fg_app = sim.members
    assert (bg_ui.anon_kb, bg_ui.file_kb, bg_ui.swapped_kb, bg_ui.zram_kb) == (
        1_300,
        0,
        0,
        0,
    )
    assert (bg_worker.anon_kb, bg_worker.file_kb) == (0, 0)
    assert (bg_worker.swapped_kb, bg_worker.zram_kb, bg_worker.killed) == (900, 450, False)
    assert (fg_app.anon_kb, fg_app.killed) == (1_300, False)

    assert sim.summary() == {
        "steps": 5,
        "free_kb": 3_350,
        "zram_used_kb": 450,
        "zram_peak_kb": 450,
        "groups": {
            "bg": {
                "usage_kb": 1_300,
                "peak_usage_kb": 1_500,
                "high_events": 4,
                "max_events": 0,
                "oom_events": 0,
                "oom_kills": 0,
                "oom_group_kills": 0,
                "throttled_steps": 1,
                "reclaimed_file_kb": 200,
                "swapped_kb": 900,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 30.0,
                "psi_full_avg10": 18.0,
                "psi_peak_some_avg10": 60.0,
                "psi_peak_full_avg10": 36.0,
                "killed_pids": [],
            },
            "fg": {
                "usage_kb": 1_300,
                "peak_usage_kb": 1_300,
                "high_events": 0,
                "max_events": 0,
                "oom_events": 0,
                "oom_kills": 0,
                "oom_group_kills": 0,
                "throttled_steps": 0,
                "reclaimed_file_kb": 0,
                "swapped_kb": 0,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 0.0,
                "psi_full_avg10": 0.0,
                "psi_peak_some_avg10": 0.0,
                "psi_peak_full_avg10": 0.0,
                "killed_pids": [],
            },
        },
    }
    # 台账不变量：初始池 5 000 + 初始常驻 1 400 = 6 400
    assert _pool(sim) == 6_400


def test_walkthrough_m_baseline_without_limits():
    """同一 charge 序列、bg 不设 high/max：不回收不换出，fg 的 usage 与有 high 时完全相同，但宿主空闲少 650。"""
    sim = MemcgSimulator(
        _m_groups(high_kb=0, max_kb=0), _m_members(), config=_m_config(), free_kb=5_000
    )
    results = sim.run(M_STEPS)
    bg_usage = [r.groups[0].usage_kb for r in results]
    fg_usage = [r.groups[1].usage_kb for r in results]
    free = [r.free_kb for r in results]
    assert bg_usage == [1_200, 1_700, 2_000, 2_400, 2_400]
    assert fg_usage == [700, 1_000, 1_200, 1_300, 1_300]
    assert free == [4_500, 3_700, 3_200, 2_700, 2_700]
    assert all(r.zram_used_kb == 0 for r in results)
    assert all(
        (g.high_hit, g.high_throttled, g.max_hit, g.oom_killed) == (False, False, False, None)
        for r in results
        for g in r.groups
    )
    summary = sim.summary()
    assert summary["free_kb"] == 2_700 and summary["zram_peak_kb"] == 0
    bg = summary["groups"]["bg"]
    assert (bg["usage_kb"], bg["peak_usage_kb"]) == (2_400, 2_400)
    assert (bg["high_events"], bg["max_events"], bg["throttled_steps"]) == (0, 0, 0)
    assert (bg["reclaimed_file_kb"], bg["swapped_kb"]) == (0, 0)
    assert (bg["psi_peak_some_avg10"], bg["psi_peak_full_avg10"]) == (0.0, 0.0)
    assert summary["groups"]["fg"]["usage_kb"] == 1_300
    assert _pool(sim) == 6_400

    # 对比有 high 的走查 M：bg 末尾 usage 1 300 vs 2 400（被钉在 max(high, 不可回收 active)），
    # 宿主 free 3 350 vs 2 700（+650 = 回收文件页 200 + 换出净释放 250+150+50），fg 不受影响
    high_sim = MemcgSimulator(
        _m_groups(), _m_members(), config=_m_config(), free_kb=5_000
    )
    high_sim.run(M_STEPS)
    assert high_sim.usage_kb("bg") == 1_300
    assert high_sim.usage_kb("fg") == sim.usage_kb("fg") == 1_300
    assert high_sim.free_kb - sim.free_kb == 650


# ---------------------------------------------------------------------------
# 走查 N：memory.max → 组内 OOM kill → 无可杀候选只记 oom
# ---------------------------------------------------------------------------


def _n_groups():
    return [MemcgGroupConfig("app", high_kb=1_000, max_kb=1_300)]


def _n_members():
    return [
        MemcgMember("app_ui", 301, "app", 300, anon_kb=400, state=ACTIVE),
        MemcgMember("app_cache", 302, "app", 900, anon_kb=400, state=CACHED),
        MemcgMember("app_service", 303, "app", 600, anon_kb=100, file_kb=100, state=CACHED),
    ]


N_STEPS = [
    (0, [MemcgCharge(303, file_kb=300)]),
    (1_000, [MemcgCharge(301, anon_kb=500)]),
    (2_000, [MemcgCharge(301, anon_kb=500)]),
    (3_000, [MemcgCharge(301, anon_kb=100)]),
    (4_000, []),
]


def _n_config():
    return MemcgConfig(zram_limit_kb=400, compress_ratio=2.0)


def test_walkthrough_n_max_oom_kill():
    sim = MemcgSimulator(_n_groups(), _n_members(), config=_n_config(), free_kb=4_000)
    results = sim.run(N_STEPS)
    assert [r.groups[0].usage_kb for r in results] == [1_000, 1_000, 1_400, 1_500, 1_500]

    # 步 1：app_service +300 file → 1 300 > high 1 000 → 回收文件页 300 → 1 000（未触顶 max 1 300）
    g0 = results[0].groups[0]
    assert (g0.high_hit, g0.high_throttled, g0.max_hit, g0.oom_killed) == (
        True,
        False,
        False,
        None,
    )
    assert (g0.reclaimed_file_kb, g0.swapped_kb) == (300, 0)
    assert (g0.psi_some_avg10, g0.psi_full_avg10) == (15.0, 0.0)
    assert (results[0].free_kb, results[0].zram_used_kb) == (4_000, 0)

    # 步 2：app_ui +500 → 1 500 > high → 文件 100 + 换出 app_cache 400（cost 200）→ 1 000
    g1 = results[1].groups[0]
    assert (g1.high_hit, g1.high_throttled, g1.max_hit, g1.oom_killed) == (
        True,
        False,
        False,
        None,
    )
    assert (g1.reclaimed_file_kb, g1.swapped_kb) == (100, 400)
    assert (g1.psi_some_avg10, g1.psi_full_avg10) == (30.0, 12.0)
    assert (results[1].free_kb, results[1].zram_used_kb) == (3_800, 200)

    # 步 3：app_ui +500 → 1 500 > high → 换出 app_service 100（cost 50）→ 1 400 仍 > high 节流；
    #       1 400 > max 1 300 → 再回收 0 → OOM：杀组内唯一 adj >= 900 的 app_cache（已无常驻页，释放 zram 200）
    g2 = results[2].groups[0]
    assert (g2.high_hit, g2.high_throttled, g2.max_hit) == (True, True, True)
    assert (g2.reclaimed_file_kb, g2.swapped_kb) == (0, 100)
    assert g2.oom_killed == MemcgOomKill(
        ts_ms=2_000,
        group="app",
        pid=302,
        name="app_cache",
        oom_score_adj=900,
        freed_kb=200,
    )
    # 观察 direct（45.0 / 24.0）后 relieve：45×0.4=18.0、24×0.4=9.6；峰值保留 45.0 / 24.0
    assert (g2.psi_some_avg10, g2.psi_full_avg10) == (18.0, 9.6)
    assert (results[2].free_kb, results[2].zram_used_kb) == (3_550, 50)

    # 步 4：app_ui +100 → 1 500；无页可回收、无 adj >= 900 的存活成员 → 只记 oom 事件不杀
    g3 = results[3].groups[0]
    assert (g3.high_hit, g3.high_throttled, g3.max_hit, g3.oom_killed) == (
        True,
        True,
        True,
        None,
    )
    assert (g3.reclaimed_file_kb, g3.swapped_kb) == (0, 0)
    assert (g3.psi_some_avg10, g3.psi_full_avg10) == (33.0, 9.6)
    assert (results[3].free_kb, results[3].zram_used_kb) == (3_450, 50)

    # 步 5：空 charge → ok 步衰减（33×0.5=16.5、9.6×0.5=4.8）
    g4 = results[4].groups[0]
    assert (g4.high_hit, g4.max_hit, g4.oom_killed) == (False, False, None)
    assert (g4.psi_some_avg10, g4.psi_full_avg10) == (16.5, 4.8)

    assert sim.summary() == {
        "steps": 5,
        "free_kb": 3_450,
        "zram_used_kb": 50,
        "zram_peak_kb": 250,
        "groups": {
            "app": {
                "usage_kb": 1_500,
                "peak_usage_kb": 1_500,
                "high_events": 4,
                "max_events": 2,
                "oom_events": 2,
                "oom_kills": 1,
                "oom_group_kills": 0,
                "throttled_steps": 2,
                "reclaimed_file_kb": 400,
                "swapped_kb": 500,
                "compress_ms": 0.0,
                "swap_cost_some": 0.0,
                "swap_in_kb": 0,
                "swap_in_ms": 0.0,
                "swap_in_cost_some": 0.0,
                "psi_some_avg10": 16.5,
                "psi_full_avg10": 4.8,
                "psi_peak_some_avg10": 45.0,
                "psi_peak_full_avg10": 24.0,
                "killed_pids": [302],
            }
        },
    }
    # 初始池 4 000 + 初始常驻 1 000 = 5 000
    assert _pool(sim) == 5_000
    assert sim.members[1].killed is True
    # 被杀进程不能再 charge
    with pytest.raises(ValueError, match="已被杀"):
        sim.step([MemcgCharge(302, anon_kb=10)], 5_000)


def test_events_and_pressure_text_roundtrip():
    sim = MemcgSimulator(_n_groups(), _n_members(), config=_n_config(), free_kb=4_000)
    sim.run(N_STEPS)
    expected_events = {
        "low": 0,
        "high": 4,
        "max": 2,
        "oom": 2,
        "oom_kill": 1,
        "oom_group_kill": 0,
    }
    assert list(sim.events("app").keys()) == list(MEMCG_EVENT_KEYS)
    assert sim.events("app") == expected_events
    text = sim.memory_events_text("app")
    assert text == (
        "low 0\nhigh 4\nmax 2\noom 2\noom_kill 1\noom_group_kill 0\n"
    )
    assert parse_memory_events(text) == expected_events
    # 未知组查询抛 KeyError
    with pytest.raises(KeyError):
        sim.events("nope")

    assert sim.group_psi("app") == (16.5, 4.8)
    assert sim.memory_pressure_text("app") == (
        "some avg10=16.50 avg60=0.00 avg300=0.00 total=0\n"
        "full avg10=4.80 avg60=0.00 avg300=0.00 total=0\n"
    )
    assert parse_psi(sim.memory_pressure_text("app")) == {
        "some": {"avg10": 16.5, "avg60": 0.0, "avg300": 0.0, "total": 0},
        "full": {"avg10": 4.8, "avg60": 0.0, "avg300": 0.0, "total": 0},
    }

    # 走查 M 跑到第 2 步：bg 的 memory.pressure 为 some 30.0 / full 12.0（fg 恒 0）
    m = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    m.run(M_STEPS[:2])
    parsed = parse_psi(m.memory_pressure_text("bg"))
    assert parsed["some"]["avg10"] == 30.0 and parsed["full"]["avg10"] == 12.0
    assert parse_psi(m.memory_pressure_text("fg")) == {
        "some": {"avg10": 0.0, "avg60": 0.0, "avg300": 0.0, "total": 0},
        "full": {"avg10": 0.0, "avg60": 0.0, "avg300": 0.0, "total": 0},
    }
    assert parse_memory_events(m.memory_events_text("bg"))["high"] == 2
    assert parse_memory_events(m.memory_events_text("fg")) == {
        key: 0 for key in MEMCG_EVENT_KEYS
    }


# ---------------------------------------------------------------------------
# 分支：只有 max 的组 / zram 容量约束 / kill_adj 与 kill_heaviest / 空 charge
# ---------------------------------------------------------------------------


def test_max_only_group_reclaims_without_high():
    sim = MemcgSimulator(
        [MemcgGroupConfig("g", max_kb=800)],
        [MemcgMember("cached", 401, "g", 900, anon_kb=600, file_kb=200, state=CACHED)],
        config=MemcgConfig(zram_limit_kb=0),
        free_kb=1_000,
    )
    r = sim.step([MemcgCharge(401, file_kb=200)], 0)
    g = r.groups[0]
    assert (g.usage_kb, g.high_hit, g.high_throttled, g.max_hit) == (800, False, False, True)
    assert (g.reclaimed_file_kb, g.swapped_kb, g.oom_killed) == (200, 0, None)
    assert (g.psi_some_avg10, g.psi_full_avg10) == (15.0, 0.0)
    assert (r.free_kb, r.zram_used_kb) == (1_000, 0)
    assert sim.events("g") == {
        "low": 0,
        "high": 0,
        "max": 1,
        "oom": 0,
        "oom_kill": 0,
        "oom_group_kill": 0,
    }


def test_no_zram_throttles_then_zram_unlocks():
    def _run(zram_limit_kb):
        sim = MemcgSimulator(
            [MemcgGroupConfig("g", high_kb=500)],
            [MemcgMember("c", 402, "g", 900, anon_kb=600, state=CACHED)],
            config=MemcgConfig(zram_limit_kb=zram_limit_kb, compress_ratio=2.0),
            free_kb=1_000,
        )
        return sim, sim.step([MemcgCharge(402, anon_kb=100)], 0)

    # zram 上限 0：组内只有匿名页可回收 → 换不出去 → 节流，usage 停在 700
    sim_a, r_a = _run(0)
    ga = r_a.groups[0]
    assert (ga.usage_kb, ga.high_hit, ga.high_throttled) == (700, True, True)
    assert (ga.reclaimed_file_kb, ga.swapped_kb) == (0, 0)
    assert (r_a.free_kb, r_a.zram_used_kb) == (900, 0)
    assert sim_a.summary()["groups"]["g"]["throttled_steps"] == 1

    # zram 上限 400（可装 800 原始页）：换出 200（cost 100）→ usage 500，不节流；free 净释放 100
    sim_b, r_b = _run(400)
    gb = r_b.groups[0]
    assert (gb.usage_kb, gb.high_hit, gb.high_throttled) == (500, True, False)
    assert (gb.reclaimed_file_kb, gb.swapped_kb) == (0, 200)
    assert (r_b.free_kb, r_b.zram_used_kb) == (1_000, 100)
    assert (gb.psi_some_avg10, gb.psi_full_avg10) == (15.0, 0.0)
    assert _pool(sim_a) == _pool(sim_b) == 1_600


def test_kill_adj_and_kill_heaviest_victim_selection():
    def _members():
        return [
            MemcgMember("ui", 501, "g", 300, anon_kb=900, state=ACTIVE),
            MemcgMember("svc", 502, "g", 500, anon_kb=200, state=CACHED),
        ]

    # 默认 kill_adj=900：svc（500）不够格、ui（300）不够格 → 只记 oom，不杀
    sim = MemcgSimulator(
        [MemcgGroupConfig("g", max_kb=1_000)],
        _members(),
        config=MemcgConfig(zram_limit_kb=0),
        free_kb=2_000,
    )
    g = sim.step([MemcgCharge(501, anon_kb=200)], 0).groups[0]
    assert (g.usage_kb, g.max_hit, g.oom_killed) == (1_300, True, None)
    assert sim.events("g")["oom"] == 1 and sim.events("g")["oom_kill"] == 0
    assert (g.psi_some_avg10, g.psi_full_avg10) == (15.0, 0.0)
    assert _pool(sim) == 2_000 + 1_100

    # kill_adj=500：svc（adj 500）够格 → 被杀，释放 anon 200；observe direct(15.0) 后 relieve → 6.0
    sim2 = MemcgSimulator(
        [MemcgGroupConfig("g", max_kb=1_000)],
        _members(),
        config=MemcgConfig(zram_limit_kb=0, kill_adj=500),
        free_kb=2_000,
    )
    g2 = sim2.step([MemcgCharge(501, anon_kb=200)], 0).groups[0]
    assert g2.oom_killed == MemcgOomKill(
        ts_ms=0, group="g", pid=502, name="svc", oom_score_adj=500, freed_kb=200
    )
    assert (g2.usage_kb, g2.psi_some_avg10, g2.psi_full_avg10) == (1_100, 6.0, 0.0)
    assert sim2.events("g")["oom"] == 1 and sim2.events("g")["oom_kill"] == 1
    assert sim2.summary()["groups"]["g"]["killed_pids"] == [502]
    assert _pool(sim2) == 3_100

    # 同 adj 两个候选：kill_heaviest=True 杀 rss 最大的 big（602，500），False 杀 pid 最小的 small（601，100）
    def _tie_sim(kill_heaviest):
        return MemcgSimulator(
            [MemcgGroupConfig("g", max_kb=500)],
            [
                MemcgMember("small", 601, "g", 900, anon_kb=100, state=CACHED),
                MemcgMember("big", 602, "g", 900, anon_kb=300, state=CACHED),
            ],
            config=MemcgConfig(zram_limit_kb=0, kill_heaviest=kill_heaviest),
            free_kb=1_000,
        )

    heavy = _tie_sim(True)
    kh = heavy.step([MemcgCharge(602, anon_kb=200)], 0).groups[0].oom_killed
    assert kh is not None and (kh.pid, kh.name, kh.freed_kb) == (602, "big", 500)
    assert heavy.events("g")["oom_kill"] == 1

    light = _tie_sim(False)
    kl = light.step([MemcgCharge(602, anon_kb=200)], 0).groups[0].oom_killed
    assert kl is not None and (kl.pid, kl.name, kl.freed_kb) == (601, "small", 100)
    assert light.events("g")["oom_kill"] == 1


def test_zero_charge_is_noop_and_unknown_pid_rejected():
    sim = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    r = sim.step([MemcgCharge(102, anon_kb=0, file_kb=0)], 0)
    bg, fg = r.groups
    assert (bg.usage_kb, bg.high_hit, bg.psi_some_avg10) == (900, False, 0.0)
    assert (fg.usage_kb, fg.high_hit) == (500, False)
    assert (r.free_kb, r.zram_used_kb) == (5_000, 0)
    assert sim.events("bg")["high"] == 0
    with pytest.raises(ValueError, match="不存在"):
        sim.step([MemcgCharge(999, anon_kb=10)], 1_000)
    # 失败的那一步不入 history
    assert len(sim.history) == 1


def test_determinism_two_runs_identical():
    sim_a = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    sim_b = MemcgSimulator(_m_groups(), _m_members(), config=_m_config(), free_kb=5_000)
    res_a = sim_a.run(M_STEPS)
    res_b = sim_b.run(M_STEPS)
    assert res_a == res_b
    assert sim_a.summary() == sim_b.summary()
    assert [(m.anon_kb, m.file_kb, m.swapped_kb, m.zram_kb, m.killed) for m in sim_a.members] == [
        (m.anon_kb, m.file_kb, m.swapped_kb, m.zram_kb, m.killed) for m in sim_b.members
    ]
