"""Общий предел подбора прокси на одну операцию, включая вложенные повторы."""
import logging
import threading
import time
from contextlib import contextmanager
from functools import wraps

_local = threading.local()
logger = logging.getLogger('mmovote.proxy_budget')


class ProxyBudgetExceeded(RuntimeError):
    """Подбор нужно отложить, а не начинать новый полный перебор."""


class ProxyBudget:
    def __init__(self, checks=None, seconds=None, *, cancelled=None):
        import config
        self.remaining = checks if checks is not None else config.PROXY_SEARCH_MAX_CHECKS
        self.seconds_left = seconds if seconds is not None else config.PROXY_SEARCH_TIMEOUT
        self.deadline = time.monotonic() + self.seconds_left
        self.search_depth = 0
        self.paused_depth = 0
        self._paused_at = None
        self.lock = threading.Lock()
        self.cancelled = cancelled

    @contextmanager
    def search(self):
        """Считать время поиска, исключая работу браузера между поисками."""
        with self.lock:
            if self.search_depth == 0:
                self.deadline = time.monotonic() + self.seconds_left
            self.search_depth += 1
        try:
            yield
        finally:
            with self.lock:
                self.search_depth -= 1
                if self.search_depth == 0:
                    self.seconds_left = max(0, self.deadline - time.monotonic())

    @contextmanager
    def pause(self):
        """Не учитывать время фонового пополнения пула в бюджете вызывающей операции."""
        with self.lock:
            if self.paused_depth == 0:
                self._paused_at = time.monotonic()
            self.paused_depth += 1
        try:
            yield
        finally:
            with self.lock:
                self.paused_depth -= 1
                if self.paused_depth == 0 and self._paused_at is not None:
                    self.deadline += max(0.0, time.monotonic() - self._paused_at)
                    self._paused_at = None

    def ensure_tail(self, min_checks: int = 4, min_seconds: float = 15.0):
        """Гарантировать минимальный остаток бюджета для проверки свежего прокси после пополнения пула."""
        if self.cancelled and self.cancelled():
            return
        with self.lock:
            if self.remaining < min_checks:
                self.remaining = min_checks
            min_deadline = time.monotonic() + min_seconds
            if self.deadline < min_deadline:
                self.deadline = min_deadline

    def take(self):
        with self.lock:
            if self.search_depth == 0:
                self.deadline = time.monotonic() + self.seconds_left
            self.timeout(8)
            if self.remaining <= 0:
                raise ProxyBudgetExceeded('Достигнут предел проверок прокси; задача отложена')
            self.remaining -= 1

    def timeout(self, requested):
        if self.cancelled and self.cancelled():
            raise ProxyBudgetExceeded('Проверка подключения остановлена перед полуночью')
        seconds = self.deadline-time.monotonic()
        if seconds <= 0.1:
            raise ProxyBudgetExceeded('Истекло время подбора прокси; задача отложена')
        # requests ограничивает соединение и чтение отдельно.
        return min(requested, seconds/2)


def current_budget():
    return getattr(_local, 'budget', None)


@contextmanager
def proxy_budget_scope(budget=None):
    previous = current_budget()
    _local.budget = budget or previous or ProxyBudget()
    try:
        yield _local.budget
    finally:
        _local.budget = previous


def bounded_proxy_search(function):
    @wraps(function)
    def call(*args, **kwargs):
        with proxy_budget_scope() as budget, budget.search():
            try:
                return function(*args, **kwargs)
            except ProxyBudgetExceeded as error:
                logger.warning('%s', error)
                return None
    return call
