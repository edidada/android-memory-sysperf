"""zram 非线性压缩/解压耗时模型 + 按代价选换出对象：knowledge/12 7.19 节。

7.10 / 7.13 节的换出 / 换入耗时都是**线性系数**：`SwapCostConfig.compress_ms_per_mb`、
`SwapInConfig.decompress_ms_per_mb` 对每 MB 原始页一视同仁，`_swap_out` 也按全局
`SimConfig.compress_ratio` 折算压缩后占用、按 `(-oom_score_adj, pid)` 顺序选换出对象。
真实 zram（lz4 / lz4hc / zstd）里不同进程的页可压缩性差别很大：

- 可压缩页按全局压缩比 R 压到 1/R，压缩耗时按 `compress_ms_per_mb`；
- 不可压缩页（高熵数据）要完整跑一遍压缩算法才会被判为不可压缩，耗时更高
  （`incompressible_ms_per_mb`），之后按原样存储（1:1）——**CPU 花了，内存没省**；
- 换入时：可压缩块要解压（`decompress_ms_per_mb`），不可压缩页原样拷贝
  （`copy_ms_per_mb`，远低于解压）。

模型：每个进程有一个可压缩页比例 `SimProcess.compressibility` c ∈ (0, 1]（默认 1.0 =
全部可压缩，与全局 `compress_ratio` 同口径）。

- 有效压缩比：`effective_ratio(R, c) = R / (R − c·(R − 1))`——换出 x kB 压缩后占
  `c·x/R + (1−c)·x`，所以等效比从 R（c = 1）单调降到 1（c → 0：不可压缩、不省内存）。
  账本沿用「换出 x 净释放 `x − int(x / r_eff)`」，只是 `r_eff` 按进程取；
- 压缩耗时：`compress_ms(x, c) = round((c·x·b + (1−c)·x·h) / 1024, 3)`
  （b = compress_ms_per_mb，h = incompressible_ms_per_mb；`x <= 0` 或两系数 0 → 0.0）；
- 解压耗时：`decompress_ms(x, c) = round((c·x·d + (1−c)·x·k) / 1024, 3)`
  （d = decompress_ms_per_mb，k = copy_ms_per_mb）；
- 每净释放 kB 的压缩代价（连续近似，`order="cost"` 的排序键）：
  `cost_per_freed_kb(R, c) = round((c·b + (1−c)·h) / (1024·c·(1 − 1/R)), 6)`
  = `round((b + ((1−c)/c)·h) / (1024·(1 − 1/R)), 6)`——关于 c 的双曲函数（**非线性**）：
  c 从 1 减到 0.5 时每净释放 kB 的代价不是 ×2，而是 `(b + h) / b` 倍（b = 5.12、h = 10.24
  时是 3 倍，c = 0.25 时是 7 倍）——不可压缩页既多花压缩 CPU 又不释放内存，双重惩罚；
- 换出候选排序（`ZramCompressConfig.order`）：
  - `"adj"`（默认）：沿用 `(-oom_score_adj, pid)`，与旧版逐字段一致；
  - `"cost"`：按 `cost_per_freed_kb(R, c)` 升序（越便宜越先换出，优先换「便宜地腾出内存」的
    进程），同价按 `(-oom_score_adj, pid)` 保证确定性；所有进程 compressibility 相同时
    与 `"adj"` 等价（回退）。
- 压缩 CPU 对 PSI 的反馈（7.21 节，`ZramCompressConfig.some_per_compress_ms`，默认 0.0 = 不计）：
  `cost_some(compress_ms) = round(compress_ms × 系数, 3)`——把本步已经算出的非线性压缩耗时
  （含反压换出，按进程可压缩性 c 折算）折成 some avg10 增量（百分点），由 `reclaim_sim` 经
  `PsiDynamics.add_some` 叠加并刷新峰值（进 `StepResult.zram_compress_cost_some` 与
  `summary()["zram_compress_cost_some"]`）。因为 `compress_ms` 本身关于 c 非线性（c 减半 ×2.4），
  所以同样是「换出 300 kB」，不可压缩页多的进程把 some 抬得更高——这就是「压缩 CPU 也是压力源」；
  系数 > 0 时必须同时启用 `SimConfig.psi`，否则 `MemorySimulator` 构造时报 ValueError。

接入方式见 `reclaim_sim.SimConfig.zram_compress`：设置后 `_swap_out` / `_swap_in` /
`_swap_in_by_heat` 按进程的有效压缩比记账，并把压缩耗时记到 `StepResult.zram_compress_ms`、
解压耗时记到 `StepResult.zram_decompress_ms`；不设置时与旧版逐字段一致。
所有默认值都是教学取值，不是真机标定。
"""
from __future__ import annotations

from dataclasses import dataclass

# 换出候选排序
ORDER_ADJ = "adj"  # 沿用 (-oom_score_adj, pid)
ORDER_COST = "cost"  # 按每净释放 kB 的压缩代价升序（同价 (-oom_score_adj, pid)）
ORDERS = (ORDER_ADJ, ORDER_COST)

# 耗时 / 代价系数名字（校验循环用；7.21 起末尾追加 some_per_compress_ms）
_COST_FIELDS = (
    "compress_ms_per_mb",
    "incompressible_ms_per_mb",
    "decompress_ms_per_mb",
    "copy_ms_per_mb",
    "some_per_compress_ms",
)


@dataclass(frozen=True)
class ZramCompressConfig:
    """zram 非线性压缩 / 解压耗时配置（教学默认 0.0 = 不计耗时；order 默认 "adj" 与旧版一致）。

    - compress_ms_per_mb：可压缩页（比例 c）每 MB 原始页的压缩耗时（ms）；
    - incompressible_ms_per_mb：不可压缩页（比例 1 − c）尝试压缩每 MB 原始页的耗时（ms，
      通常高于可压缩页：完整跑一遍算法却判为不可压缩，随后按原样 1:1 存储）；
    - decompress_ms_per_mb：可压缩页换入时每 MB 原始页的解压耗时（ms）；
    - copy_ms_per_mb：不可压缩页换入时每 MB 原始页的拷贝耗时（ms，通常远低于解压）；
    - order：换出候选排序，`"adj"`（默认，`(-adj, pid)`）或 `"cost"`（按每净释放 kB 的
      压缩代价升序，同价 `(-adj, pid)`）；
    - some_per_compress_ms：压缩 CPU 对 PSI 的反馈系数（7.21，默认 0.0 = 不反馈）——每 1 ms
      非线性压缩耗时（`ZramCompressModel.compress_ms` 合计，含反压换出）额外把 some avg10
      推高多少个百分点（经 `PsiDynamics.add_some` 叠加；> 0 时要求 `SimConfig.psi` 已启用）。
    """

    compress_ms_per_mb: float = 0.0
    incompressible_ms_per_mb: float = 0.0
    decompress_ms_per_mb: float = 0.0
    copy_ms_per_mb: float = 0.0
    order: str = ORDER_ADJ
    some_per_compress_ms: float = 0.0


def validate_zram_compress_config(config: ZramCompressConfig) -> None:
    """校验非线性压缩配置：order 合法、五个系数非负且非 NaN（`not (x >= 0.0)` 同时拦住负数与 NaN）。"""
    if config.order not in ORDERS:
        raise ValueError("order 必须是 'adj' 或 'cost' 之一")
    for name in _COST_FIELDS:
        if not (getattr(config, name) >= 0.0):
            raise ValueError(f"{name} 不能为负")


def validate_compressibility(value: float) -> None:
    """校验可压缩页比例 c ∈ (0, 1]（`not (c > 0 and c <= 1)` 同时拦住 0、负数、>1 与 NaN）。"""
    if not (value > 0.0 and value <= 1.0):
        raise ValueError("compressibility 必须在 (0, 1] 内")


class ZramCompressModel:
    """非线性压缩 / 解压耗时与按代价排序的折算器（无状态）。

    有效压缩比由调用方传入全局压缩比 `base_ratio`（= `SimConfig.compress_ratio`）与
    进程的 `compressibility`；其余方法只依赖本配置的四个系数。
    """

    def __init__(self, config: ZramCompressConfig | None = None) -> None:
        self.config = config or ZramCompressConfig()
        validate_zram_compress_config(self.config)

    @property
    def order(self) -> str:
        return self.config.order

    def effective_ratio(self, base_ratio: float, compressibility: float) -> float:
        """可压缩页比例 c 下的等效压缩比 `R / (R − c·(R − 1))`：c = 1 时恰好等于 R，c → 0 时趋于 1。"""
        return base_ratio / (base_ratio - compressibility * (base_ratio - 1.0))

    def compress_ms(self, kb: int, compressibility: float) -> float:
        """换出 `kb` kB 原始匿名页的压缩耗时（ms）：`round((c·kb·b + (1−c)·kb·h) / 1024, 3)`。

        `kb <= 0` 或两系数都为 0 时返回 0.0。
        """
        if kb <= 0:
            return 0.0
        b = self.config.compress_ms_per_mb
        h = self.config.incompressible_ms_per_mb
        if b <= 0.0 and h <= 0.0:
            return 0.0
        return round(
            (compressibility * kb * b + (1.0 - compressibility) * kb * h) / 1024.0,
            3,
        )

    def decompress_ms(self, kb: int, compressibility: float) -> float:
        """换入 `kb` kB 原始匿名页的解压 + 拷贝耗时（ms）：`round((c·kb·d + (1−c)·kb·k) / 1024, 3)`。

        `kb <= 0` 或两系数都为 0 时返回 0.0。
        """
        if kb <= 0:
            return 0.0
        d = self.config.decompress_ms_per_mb
        k = self.config.copy_ms_per_mb
        if d <= 0.0 and k <= 0.0:
            return 0.0
        return round(
            (compressibility * kb * d + (1.0 - compressibility) * kb * k) / 1024.0,
            3,
        )

    def cost_some(self, compress_ms: float) -> float:
        """把本步的非线性压缩耗时 `compress_ms`（ms）折算成 some avg10 增量（百分点，7.21）。

        `cost_some = round(compress_ms × some_per_compress_ms, 3)`；`compress_ms <= 0` 或
        系数 `some_per_compress_ms <= 0`（默认）时返回 0.0（不计代价、不调用 `add_some`）。
        因为入参 `compress_ms` 本身就是按进程可压缩性 c 非线性折算出来的（见 `compress_ms`），
        这里再乘一个系数，所以同一换出量下不可压缩页越多，抬升的 some 越高。
        """
        k = self.config.some_per_compress_ms
        if compress_ms <= 0.0 or k <= 0.0:
            return 0.0
        return round(compress_ms * k, 3)

    def cost_per_freed_kb(self, base_ratio: float, compressibility: float) -> float:
        """每净释放 1 kB 的压缩代价（ms，连续近似，round 6，不含 `int()` 截断）。

        `(c·b + (1−c)·h) / (1024·c·(1 − 1/R))` = `(b + ((1−c)/c)·h) / (1024·(1 − 1/R))`：
        关于 c 的双曲函数（非线性）；两系数都为 0 时为 0.0（所有进程同价，排序回退 adj）。
        """
        b = self.config.compress_ms_per_mb
        h = self.config.incompressible_ms_per_mb
        if b <= 0.0 and h <= 0.0:
            return 0.0
        c = compressibility
        return round(
            (c * b + (1.0 - c) * h) / (1024.0 * c * (1.0 - 1.0 / base_ratio)),
            6,
        )
