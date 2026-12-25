from __future__ import annotations

from router.config import APP_CONFIG
from router.models import ExternalModelMapping, Ips
from router.repositories.external import ExternalRouteRepository
from router.repositories.models import ModelRepository
from router.repositories.servers import ServerRepository
from router.admission.checks import AdmissionService


class ModelCatalogService:
    """Per-user, per-port model capability payload served at ``GET /v1/models``.

    The response is OpenAI-compatible (``object: "list"`` with per-model
    entries) plus extra capability fields per model:

    - ``max_context``: the largest ``servers.context_window`` among the
      model's online servers (``null`` = unlimited).
    - ``max_output_tokens``: the output-token ceiling admission enforces
      for the model (``models.max_tokens``).
    - ``concurrent_limit``: the concurrency ceiling admission enforces right
      now (base ``concurrent_limit``, ×4 during the off-peak boost).
      ``null`` when there is no ceiling: the VIP port, or a VIP identity
      (``user_ips.vip``), where the concurrency check is skipped.

    A synthetic ``auto`` entry reports the auto-routing entrance: the global
    ``auto_max_tokens`` cap, a context ceiling every possible auto target can
    honor, and the auto concurrency ceiling. Because auto picks its target at
    request time, advertising one target's window could mislead users when
    another target is chosen, so the entry advertises the smallest max-context
    among all models auto may redirect to.

    The payload exposes only the model list, the caller's IP, and per-model
    capabilities — gateway internals (port, VIP channel state, boost window)
    are intentionally not included.
    """

    def __init__(self):
        proxy_config = APP_CONFIG.get("proxy", {})
        self.auto_max_tokens = int(proxy_config.get("auto_max_tokens", 65536))
        self.auto_concurrent_limit = int(
            APP_CONFIG.get("router", {}).get("auto_concurrent_limit", 8)
        )

    def capabilities(
        self,
        ip: Ips,
        is_vip_channel: bool,
        employee_no: str | None = None,
        is_identity_vip: bool = False,
    ) -> dict:
        # Deprecation is an access-control word on the normal port: deprecated
        # models are blocked there but still served to VIP users / auto routing.
        models = [
            model
            for model in ModelRepository.list_online()
            if is_vip_channel or not model.deprecation
        ]
        limit_exempt = is_vip_channel or is_identity_vip
        data = [self._model_entry(model, limit_exempt) for model in models]
        data.append(self._auto_entry(limit_exempt))
        # Issue #373: a model whose external policy is ``primary`` is served
        # only by its provider, so it is listed as that provider's for every
        # caller on the normal port. VIP-port requests never go external, so
        # the VIP-port catalog stays internal-only.
        if not is_vip_channel:
            data = self._merge_external_entries(data)

        payload = {
            "object": "list",
            "data": data,
            "ip": ip.ip,
        }
        if employee_no:
            payload["employee_no"] = employee_no
        return payload

    @staticmethod
    def _merge_external_entries(data: list[dict]) -> list[dict]:
        """Overlay the ``primary`` external policies on the internal list.

        A primary name shadows the internal entry (the provider is the only
        service); every other model — internal-only, ``backup`` or ``never``
        policies — keeps its gateway entry. The router enforces no limits for
        external calls, so these entries advertise null capabilities. A policy
        whose provider has no key row has nothing to be served by and is
        skipped.
        """
        entries = []
        for policy in ExternalRouteRepository.list_policies():
            if policy.mode != ExternalModelMapping.MODE_PRIMARY:
                continue
            provider = ExternalRouteRepository.provider_name(policy.policy_id)
            if provider is None:
                continue
            entries.append((policy.internal_model_name, provider))
        if not entries:
            return data
        external_names = {name.casefold() for name, _provider in entries}
        data = [
            entry
            for entry in data
            if entry["id"] == "auto" or entry["id"].casefold() not in external_names
        ]
        for name, provider in entries:
            data.append(
                {
                    "id": name,
                    "object": "model",
                    "created": 0,
                    "owned_by": f"external:{provider}",
                    "max_context": None,
                    "max_output_tokens": None,
                    "concurrent_limit": None,
                }
            )
        return data

    def _model_entry(self, model, limit_exempt: bool) -> dict:
        return {
            "id": model.model_name,
            "object": "model",
            "created": 0,
            "owned_by": "gateway",
            "max_context": self._max_context(ServerRepository.list_by_model_id(model.id)),
            "max_output_tokens": model.max_tokens,
            "concurrent_limit": None
            if limit_exempt
            else AdmissionService.compute_concurrent_limit(model.concurrent_limit),
        }

    def _auto_entry(self, limit_exempt: bool) -> dict:
        return {
            "id": "auto",
            "object": "model",
            "created": 0,
            "owned_by": "gateway",
            "max_context": self._auto_max_context(),
            "max_output_tokens": self.auto_max_tokens,
            "concurrent_limit": None
            if limit_exempt
            else AdmissionService.compute_concurrent_limit(self.auto_concurrent_limit),
        }

    def _auto_max_context(self) -> int | None:
        """Smallest max-context among models auto routing may redirect to.

        Auto picks its target at request time from the auto-selectable models
        (``complexity_min``/``complexity_max`` set) or the multimodal model
        for image requests, so the advertised ceiling is the minimum of their
        per-model maxima — a value every possible target can honor. ``None``
        when every target is unlimited or there are no targets.
        """
        targets = list(ModelRepository.list_auto_selectable_models())
        multimodal = ModelRepository.get_multimodal_model()
        if multimodal is not None:
            targets.append(multimodal)
        maxima = [
            self._max_context(ServerRepository.list_by_model_id(model.id))
            for model in targets
        ]
        finite = [value for value in maxima if value is not None]
        return min(finite) if finite else None

    @staticmethod
    def _max_context(servers) -> int | None:
        """Largest ``context_window`` among servers; ``None`` when all are unlimited."""
        context_windows = [s.context_window for s in servers if s.context_window is not None]
        return max(context_windows) if context_windows else None
