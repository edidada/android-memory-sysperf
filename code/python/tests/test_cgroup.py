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
