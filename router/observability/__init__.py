"""Observability leaf package: request-id context, per-request log files, log
handlers, event-log helpers (``events``) and log redaction (``redact``).

Pure infrastructure with no dependency on forwarding / services / repositories /
API, so every layer (including the data layer) may import it without inverting
the layering (design doc §2.2 rule 1; asserted by ``tests/test_architecture.py``).
"""
