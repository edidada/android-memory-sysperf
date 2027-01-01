"""zram 非线性压缩 CPU 代价 → some 反馈接 PSI（knowledge/12 第 7.21 节）。

覆盖（全部手算，无外部依赖）：
- `ZramCompressModel.cost_some(compress_ms) = round(compress_ms × some_per_compress_ms, 3)`：
  compress_ms <= 0 或系数 0 → 0.0；`some_per_compress_ms` 负数 / NaN 报 `some_per_compress_ms 不能为负`；
- 走查 BD（走查 AB 单进程 c=0.5 + 默认 PSI + 系数 4.0，`steps=[(0, 0), (1_000, 0)]`）：
  步 1 换出 300（compress 2.25 → some 代价 9.0）→ `observe 2.0 + 9.0 = 11.0`；步 2 换入 100（解压 0.275）
  再换出 102（compress 0.765 → 3.06）→ `observe 13.0 + 3.06 = 16.06`；汇总 `zram_compress_ms=3.015 /
  zram_compress_cost_some=12.06 / psi_some_avg10=16.06 / psi_peak_some_avg10=16.06`，账本（swapped 402 /
  zram 202 / swap_in 100 / 25 页 / min_free 500）与系数 0 基线逐字段一致，基线 some 峰值 4.0 → 抬升 12.06；
- 走查 BE（c=1.0 全可压缩基线，系数 4.0）：步 1 换出 150（compress 0.75 → 3.0，some 5.0）→ 步 2 换入 100
  （解压 0.5）再换出 101（compress 0.505 → 2.02，some 9.02）；汇总 `zram_compress_ms=1.255 /
  zram_compress_cost_some=5.02 / psi_peak_some_avg10=9.02`；对比 BD：非线性（c=0.5 时压缩耗时与 some 代价
  都是 c=1.0 的约 2.4 倍，但换出量 402 vs 251 反而更多）；
- 走查 BF（`mem_total_kb=4_000`，系数 32.0）：步 1 `observe 2.0 + 72.0 = 74.0` ≥ `psi_critical=70.0` →
  `psi_level="critical"`、`psi_triggered=True` → 旧路径按 `psi_critical` 杀掉唯一进程（freed 800、free 1300）→
  `relieve` 后 some 29.6、峰值保留 74.0；系数 0 对照 `psi_level="none"`、不杀、free 500；
- 走查 BG（what-if 轴 `zram_compress.some_per_compress_ms` ∈ (0.0, 4.0, 16.0, 17.0, 32.0)，`mem_total_kb=4_000`）：
  `zram_compress_cost_some = [0.0, 9.0, 36.0, 38.25, 72.0]`、`psi_peak_some_avg10 = [2.0, 11.0, 38.0, 40.25, 74.0]`、
  `psi_some_avg10 = [2.0, 11.0, 38.0, 40.25, 29.6]`、`kills = [0, 0, 0, 0, 1]`（只有 32.0 触发 kill_step=1）；
- 走查 BH（反压阈值 10.0 / 余量 100 / 系数 4.0，`mem_total_kb=20_000`）：步 1 some 11.0 未达阈值；
  步 2 `observe → 13.0` 达阈值 → 反压再换出 300（free 600）→ 本步 `zram_compress_ms=3.015` → some 25.06；
  汇总 `swapped_kb=702 / zram_used_kb=402 / backpressure_steps=1 / zram_compress_cost_some=21.06 /
  psi_peak_some_avg10=25.06`；系数 0 基线反压永不触发（swapped 402 / zram 202 / some 4.0）；
- 走查 BI（线性 `swap_cost` 与非线性 `zram_compress` 两套换出代价同时启用：2.0 / 5.12 / scope=all + 系数 4.0）：
  步 1 `some 代价 0.586 + 9.0 = 11.586`、`swap_compress_ms=1.5`；步 2 `0.199 + 3.06 → 16.845`、
  `swap_compress_ms=0.51`；汇总 `swap_compress_ms=2.01 / swap_cost_some=0.785 / zram_compress_ms=3.015 /
  zram_compress_cost_some=12.06`（两套口径各自累计、add_some 叠加）；
- 校验与回归：系数 > 0 且 `psi=None` 构造报错；系数 0 + `psi=None` 与旧版一致（新键恒 0.0）；
  ok 步（无换出）不调用 add_some、峰值不变；`run_grid` 非法取值 / 缺 psi 包成 `参数组合 {...} 非法: ...`。
"""
import math

import pytest

from sysperf.freezer_model import CACHED
from sysperf.lmkd_whatif import make_config, run_grid
from sysperf.psi_dynamics import PsiBackpressureConfig, PsiDynamicsConfig
from sysperf.reclaim_sim import MemorySimulator, SimConfig, SimProcess
from sysperf.swap_cost import SwapCostConfig
from sysperf.swapin import SwapInConfig
from sysperf.zram_compress import (
    ZramCompressConfig,
    ZramCompressModel,
    validate_zram_compress_config,
)

# 典型系数（教学取值，同 7.19 节）：压缩 5.12 / 不可压缩 10.24 / 解压 5.12 / 拷贝 0.512 ms/MB
BASE = dict(
    compress_ms_per_mb=5.12,
    incompressible_ms_per_mb=10.24,
    decompress_ms_per_mb=5.12,
    copy_ms_per_mb=0.512,
)


def _zc(some_per_compress_ms: float = 0.0, **overrides) -> ZramCompressConfig:
    kwargs = dict(BASE)
    kwargs.update(overrides)
    return ZramCompressConfig(some_per_compress_ms=some_per_compress_ms, **kwargs)


def _cfg(
    some_per_compress_ms: float = 4.0,
    *,
    psi=True,
    mem_total_kb: int = 20_000,
    psi_backpressure: PsiBackpressureConfig | None = None,
    swap_cost: SwapCostConfig | None = None,
) -> SimConfig:
    """走查 BD 底座：mem 20 000（或 4 000）、low 500、min 300、zram 2 000、ratio 3.0、swap_in 预算 100。"""
    return SimConfig(
        mem_total_kb=mem_total_kb,
        low_watermark_kb=500,
        min_watermark_kb=300,
        zram_limit_kb=2_000,
        compress_ratio=3.0,
        kill_timeout_ms=1_000,
        reclaim_adj_threshold=900,
        psi=PsiDynamicsConfig() if psi else None,
        swap_total_kb=0,
        psi_backpressure=psi_backpressure,
        swap_cost=swap_cost,
        swap_in=SwapInConfig(
            page_kb=4,
            fault_kb_per_step=100,
            decompress_ms_per_mb=0.0,
            cost_some_per_mb=0.0,
        ),
        zram_compress=_zc(some_per_compress_ms),
    )


def _process(compressibility: float = 0.5) -> SimProcess:
    """走查 AB / BD 的单进程：pid 100、adj 900、anon 900、c 默认 0.5（半不可压缩）。"""
    return SimProcess(
        "com.example.mid",
        100,
        900,
        anon_kb=900,
        file_kb=0,
        state=CACHED,
        compressibility=compressibility,
    )


def _members():
    return [_process()]


TWO_STEPS = [(0, 0), (1_000, 0)]


# ---------------------------------------------------------------------------
# 1. 纯折算与校验
# ---------------------------------------------------------------------------


def test_cost_some_helper_and_validation():
    model = ZramCompressModel(_zc(some_per_compress_ms=4.0))
    # round(compress_ms × 系数, 3)：步 1 compress 2.25 → 9.0；步 2 0.765 → 3.06
    assert model.cost_some(2.25) == 9.0
    assert model.cost_some(0.765) == 3.06
    assert model.cost_some(0.505) == 2.02
    # compress_ms <= 0 或系数 0（默认）→ 0.0
    assert model.cost_some(0.0) == 0.0
    assert model.cost_some(-1.5) == 0.0
    zero = ZramCompressModel(_zc(some_per_compress_ms=0.0))
    assert zero.cost_some(2.25) == 0.0
    assert ZramCompressModel(ZramCompressConfig()).cost_some(2.25) == 0.0

    # 默认 0.0 不改变旧行为；负数 / NaN 报「不能为负」
    assert ZramCompressConfig().some_per_compress_ms == 0.0
    for bad in (-0.1, math.nan):
        with pytest.raises(ValueError, match="some_per_compress_ms 不能为负"):
            validate_zram_compress_config(ZramCompressConfig(some_per_compress_ms=bad))
    with pytest.raises(ValueError, match="some_per_compress_ms 不能为负"):
        ZramCompressModel(ZramCompressConfig(some_per_compress_ms=-1.0))


# ---------------------------------------------------------------------------
# 2. 走查 BD：单进程 c=0.5，压缩 CPU 抬升 some（对照系数 0 基线）
# ---------------------------------------------------------------------------


def test_walkthrough_bd_feedback_raises_some():
    sim = MemorySimulator(_cfg(4.0), [_process()], free_kb=400)
    r1 = sim.step(0, 0)
    # 步 1：kswapd 换出 300（zram 200、free 500、compress 2.25）→ observe some 2.0 → +9.0 = 11.0
    assert r1.action == "kswapd"
    assert (r1.swapped_kb, r1.zram_used_kb, r1.free_kb) == (300, 200, 500)
    assert r1.zram_compress_ms == 2.25
    assert r1.zram_compress_cost_some == 9.0
    assert r1.psi_some_avg10 == 11.0
    assert r1.psi_full_avg10 == 0.0
    assert r1.psi_level == "medium"
    assert r1.psi_triggered is False
    assert r1.kills == ()

    r2 = sim.step(0, 1_000)
    # 步 2：换入 100（c 66、free 466、解压 0.275）→ 再换出 102（compress 0.765、free 500）
    # → observe 11.0 + 2.0 = 13.0 → +3.06 = 16.06
    assert r2.swap_in_kb == 100
    assert r2.swap_in_pages == 25
    assert r2.zram_decompress_ms == 0.275
    assert r2.action == "kswapd"
    assert (r2.swapped_kb, r2.zram_used_kb, r2.free_kb) == (102, 202, 500)
    assert r2.zram_compress_ms == 0.765
    assert r2.zram_compress_cost_some == 3.06
    assert r2.psi_some_avg10 == 16.06
    assert r2.psi_full_avg10 == 0.0
    assert r2.psi_level == "medium"
    assert r2.kills == ()

    summary = sim.summary()
    assert summary["zram_compress_ms"] == 3.015
    assert summary["zram_compress_cost_some"] == 12.06
    assert summary["psi_some_avg10"] == 16.06
    assert summary["psi_peak_some_avg10"] == 16.06
    assert summary["psi_full_avg10"] == 0.0
    assert summary["psi_peak_full_avg10"] == 0.0
    assert summary["swapped_kb"] == 402
    assert summary["zram_used_kb"] == 202
    assert summary["zram_peak_kb"] == 202
    assert summary["swap_in_kb"] == 100
    assert summary["swap_in_pages"] == 25
    assert summary["min_free_kb"] == 500
    assert summary["kswapd_steps"] == 2
    assert summary["kills"] == 0

    # 系数 0 基线：账本逐字段一致，只有 PSI 不同（some 2.0 → 4.0，峰值 4.0）
    base = MemorySimulator(_cfg(0.0), [_process()], free_kb=400)
    b1 = base.step(0, 0)
    b2 = base.step(0, 1_000)
    assert (b1.zram_compress_cost_some, b1.psi_some_avg10) == (0.0, 2.0)
    assert (b2.zram_compress_cost_some, b2.psi_some_avg10) == (0.0, 4.0)
    bsum = base.summary()
    assert bsum["zram_compress_ms"] == 3.015
    assert bsum["zram_compress_cost_some"] == 0.0
    assert bsum["psi_peak_some_avg10"] == 4.0
    for key in ("swapped_kb", "zram_used_kb", "zram_peak_kb", "swap_in_kb", "swap_in_pages", "min_free_kb", "kills"):
        assert summary[key] == bsum[key], key
    # 峰值抬升量 = 累计代价（代价叠加在当步 some 上并刷新峰值，最后一步即峰值）
    assert round(summary["psi_peak_some_avg10"] - bsum["psi_peak_some_avg10"], 3) == summary["zram_compress_cost_some"]


# ---------------------------------------------------------------------------
# 3. 走查 BE：c=1.0 全可压缩基线（非线性：同样的换出量，c=0.5 的代价约 2.4 倍）
# ---------------------------------------------------------------------------


def test_walkthrough_be_compressible_baseline_is_cheaper():
    sim = MemorySimulator(_cfg(4.0), [_process(1.0)], free_kb=400)
    r1 = sim.step(0, 0)
    # 步 1：r_eff=3.0、x=150、cost=50、free=500、compress=150×0.005=0.75 → some 2.0 + 3.0 = 5.0
    assert (r1.swapped_kb, r1.zram_used_kb, r1.free_kb) == (150, 50, 500)
    assert r1.zram_compress_ms == 0.75
    assert r1.zram_compress_cost_some == 3.0
    assert r1.psi_some_avg10 == 5.0
    assert r1.psi_level == "medium"

    r2 = sim.step(0, 1_000)
    # 步 2：换入 100（c 33、free 433、解压 0.5）→ 再换出 101（compress 0.505、free 501）
    # → observe 7.0 → +2.02 = 9.02
    assert (r2.swap_in_kb, r2.zram_decompress_ms, r2.zram_compress_ms) == (100, 0.5, 0.505)
    assert (r2.swapped_kb, r2.zram_used_kb, r2.free_kb) == (101, 50, 501)
    assert r2.zram_compress_cost_some == 2.02
    assert r2.psi_some_avg10 == 9.02
    assert r2.psi_level == "medium"
    assert r2.kills == ()

    summary = sim.summary()
    assert summary["zram_compress_ms"] == 1.255
    assert summary["zram_compress_cost_some"] == 5.02
    assert summary["psi_some_avg10"] == 9.02
    assert summary["psi_peak_some_avg10"] == 9.02
    assert summary["swapped_kb"] == 251
    assert summary["zram_used_kb"] == 50
    assert summary["swap_in_kb"] == 100
    assert summary["min_free_kb"] == 500
    assert summary["kills"] == 0

    # 非线性：c=0.5（走查 BD）的压缩耗时与 some 代价都是 c=1.0 的约 2.4 倍，换出量 402 vs 251 反而更多
    mid = MemorySimulator(_cfg(4.0), [_process(0.5)], free_kb=400)
    mid.run(TWO_STEPS)
    msum = mid.summary()
    assert msum["zram_compress_ms"] == 3.015
    assert msum["zram_compress_cost_some"] == 12.06
    assert msum["psi_peak_some_avg10"] == 16.06
    assert msum["zram_compress_cost_some"] / summary["zram_compress_cost_some"] == pytest.approx(2.4, rel=0.01)
    assert msum["zram_compress_ms"] / summary["zram_compress_ms"] == pytest.approx(2.4, rel=0.01)
    assert msum["swapped_kb"] - summary["swapped_kb"] == 151


# ---------------------------------------------------------------------------
# 4. 走查 BF：some 抬过 psi_critical → 旧路径触发 psi_critical kill（对照系数 0）
# ---------------------------------------------------------------------------


def test_walkthrough_bf_escalation_triggers_psi_kill():
    # mem_total 4 000：free 500 时比例 0.125 > 0.10，压力等级只由 PSI some 决定
    sim = MemorySimulator(_cfg(32.0, mem_total_kb=4_000), [_process()], free_kb=400)
    r1 = sim.step(0, 0)
    # observe 2.0 → +2.25×32=72.0 → some 74.0 ≥ psi_critical 70 → CRITICAL → 杀唯一进程
    # （换出后 anon 600 + zram 200 = freed 800 → free 1300）→ relieve some 74.0×0.4 = 29.6
    assert r1.action == "kswapd"
    assert (r1.swapped_kb, r1.zram_used_kb) == (300, 0)
    assert r1.zram_compress_ms == 2.25
    assert r1.zram_compress_cost_some == 72.0
    assert r1.psi_level == "critical"
    assert r1.psi_triggered is True
    assert r1.psi_some_avg10 == 29.6
    assert r1.psi_full_avg10 == 0.0
    assert r1.free_kb == 1_300
    assert len(r1.kills) == 1
    kill = r1.kills[0]
    assert (kill.ts_ms, kill.pid, kill.name) == (0, 100, "com.example.mid")
    assert (kill.oom_score_adj, kill.freed_kb, kill.reason) == (900, 800, "psi_critical")

    summary = sim.summary()
    assert summary["kills"] == 1
    assert summary["psi_kills"] == 1
    assert summary["psi_triggered_steps"] == 1
    assert summary["psi_peak_some_avg10"] == 74.0  # 峰值保留（kill 后的 relieve 不清峰值）
    assert summary["psi_some_avg10"] == 29.6
    assert summary["zram_compress_cost_some"] == 72.0
    assert summary["zram_compress_ms"] == 2.25
    assert summary["zram_used_kb"] == 0
    assert summary["swapped_kb"] == 300
    assert summary["min_free_kb"] == 1_300
    assert summary["killed_names"] == ["com.example.mid"]

    # 系数 0 基线：some 2.0 < psi_low 10.0、比例 0.125 > 0.10 → 等级 none，不触发、不杀
    base = MemorySimulator(_cfg(0.0, mem_total_kb=4_000), [_process()], free_kb=400)
    b1 = base.step(0, 0)
    assert b1.psi_some_avg10 == 2.0
    assert b1.psi_level == "none"
    assert b1.psi_triggered is False
    assert b1.kills == ()
    assert b1.free_kb == 500
    assert b1.zram_compress_cost_some == 0.0
    bsum = base.summary()
    assert bsum["kills"] == 0
    assert bsum["psi_peak_some_avg10"] == 2.0
    assert bsum["zram_used_kb"] == 200


# ---------------------------------------------------------------------------
# 5. 走查 BG：what-if 轴 zram_compress.some_per_compress_ms 的等级升级表
# ---------------------------------------------------------------------------


def test_walkthrough_bg_what_if_axis_escalation():
    base = _cfg(0.0, mem_total_kb=4_000)
    grid = run_grid(
        base,
        _members,
        [(0, 0)],
        {"zram_compress.some_per_compress_ms": (0.0, 4.0, 16.0, 17.0, 32.0)},
        free_kb=400,
    )
    assert grid.axis_names == ("zram_compress.some_per_compress_ms",)
    assert len(grid) == 5
    # 账本与代价无关：5 点都换出 300、占 200 zram、compress 2.25
    assert grid.values("swapped_kb") == [300] * 5
    # k=32 触发 psi_critical kill：进程被杀、zram 清空（前 4 点仍占 200）
    assert grid.values("zram_used_kb") == [200, 200, 200, 200, 0]
    assert grid.values("zram_compress_ms") == [2.25] * 5
    assert grid.values("zram_compress_cost_some") == [0.0, 9.0, 36.0, 38.25, 72.0]
    # 2.0 + 代价：2.0 / 11.0（LOW）/ 38.0（LOW）/ 40.25（MEDIUM）/ 74.0（CRITICAL → kill → relieve 29.6）
    assert grid.values("psi_peak_some_avg10") == [2.0, 11.0, 38.0, 40.25, 74.0]
    assert grid.values("psi_some_avg10") == [2.0, 11.0, 38.0, 40.25, 29.6]
    assert grid.values("kills") == [0, 0, 0, 0, 1]
    assert [p.kill_steps for p in grid.points] == [(), (), (), (), (1,)]
    # 32.0 那一点杀完进程后 zram 清空、空闲 1300
    assert grid.values("zram_used_kb")[4] == 0
    assert grid.values("min_free_kb") == [500, 500, 500, 500, 1_300]
    # 主效应：单轴 marginal 就是逐点取值
    assert grid.marginal("zram_compress.some_per_compress_ms", "zram_compress_cost_some") == {
        0.0: 0.0,
        4.0: 9.0,
        16.0: 36.0,
        17.0: 38.25,
        32.0: 72.0,
    }
    # make_config 只改 some_per_compress_ms，base 不变
    new = make_config(base, {"zram_compress.some_per_compress_ms": 17.0})
    assert new.zram_compress.some_per_compress_ms == 17.0
    assert new.zram_compress.compress_ms_per_mb == 5.12
    assert new.zram_compress.incompressible_ms_per_mb == 10.24
    assert base.zram_compress.some_per_compress_ms == 0.0


# ---------------------------------------------------------------------------
# 6. 走查 BH：反馈把下一步推过反压阈值 → 反压多换出 300（对照系数 0）
# ---------------------------------------------------------------------------


def test_walkthrough_bh_backpressure_feedback_loop():
    bp = PsiBackpressureConfig(some_threshold=10.0, full_threshold=100.0, target_margin_kb=100)
    sim = MemorySimulator(_cfg(4.0, psi_backpressure=bp), [_process()], free_kb=400)
    r1 = sim.step(0, 0)
    # 步 1：observe 2.0 < 10.0 不反压；+9.0 = 11.0
    assert r1.backpressure is False
    assert r1.psi_some_avg10 == 11.0
    assert r1.zram_compress_cost_some == 9.0

    r2 = sim.step(0, 1_000)
    # 步 2：换入 100 → free 466；kswapd 换出 102 → free 500；observe → 13.0 ≥ 10.0 → 反压
    # 目标 free 600：再换出 300（free 600、zram 402）→ 本步 compress 0.765 + 2.25 = 3.015
    # → 反馈 3.015×4 = 12.06 → some 13.0 + 12.06 = 25.06
    assert r2.swap_in_kb == 100
    assert r2.zram_decompress_ms == 0.275
    assert r2.action == "kswapd"
    assert r2.backpressure is True
    assert r2.backpressure_file_kb == 0
    assert r2.backpressure_swapped_kb == 300
    assert r2.backpressure_compress_ms == 0.0  # 线性反压系数未设，反压耗时只记在非线性口径
    assert r2.swapped_kb == 402
    assert r2.zram_used_kb == 402
    assert r2.free_kb == 600
    assert r2.zram_compress_ms == 3.015
    assert r2.zram_compress_cost_some == 12.06
    assert r2.psi_some_avg10 == 25.06
    assert r2.psi_full_avg10 == 0.0
    assert r2.kills == ()

    summary = sim.summary()
    assert summary["swapped_kb"] == 702
    assert summary["zram_used_kb"] == 402
    assert summary["zram_peak_kb"] == 402
    assert summary["backpressure_steps"] == 1
    assert summary["backpressure_swapped_kb"] == 300
    assert summary["backpressure_compress_ms"] == 0.0
    assert summary["swap_compress_ms"] == 0.0
    assert summary["swap_cost_some"] == 0.0
    assert summary["zram_compress_ms"] == 5.265
    assert summary["zram_compress_cost_some"] == 21.06
    assert summary["psi_some_avg10"] == 25.06
    assert summary["psi_peak_some_avg10"] == 25.06
    assert summary["swap_in_kb"] == 100
    assert summary["swap_in_pages"] == 25
    assert summary["min_free_kb"] == 500  # 步 1 末 free 500 低于步 2 末 600，全步最小值仍是 500
    assert summary["kswapd_steps"] == 2
    assert summary["kills"] == 0

    # 系数 0 基线：some 只到 4.0，反压阈值 10.0 永不触发 → 少换出 300、zram 峰值 202
    base = MemorySimulator(_cfg(0.0, psi_backpressure=bp), [_process()], free_kb=400)
    b1 = base.step(0, 0)
    b2 = base.step(0, 1_000)
    assert (b1.backpressure, b2.backpressure) == (False, False)
    assert (b1.psi_some_avg10, b2.psi_some_avg10) == (2.0, 4.0)
    bsum = base.summary()
    assert bsum["swapped_kb"] == 402
    assert bsum["zram_used_kb"] == 202
    assert bsum["backpressure_steps"] == 0
    assert bsum["zram_compress_ms"] == 3.015
    assert bsum["zram_compress_cost_some"] == 0.0
    assert bsum["psi_peak_some_avg10"] == 4.0
    assert bsum["min_free_kb"] == 500
    assert summary["swapped_kb"] - bsum["swapped_kb"] == 300


# ---------------------------------------------------------------------------
# 7. 走查 BI：线性 swap_cost 与非线性 zram 反馈两套口径叠加
# ---------------------------------------------------------------------------


def test_walkthrough_bi_linear_plus_nonlinear_cost():
    sc = SwapCostConfig(swap_cost_some_per_mb=2.0, compress_ms_per_mb=5.12, scope="all")
    sim = MemorySimulator(_cfg(4.0, swap_cost=sc), [_process()], free_kb=400)
    r1 = sim.step(0, 0)
    # 步 1：线性 300 kB → some 代价 round(300×2/1024, 3)=0.586、耗时 1.5；非线性 2.25 → 9.0
    # some：observe 2.0 → +0.586 = 2.586 → +9.0 = 11.586
    assert r1.swap_compress_ms == 1.5
    assert r1.backpressure_compress_ms == 0.0
    assert r1.swap_cost_some == 0.586
    assert r1.zram_compress_ms == 2.25
    assert r1.zram_compress_cost_some == 9.0
    assert r1.psi_some_avg10 == 11.586
    assert r1.psi_level == "medium"
    assert r1.kills == ()

    r2 = sim.step(0, 1_000)
    # 步 2：线性 102 kB → 0.199 / 0.51；非线性 0.765 → 3.06
    # some：observe 13.586 → +0.199 = 13.785 → +3.06 = 16.845
    assert r2.swap_compress_ms == 0.51
    assert r2.swap_cost_some == 0.199
    assert r2.zram_compress_ms == 0.765
    assert r2.zram_compress_cost_some == 3.06
    assert r2.psi_some_avg10 == 16.845
    assert r2.psi_level == "medium"
    assert r2.kills == ()

    summary = sim.summary()
    assert summary["swap_compress_ms"] == 2.01
    assert summary["swap_cost_some"] == 0.785
    assert summary["zram_compress_ms"] == 3.015
    assert summary["zram_compress_cost_some"] == 12.06
    assert summary["psi_some_avg10"] == 16.845
    assert summary["psi_peak_some_avg10"] == 16.845
    assert summary["swapped_kb"] == 402
    assert summary["zram_used_kb"] == 202
    assert summary["kills"] == 0

    # 两套口径互不覆盖：非线性压缩耗时（3.015）比线性同系数（5.12 ms/MB）口径的 2.01 更贵
    assert summary["zram_compress_ms"] > summary["swap_compress_ms"]
    # 只开线性 swap_cost（系数 4.0 → zram 系数 0）：some 只含线性代价
    only_linear = MemorySimulator(_cfg(0.0, swap_cost=sc), [_process()], free_kb=400)
    only_linear.run(TWO_STEPS)
    lsum = only_linear.summary()
    assert lsum["swap_cost_some"] == 0.785
    assert lsum["zram_compress_cost_some"] == 0.0
    assert lsum["psi_peak_some_avg10"] == 4.0 + 0.785


# ---------------------------------------------------------------------------
# 8. 校验与回归：psi 前提、系数 0 等价旧版、ok 步不刷峰值、run_grid 报错包装
# ---------------------------------------------------------------------------


def test_feedback_requires_psi_and_zero_coefficient_regression():
    # 系数 > 0 且未启用 psi → 构造报错
    with pytest.raises(
        ValueError,
        match="zram_compress.some_per_compress_ms > 0 需要同时启用 psi（压缩代价的 some 增量经 PsiDynamics.add_some 叠加）",
    ):
        MemorySimulator(_cfg(4.0, psi=False), [_process()], free_kb=400)

    # 系数 0 + 未启用 psi → 合法，新键恒 0.0，账本与 7.19 走查 AB 一致
    legacy = MemorySimulator(_cfg(0.0, psi=False), [_process()], free_kb=400)
    l1 = legacy.step(0, 0)
    l2 = legacy.step(0, 1_000)
    assert l1.zram_compress_cost_some == 0.0 and l2.zram_compress_cost_some == 0.0
    assert legacy.summary()["zram_compress_cost_some"] == 0.0
    assert legacy.summary()["zram_compress_ms"] == 3.015
    assert legacy.summary()["swapped_kb"] == 402

    # 开了 psi + 系数 4.0，但本步 free ≥ low（ok 步、没有换出）→ 不调用 add_some，some 与峰值都不动
    idle = MemorySimulator(_cfg(4.0), [_process()], free_kb=600)
    r = idle.step(0, 0)
    assert r.action == "ok"
    assert r.swapped_kb == 0
    assert r.zram_compress_ms == 0.0
    assert r.zram_compress_cost_some == 0.0
    assert r.psi_some_avg10 == 0.0
    s = idle.summary()
    assert s["zram_compress_cost_some"] == 0.0
    assert s["psi_peak_some_avg10"] == 0.0

    # run_grid：非法取值 / 缺 psi 都被包成「参数组合 {...} 非法: ...」，__cause__ 保留原始 ValueError
    with pytest.raises(ValueError) as ei:
        run_grid(
            _cfg(0.0, mem_total_kb=4_000),
            _members,
            [(0, 0)],
            {"zram_compress.some_per_compress_ms": (-1.0,)},
            free_kb=400,
        )
    assert "参数组合 {zram_compress.some_per_compress_ms=-1.0} 非法: some_per_compress_ms 不能为负" in str(ei.value)
    assert isinstance(ei.value.__cause__, ValueError)

    with pytest.raises(ValueError) as ei:
        run_grid(
            _cfg(0.0, psi=False),
            _members,
            [(0, 0)],
            {"zram_compress.some_per_compress_ms": (4.0,)},
            free_kb=400,
        )
    msg = str(ei.value)
    assert msg.startswith("参数组合 {zram_compress.some_per_compress_ms=4.0} 非法: ")
    assert "zram_compress.some_per_compress_ms > 0 需要同时启用 psi" in msg
