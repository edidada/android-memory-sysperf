import pytest

from sysperf.predictor import SlidingWindowPredictor


def test_predict_ranks_recent_and_frequent():
    p = SlidingWindowPredictor(window=20)
    for app in ["a", "b", "a", "c", "a"]:
        p.observe(app)
    # 逆序权重: a=1+3+5=9, b=4, c=2
    assert p.predict(3) == [("a", 9), ("b", 4), ("c", 2)]
    assert p.predict(1) == [("a", 9)]


def test_window_drops_old_entries():
    p = SlidingWindowPredictor(window=3)
    for app in ["a", "b", "c", "d"]:
        p.observe(app)
    assert p.history == ["b", "c", "d"]
    assert p.predict(1)[0][0] == "d"


def test_empty_history():
    p = SlidingWindowPredictor()
    assert p.predict() == []


def test_invalid_args():
    with pytest.raises(ValueError):
        SlidingWindowPredictor(window=0)
    with pytest.raises(ValueError):
        SlidingWindowPredictor().predict(k=0)
