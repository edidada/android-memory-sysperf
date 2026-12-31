import pytest

from sysperf.cgroup import find_memory_cgroup, parse_memory_events, parse_proc_cgroup

EVENTS = """low 0
high 1024
max 3
oom 0
oom_kill 1
oom_group_kill 0
"""


def test_parse_memory_events():
    events = parse_memory_events(EVENTS)
    assert events == {
        "low": 0,
        "high": 1024,
        "max": 3,
        "oom": 0,
        "oom_kill": 1,
        "oom_group_kill": 0,
    }


def test_parse_memory_events_ignores_bad_lines():
    assert parse_memory_events("bad\noom 1\n") == {"oom": 1}


def test_parse_proc_cgroup_v1():
    text = "5:memory:/uid_10123/pid_5678\n3:cpu:/uid_10123/pid_5678\n"
    entries = parse_proc_cgroup(text)
    assert len(entries) == 2
    assert entries[0] == {
        "hierarchy": "5",
        "controllers": "memory",
        "path": "/uid_10123/pid_5678",
    }
    assert find_memory_cgroup(entries) == "/uid_10123/pid_5678"


def test_parse_proc_cgroup_v2():
    text = "0::/uid_10123/pid_5678\n"
    entries = parse_proc_cgroup(text)
    assert entries == [
        {"hierarchy": "0", "controllers": "", "path": "/uid_10123/pid_5678"}
    ]
    assert find_memory_cgroup(entries) == "/uid_10123/pid_5678"


def test_parse_proc_cgroup_ignores_bad_lines():
    assert parse_proc_cgroup("no-colons-here\n") == []


def test_find_memory_cgroup_missing():
    with pytest.raises(ValueError):
        find_memory_cgroup([{"hierarchy": "3", "controllers": "cpu", "path": "/x"}])


def test_find_memory_cgroup_hybrid_prefers_memory_controller():
    # hybrid 环境且 0:: 排在前面：仍应选中显式声明 memory 控制器的 v1 路径
    text = (
        "0::/user.slice/user-0.slice\n"
        "3:cpu,io:/uid_10123/pid_5678\n"
        "5:memory:/uid_10123/pid_5678\n"
    )
    entries = parse_proc_cgroup(text)
    assert find_memory_cgroup(entries) == "/uid_10123/pid_5678"


def test_find_memory_cgroup_hybrid_multi_controller_list():
    # 控制器列表用逗号分隔、含前后空格，memory 不是第一个也要命中
    text = "0::/unified/root\n4:cpu, memory ,io:/app/group\n"
    entries = parse_proc_cgroup(text)
    assert find_memory_cgroup(entries) == "/app/group"


def test_find_memory_cgroup_falls_back_to_v2():
    # 只有统一层级（无显式 memory 控制器）时回退到 0:: 路径
    text = "1:cpu:/a/b\n0::/uid_10200/pid_9\n"
    entries = parse_proc_cgroup(text)
    assert find_memory_cgroup(entries) == "/uid_10200/pid_9"
