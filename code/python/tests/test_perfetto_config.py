import pytest

from sysperf.perfetto_config import DEFAULT_DATA_SOURCES, build_trace_config


def test_default_config_contains_sources_and_duration():
    cfg = build_trace_config()
    for name in DEFAULT_DATA_SOURCES:
        assert f'name: "{name}"' in cfg
    assert "duration_ms: 10000" in cfg
    assert "size_kb: 32768" in cfg


def test_custom_sources():
    cfg = build_trace_config(duration_ms=5000, buffer_size_kb=1024, data_sources=["linux.ftrace"])
    assert 'name: "linux.ftrace"' in cfg
    assert "duration_ms: 5000" in cfg
    assert "size_kb: 1024" in cfg


def test_every_data_source_targets_buffer_zero():
    # 缺少 target_buffer 时 perfetto 不会把数据源写进 buffer，抓出来是空 trace
    cfg = build_trace_config()
    assert cfg.count("data_sources {") == len(DEFAULT_DATA_SOURCES)
    assert cfg.count("target_buffer: 0") == len(DEFAULT_DATA_SOURCES)
    # target_buffer 必须紧跟 name 出现在同一个 config 块内
    for name in DEFAULT_DATA_SOURCES:
        assert f'    name: "{name}"\n    target_buffer: 0\n' in cfg


def test_single_buffer_only():
    cfg = build_trace_config(data_sources=["linux.ftrace", "linux.psitop"])
    assert cfg.count("buffers {") == 1
    assert cfg.count("fill_policy: RING_BUFFER") == 1
    assert cfg.count("target_buffer: 0") == 2


def test_invalid_args():
    with pytest.raises(ValueError):
        build_trace_config(duration_ms=0)
    with pytest.raises(ValueError):
        build_trace_config(buffer_size_kb=0)
    with pytest.raises(ValueError):
        build_trace_config(data_sources=[])
