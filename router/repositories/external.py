from __future__ import annotations

import random

from django.db.models import F, Value
from django.db.models.functions import Greatest, Least
from django.utils import timezone

from router.models import ExternalModelMapping, ExternalRoute
from router.utils.target import parse_external_key_target


class ExternalRouteRepository:
    """Lookup, key pool and circuit-breaker state for external providers
    (issue #287; key-pool redesign issue #373).

    A provider is the ``external_routes`` rows sharing one ``base_url`` and
    one ``model_mapping_policy`` — one row per API key. The provider fields
    and the breaker columns are denormalized per row but always updated for
    the whole ``base_url`` group, so every key of a provider sees the same
    circuit state. ``external_model_mappings`` rows name their provider
    through ``policy_id`` (the group's ``model_mapping_policy``).
    """

    # -- model policy ----------------------------------------------------------

    @staticmethod
    def get_policy(internal_model_name: str) -> ExternalModelMapping | None:
        """The model's external policy (whatever its mode), or None."""
        if not internal_model_name:
            return None
        return (
            ExternalModelMapping.objects.filter(
                internal_model_name=internal_model_name,
                deleted_at__isnull=True,
            )
            .first()
        )

    @staticmethod
    def list_policies() -> list[ExternalModelMapping]:
        return list(ExternalModelMapping.objects.filter(deleted_at__isnull=True).order_by("id"))

    # -- provider keys ---------------------------------------------------------

    @staticmethod
    def provider_keys(policy_id: int) -> list[ExternalRoute]:
        """Every non-deleted key row of the provider, in id order (any state)."""
        return list(
            ExternalRoute.objects.filter(
                model_mapping_policy=policy_id,
                deleted_at__isnull=True,
            ).order_by("id")
        )

    @staticmethod
    def provider_name(policy_id: int) -> str | None:
        """The provider label (``router_result``, catalog ``owned_by``)."""
        return (
            ExternalRoute.objects.filter(model_mapping_policy=policy_id, deleted_at__isnull=True)
            .order_by("id")
            .values_list("name", flat=True)
            .first()
        )

    @staticmethod
    def list_usable_keys(policy_id: int, now=None, exclude_ids: set[int] | None = None) -> list[ExternalRoute]:
        """Keys a new request may be sent with: active, not blocked, the
        provider circuit routable, and not in ``exclude_ids`` (keys a request
        already tried while absorbing rate limits). Empty when the provider
        has no such key left."""
        now = now or timezone.now()
        exclude_ids = exclude_ids or set()
        keys = [
            key
            for key in ExternalRouteRepository.provider_keys(policy_id)
            if key.is_active
            and key.id not in exclude_ids
            and (key.blocked_until is None or key.blocked_until <= now)
        ]
        if not keys or not ExternalRouteRepository.is_routable(keys[0], now):
            return []
        return keys

    @staticmethod
    def pick_least_loaded(keys: list[ExternalRoute]) -> ExternalRoute | None:
        """A random key among those with the fewest in-flight requests.

        Ties go to a random winner (issue #318's rule for servers): a plain
        ``min()`` would keep sending every new conversation to the lowest-id
        key and never spread the provider's per-key prefix caches.
        """
        if not keys:
            return None
        min_load = min(int(key.workload or 0) for key in keys)
        return random.choice([key for key in keys if int(key.workload or 0) == min_load])

    @staticmethod
    def increment_workload(key: ExternalRoute) -> None:
        ExternalRoute.objects.filter(id=key.id).update(workload=F("workload") + 1)
        key.workload = (key.workload or 0) + 1

    @staticmethod
    def decrement_workload(key: ExternalRoute) -> None:
        ExternalRoute.objects.filter(id=key.id, workload__gt=0).update(workload=F("workload") - 1)
        key.workload = max((key.workload or 0) - 1, 0)

    @staticmethod
    def decrement_workload_by_targets(target_counts: dict[str, int]) -> None:
        """Release key workload for stale requests grouped by target string.

        Only ``<base_url>#k<id>`` targets name a key; legacy bare provider
        base_urls (issue #287 rows) and foreign strings are skipped.
        """
        for target, count in target_counts.items():
            if not target or count <= 0:
                continue
            _base_url, key_id = parse_external_key_target(target)
            if key_id is None:
                continue
            ExternalRoute.objects.filter(id=key_id).update(
                workload=Greatest(F("workload") - count, Value(0))
            )

    @staticmethod
    def block_key(key: ExternalRoute, until) -> None:
        """Keep new requests off the key until ``until`` (a datetime)."""
        ExternalRoute.objects.filter(id=key.id).update(blocked_until=until)
        key.blocked_until = until

    # -- provider circuit ------------------------------------------------------

    @staticmethod
    def is_routable(route: ExternalRoute, now=None) -> bool:
        """True when the provider's circuit allows a send.

        Mirrors ServerRepository._filter_routable: closed always; an open
        circuit becomes a half-open probe once its cooldown expired; half-open
        accepts the probe. Unlike servers there is no probe limit — the key
        pool has no bearing on whether the *provider* is healthy — a failed
        probe re-opens the circuit with doubled cooldown. ``route`` may be any
        key row of the provider: the breaker columns are kept identical group-wide.
        """
        if route.circuit_state == "closed":
            return True
        if route.circuit_state == "open":
            now = now or timezone.now()
            if route.last_state_change_at and (now - route.last_state_change_at).total_seconds() >= route.cooldown_seconds:
                ExternalRouteRepository.transition_to_half_open(route, now)
                return True
            return False
        return route.circuit_state == "half_open"

    @staticmethod
    def transition_to_half_open(route: ExternalRoute, now=None) -> None:
        now = now or timezone.now()
        # Compare-and-set on the whole group: only transition rows still open,
        # so a concurrent record_success (-> closed) is not clobbered.
        updated = ExternalRoute.objects.filter(
            base_url=route.base_url,
            circuit_state="open",
            deleted_at__isnull=True,
        ).update(
            circuit_state="half_open",
            last_state_change_at=now,
            updated_at=now,
        )
        if updated:
            route.circuit_state = "half_open"
            route.last_state_change_at = now

    @staticmethod
    def record_failure(
        route: ExternalRoute,
        failure_threshold: int,
        base_cooldown_seconds: int,
        max_cooldown_seconds: int,
    ) -> None:
        """Count a provider failure; open the circuit at the threshold.

        Cooldown escalation is per recovery cycle, not per failure: once the
        circuit is open, further failures are casualties of requests sent
        before the outage was detected and must not escalate the cooldown or
        re-stamp ``last_state_change_at`` (issue #300). Each transition is a
        compare-and-set on the group's current DB state, so stale in-memory
        snapshots cannot re-apply it.
        """
        now = timezone.now()
        group = ExternalRoute.objects.filter(base_url=route.base_url, deleted_at__isnull=True)
        group.update(consecutive_failures=F("consecutive_failures") + 1, updated_at=now)
        route.consecutive_failures = (route.consecutive_failures or 0) + 1

        if route.consecutive_failures < failure_threshold:
            return
        if route.circuit_state == "half_open":
            # A probe request failed: double the cooldown of this recovery cycle.
            new_cooldown = min(route.cooldown_seconds * 2, max_cooldown_seconds)
            updated = group.filter(circuit_state="half_open").update(
                circuit_state="open",
                last_state_change_at=now,
                cooldown_seconds=Least(F("cooldown_seconds") * 2, Value(max_cooldown_seconds)),
                updated_at=now,
            )
        else:
            # Threshold crossed from closed: open with the base cooldown. The
            # compare-and-set on "closed" skips groups already open or
            # half_open — a half_open group is only re-opened by its own
            # probe failing.
            new_cooldown = base_cooldown_seconds
            updated = group.filter(circuit_state="closed").update(
                circuit_state="open",
                last_state_change_at=now,
                cooldown_seconds=base_cooldown_seconds,
                updated_at=now,
            )
        if updated:
            route.circuit_state = "open"
            route.last_state_change_at = now
            route.cooldown_seconds = new_cooldown

    @staticmethod
    def record_success(route: ExternalRoute, base_cooldown_seconds: int) -> None:
        """Reset the provider's failure counter and close the circuit."""
        now = timezone.now()
        ExternalRoute.objects.filter(base_url=route.base_url, deleted_at__isnull=True).update(
            consecutive_failures=0,
            circuit_state="closed",
            last_state_change_at=now,
            cooldown_seconds=base_cooldown_seconds,
            updated_at=now,
        )
        route.consecutive_failures = 0
        route.circuit_state = "closed"
        route.last_state_change_at = now
        route.cooldown_seconds = base_cooldown_seconds
