from __future__ import annotations

import logging

from router.config import APP_CONFIG
from router.load import is_over_capacity
from router.models import ExternalModelMapping, ExternalRoute
from router.repositories.external import ExternalRouteRepository
from router.repositories.servers import ServerRepository
from router.route_algorithm.external_policy import decide_external

logger = logging.getLogger(__name__)


def _rule_matches(expected, actual) -> bool:
    """One condition of a forced rule. A list value matches any of its items;
    text compares case-insensitively (zone, employee number), a number as an
    int (department id). An unknown subject value never matches."""
    if actual is None or actual == "":
        return False
    values = expected if isinstance(expected, (list, tuple, set)) else [expected]
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            try:
                if int(actual) == value:
                    return True
            except (TypeError, ValueError):
                continue
        elif str(value).strip().casefold() == str(actual).strip().casefold():
            return True
    return False


class ExternalRouteService:
    """Decide whether a request is forwarded to an external provider, and
    with which of its API keys (issue #287, redesigned by issue #373).

    The decision is the model's ``external_model_mappings`` policy
    (``route_algorithm.external_policy``): a ``primary`` model is served by
    its provider for every caller; a ``backup`` model overflows to the
    provider when its internal deployment is over its workload threshold, and
    keeps continuations where their prefix cache lives; a ``never`` policy
    never diverts. A forced rule (``external.forced_rules``) sends a request
    to the provider whatever the workload says. The key is the holder's when
    the conversation's prefix lives with a key, else the least-loaded usable
    key. Anything not resolved returns ``None`` and the request stays on the
    internal pipeline: internal model names keep their normal handling,
    provider-only names fall to the standard unknown-model 400.
    """

    def policy(self, internal_model_name: str) -> ExternalModelMapping | None:
        """The model's external policy, whatever its mode; None without one."""
        return ExternalRouteRepository.get_policy(internal_model_name)

    @staticmethod
    def forced(*, zone: str | None, employee_no: str | None, department_id: int | None) -> bool:
        """True when a configured rule matches the request: every condition of
        the rule must hold (``zone``, ``employee_no``, ``department_id``)."""
        subject = {"zone": zone, "employee_no": employee_no, "department_id": department_id}
        for rule in APP_CONFIG.get("external", {}).get("forced_rules") or []:
            if not isinstance(rule, dict) or not rule:
                continue
            if all(_rule_matches(expected, subject.get(key)) for key, expected in rule.items()):
                return True
        return False

    def skips_internal_checks(
        self, internal_model_name: str, *, zone: str | None = None, employee_no: str | None = None,
        department_id: int | None = None,
    ) -> ExternalModelMapping | None:
        """Admission (hook-1): the policy of a request that is *certain* to go
        external — ``primary``, or a forced rule — so the gate may skip the
        internal capacity checks and the unknown-model 400 for provider-only
        names. None when the internal checks must apply as usual, including
        a ``backup`` model (its overflow is decided after these checks) and a
        provider that currently has no usable key (the internal pipeline then
        decides, exactly as before)."""
        policy = self.policy(internal_model_name)
        if policy is None or policy.mode == ExternalModelMapping.MODE_NEVER:
            return None
        certain = policy.mode == ExternalModelMapping.MODE_PRIMARY or self.forced(
            zone=zone, employee_no=employee_no, department_id=department_id
        )
        if not certain:
            return None
        if not ExternalRouteRepository.list_usable_keys(policy.policy_id):
            return None
        return policy

    def resolve(
        self, internal_model_name: str, *, holder=None, model_id: int | None = None,
        zone: str | None = None, employee_no: str | None = None, department_id: int | None = None,
    ) -> tuple[ExternalRoute, ExternalModelMapping, str] | None:
        """Dispatch (hook-2): ``(key, policy, reason)`` to send the request
        with, or ``None`` to serve it internally. ``holder`` is the chooser's
        ``PrefixHolder`` for the request (None: nothing cached); ``model_id``
        is the internal model whose deployment capacity decides a ``backup``
        overflow (None: no internal deployment, so every request overflows).
        """
        policy = self.policy(internal_model_name)
        if policy is None or policy.mode == ExternalModelMapping.MODE_NEVER:
            return None
        config = APP_CONFIG.get("external", {})
        over_capacity = False
        if policy.mode == ExternalModelMapping.MODE_BACKUP and model_id is not None:
            over_capacity = is_over_capacity(
                ServerRepository.list_by_model_id(model_id, vip=False),
                float(config.get("overflow_ratio", 0.7)),
            )
        decision = decide_external(
            mode=policy.mode,
            forced=self.forced(zone=zone, employee_no=employee_no, department_id=department_id),
            holder=holder,
            over_capacity=over_capacity,
            continuation_hit=float(config.get("continuation_prefix_hit", 0.5)),
        )
        if not decision.external:
            return None
        keys = ExternalRouteRepository.list_usable_keys(policy.policy_id)
        if not keys:
            if not ExternalRouteRepository.provider_keys(policy.policy_id):
                # Misconfiguration guard: a diverting policy with no key
                # configured must not be served with a client credential.
                logger.error(
                    "external policy %r (provider %s) diverts but the provider has no key; keeping requests internal",
                    policy.internal_model_name,
                    policy.policy_id,
                )
            # Else every key is inactive or blocked, or the provider circuit
            # is open: the breaker state on the rows says why; nothing to log
            # per request.
            return None
        key = next((k for k in keys if k.id == decision.key_id), None) or ExternalRouteRepository.pick_least_loaded(keys)
        return key, policy, decision.reason
