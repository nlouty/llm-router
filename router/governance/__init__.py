"""Server-pool governance (design doc §2.3): the runtime state of the
``servers`` pool — health probing (``health``), the VIP pool (``vip``) and the
circuit-breaker policy (``breaker``).

The package depends on ``repositories`` / ``config`` / ``observability`` /
``route_algorithm`` only; it never imports the forwarding kernel, ``services``
or ``api`` (asserted by ``tests/test_architecture.py``).
"""
