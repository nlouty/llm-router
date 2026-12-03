"""Backwards-compatible re-export: the circuit-breaker policy lives in
``router/breaker.py``."""
from router.breaker import CircuitBreakerService  # noqa: F401

__all__ = ["CircuitBreakerService"]
