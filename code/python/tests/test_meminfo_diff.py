import pytest

from sysperf.meminfo_diff import (
    ProcessDelta,
    diff_meminfo,
    parse_dumpsys_meminfo,
)

# 含 process / OOM adjustment / category 三个段落，模拟真机 dumpsys meminfo 输出
DUMPSYS = """Applications Memory Usage (in Kilobytes):
Uptime: 123456 Realtime: 123456

Total PSS by process:
    120000 kB: com.example.app (pid 1234 / activities)
     45000 kB: com.example.app:remote (pid 5678)
     30000 kB: com.android.systemui (pid 901)

Total PSS by OOM adjustment:
    150000 kB: Native
    120000 kB: Foreground
     45000 kB: Cached
     30000 kB: System

Total PSS by category:
    180000 kB: Native
     60000 kB: Dalvik
     20000 kB: .so
"""


def test_parse_only_process_section_not_double_counted():
    procs = parse_dumpsys_meminfo(DUMPSYS)
    assert procs == {
        "com.example.app": 120000,
        "com.example.app:remote": 45000,
        "com.android.systemui": 30000,
    }
    # 分类名不得混入
    assert "Native" not in procs
    assert "Dalvik" not in procs
    assert "Foreground" not in procs


def test_parse_accumulates_duplicate_process_names():
    text = (
        "Total PSS by process:\n"
        "    1000 kB: com.foo (pid 1 / activities)\n"
        "    2000 kB: com.foo (pid 2)\n"
        "    500 kB: com.bar (pid 3)\n"
        "\n"
        "Total PSS by category:\n"
        "    9999 kB: Native\n"
    )
    assert parse_dumpsys_meminfo(text) == {"com.foo": 3000, "com.bar": 500}


def test_parse_with_comma_thousands_and_blank_after_header():
    text = (
        "Total PSS by process:\n"
        "\n"
        "  1,234,567 kB: com.big.app (pid 10)\n"
        "Total PSS by OOM adjustment:\n"
        "  1,234,567 kB: Cached\n"
    )
    assert parse_dumpsys_meminfo(text) == {"com.big.app": 1234567}


def test_parse_empty_and_no_section():
    assert parse_dumpsys_meminfo("") == {}
    assert parse_dumpsys_meminfo("Total RAM: 8,000,000 kB\nFree RAM: 2,000,000 kB\n") == {}
    assert parse_dumpsys_meminfo("Total PSS by process:\n\n\n") == {}


def test_diff_meminfo_sorted_by_delta():
    before = {"com.a": 100, "com.b": 200, "com.c": 300}
    after = {"com.a": 100, "com.b": 350, "com.c": 250, "com.d": 50}
    rows = diff_meminfo(before, after)
    assert [r.name for r in rows] == ["com.b", "com.d", "com.a", "com.c"]
    assert rows[0] == ProcessDelta("com.b", 200, 350, 150)
    assert rows[1] == ProcessDelta("com.d", 0, 50, 50)
    assert rows[2] == ProcessDelta("com.a", 100, 100, 0)
    assert rows[3] == ProcessDelta("com.c", 300, 250, -50)


def test_diff_meminfo_empty():
    assert diff_meminfo({}, {}) == []
    rows = diff_meminfo({}, {"x": 5})
    assert rows == [ProcessDelta("x", 0, 5, 5)]
