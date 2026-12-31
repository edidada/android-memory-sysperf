"""PSI（/proc/pressure/memory）内存压力的教学动态模型。

对应知识点：`knowledge/12-end-to-end-reclaim-simulation.md` 第 7 节、`knowledge/02-lmkd-psi.md`。

真实 PSI 由内核在任务因内存分配而 stall 时累计时间，并按 10s/60s/300s 指数衰减窗口给出
`some avg10`（至少一个任务被 stall 的时间占比）与 `full avg10`（所有非 idle 任务都被 stall
的时间占比），lmkd 靠监听 `/proc/pressure/memory` 的 POLLPRI 事件做 kill 决策。

本模块不复刻内核追踪算法，只保留调优/面试最关心的四条性质：
1. 分配掉到 min 水位以下（direct reclaim 步）推高 some；**连续** direct reclaim 才推高 full
   （单次同步回收只 stall 了分配线程自己，持续回收才会拖住整个系统）；
2. kswapd 步只轻微推高 some（后台回收也有少量 stall），full 按衰减系数回落；
3. 压力解除（ok 步）指数衰减，低于 `min_reported` 归零；kill 一次进程后按 `relief_factor`
   折扣释放（模拟杀掉进程腾出内存后 stall 消失、lmkd 重新布防），并重置连续 direct 计数；
4. PSI 反压（`PsiBackpressureConfig` / `PsiBackpressure`，供 `reclaim_sim` 使用）：some/full
   达到阈值就判定"该提前回收了"，与 `PsiDynamics` 的状态无关，只做阈值比较与目标水位换算；
   反压换出的**代价**（见 knowledge/12 7.9 节）可选建模：`PsiBackpressureConfig` 的
   `swap_cost_some_per_mb` 把反压换出的原始匿名页量折算成 some avg10 额外增量（经
   `PsiDynamics.add_some` 累加并按 `some_max` 封顶），`compress_ms_per_mb` 把同一批换出量
   折算成 zram 压缩 CPU 耗时（ms，累计到 `StepResult.backpressure_compress_ms`）；
   两个系数默认 0.0 = 不计代价，行为与旧版完全一致。

所有默认值都是教学取值，不是任何真机标定结果。
"""
from __future__ import annotations

from dataclasses import dataclass

from .watermark import DIRECT_RECLAIM, KSWAPD, OK


@dataclass(frozen=True)
class PsiDynamicsConfig:
    """PSI 动态模型配置（avg10 量纲：百分比 0~100）。

    - some_gain_kswapd：kswapd 步 some avg10 增量；
    - some_gain_direct：direct reclaim 步 some avg10 增量；
    - full_gain_direct：连续 direct reclaim 达到阈值后，每个 direct 步 full avg10 增量；
    - full_after_consecutive_direct：连续几个 direct reclaim 步之后 full 才开始累积；
    - decay_factor：ok 步的指数衰减系数（0 < factor < 1，越小回落越快）；
    - min_reported：衰减/折扣后低于该值直接记 0.0；
    - some_max / full_max：上限（真实 avg10 上限就是 100）；
    - relief_factor：一次 kill 之后压力折扣系数（0 < factor <= 1）。
    """

    some_gain_kswapd: float = 2.0
    some_gain_direct: float = 15.0
    full_gain_direct: float = 12.0
    full_after_consecutive_direct: int = 2
    decay_factor: float = 0.5
    min_reported: float = 0.05
    some_max: float = 100.0
    full_max: float = 100.0
    relief_factor: float = 0.4


def _validate_config(config: PsiDynamicsConfig) -> None:
    if (
        config.some_gain_kswapd < 0
        or config.some_gain_direct < 0
        or config.full_gain_direct < 0
    ):
        raise ValueError("PSI 增量不能为负")
    if config.full_after_consecutive_direct < 1:
        raise ValueError("full_after_consecutive_direct 必须 >= 1")
    if not (0.0 < config.decay_factor < 1.0):
        raise ValueError("decay_factor 必须在 (0, 1) 之间")
    if not (0.0 < config.relief_factor <= 1.0):
        raise ValueError("relief_factor 必须在 (0, 1] 之间")
    if config.min_reported < 0:
        raise ValueError("min_reported 不能为负")
    if config.some_max <= 0 or config.full_max <= 0:
        raise ValueError("some_max / full_max 必须 > 0")


class PsiDynamics:
    """按每步回收动作更新 `some avg10` / `full avg10` 的确定性状态机。

    用法：每个仿真步在拿到 `watermark.reclaim_action` 的结果后调用 `observe(action)`；
    发生 kill 后调用 `relieve()`。所有更新结果四舍五入到 3 位小数，便于确定性断言。
    """

    def __init__(self, config: PsiDynamicsConfig | None = None) -> None:
        self.config = config or PsiDynamicsConfig()
        _validate_config(self.config)
        self.some_avg10 = 0.0
        self.full_avg10 = 0.0
        self.consecutive_direct_steps = 0
        self.peak_some_avg10 = 0.0
        self.peak_full_avg10 = 0.0

    # ---------- 内部工具 ----------
    def _scale(self, value: float, factor: float) -> float:
        """按系数缩放（衰减 / 折扣）；结果低于 min_reported 记 0.0。"""
        scaled = value * factor
        if scaled < self.config.min_reported:
            return 0.0
        return round(scaled, 3)

    def _record_peak(self) -> None:
        if self.some_avg10 > self.peak_some_avg10:
            self.peak_some_avg10 = self.some_avg10
        if self.full_avg10 > self.peak_full_avg10:
            self.peak_full_avg10 = self.full_avg10

    # ---------- 状态推进 ----------
    def observe(self, action: str) -> tuple[float, float]:
        """按本步回收动作更新压力，返回更新后的 `(some_avg10, full_avg10)`。"""
        cfg = self.config
        if action == DIRECT_RECLAIM:
            self.consecutive_direct_steps += 1
            self.some_avg10 = round(
                min(cfg.some_max, self.some_avg10 + cfg.some_gain_direct), 3
            )
            if self.consecutive_direct_steps >= cfg.full_after_consecutive_direct:
                self.full_avg10 = round(
                    min(cfg.full_max, self.full_avg10 + cfg.full_gain_direct), 3
                )
        elif action == KSWAPD:
            self.consecutive_direct_steps = 0
            self.some_avg10 = round(
                min(cfg.some_max, self.some_avg10 + cfg.some_gain_kswapd), 3
            )
            self.full_avg10 = self._scale(self.full_avg10, cfg.decay_factor)
        elif action == OK:
            self.consecutive_direct_steps = 0
            self.some_avg10 = self._scale(self.some_avg10, cfg.decay_factor)
            self.full_avg10 = self._scale(self.full_avg10, cfg.decay_factor)
        else:
            raise ValueError(f"未知的回收动作: {action!r}")
        self._record_peak()
        return self.some_avg10, self.full_avg10

    def relieve(self) -> tuple[float, float]:
        """一次 kill 之后按 relief_factor 折扣释放压力，并重置连续 direct 计数。

        返回折扣后的 `(some_avg10, full_avg10)`；峰值字段保留（用于事后看"压力最高到过多少"）。
        """
        cfg = self.config
        self.some_avg10 = self._scale(self.some_avg10, cfg.relief_factor)
        self.full_avg10 = self._scale(self.full_avg10, cfg.relief_factor)
        self.consecutive_direct_steps = 0
        return self.some_avg10, self.full_avg10

    def add_some(self, delta: float) -> float:
        """外部压力源（如反压换出的压缩/回收代价）额外推高 some avg10，返回推高后的值。

        - `delta < 0` 抛 ValueError；`delta == 0.0` 直接返回当前值（不计峰值）；
        - 累加后按 `some_max` 封顶并四舍五入到 3 位小数，同步刷新 `peak_some_avg10`；
        - 不改 `full_avg10` 与 `consecutive_direct_steps`（它只是叠加的压力，不改变回收动作状态）。
        """
        if delta < 0:
            raise ValueError("some 增量不能为负")
        if delta == 0.0:
            return self.some_avg10
        self.some_avg10 = round(min(self.config.some_max, self.some_avg10 + delta), 3)
        self._record_peak()
        return self.some_avg10


@dataclass(frozen=True)
class PsiBackpressureConfig:
    """PSI 反压回收配置：some/full avg10 达到阈值时，在空闲尚未跌破 low 水位前提前回收。

    - some_threshold：some avg10 >= 该值（百分比 0~100）触发反压；
    - full_threshold：full avg10 >= 该值同样触发反压（任一满足即触发）；
    - target_margin_kb：反压回收目标 = `low_watermark_kb + target_margin_kb`——把空闲垫高到
      low 水位之上，给下一次分配留缓冲（0 表示只补到 low 水位，此时 normal 回收已完成，反压不额外动作）；
    - swap_cost_some_per_mb：反压换出代价系数（默认 0.0 = 不计代价）——反压每换出 1 MB（1024 kB）
      原始匿名页，额外把 some avg10 推高多少个百分点（经 `PsiDynamics.add_some` 叠加并封顶）；
    - compress_ms_per_mb：反压换出代价系数（默认 0.0 = 不计代价）——zram 压缩每 1 MB 原始匿名页
      的 CPU 耗时（毫秒），累计到 `StepResult.backpressure_compress_ms` 与 `summary()`。
    """

    some_threshold: float = 40.0
    full_threshold: float = 10.0
    target_margin_kb: int = 0
    swap_cost_some_per_mb: float = 0.0
    compress_ms_per_mb: float = 0.0


def validate_backpressure_config(config: PsiBackpressureConfig) -> None:
    if not (0.0 <= config.some_threshold <= 100.0):
        raise ValueError("some_threshold 必须在 [0, 100] 之间")
    if not (0.0 <= config.full_threshold <= 100.0):
        raise ValueError("full_threshold 必须在 [0, 100] 之间")
    if config.target_margin_kb < 0:
        raise ValueError("target_margin_kb 不能为负")
    # 用 `not (x >= 0.0)` 同时拦住负数与 NaN
    if not (config.swap_cost_some_per_mb >= 0.0):
        raise ValueError("swap_cost_some_per_mb 不能为负")
    if not (config.compress_ms_per_mb >= 0.0):
        raise ValueError("compress_ms_per_mb 不能为负")


class PsiBackpressure:
    """PSI 反压判定器：阈值比较 + 目标水位换算 + 换出代价折算（无状态）。"""

    def __init__(self, config: PsiBackpressureConfig | None = None) -> None:
        self.config = config or PsiBackpressureConfig()
        validate_backpressure_config(self.config)

    def triggered(self, some_avg10: float, full_avg10: float) -> bool:
        """some 或 full 任一达到阈值即认为需要提前回收。"""
        return (
            some_avg10 >= self.config.some_threshold
            or full_avg10 >= self.config.full_threshold
        )

    def target_free_kb(self, low_watermark_kb: int) -> int:
        """反压回收的目标空闲内存（kB）。"""
        return low_watermark_kb + self.config.target_margin_kb

    def swap_cost_some(self, swapped_kb: int) -> float:
        """反压换出 `swapped_kb` kB 原始匿名页带来的 some avg10 额外增量（百分点）。

        `swapped_kb <= 0` 或系数为 0 时返回 0.0；否则 `round(swapped_kb * 系数 / 1024, 3)`。
        """
        if swapped_kb <= 0 or self.config.swap_cost_some_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.config.swap_cost_some_per_mb / 1024.0, 3)

    def compress_ms(self, swapped_kb: int) -> float:
        """反压换出 `swapped_kb` kB 原始匿名页的 zram 压缩 CPU 耗时（ms）。

        `swapped_kb <= 0` 或系数为 0 时返回 0.0；否则 `round(swapped_kb * 系数 / 1024, 3)`。
        """
        if swapped_kb <= 0 or self.config.compress_ms_per_mb <= 0.0:
            return 0.0
        return round(swapped_kb * self.config.compress_ms_per_mb / 1024.0, 3)
