from sysperf.lmkd_log import (
    KillRecord,
    parse_am_kill,
    parse_kill_log,
    parse_lmkd_kill,
    summarize,
)

MIXED_LOG = """\
12-31 11:00:01.000  1234  1300 I am_kill : [0,1234,com.example.app,900,empty]
12-31 11:00:02.000  1234  1300 I am_kill : [0,5678,950,empty]   # 旧版 4 元组（第 3 项是 adj）
12-31 11:00:03.000  1234  1300 I am_kill : [10,2222,com.example.bg,-1023,low memory]
12-31 11:00:04.000   500   500 I lmkd    : Kill 'com.example.heavy' (3333), uid 10234, oom_adj 950 to free 51234kB
12-31 11:00:05.000   500   500 I lmkd    : Kill 'com.example.new' (4444), uid 555, oom_score_adj 700 to free 2048kB
12-31 11:00:06.000  1234  1300 I am_kill : [0,1234,com.example.app,900,empty]
some unrelated line
"""


def test_parse_am_kill_five_tuple():
    rec = parse_am_kill("I am_kill ( 1234): [0,1234,com.example.app,900,empty]")
    assert rec == KillRecord(pid=1234, adj=900, reason="empty", source="am_kill", name="com.example.app")


def test_parse_am_kill_five_tuple_reason_with_spaces():
    rec = parse_am_kill("12-31 I am_kill: [10,2222,com.example.bg,-1023,low memory]")
    assert rec is not None
    assert rec.name == "com.example.bg"
    assert rec.adj == -1023
    assert rec.reason == "low memory"


def test_parse_am_kill_four_tuple_legacy():
    rec = parse_am_kill("I am_kill : [0,5678,950,empty]")
    assert rec == KillRecord(pid=5678, adj=950, reason="empty", source="am_kill", name=None)


def test_parse_am_kill_not_matched():
    assert parse_am_kill("I am_proc_start: [0,1234,com.foo,activity]") is None
    assert parse_am_kill("am_kill: [not,valid]") is None
    assert parse_am_kill("") is None


def test_parse_lmkd_kill_both_field_names():
    rec = parse_lmkd_kill(
        "I lmkd: Kill 'com.example.heavy' (3333), uid 10234, oom_adj 950 to free 51234kB"
    )
    assert rec == KillRecord(
        pid=3333, adj=950, reason="lmkd", source="lmkd", name="com.example.heavy", uid="10234"
    )
    rec2 = parse_lmkd_kill(
        "I lmkd: Kill 'com.example.new' (4444), uid 555, oom_score_adj 700 to free 2048kB"
    )
    assert rec2 is not None
    assert rec2.adj == 700 and rec2.name == "com.example.new"
    assert parse_lmkd_kill("I lmkd: no kill here") is None


def test_parse_kill_log_and_summarize():
    records = parse_kill_log(MIXED_LOG)
    assert len(records) == 6
    assert [r.source for r in records] == ["am_kill", "am_kill", "am_kill", "lmkd", "lmkd", "am_kill"]
    assert records[3].name == "com.example.heavy"

    s = summarize(records)
    assert s["total"] == 6
    assert s["by_reason"]["empty"] == 3
    assert s["by_reason"]["lmkd"] == 2
    assert s["by_reason"]["low memory"] == 1
    assert s["by_adj"][900] == 2
    assert s["by_adj"][950] == 2  # 4 元组旧格式的 950 + lmkd 主日志的 950
    assert s["by_name"]["com.example.app"] == 2
    assert s["by_name"]["5678"] == 1  # 4 元组无进程名，回退为 pid


def test_parse_kill_log_empty():
    assert parse_kill_log("") == []
    s = summarize([])
    assert s["total"] == 0
