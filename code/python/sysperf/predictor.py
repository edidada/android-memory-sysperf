"""滑动窗口应用预测：AI Runtime 负载预测的最小可验证原型。"""
from __future__ import annotations

from typing import Dict, List, Tuple


class SlidingWindowPredictor:
    """记录最近 window 次应用使用序列，按"越近权重越高"打分预测下一个应用。"""

    def __init__(self, window: int = 20) -> None:
        if window <= 0:
            raise ValueError("window 必须 > 0")
        self.window = window
        self._history: List[str] = []

    def observe(self, app: str) -> None:
        self._history.append(app)
        if len(self._history) > self.window:
            self._history = self._history[-self.window :]

    @property
    def history(self) -> List[str]:
        return list(self._history)

    def predict(self, k: int = 3) -> List[Tuple[str, int]]:
        """返回 [(app, score), ...] 前 k 名。

        分数 = 位置权重之和：最近一次权重为 len(history)，最久一次权重为 1，
        即越近的使用记录权重越高。
        """
        if k <= 0:
            raise ValueError("k 必须 > 0")
        scores: Dict[str, int] = {}
        total = len(self._history)
        for index, app in enumerate(reversed(self._history)):
            scores[app] = scores.get(app, 0) + (total - index)
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return ranked[:k]
