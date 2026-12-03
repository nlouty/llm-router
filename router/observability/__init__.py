"""Observability leaf package: request-id context, per-request log files, log handlers.

Pure infrastructure with no dependency on services / repositories / API, so every
layer (including the data layer) may import it without inverting the layering
(design doc §2.2 rule 1).
"""
