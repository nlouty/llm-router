from __future__ import annotations

import logging

from router.models import ExternalModelMapping, ExternalRoute
from router.repositories.external import ExternalRouteRepository

logger = logging.getLogger(__name__)


class ExternalRouteService:
    """Decide whether a request is forwarded to an external provider, and
    with which of its API keys (issue #287, redesigned by issue #373).

    A request is eligible when the requested router-facing model name has an
    ``external_model_mappings`` policy whose ``mode`` is ``primary`` — the
    provider is the only service — and the provider's circuit is routable
    with at least one usable key. The key is picked least-loaded (random among
    ties); the per-key prefix-cache affinity of issue #373 builds on this
    later. The other modes stay internal for now: ``backup`` (new
    conversations overflow to the provider once the internal deployment is
    busy) and ``never``. Anything not resolved returns ``None`` and the
    request stays on the internal pipeline: internal model names keep their
    normal handling, provider-only names fall to the standard unknown-model
    400.
    """

    def resolve(self, internal_model_name: str) -> tuple[ExternalRoute, ExternalModelMapping] | None:
        """``(key row, policy)`` to send the request with, or ``None``."""
        if not internal_model_name:
            return None
        policy = ExternalRouteRepository.get_policy(internal_model_name)
        if policy is None or policy.mode != ExternalModelMapping.MODE_PRIMARY:
            return None
        if not ExternalRouteRepository.provider_keys(policy.policy_id):
            # Misconfiguration guard: a primary model with no key configured
            # must not be served with a client credential — stay internal.
            logger.error(
                "external policy %r (provider %s) is primary but the provider has no key; keeping requests internal",
                policy.internal_model_name,
                policy.policy_id,
            )
            return None
        key = ExternalRouteRepository.pick_least_loaded(ExternalRouteRepository.list_usable_keys(policy.policy_id))
        if key is None:
            # Every key inactive or blocked, or the provider circuit is open:
            # the breaker state on the rows says why; nothing to log per request.
            return None
        return key, policy
