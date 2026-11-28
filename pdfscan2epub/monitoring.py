"""轻量运行时指标（可选 Prometheus，缺省为进程内累计）。

PDF→EPUB 管线只需要一个 LLM token 计数钩子（``llm_api_tokens``）。为了不在
不同环境下重复实现指标栈：

* 安装了 ``prometheus-client`` 时，直接桥接官方 ``Counter``（可被
  ``prometheus_client.generate_latest()`` 抓取）；
* 未安装时，退化为**进程内计数器**——接口一致（``labels(...).inc(n)``），
  只是不暴露抓取端点。这样本包的基础安装不额外引入监控依赖。
"""

from __future__ import annotations

import threading

try:  # pragma: no cover - 取决于运行环境是否装了 prometheus-client
    from prometheus_client import Counter as _PromCounter

    llm_api_tokens = _PromCounter(
        "pdfscan2epub_llm_api_tokens_total",
        "LLM API Token 消耗",
        ["type"],  # type: "prompt" | "completion" | "prompt_cache_hit" | "prompt_cache_miss"
    )
except Exception:  # pragma: no cover - 无 prometheus-client 时的回退
    class _InProcessCounter:
        """最小可用的计数器：支持 ``labels(...).inc(n)`` 链式调用。"""

        def __init__(self, name: str) -> None:
            self.name = name
            self._lock = threading.Lock()
            self._values: dict[tuple, float] = {}

        def labels(self, **labels):
            key = tuple(sorted(labels.items()))
            with self._lock:
                self._values.setdefault(key, 0.0)
            return _BoundCounter(self, key)

        def total(self) -> float:
            with self._lock:
                return sum(self._values.values())

    class _BoundCounter:
        def __init__(self, parent: "_InProcessCounter", key: tuple) -> None:
            self._parent = parent
            self._key = key

        def inc(self, amount: float = 1.0) -> None:
            with self._parent._lock:
                self._parent._values[self._key] += amount

    llm_api_tokens = _InProcessCounter("pdfscan2epub_llm_api_tokens_total")


def snapshot() -> dict:
    """返回当前 LLM token 计数快照（便于 CLI / 测试查看）。"""
    values = getattr(llm_api_tokens, "_values", None)
    if values is None:
        return {}
    return {" | ".join(f"{k}={v}" for k, v in key) if key else "total": total
            for key, total in values.items()}


__all__ = ["llm_api_tokens", "snapshot"]
