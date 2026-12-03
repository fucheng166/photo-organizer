"""预算控制：单次任务上限 + 每月上限。每次发起请求前检查，超限即停止。"""
from __future__ import annotations

import threading

from .store import Store


class BudgetExceeded(Exception):
    pass


class BudgetGuard:
    def __init__(self, store: Store, task_limit: float, monthly_limit: float,
                 per_call_estimate: float, mock: bool = False):
        self.store = store
        self.task_limit = task_limit
        self.monthly_limit = monthly_limit
        self.per_call_estimate = per_call_estimate
        self.mock = mock
        self.task_spent = 0.0
        self._reserved = 0.0
        self._lock = threading.Lock()
        self._month_base = 0.0 if mock else store.month_spent()

    def reserve(self) -> None:
        """发起请求前预留一次调用的估算费用；超限抛出 BudgetExceeded。"""
        with self._lock:
            projected = self.task_spent + self._reserved + self.per_call_estimate
            if projected > self.task_limit:
                raise BudgetExceeded(
                    f"达到单次任务预算上限 {self.task_limit:.2f} 元（已用 {self.task_spent:.4f}）")
            if self._month_base + projected > self.monthly_limit:
                raise BudgetExceeded(
                    f"达到月度预算上限 {self.monthly_limit:.2f} 元"
                    f"（本月已用 {self._month_base + self.task_spent:.4f}）")
            self._reserved += self.per_call_estimate

    def settle(self, actual_cost: float) -> None:
        with self._lock:
            self._reserved = max(0.0, self._reserved - self.per_call_estimate)
            self.task_spent += actual_cost
