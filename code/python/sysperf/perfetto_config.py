"""生成内存场景 perfetto 抓取配置草稿（pbtxt）。"""
from __future__ import annotations

from typing import Iterable, List, Optional

DEFAULT_DATA_SOURCES = ("linux.ftrace", "linux.sys_stats", "linux.proc_stats")


def build_trace_config(
    duration_ms: int = 10_000,
    buffer_size_kb: int = 32 * 1024,
    data_sources: Optional[Iterable[str]] = None,
) -> str:
    """生成最小可用的 TraceConfig 文本。

    参数非法（duration/buffer <= 0 或 data_sources 为空）时抛 ValueError。
    注意：这只是配置草稿，实际抓取前应按 perfetto 文档补充每个数据源的详细配置。
    每个 data_sources 项都写入 target_buffer: 0，指向唯一的 buffer（缺省 target_buffer
    时 perfetto 不会把该数据源写入 buffer，抓出来是空 trace）。
    """
    if duration_ms <= 0:
        raise ValueError("duration_ms 必须 > 0")
    if buffer_size_kb <= 0:
        raise ValueError("buffer_size_kb 必须 > 0")

    sources: List[str] = (
        list(data_sources) if data_sources is not None else list(DEFAULT_DATA_SOURCES)
    )
    if not sources:
        raise ValueError("data_sources 不能为空")

    lines = [
        "buffers {",
        f"  size_kb: {buffer_size_kb}",
        "  fill_policy: RING_BUFFER",
        "}",
        f"duration_ms: {duration_ms}",
    ]
    for name in sources:
        lines.extend(
            [
                "data_sources {",
                "  config {",
                f'    name: "{name}"',
                "    target_buffer: 0",
                "  }",
                "}",
            ]
        )
    return "\n".join(lines) + "\n"
