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


def test_invalid_args():
    with pytest.raises(ValueError):
        build_trace_config(duration_ms=0)
    with pytest.raises(ValueError):
        build_trace_config(buffer_size_kb=0)
    with pytest.raises(ValueError):
        build_trace_config(data_sources=[])
