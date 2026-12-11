from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from typing import Any

from router.config import APP_CONFIG
from router.forwarding.domain.body import disable_thinking as _disable_thinking, rewrite_model
from router.forwarding.domain.outcomes import extract_fail_reason
from router.observability.request_log import append_request_log
from router.repositories.models import ModelRepository
from router.repositories.requests import RequestRepository
from router.repositories.servers import ServerRepository
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.least_connection import (
    LeastConnectionServerChooser,
    effective_weight,
)
from router.route_algorithm.probe import ProbeResponse, RoutingProbe
from router.utils.session import is_forced_routing_session as _is_forced_routing_session


@dataclass
class AutoRouteDecision:
    model: Any
    router_result: str | None = None


class AutoRouteAlgorithm:
    SMALL_REQUEST_ROUTING_TOKEN_LIMIT = 3000
    # Complexity assumed whenever auto routing has no usable complexity
    # target: the classifier produced no score, or the scored complexity has
    # no unique target (overlapping ranges, a range gap). The request is then
    # routed like a complexity-1 answer — there is no fallback model.
    FALLBACK_COMPLEXITY = 1
    PREFIX_CACHE_AUTO_HIT_THRESHOLD = 0.7
    ROUTING_USER_PROMPT_CHAR_LIMIT = 500
    ROUTING_USER_PROMPT_COLLAPSE_MULTIPLIER = 3
    ROUTING_USER_PROMPT_MESSAGE_LIMIT = 20

    def __init__(self, chooser=None, probe: RoutingProbe | None = None, holders_for_model: Any = None):
        self.chooser = chooser
        # The routing LLM is reached through the RoutingProbe port (design
        # D11) and the candidate pool through an injected per-request memo.
        # Neither is a proxy object: route_algorithm holds no kernel reference.
        self.probe: RoutingProbe | None = probe
        self.holders_for_model = holders_for_model
        self.workload_chooser = LeastConnectionServerChooser.for_server_workload()
        self._router_system_prompt = None

    def should_auto_select(self, parsed, model, is_vip_channel: bool) -> bool:
        if ModelRepository.is_auto_model_name(parsed.model_name):
            return True
        if is_vip_channel:
            return False
        return ModelRepository.should_auto_select(model)

    def resolve(
        self,
        parsed,
        record,
        context: ServerSelectionContext,
        model,
        is_vip_channel: bool,
    ) -> AutoRouteDecision:
        origin_model_name = context.origin_model_name or parsed.model_name
        model, router_result = self._resolve_multimodal_model(
            parsed,
            record,
            context,
            model,
            is_vip_channel,
            origin_model_name,
        )
        if router_result is None:
            model, router_result = self._resolve_forced_session_routing_model(
                parsed,
                record,
                context,
                model,
                is_vip_channel,
                origin_model_name,
            )
        if router_result is None:
            model, router_result = self._resolve_small_request_routing_model(
                parsed,
                record,
                context,
                model,
                is_vip_channel,
                origin_model_name,
            )
        if router_result is None:
            model, router_result = self._resolve_auto_model(
                parsed,
                record,
                context,
                model,
                context.auto_model_selection,
                origin_model_name,
            )
        context.router_result = router_result
        return AutoRouteDecision(model=model, router_result=router_result)

    def _resolve_multimodal_model(
        self,
        parsed,
        record,
        context: ServerSelectionContext,
        model,
        is_vip_channel: bool,
        origin_model_name: str | None,
    ):
        # Multimodal detection outranks small-request routing (issue #324):
        # an image-bearing auto request must reach the vision model instead of
        # the text-only routing classifier, whose image failures surface as
        # gateway_timeout_error request timeouts. With no multimodal target
        # configured, the request falls through to small-request routing and
        # text auto selection unchanged.
        if (
            is_vip_channel
            or not context.auto_model_selection
            or not self._is_multimodal(parsed.body, getattr(context, "body_data", None))
        ):
            return model, None

        multimodal_model = ModelRepository.get_multimodal_model()
        if multimodal_model is None:
            return model, None

        prefixed = self._router_result_with_origin(origin_model_name, "multimodal_bypass")
        self._apply_resolved_model(parsed, record, context, multimodal_model, prefixed)
        return multimodal_model, prefixed

    @staticmethod
    def _router_result_with_origin(
        origin_model_name: str | None,
        router_result: str | None,
    ) -> str | None:
        # IMPORTANT: the origin model name is stored as the prefix of
        # router_result (everything before the first ":"). AdmissionService
        # reads this prefix to bucket in-flight requests by their entrance
        # model during concurrency checks. Do not remove or reorder this
        # prefix without updating check_concurrency.
        if not router_result or not origin_model_name:
            return router_result
        return f"{origin_model_name}:{router_result}"[:300]

    def _resolve_auto_model(
        self,
        parsed,
        record,
        context: ServerSelectionContext,
        model,
        auto_model_selection: bool,
        origin_model_name: str | None,
    ):
        if not auto_model_selection:
            return model, None

        model, router_result = self._get_auto_route_model(parsed.body, record, context)
        prefixed = self._router_result_with_origin(origin_model_name, router_result)
        if model:
            self._apply_resolved_model(parsed, record, context, model, prefixed)
            # Real tokenizer counting happens after resolve() returns in
            # ProxyService (when the toggle is on); nothing to do here.
        return model, prefixed

    def _resolve_small_request_routing_model(
        self,
        parsed,
        record,
        context: ServerSelectionContext,
        model,
        is_vip_channel: bool,
        origin_model_name: str | None,
    ):
        # Small-request routing only applies to auto requests (issue #227);
        # explicit model requests are never rewritten to the routing model,
        # except for the configured forced sessions handled above (issue #357).
        if (
            is_vip_channel
            or not context.auto_model_selection
            or not self.should_route_small_request(parsed)
        ):
            return model, None

        routing_model = self._get_small_request_routing_model()
        if routing_model is None:
            return model, None

        prefixed = self._router_result_with_origin(origin_model_name, "small_request_routing")
        self._apply_resolved_model(
            parsed,
            record,
            context,
            routing_model,
            prefixed,
            disable_thinking=True,
        )
        return routing_model, prefixed

    def _resolve_forced_session_routing_model(
        self,
        parsed,
        record,
        context: ServerSelectionContext,
        model,
        is_vip_channel: bool,
        origin_model_name: str | None,
    ):
        # Issue #357: a configured session always gets the routing model, even
        # when it names a concrete model. Those agents only issue trivial
        # requests, so the model their client was configured with is
        # overridden. Unlike small-request routing this is neither auto- nor
        # size-gated. The trivial chrys roles (issue #376) take the same
        # path: they are stored as "{role}/{id}" and matched by a "role/*"
        # entry. It still runs after multimodal detection, and an
        # image-bearing request is never forced onto the text-only routing
        # model (same rationale as issue #324). VIP-port requests keep their
        # model, like every other auto-routing rewrite. With no routing model
        # that has a routable pool, the request falls through unchanged.
        if is_vip_channel or not self.is_forced_routing_session(
            getattr(context, "session", None)
        ):
            return model, None
        if self._is_multimodal(parsed.body, getattr(context, "body_data", None)):
            return model, None

        routing_model = self._get_small_request_routing_model()
        if routing_model is None:
            return model, None

        prefixed = self._router_result_with_origin(
            origin_model_name, "forced_session_routing"
        )
        self._apply_resolved_model(
            parsed,
            record,
            context,
            routing_model,
            prefixed,
            disable_thinking=True,
        )
        return routing_model, prefixed

    def should_route_small_request(self, parsed) -> bool:
        estimated = int(parsed.estimated_full_body_tokens or 0)
        # 0 means no countable body: never send those requests to the
        # small-request routing model.
        return 0 < estimated < self.SMALL_REQUEST_ROUTING_TOKEN_LIMIT

    @staticmethod
    def _get_small_request_routing_model():
        for routing_model in ModelRepository.get_routing_models():
            if ServerRepository.list_pd_holders(routing_model.id, vip=False):
                return routing_model
        return None

    @staticmethod
    def is_forced_routing_session(session: str | None) -> bool:
        """True when ``session`` — the value returned by ``extract_session_id``
        — is a forced session (issue #357). The rule lives next to the session
        format in ``router.utils.session``: an exact entry, or a ``role/*``
        entry covering the ``{role}/{id}`` sessions of the trivial chrys
        purposes (issue #376). An unset or non-string session never matches."""
        return _is_forced_routing_session(session)

    def _apply_resolved_model(
        self,
        parsed,
        record,
        context: ServerSelectionContext,
        model,
        router_result: str | None = None,
        disable_thinking: bool = False,
    ) -> None:
        record.model_id = model.id
        record.router_result = router_result
        record.save(update_fields=["model_id", "router_result"])
        parsed.model_name = model.model_name
        try:
            new_body, new_data = AutoRouteAlgorithm._rewrite_body_data(
                getattr(parsed, "data", None),
                parsed.body,
                model.model_name,
                disable_thinking,
            )
        except Exception:
            new_body, new_data = parsed.body, getattr(parsed, "data", None)
        parsed.body = new_body
        if new_data is not None:
            parsed.data = new_data
        context.model_id = model.id
        context.model_name = model.model_name
        context.body = new_body
        if new_data is not None:
            context.body_data = new_data

    def _get_auto_route_model(
        self,
        body: bytes,
        record: Any,
        context: ServerSelectionContext,
    ) -> tuple[Any, str | None]:
        # Parsed JSON of the request, threaded from RequestParser so the whole
        # routing path parses the body exactly once (Action 5).
        body_data = getattr(context, "body_data", None)

        auto_models = ModelRepository.list_auto_selectable_models()
        if not auto_models:
            return None, self._routing_unavailable_result(
                "missing_target_model",
                "no auto-routing target model for auto request",
            )

        healthy_models = [
            model for model in auto_models if self._model_is_healthy(model.id)
        ]
        # When nothing is healthy anywhere, keep the full target set so
        # behavior degrades to the pre-filter one: the complexity-matched
        # model still receives the request (half-open probe or upstream
        # failure) instead of being rejected at model selection.
        selection_models = healthy_models or auto_models
        model_names = [model.model_name for model in selection_models]

        sticky_model = self._resolve_sticky_model(context)
        if sticky_model is not None:
            return sticky_model, "session-sticky"

        # The prefix cache is keyed by prompt prefix, not session, so a sticky
        # miss with a session id must go to complexity estimation instead of
        # pinning a different task that shares the same agent prefix (#299).
        if not getattr(context, "session", None):
            cached_model = self._check_cache_hit(body, selection_models, model_names, body_data)
            if cached_model:
                return cached_model, "cache_hit"

        return self._query_routing_llm(
            body,
            record,
            context,
            selection_models,
            model_names,
            target_models=auto_models,
        )

    def _is_multimodal(self, body: bytes, parsed_data: dict | None = None) -> bool:
        try:
            if isinstance(parsed_data, dict):
                data = parsed_data
            else:
                data = json.loads(body.decode("utf-8"))
            for message in data.get("messages", []):
                if self._has_chat_image_part(message.get("content")):
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _has_chat_image_part(content: Any) -> bool:
        if not isinstance(content, list):
            return False
        return any(
            isinstance(part, dict)
            and part.get("type") == "image_url"
            and bool(part.get("image_url"))
            for part in content
        )

    def _check_cache_hit(
        self,
        body: bytes,
        active_models: list[Any],
        model_names: list[str],
        parsed_data: dict | None = None,
    ) -> Any | None:
        if self._user_prompt_count_from_body(body, parsed_data) == 1:
            return None

        chooser = self.chooser
        if hasattr(chooser, "get_all_model_prefix_ratios"):
            ratios = chooser.get_all_model_prefix_ratios(body, model_names)
            if ratios:
                cache_hits = []
                for model in active_models:
                    ratio = float(ratios.get(model.model_name) or 0.0)
                    if ratio > self.PREFIX_CACHE_AUTO_HIT_THRESHOLD:
                        cache_hits.append(model)
                if len(cache_hits) == 1:
                    return cache_hits[0]
        return None

    def _resolve_sticky_model(self, context: ServerSelectionContext) -> Any | None:
        session = getattr(context, "session", None)
        if not isinstance(session, str) or not session:
            return None

        choices = RequestRepository.list_recent_session_choices(session)
        # Choices often repeat the same model id; resolve each id once per
        # request instead of hitting the models table per choice.
        models: dict[int, Any] = {}
        for choice in choices:
            if not self.is_sticky_anchor_result(choice.get("router_result")):
                continue
            model_id = choice.get("model_id")
            if model_id not in models:
                models[model_id] = ModelRepository.get_by_id(model_id)
            model = models[model_id]
            if model is not None and self._model_is_healthy(model.id):
                return model
        return None

    def _model_pool(self, model_id: int) -> list:
        # Reuse the per-request candidate memo the dispatcher hands in, so the
        # later candidate selection for the same model does not re-query the DB.
        if self.holders_for_model is not None:
            return self.holders_for_model(model_id)
        return ServerRepository.list_pd_holders(model_id, vip=False)

    def _model_is_healthy(self, model_id: int) -> bool:
        # Healthy means at least one routable server with a closed circuit.
        # list_pd_holders already drops offline, soft-deleted, VIP and
        # cooldown-unexpired circuit-open servers, so a non-empty pool
        # without a closed server is exactly the probe tier: half-open
        # servers with spare probe capacity, which may still be down and
        # must not be trusted for model selection.
        return any(
            server.circuit_state == "closed" for server in self._model_pool(model_id)
        )

    @staticmethod
    def is_sticky_anchor_result(router_result: str | None) -> bool:
        # router_result is "{origin_model}:{decision}..." so the decision token
        # is never at the start; use substring membership, not a prefix check.
        # forced_session_routing (issue #357) is a policy rewrite rather than a
        # per-session model choice, so it must not pin the session either.
        if not router_result:
            return False
        return (
            "small_request_routing" not in router_result
            and "multimodal_bypass" not in router_result
            and "forced_session_routing" not in router_result
        )

    @staticmethod
    def _user_prompt_count_from_body(body: bytes, parsed_data: dict | None = None) -> int:
        try:
            if isinstance(parsed_data, dict):
                data = parsed_data
            else:
                data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 0
        if not isinstance(data, dict):
            return 0

        source_messages = data.get("messages")
        if not isinstance(source_messages, list):
            return 0

        return sum(
            1
            for message in source_messages
            if isinstance(message, dict) and message.get("role") == "user"
        )

    def _query_routing_llm(
        self,
        body: bytes,
        record: Any,
        context: ServerSelectionContext,
        active_models: list[Any],
        model_names: list[str],
        target_models: list[Any] | None = None,
    ) -> tuple[Any, str | None]:
        complexity, router_result = self._query_routing_complexity(
            body,
            record,
            context,
            model_names,
        )
        if complexity is None:
            # The classifier produced no usable complexity (no routing model
            # or probe, non-200, exception, invalid output, or no user query
            # to classify).
            return self._resolve_fallback_complexity(
                active_models, target_models, router_result
            )

        matched = self._models_for_complexity(active_models, complexity)
        if len(matched) == 1:
            return matched[0], router_result
        if len(matched) > 1:
            # Overlapping ranges: the score has no unique target.
            return self._resolve_fallback_complexity(
                active_models,
                target_models,
                self._multiple_models_for_complexity_result(complexity, matched),
            )

        if target_models is None:
            return self._resolve_fallback_complexity(
                active_models, None, self._no_model_for_complexity_result(complexity)
            )
        return self._resolve_unavailable_complexity(
            complexity, active_models, target_models
        )

    def _resolve_unavailable_complexity(
        self,
        complexity: int,
        healthy_models: list[Any],
        target_models: list[Any],
    ) -> tuple[Any, str | None]:
        """Pick a target when no healthy model covers this complexity.

        Reached only when ``healthy_models`` is a strict, non-empty subset of
        ``target_models``: the caller substitutes the full target set when
        nothing is healthy anywhere, and a single match on that set returns
        before reaching this method.
        """
        matched_targets = self._models_for_complexity(target_models, complexity)
        if not matched_targets:
            # No target range covers this complexity at all: a configuration
            # gap, not an outage — route as the fallback complexity.
            return self._resolve_fallback_complexity(
                healthy_models,
                target_models,
                self._no_model_for_complexity_result(complexity),
            )

        # Every model covering this complexity is unavailable. Its half-open
        # servers still accept limited probe traffic (half_open_probe_limit),
        # which is the in-band recovery path: one successful request closes
        # the circuit and returns the model to the healthy set, while cooldown
        # expiry paces the retries.
        if self._availability_probe_enabled():
            probe_model = next(
                (model for model in matched_targets if self._model_pool(model.id)),
                None,
            )
            if probe_model is not None:
                return probe_model, self._availability_probe_result(complexity)

        survivor = (
            healthy_models[0]
            if len(healthy_models) == 1
            else self._pick_least_loaded(healthy_models)
        )
        return survivor, self._availability_fallback_result(
            complexity, matched_targets
        )

    def _resolve_fallback_complexity(
        self,
        healthy_models: list[Any],
        target_models: list[Any] | None,
        reason_result: str | None,
    ) -> tuple[Any, str | None]:
        """Route a request without a usable complexity target as ``FALLBACK_COMPLEXITY``.

        Reached when the classifier produced no score, or when the scored
        complexity has no unique target (overlapping ranges, a range gap).
        ``reason_result`` says which and is kept as the detail of the
        recorded decision. There is no fallback model: the request goes to
        whatever target serves the fallback complexity, through the same
        availability rules as a real score.
        """
        complexity = self.FALLBACK_COMPLEXITY
        router_result = self._fallback_complexity_result(complexity, reason_result)
        matched = self._models_for_complexity(healthy_models, complexity)
        if matched:
            # Normally exactly one target covers the fallback complexity.
            # Ranges overlapping it as well are settled by lowest id rather
            # than reported as another ambiguity.
            return matched[0], router_result
        if target_models and self._models_for_complexity(target_models, complexity):
            # Covered only by unavailable targets: the regular availability
            # ladder (half-open probe, then divert to a survivor) applies.
            return self._resolve_unavailable_complexity(
                complexity, healthy_models, target_models
            )
        # Nothing covers the fallback complexity (the configured scale does
        # not start at 1): the simplest configured tier is the nearest target.
        return (
            min(
                healthy_models,
                key=lambda model: (model.complexity_min, model.id),
                default=None,
            ),
            router_result,
        )

    def _query_routing_complexity(
        self,
        body: bytes,
        record: Any,
        context: ServerSelectionContext,
        model_names: list[str] | None = None,
    ) -> tuple[int | None, str | None]:
        routing_models = ModelRepository.get_routing_models()
        if not routing_models:
            return None, self._routing_unavailable_result(
                "missing_routing_model",
                "no routing model configured",
            )

        routing_model = self._pick_routing_model(routing_models)
        if routing_model is None:
            return None, self._routing_unavailable_result()

        self._ensure_system_prompt(model_names)
        # Reuse the parsed JSON threaded on the context so the routing payload
        # is built without re-parsing the request body (Action 5).
        payload = self._build_routing_payload(
            routing_model.model_name, body, getattr(context, "body_data", None)
        )
        if len(payload.get("messages", [])) <= 1:
            return None, "no_user_query"

        # Ask the routing model through the RoutingProbe port (design D11): the
        # forwarding layer re-enters its own pipeline with skip_rewrite=True,
        # so the choosing request follows the same PD-aware logic as any
        # client request (candidate filter, cluster-aware chooser, two-phase
        # prefill -> decode dispatch, retries) and is recorded with the
        # llm-choosing conventions (ip_id=0, user_agent="llm-choosing").
        # Recursion terminates because the probe policy never re-enters auto
        # routing.
        if self.probe is None:
            return None, self._routing_unavailable_result(
                "missing_routing_probe", "no routing probe configured"
            )
        try:
            # timeout=None: the probe enforces its own configured choosing
            # budget (proxy.llm_choosing_timeout_seconds).
            probe = self.probe.ask(getattr(context, "ctx", None), routing_model, payload)
        except Exception as exc:
            router_result = self._routing_exception_result(exc)
            self._log_probe_error(record.id, f"Routing LLM error: {str(exc)}")
            return None, router_result

        if not probe.ok:
            return None, self._routing_response_error_result(probe)

        try:
            result = (
                json.loads(bytes(probe.content).decode("utf-8"))
                .get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                .strip()
            )
        except Exception as exc:
            router_result = self._routing_exception_result(
                exc,
                status_code=probe.status_code,
            )
            self._log_probe_error(record.id, f"Routing LLM error: {str(exc)}")
            return None, router_result

        complexity = self._routing_complexity(result)
        if complexity is None:
            return None, self._invalid_routing_result(result)

        return complexity, self._complexity_routing_result(complexity)

    @staticmethod
    def _log_probe_error(request_id: int, message: str) -> None:
        try:
            append_request_log(request_id, message)
        except Exception:  # noqa: BLE001 — diagnostics must never break routing
            pass

    def _pick_routing_model(self, routing_models: list[Any]) -> Any | None:
        """Pick the routing model with the least-loaded PD-aware candidate pool.

        The old server-level pick chose the globally least-workload routing
        server and used its model; the winning pool's minimum equals that
        global minimum, so the same model is chosen while the actual server is
        picked inside forward_internal (cluster-aware). Decoders and
        decoder-less prefillers are excluded by list_pd_holders.
        """
        return self._pick_least_loaded(routing_models)

    def _pick_least_loaded(self, models: list[Any]) -> Any | None:
        """Model whose PD-aware candidate pool is least loaded.

        A pool's load is its minimum workload/weight; models without routable
        servers are skipped; ties break randomly.
        """
        best_models: list[Any] = []
        best_load: float | None = None
        for model in models:
            servers = self._model_pool(model.id)
            if not servers:
                continue
            load = min(
                int(getattr(server, "workload", 0) or 0) / effective_weight(server)
                for server in servers
            )
            if best_load is None or load < best_load:
                best_models, best_load = [model], load
            elif load == best_load:
                best_models.append(model)
        return random.choice(best_models) if best_models else None

    def _routing_response_error_result(self, probe: ProbeResponse) -> str:
        status_code = probe.status_code
        message = probe.fail_reason or extract_fail_reason(
            bytes(probe.content), probe.reason or "routing request failed"
        )
        return self._format_router_result("routing_failed", status_code, message)

    def _routing_exception_result(
        self,
        exc: Exception,
        status_code: int | None = None,
    ) -> str:
        return self._format_router_result("routing_error", status_code, str(exc))

    def _routing_unavailable_result(
        self,
        code: str = "missing_routing_server",
        message: str = "no available routing server",
    ) -> str:
        return self._format_router_result("routing_failed", code, message)

    def _invalid_routing_result(self, result: str) -> str:
        detail = self._compact_router_message(result) or "empty routing result"
        return self._format_router_result(
            "routing_failed",
            "invalid_routing_result",
            f"router returned no valid complexity: {detail}",
        )

    def _no_model_for_complexity_result(self, complexity: int) -> str:
        return self._format_router_result(
            "routing_failed",
            "no_model_for_complexity",
            f"complexity {complexity} has no matching auto-routing target model",
        )

    @staticmethod
    def _fallback_complexity_result(complexity: int, reason_result: str | None) -> str:
        # Same shape as the availability decisions (complexity:<score>:<kind>:
        # <detail>), with the reason there is no usable target as the detail.
        # Like them it is a session-sticky anchor.
        detail = AutoRouteAlgorithm._compact_router_message(reason_result) or "routing_failed"
        return f"complexity:{complexity}:fallback:{detail}"[:300]

    @staticmethod
    def _availability_probe_result(complexity: int) -> str:
        return f"complexity:{complexity}:availability_probe"

    @staticmethod
    def _availability_fallback_result(
        complexity: int,
        skipped_models: list[Any],
    ) -> str:
        skipped = ",".join(str(model.model_name) for model in skipped_models)
        detail = AutoRouteAlgorithm._compact_router_message(
            f"targets unavailable ({skipped})"
        )
        return f"complexity:{complexity}:availability_fallback:{detail}"

    @staticmethod
    def _availability_probe_enabled() -> bool:
        return bool(
            APP_CONFIG.get("router", {}).get("availability_probe_enabled", True)
        )

    def _multiple_models_for_complexity_result(
        self,
        complexity: int,
        models: list[Any],
    ) -> str:
        model_names = ",".join(str(model.model_name) for model in models)
        return self._format_router_result(
            "routing_failed",
            "multiple_models_for_complexity",
            f"complexity {complexity} matched multiple auto-routing target models: {model_names}",
        )

    @staticmethod
    def _complexity_routing_result(complexity: int) -> str:
        return f"complexity:{complexity}"

    @classmethod
    def _routing_complexity(cls, result: str) -> int | None:
        text = str(result or "")
        try:
            parsed = json.loads(cls._strip_json_fence(text))
        except (TypeError, json.JSONDecodeError):
            return cls._extract_complexity_number(text)

        value = parsed.get("complexity") if isinstance(parsed, dict) else parsed
        complexity = cls._complexity_from_value(value)
        if complexity is not None:
            return complexity
        return cls._extract_complexity_number(text)

    @staticmethod
    def _complexity_from_value(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            complexity = value
        elif isinstance(value, str) and value.strip().isdigit():
            complexity = int(value.strip())
        else:
            return None
        return complexity if 1 <= complexity <= 10 else None

    @staticmethod
    def _extract_complexity_number(text: str) -> int | None:
        for match in re.finditer(r"(?<![\d.])(10|[1-9])(?!\.\d)(?!\d)", str(text or "")):
            return int(match.group(1))
        return None

    @staticmethod
    def _models_for_complexity(models: list[Any], complexity: int) -> list[Any]:
        return [
            model
            for model in models
            if model.complexity_min is not None
            and model.complexity_max is not None
            and model.complexity_min <= complexity <= model.complexity_max
        ]

    @staticmethod
    def _strip_json_fence(result: str) -> str:
        text = str(result or "").strip()
        if not text.startswith("```"):
            return text
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()

    @staticmethod
    def _format_router_result(
        prefix: str,
        status_code: int | str | None,
        message: str,
    ) -> str:
        code = str(status_code) if status_code is not None else "exception"
        detail = AutoRouteAlgorithm._compact_router_message(message)
        return f"{prefix}:{code}:{detail}"[:300]

    @staticmethod
    def _compact_router_message(message: Any) -> str:
        return " ".join(str(message or "").split())

    def _ensure_system_prompt(self, model_names: list[str] | None = None) -> None:
        if self._router_system_prompt is not None:
            return

        prompt_path = APP_CONFIG.get("router", {}).get(
            "system_prompt_path",
            "router/assets/router_system_prompt.md",
        )
        try:
            with open(prompt_path, "r") as prompt_file:
                self._router_system_prompt = prompt_file.read()
        except Exception:
            self._router_system_prompt = (
                "You are an LLM request complexity classifier. "
                'Return only compact JSON like {"complexity":5}, '
                "where complexity is an integer from 1 to 10."
            )

    def _build_routing_payload(
        self, model_name: str, body: bytes, parsed_data: dict | None = None
    ) -> dict[str, Any]:
        payload = {
            "model": model_name,
            "messages": self._routing_messages_from_body(body, parsed_data),
            "stream": False,
            "response_format": self._routing_response_format(),
        }
        self.disable_thinking(payload)
        return payload

    @staticmethod
    def _routing_response_format() -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "routing_complexity",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "complexity": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 10,
                        }
                    },
                    "required": ["complexity"],
                    "additionalProperties": False,
                },
            },
        }

    def _routing_messages_from_body(self, body: bytes, parsed_data: dict | None = None) -> list[dict[str, Any]]:
        messages = [{"role": "system", "content": self._router_system_prompt}]
        messages.extend(self._user_messages_from_body(body, parsed_data))
        return messages

    @staticmethod
    def _user_messages_from_body(body: bytes, parsed_data: dict | None = None) -> list[dict[str, Any]]:
        try:
            if isinstance(parsed_data, dict):
                data = parsed_data
            else:
                data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []

        source_messages = data.get("messages")
        if not isinstance(source_messages, list):
            return []

        user_contents: list[str] = []
        for message in source_messages:
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                user_contents.append(content)
            elif isinstance(content, list):
                text_parts = [
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                if text_parts:
                    user_contents.append(" ".join(text_parts))

        selected = user_contents[-AutoRouteAlgorithm.ROUTING_USER_PROMPT_MESSAGE_LIMIT :]
        formatted_messages: list[dict[str, Any]] = []
        ordinals = ["1st", "2nd", "3rd"]

        for index, content in enumerate(selected):
            ordinal = ordinals[index] if index < len(ordinals) else f"{index + 1}th"
            content = AutoRouteAlgorithm._truncate_routing_user_prompt(content)
            formatted_messages.append(
                {
                    "role": "user",
                    "content": f"Here is the user's {ordinal} message:\n```\n{content}\n```\n",
                }
            )
        return formatted_messages

    @classmethod
    def _truncate_routing_user_prompt(cls, content: str) -> str:
        collapse_threshold = (
            cls.ROUTING_USER_PROMPT_CHAR_LIMIT
            * cls.ROUTING_USER_PROMPT_COLLAPSE_MULTIPLIER
        )
        if len(content) <= collapse_threshold:
            return content
        limit = cls.ROUTING_USER_PROMPT_CHAR_LIMIT
        omitted = len(content) - 2 * limit
        return (
            content[:limit]
            + f" ... collapsed {omitted} chars ... "
            + content[-limit:]
        )

    @staticmethod
    def check_context_overflow(status_code: int, context_window: int | None, fail_reason: str) -> bool:
        # The upstream server reports its own configured context window in the
        # 400 error body when a request exceeds it. A NULL context window means
        # the server advertises no limit, so it never signals overflow.
        return status_code == 400 and bool(context_window) and str(context_window) in fail_reason

    @staticmethod
    def _rewrite_body_data(
        parsed_data: dict | None,
        body: bytes,
        model_name: str,
        disable_thinking: bool,
    ) -> tuple[bytes, dict]:
        """Rewrite the body with the resolved model, reusing already-parsed JSON
        (``forwarding.body.rewrite_model``)."""
        return rewrite_model(parsed_data, body, model_name, disable_thinking)

    @staticmethod
    def disable_thinking(body_data: dict[str, Any]) -> None:
        _disable_thinking(body_data)
