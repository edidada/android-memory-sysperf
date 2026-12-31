import pytest

from sysperf.predictor import SlidingWindowPredictor


def test_predict_ranks_recent_and_frequent():
    p = SlidingWindowPredictor(window=20)
    for app in ["a", "b", "a", "c", "a"]:
        p.observe(app)
    # 最近一次权重最高：a=5+3+1=9, c=4, b=2
    assert p.predict(3) == [("a", 9), ("c", 4), ("b", 2)]
    assert p.predict(1) == [("a", 9)]


def test_window_drops_old_entries():
    p = SlidingWindowPredictor(window=3)
    for app in ["a", "b", "c", "d"]:
        p.observe(app)
    assert p.history == ["b", "c", "d"]
    # 最近权重最高：d=3, c=2, b=1；a 已被窗口丢弃
    assert p.predict(3) == [("d", 3), ("c", 2), ("b", 1)]
    assert all(app != "a" for app, _ in p.predict(3))


def test_empty_history():
    p = SlidingWindowPredictor()
    assert p.predict() == []


def test_invalid_args():
    with pytest.raises(ValueError):
        SlidingWindowPredictor(window=0)
    with pytest.raises(ValueError):
        SlidingWindowPredictor().predict(k=0)
