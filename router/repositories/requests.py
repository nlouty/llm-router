from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http import HTTPStatus

from django.db import models
from django.utils import timezone

from router.models import Department, Ips, RequestRecord, UserIP
from router.reporting.time_buckets import format_bucket
from router.utils.target import parse_pd_decode_target, parse_pd_prefill_target


# Re-exported for callers/tests; the conventions are defined in the kernel's contracts.
from router.forwarding.contracts import LLM_CHOOSING_IP_ID, LLM_CHOOSING_USER_AGENT  # noqa: E402,F401


def is_processing_q() -> models.Q:
    """Return a Q object matching all in-flight (non-terminal) task_status values."""
    return models.Q(task_status__in=["processing", "prefilling", "decoding"])


def internal_only_q() -> models.Q:
    """Rows served by internal servers only (issue #308): external-provider
    rows carry ``router_result = "external:<provider>:<model>"``; NULL or any
    other prefix (``auto:``, ``user-model:``, ...) means internal serving."""
    return models.Q(router_result__isnull=True) | ~models.Q(
        router_result__startswith="external:"
    )


def filter_by_provider(qs: models.QuerySet, provider: str | None) -> models.QuerySet:
    """Optional ``provider`` statistics filter (issue #371).

    ``internal`` keeps the rows served by the ``servers`` table (self-hosted,
    固态自有 - the ``internal_only_q`` set); any other value is an
    ``external_routes.name`` label (e.g. ``Turing``, 图灵资源), matched
    case-insensitively as the ``external:<provider>:`` prefix of
    ``router_result``. A row counts for the resource that actually served it
    (backup overflow and forced rules included), whatever its ``zone``.
    ``None`` or blank leaves ``qs`` untouched.
    """
    if not provider:
        return qs
    if provider.lower() == "internal":
        return qs.filter(internal_only_q())
    return qs.filter(router_result__istartswith=f"external:{provider}:")


def employee_scope_q(employee_no: str) -> models.Q | None:
    """Request filter for one employee's footprint, or ``None`` when unknown.

    Mirrors the concurrency scope (issue #301): every non-deleted ``user_ips``
    row of the employee contributes its id (apikey or IP-backed) and, when
    IP-backed, its ``ip_id``. Invalidated rows are kept as tombstones so
    historical requests whose ``user_ip_id`` points at them still resolve.
    """
    from router.models import UserIP

    user_ip_ids: set[int] = set()
    ip_ids: set[int] = set()
    for row in UserIP.objects.filter(
        employee_no__iexact=employee_no, deleted_at__isnull=True
    ).values("id", "ip_id"):
        user_ip_ids.add(row["id"])
        if row["ip_id"] and row["ip_id"] > 0:
            ip_ids.add(row["ip_id"])
    if not user_ip_ids and not ip_ids:
        return None
    return concurrency_scope_q(sorted(user_ip_ids), sorted(ip_ids))


def resolve_group_employee_numbers(groups: list[dict]) -> list[tuple[dict, str]]:
    """``(row, employee_no)`` for each grouped request row, the owner resolved
    by ``_OwnerDirectory`` (the request's apikey row first, then the IP's valid
    ``user_ips`` row, else ``"stale"``; soft-deleted credential rows count as
    absent) — the same resolution ``summarize_success_by_employee_and_ip`` uses.
    """
    directory = _OwnerDirectory.load(groups)
    resolved = []
    for row in groups:
        owner = directory.resolve_owner(row)
        resolved.append((row, owner.employee_no if owner is not None else "stale"))
    return resolved


def concurrency_scope_q(user_ip_ids: list[int] | None, ip_ids: list[int] | None) -> models.Q:
    """Rows belonging to a concurrency scope: any of the ``user_ips`` row ids
    OR any of the bound IP ids (issue #301). Falsy when both lists are empty;
    callers must skip filtering then (``.filter(Q())`` would match every row)."""
    scope = models.Q()
    if user_ip_ids:
        scope |= models.Q(user_ip_id__in=user_ip_ids)
    if ip_ids:
        scope |= models.Q(ip_id__in=ip_ids)
    return scope


_EXTRA_STATUS_PHRASES = {
    499: "Client Closed Request",
}

# requests.vllm_id width (RequestRecord.vllm_id): a PD pair is ~92 chars with
# vllm's 41-char ``chatcmpl-<uuid>`` ids.
VLLM_ID_MAX_LENGTH = 200


def _status_text(code: int) -> str:
    try:
        phrase = HTTPStatus(code).phrase
    except ValueError:
        phrase = _EXTRA_STATUS_PHRASES.get(code, "")
    return f"{code} {phrase}".rstrip()


@dataclass
class _StaleHoldings:
    """Resources still held by stale in-flight records, each keyed by its target."""

    processing_targets: dict[str, int] = field(default_factory=dict)  # target_pod_ip -> count (non-PD)
    external_targets: dict[str, int] = field(default_factory=dict)  # "<base_url>#k<id>" -> count (issue #373)
    prefilling_targets: dict[str, int] = field(default_factory=dict)  # prefiller base_url -> count
    decoding_workload: dict[str, int] = field(default_factory=dict)  # decoder base_url -> count
    decoder_tokens: dict[str, float] = field(default_factory=dict)  # decoder base_url -> active_tokens sum

    def collect(self, record: RequestRecord) -> None:
        """Count what one stale record still holds; each phase holds different resources."""
        target = record.target_pod_ip or ""
        if record.task_status == "prefilling":
            self._bump(self.prefilling_targets, parse_pd_prefill_target(target))
        elif record.task_status == "decoding":
            decoder = parse_pd_decode_target(target)
            self._bump(self.decoding_workload, decoder)
            self._bump(self.decoder_tokens, decoder, float(record.input_token_cnt or 0))
        elif record.task_status == "processing" and target:
            # An external request holds a provider key, not a server.
            if (record.router_result or "").startswith("external:"):
                self._bump(self.external_targets, target)
            else:
                self._bump(self.processing_targets, target)

    @staticmethod
    def _bump(counts: dict, key: str | None, amount: float = 1) -> None:
        if key is not None:
            counts[key] = counts.get(key, 0) + amount

    def release(self) -> None:
        """Hand every held resource back to its owner (atomic workload decrements)."""
        from router.repositories.external import ExternalRouteRepository
        from router.repositories.servers import ServerRepository

        if self.processing_targets:
            ServerRepository.decrement_workload_by_targets(self.processing_targets)
        if self.external_targets:
            ExternalRouteRepository.decrement_workload_by_targets(self.external_targets)
        if self.prefilling_targets:
            ServerRepository.decrement_workload_by_targets(self.prefilling_targets)
        # Decoder: decrement workload + release active_tokens on the exact
        # rows — qualified targets carry the owning row's id (issue #310).
        if self.decoding_workload:
            ServerRepository.decrement_workload_by_targets(self.decoding_workload)
        if self.decoder_tokens:
            ServerRepository.release_active_tokens_by_targets(self.decoder_tokens)


@dataclass
class _OwnerDirectory:
    """Lookups that resolve an aggregated ``(user_ip_id, ip_id)`` group to the
    ``user_ips`` row owning its employee number (issue #295), plus the
    department rows those owners point at."""

    ips: dict[int, str]  # ip_id -> address
    credentials: dict[int, UserIP]  # user_ip_id -> the row the request authenticated with
    ip_users: dict[int, UserIP]  # ip_id -> the IP-backed user_ips row
    departments: dict[int, Department] = field(default_factory=dict)  # department_id -> row

    @classmethod
    def load(cls, groups: list[dict]) -> _OwnerDirectory:
        """Load the ips / user_ips rows the groups refer to; soft-deleted rows are absent."""
        ip_ids = sorted({row.get("ip_id") for row in groups if row.get("ip_id")})
        user_ip_ids = sorted({row.get("user_ip_id") for row in groups if row.get("user_ip_id")})
        return cls(
            ips={obj.id: obj.ip for obj in Ips.objects.filter(id__in=ip_ids, deleted_at__isnull=True)},
            # A credential row that is soft-deleted counts as "no apikey".
            credentials={
                obj.id: obj for obj in UserIP.objects.filter(id__in=user_ip_ids, deleted_at__isnull=True)
            },
            ip_users={
                obj.ip_id: obj
                for obj in UserIP.objects.filter(
                    ip_id__in=ip_ids, is_valid=True, deleted_at__isnull=True
                )
            },
        )

    def load_departments(self, owners: Iterable[UserIP | None]) -> None:
        """Load the department rows the owners belong to (soft-deleted rows are absent)."""
        dept_ids = [owner.department_id for owner in owners if owner and owner.department_id]
        self.departments = {
            dept.id: dept for dept in Department.objects.filter(id__in=dept_ids, deleted_at__isnull=True)
        }

    def resolve_owner(self, group: dict) -> UserIP | None:
        """employee_no priority: the request's credential row (when it is an apikey
        carrying one), then the IP's own row; ``None`` leaves it unresolved."""
        credential = self.credentials.get(group.get("user_ip_id"))
        if credential is not None and credential.apikey and credential.employee_no:
            return credential
        ip_user = self.ip_users.get(group.get("ip_id"))
        if ip_user is not None and ip_user.employee_no:
            return ip_user
        return None

    def department_of(self, owner: UserIP | None) -> Department | None:
        """The owner's department row, or ``None`` for an unresolved owner or id."""
        if owner is None or not owner.department_id:
            return None
        return self.departments.get(owner.department_id)


@dataclass(frozen=True)
class _SuccessFilters:
    """Row filters applied after the Python-side merge; ``None`` or ``"all"`` disables one."""

    dept1: str | None = None
    dept2: str | None = None
    dept3: str | None = None
    dept4: str | None = None
    employee_no: list[str] | None = None
    user_name: list[str] | None = None
    ip: list[str] | None = None

    def matches(self, entry: dict, owner: UserIP | None, dept: Department | None) -> bool:
        """Whether the merged ``entry`` (with its owner and department) passes every filter."""
        if not self._matches_department(dept):
            return False
        if self.employee_no and entry["employee_no"] not in self.employee_no:
            return False
        if self.user_name and ((owner.user_name if owner else "") or "") not in self.user_name:
            return False
        if self.ip and entry["ip"] not in self.ip:
            return False
        return True

    def _matches_department(self, dept: Department | None) -> bool:
        actual = (dept.dept1, dept.dept2, dept.dept3, dept.dept4) if dept else ("", "", "", "")
        for wanted, have in zip((self.dept1, self.dept2, self.dept3, self.dept4), actual):
            if wanted and wanted != "all" and have != wanted:
                return False
        return True


def _merge_success_groups(groups: list[dict], directory: _OwnerDirectory) -> dict[tuple[str, str], dict]:
    """Second-stage merge in Python: one (employee_no, ip) may come from several
    user_ip_ids (e.g. several blank-employee keys falling back to the same IP)."""
    merged: dict[tuple[str, str], dict] = {}
    for row in groups:
        owner = directory.resolve_owner(row)
        employee_no = owner.employee_no if owner is not None else "stale"
        key = (employee_no, directory.ips.get(row["ip_id"], ""))
        ip_user = directory.ip_users.get(row["ip_id"])
        entry = merged.setdefault(key, _success_entry(employee_no, key[1], ip_user, owner))
        entry["access_count"] += row["access_count"]
        entry["prefix_cache"] += row["prefix_cache"] or 0
        entry["input_token"] += row["input_token"] or 0
        entry["output_token"] += row["output_token"] or 0
    return merged


def _success_entry(employee_no: str, ip: str, ip_user: UserIP | None, owner: UserIP | None) -> dict:
    """A zeroed result row; ``ip_employee_no`` is the IP's own employee number, for
    checking that the apikey and the IP belong to the same person."""
    return {
        "employee_no": employee_no,
        "ip": ip,
        "ip_employee_no": ip_user.employee_no if ip_user is not None else "",
        "access_count": 0,
        "prefix_cache": 0,
        "input_token": 0,
        "output_token": 0,
        "owner": owner,
    }


def _finalize_success_entry(entry: dict, owner: UserIP | None, dept: Department | None) -> dict:
    """Attach the owner's user/charge and its department chain; drop the helper ``owner``."""
    entry.pop("owner")
    entry["user_name"] = owner.user_name if owner else ""
    entry["user_charge"] = owner.user_charge if owner else ""
    entry["dept1"] = dept.dept1 if dept else ""
    entry["dept2"] = dept.dept2 if dept else ""
    entry["dept3"] = dept.dept3 if dept else ""
    entry["dept4"] = dept.dept4 if dept else ""
    return entry


class RequestRepository:
    @staticmethod
    def external_requests():
        return RequestRecord.objects.exclude(ip_id=LLM_CHOOSING_IP_ID)

    @staticmethod
    def create_processing(
        ip_id: int | None,
        model_id: int,
        is_stream: bool,
        user_agent: str | None,
        user_ip_id: int = 0,
        vip: bool = False,
        estimate_tokens: int = 0,
        session: str | None = None,
        zone: str = "YELLOW",
    ) -> RequestRecord:
        return RequestRecord.objects.create(
            user_ip_id=user_ip_id,
            vip=vip,
            ip_id=ip_id,
            send_time=timezone.now(),
            model_id=model_id,
            task_status="processing",
            is_stream=is_stream,
            user_agent=(user_agent or "")[:500],
            input_token_cnt=0,
            output_token_cnt=0,
            attempt_count=0,
            prefix_cache=0.0,
            final_prefix_cache=0,
            last_match=None,
            estimate_tokens=estimate_tokens,
            session=(session or "")[:255] or None,
            zone=(zone or "YELLOW")[:10],
        )

    @staticmethod
    def create_blocked(
        ip_id: int | None,
        model_id: int,
        is_stream: bool | None,
        user_agent: str | None,
        status_code: int,
        fail_reason: str,
        user_ip_id: int = 0,
        vip: bool = False,
        estimate_tokens: int = 0,
        zone: str = "YELLOW",
    ) -> RequestRecord:
        now = timezone.now()
        return RequestRecord.objects.create(
            user_ip_id=user_ip_id,
            vip=vip,
            ip_id=ip_id,
            send_time=now,
            end_time=now,
            latency=0,
            model_id=model_id,
            input_token_cnt=0,
            output_token_cnt=0,
            task_status="failed",
            status=_status_text(status_code),
            fail_reason=fail_reason[:200],
            is_stream=is_stream,
            user_agent=(user_agent or "")[:500],
            attempt_count=0,
            prefix_cache=0.0,
            final_prefix_cache=0,
            last_match=None,
            estimate_tokens=estimate_tokens,
            zone=(zone or "YELLOW")[:10],
        )

    @staticmethod
    def finish(
        record: RequestRecord,
        http_status: int,
        reason: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        target_pod_ip: str | None = None,
        model_id: int | None = None,
        task_status: str | None = None,
        attempt_count: int | None = None,
        final_prefix_cache: int = 0,
        router_result: str | None = None,
        ttft: int | None = None,
        success_note: str | None = None,
        vllm_id: str | None = None,
    ) -> None:
        end_time = timezone.now()
        record.end_time = end_time
        record.latency = int((end_time - record.send_time).total_seconds() * 1000)
        record.status = _status_text(http_status)
        record.task_status = task_status or ("success" if 200 <= http_status < 300 else "failed")
        if record.task_status == "success":
            record.fail_reason = success_note[:200] if success_note else None
        else:
            record.fail_reason = reason[:200]
        # Token counts are write-when-known (like ttft below): a PD request
        # whose prefill completed already holds the prefiller's final
        # prompt / cached-token counts (record_prefill, issue #330), and the
        # failure helpers — which pass no usage — must not reset them to 0
        # when the decode phase fails afterwards. ``vllm_id`` follows the
        # same rule (issue #383): only a terminal write that saw the
        # response's id touches the column, so a decode failure keeps the
        # prefill leg's id written by record_prefill.
        if input_tokens:
            record.input_token_cnt = input_tokens
        if output_tokens:
            record.output_token_cnt = output_tokens
        if final_prefix_cache:
            record.final_prefix_cache = final_prefix_cache
        if router_result:
            record.router_result = router_result[:300]
        update_fields = [
            "end_time",
            "latency",
            "status",
            "task_status",
            "fail_reason",
            "input_token_cnt",
            "output_token_cnt",
            "final_prefix_cache",
            "router_result",
        ]
        if vllm_id:
            record.vllm_id = vllm_id[:VLLM_ID_MAX_LENGTH]
            update_fields.append("vllm_id")
        if target_pod_ip:
            record.target_pod_ip = target_pod_ip[:500]
            update_fields.append("target_pod_ip")
        if model_id is not None:
            record.model_id = model_id
            update_fields.append("model_id")
        if attempt_count is not None:
            record.attempt_count = attempt_count
            update_fields.append("attempt_count")
        if ttft is not None:
            record.ttft = ttft
            update_fields.append("ttft")
        record.save(update_fields=update_fields)

    @staticmethod
    def record_attempt(
        record: RequestRecord,
        target_pod_ip: str | None,
        attempt_count: int,
        prefix_cache: float | None = None,
        last_match: int | None = None,
    ) -> None:
        record.attempt_count = attempt_count
        update_fields = ["attempt_count"]
        if target_pod_ip:
            record.target_pod_ip = target_pod_ip[:500]
            update_fields.append("target_pod_ip")
        if prefix_cache is not None:
            record.prefix_cache = prefix_cache
            update_fields.append("prefix_cache")
        record.last_match = last_match
        update_fields.append("last_match")
        record.save(update_fields=update_fields)

    @staticmethod
    def prefix_hit_outcome(request_id: int | None) -> tuple[float, float] | None:
        """``(predicted, actual)`` prefix-cache hit ratios of a finished request.

        predicted is the router's dispatch-time estimate (``prefix_cache``),
        actual is what the upstream usage reported (``final_prefix_cache /
        input_token_cnt``). None whenever the ratio is undefined — unknown id,
        not a success, or zero input tokens — so the issue #362 consecutive
        cache-miss eviction never acts on a failed or unfinished request.
        Primary-key lookup, like every other per-request read here.
        """
        if request_id is None:
            return None
        row = (
            RequestRecord.objects
            .filter(id=request_id)
            .values_list("prefix_cache", "final_prefix_cache", "input_token_cnt", "task_status")
            .first()
        )
        if row is None:
            return None
        predicted, cached_tokens, input_tokens, task_status = row
        if task_status != "success" or not input_tokens:
            return None
        return float(predicted or 0.0), float(cached_tokens or 0) / float(input_tokens)

    @staticmethod
    def record_model_choosing_latency(record: RequestRecord, latency_ms: int) -> None:
        record.model_choosing_latency = max(0, int(latency_ms))
        record.save(update_fields=["model_choosing_latency"])

    @staticmethod
    def record_ttft(record: RequestRecord, ttft_ms: int) -> None:
        # Persisted at the first-token moment so the value survives any later
        # failure (finish() never overwrites a non-NULL ttft).
        record.ttft = max(0, int(ttft_ms))
        record.save(update_fields=["ttft"])

    @staticmethod
    def record_vllm_id(record: RequestRecord, vllm_id: str | None) -> None:
        """The upstream response id, written the moment it is known (issue
        #383): a stream's first ``data:`` frame, so a later timeout or
        disconnect leaves the id on the row. The caller passes the value in
        its final grammar (plain id, or the PD ``P: … -- D: …`` form built by
        ``pd_vllm_id``); a PD recompute round passes the new round's pair and
        replaces the previous one."""
        if not vllm_id:
            return
        record.vllm_id = vllm_id[:VLLM_ID_MAX_LENGTH]
        record.save(update_fields=["vllm_id"])

    @staticmethod
    def cleanup_stale(
        model_id: int | None = None,
        threshold_minutes: int = 66,
        user_ip_ids: list[int] | None = None,
        ip_ids: list[int] | None = None,
    ) -> int:
        from django.db import transaction

        cutoff = timezone.now() - timedelta(minutes=threshold_minutes)
        qs = RequestRecord.objects.filter(send_time__lt=cutoff).filter(is_processing_q())
        if model_id:
            qs = qs.filter(model_id=model_id)
        scope = concurrency_scope_q(user_ip_ids, ip_ids)
        if scope:
            qs = qs.filter(scope)

        with transaction.atomic():
            stale_records = list(qs.select_for_update(skip_locked=True)[:100])
            if not stale_records:
                return 0

            # Separate records by status: each phase holds different resources.
            holdings = _StaleHoldings()
            for record in stale_records:
                holdings.collect(record)

            # Atomic status update
            RequestRecord.objects.filter(id__in=[record.id for record in stale_records]).update(
                task_status="incomplete",
                end_time=timezone.now(),
                fail_reason="stale processing",
            )
            holdings.release()
            return len(stale_records)

    @staticmethod
    def list_processing_for_concurrency(user_ip_ids: list[int], ip_ids: list[int]) -> list[dict]:
        """In-flight rows inside a concurrency scope, excluding VIP traffic (``vip = TRUE``).

        The scope is an employee footprint (issue #301): his ``user_ips`` row
        ids (apikey or IP-backed) OR the ip ids of his bound IPs. The OR is
        per row, so a request carrying his apikey *and* coming from his IP
        still counts exactly once. Anonymous traffic passes its single IP.
        VIP-channel and VIP-identity requests are accounted separately by VIP
        scaling, so they must not be counted against a user's concurrency
        bucket.
        """
        scope = concurrency_scope_q(user_ip_ids, ip_ids)
        if not scope:
            return []
        return list(
            RequestRecord.objects.filter(is_processing_q())
            .exclude(vip=True)
            .filter(scope)
            .values("model_id", "router_result")
        )

    @staticmethod
    def list_recent_session_choices(session: str, limit: int = 10) -> list[dict]:
        """Recent committed model choices for one session, newest first.

        No time bound: the newest anchor wins however old it is (issue #313),
        so a session keeps its model until that model stops serving. Only
        rows that already carry a concrete model and a router_result are
        returned; callers decide which of those results count as sticky anchors.
        """
        if not session:
            return []
        return list(
            RequestRecord.objects.filter(
                session=session,
                model_id__gt=0,
                router_result__isnull=False,
            )
            .order_by("-send_time", "-id")
            .values("id", "model_id", "router_result")[:limit]
        )

    @staticmethod
    def last_session_target(session: str | None, exclude_request_id: int | None = None) -> str | None:
        """``target_pod_ip`` of the session's last dispatched request (issue #381).

        Newest first by ``send_time`` then ``id`` — the order of
        ``list_recent_session_choices`` — skipping the requesting row and rows
        that never reached a server (no target yet). The raw string is
        returned in whichever format the attempt wrote it (``router/utils/
        target.py``); ``None`` without a session or predecessor, which the
        harness retry treats as "nothing to avoid".
        """
        if not session:
            return None
        qs = RequestRecord.objects.filter(session=session).exclude(target_pod_ip__isnull=True).exclude(target_pod_ip="")
        if exclude_request_id:
            qs = qs.exclude(id=exclude_request_id)
        target = qs.order_by("-send_time", "-id").values_list("target_pod_ip", flat=True).first()
        return target or None

    @staticmethod
    def count_processing_by_targets(targets: list[str]) -> dict[str, int]:
        if not targets:
            return {}
        return {
            row["target_pod_ip"]: row["count"]
            for row in RequestRecord.objects.filter(target_pod_ip__in=targets).filter(is_processing_q())
            .values("target_pod_ip")
            .annotate(count=models.Count("id"))
        }

    @staticmethod
    def count_vip_processing(model_id: int) -> int:
        return RequestRecord.objects.filter(
            vip=True, model_id=model_id
        ).filter(is_processing_q()).count()

    @staticmethod
    def count_distinct_ips(
        start: datetime, end: datetime, zone: str | None = None, provider: str | None = None
    ) -> int:
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            ip_id__isnull=False,
            task_status="success",
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        return qs.values("ip_id").distinct().count()

    @staticmethod
    def count_success_requests(
        start: datetime, end: datetime, zone: str | None = None, provider: str | None = None
    ) -> int:
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        return qs.count()

    @staticmethod
    def count_success_requests_by_model(
        start: datetime,
        end: datetime,
        model_id: int,
        zone: str | None = None,
        provider: str | None = None,
    ) -> int:
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
            model_id=model_id,
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        return qs.count()

    @staticmethod
    def count_success_requests_grouped_by_model(
        start: datetime,
        end: datetime,
        model_ids: list[int],
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict[int, int]:
        if not model_ids:
            return {}
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
            model_id__in=model_ids,
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        return {
            row["model_id"]: row["count"]
            for row in qs.values("model_id").annotate(count=models.Count("id"))
        }

    @staticmethod
    def count_success_by_user_agent(
        start: datetime,
        end: datetime,
        employee_no: str | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict[str, int]:
        """Successful requests grouped by raw ``user_agent`` (agent type).

        Internal routing rows (``ip_id = 0``) are excluded. ``start``/``end``
        are required on purpose: the group-by has no index on ``user_agent``,
        so an unbounded aggregate would sequential-scan the whole ``requests``
        table (seconds of CPU on a 30M-row table). With a ``send_time`` range
        the query is served by ``idx_requests_success_send``. An unknown
        employee yields ``{}``.
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
        )
        if employee_no:
            scope = employee_scope_q(employee_no)
            if scope is None:
                return {}
            qs = qs.filter(scope)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)

        counts: dict[str, int] = {}
        for row in (
            qs.values("user_agent")
            .annotate(count=models.Count("id"))
            .order_by("-count")
        ):
            key = row["user_agent"] or ""
            counts[key] = counts.get(key, 0) + row["count"]
        return counts

    @staticmethod
    def summarize_success_by_user_agent(
        start: datetime, end: datetime, zone: str | None = None, provider: str | None = None
    ) -> dict[str, dict]:
        """Per-user_agent usage summary for successful external requests.

        Groups by raw ``user_agent`` and reports token sums, request count and
        distinct user count. Users are deduplicated by resolved employee
        number (apikey row first, then the IP's ``user_ips`` row, else
        ``"stale"``), matching ``summarize_success_by_employee_and_ip``.
        Internal routing rows (``ip_id = 0``) are excluded.
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
            ip_id__isnull=False,
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        groups = list(
            qs.values("user_agent", "user_ip_id", "ip_id").annotate(
                request_count=models.Count("id"),
                input_token_cnt=models.Sum("input_token_cnt"),
                output_token_cnt=models.Sum("output_token_cnt"),
                final_prefix_cache=models.Sum("final_prefix_cache"),
            )
        )
        if not groups:
            return {}

        stats: dict[str, dict] = {}
        users_by_agent: dict[str, set[str]] = defaultdict(set)
        for row, employee_no in resolve_group_employee_numbers(groups):
            key = row["user_agent"] or ""
            entry = stats.setdefault(
                key,
                {
                    "input_token_cnt": 0,
                    "output_token_cnt": 0,
                    "final_prefix_cache": 0,
                    "user_count": 0,
                    "request_count": 0,
                },
            )
            entry["input_token_cnt"] += row["input_token_cnt"] or 0
            entry["output_token_cnt"] += row["output_token_cnt"] or 0
            entry["final_prefix_cache"] += row["final_prefix_cache"] or 0
            entry["request_count"] += row["request_count"]
            users_by_agent[key].add(employee_no)

        for key, entry in stats.items():
            entry["user_count"] = len(users_by_agent[key])
        return stats

    @staticmethod
    def summarize_success_tokens_by_user(
        start: datetime,
        end: datetime,
        user_agent: str | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict[str, dict]:
        """Per-user token sums for successful external requests.

        Users are keyed by resolved employee number (apikey row first, then the
        IP's ``user_ips`` row, else ``"stale"``). ``user_agent`` optionally
        filters requests by case-insensitive substring match. Internal routing
        rows (``ip_id = 0``) are excluded.
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
            ip_id__isnull=False,
        )
        if user_agent:
            qs = qs.filter(user_agent__icontains=user_agent)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)

        groups = list(
            qs.values("user_ip_id", "ip_id").annotate(
                input_token_cnt=models.Sum("input_token_cnt"),
                output_token_cnt=models.Sum("output_token_cnt"),
                final_prefix_cache=models.Sum("final_prefix_cache"),
            )
        )
        if not groups:
            return {}

        stats: dict[str, dict] = {}
        for row, employee_no in resolve_group_employee_numbers(groups):
            entry = stats.setdefault(
                employee_no,
                {
                    "input_token_cnt": 0,
                    "output_token_cnt": 0,
                    "final_prefix_cache": 0,
                },
            )
            entry["input_token_cnt"] += row["input_token_cnt"] or 0
            entry["output_token_cnt"] += row["output_token_cnt"] or 0
            entry["final_prefix_cache"] += row["final_prefix_cache"] or 0
        return stats

    @staticmethod
    def list_non_ok_requests(
        start: datetime, end: datetime, zone: str | None = None, provider: str | None = None
    ) -> list[dict]:
        """External requests in ``[start, end]`` whose status is not "200 OK".

        NULL status is included. Internal routing rows (``ip_id = 0``) are
        excluded. Every ``requests`` column is returned, enriched with the
        client ``ip``, ``model_name`` and the resolved user's ``employee_no`` /
        ``user_name`` (apikey row first, then the IP's valid ``user_ips`` row;
        empty when unresolved).
        """
        from router.models import Ips, Model, UserIP

        qs = RequestRepository.external_requests().filter(
            send_time__gte=start, send_time__lte=end
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        rows = list(
            qs.exclude(status="200 OK")
            .values()
            .order_by("-send_time", "-id")
        )
        if not rows:
            return []

        ip_ids = sorted({row["ip_id"] for row in rows if row["ip_id"]})
        credential_ids = sorted({row["user_ip_id"] for row in rows if row["user_ip_id"]})
        model_ids = sorted({row["model_id"] for row in rows if row["model_id"]})

        ips_map = {
            obj.id: obj.ip
            for obj in Ips.objects.filter(id__in=ip_ids, deleted_at__isnull=True)
        }
        models_map = {
            obj.id: obj.model_name
            for obj in Model.objects.filter(id__in=model_ids)
        }
        credentials_map = {
            obj.id: obj
            for obj in UserIP.objects.filter(id__in=credential_ids, deleted_at__isnull=True)
        }
        ip_user_map = {
            obj.ip_id: obj
            for obj in UserIP.objects.filter(
                ip_id__in=ip_ids, is_valid=True, deleted_at__isnull=True
            )
        }

        result = []
        for row in rows:
            credential = credentials_map.get(row["user_ip_id"])
            ip_user = ip_user_map.get(row["ip_id"])
            owner = None
            if credential is not None and credential.apikey and credential.employee_no:
                owner = credential
            elif ip_user is not None and ip_user.employee_no:
                owner = ip_user

            result.append(
                {
                    **row,
                    "ip": ips_map.get(row["ip_id"], ""),
                    "model_name": models_map.get(row["model_id"], ""),
                    "employee_no": owner.employee_no if owner else "",
                    "user_name": owner.user_name if owner else "",
                }
            )
        return result

    @staticmethod
    def average_latency_by_bucket(
        start: datetime,
        end: datetime,
        bucket_expr,
        model_id: int | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict:
        # Provider-served rows are latency data too (issue #373: a primary
        # model has no other rows); ``provider=internal`` restores the
        # servers-only view the latency charts had under issue #308.
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
            latency__isnull=False,
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        return {
            row["bucket"]: row["avg_latency"]
            for row in qs.annotate(bucket=bucket_expr).values("bucket").annotate(avg_latency=models.Avg("latency")).order_by("bucket")
        }

    @staticmethod
    def count_success_by_bucket(
        start: datetime,
        end: datetime,
        model_id: int | None,
        bucket_expr,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict:
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        
        return {
            row["bucket"]: row["count"]
            for row in qs.annotate(bucket=bucket_expr)
            .values("bucket")
            .annotate(count=models.Count("id"))
            .order_by("bucket")
        }

    @staticmethod
    def count_distinct_ips_by_bucket(
        start: datetime,
        end: datetime,
        model_id: int | None,
        bucket_expr,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict:
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success",
            ip_id__isnull=False,
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)

        return {
            row["bucket"]: row["count"]
            for row in qs.annotate(bucket=bucket_expr)
            .values("bucket")
            .annotate(count=models.Count("ip_id", distinct=True))
            .order_by("bucket")
        }

    @staticmethod
    def latency_rows_for_boxplot(
        start: datetime,
        end: datetime,
        model_ids: list[int],
        zone: str | None = None,
        provider: str | None = None,
    ) -> list[dict]:
        if not model_ids:
            return []
        qs = (
            RequestRepository.external_requests()
            .filter(
                send_time__gte=start,
                send_time__lte=end,
                task_status="success",
                latency__isnull=False,
                model_id__in=model_ids,
            )
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        return list(qs.values("model_id", "send_time", "latency"))

    @staticmethod
    def sum_input_tokens(
        start: datetime,
        end: datetime,
        model_id: int | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict:
        """Calculate the sum of input_token_cnt and final_prefix_cache for the given time range.

        Args:
            start: Start datetime
            end: End datetime
            model_id: Optional model ID to filter by. If None, returns sum for all models.

        Returns:
            dict containing:
                - total_input: sum of input_token_cnt
                - cache_hit: sum of final_prefix_cache (命中)
                - cache_miss: total_input - cache_hit (未命中)
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success"
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        result = qs.aggregate(
            total_input=models.Sum("input_token_cnt"),
            cache_hit=models.Sum("final_prefix_cache")
        )
        total_input = result["total_input"] or 0
        cache_hit = result["cache_hit"] or 0
        cache_miss = total_input - cache_hit
        return {
            "total_input": total_input,
            "cache_hit": cache_hit,
            "cache_miss": cache_miss
        }

    @staticmethod
    def sum_output_tokens(
        start: datetime,
        end: datetime,
        model_id: int | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> int:
        """Calculate the sum of output_token_cnt for the given time range.

        Args:
            start: Start datetime
            end: End datetime
            model_id: Optional model ID to filter by. If None, returns sum for all models.
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success"
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)
        result = qs.aggregate(
            total_output=models.Sum("output_token_cnt")
        )
        return result["total_output"] or 0

    @staticmethod
    def sum_input_tokens_by_bucket(
        start: datetime,
        end: datetime,
        bucket_expr,
        model_id: int | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict:
        """Aggregate input_token_cnt and final_prefix_cache by time bucket.

        Args:
            start: Start datetime
            end: End datetime
            bucket_expr: Django Trunc function (TruncHour/TruncDay/TruncMonth)
            model_id: Optional model ID to filter by. If None, aggregates for all models.

        Returns:
            dict mapping bucket string -> {total_input, cache_hit, cache_miss}
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success"
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)
        
        # Determine granularity from bucket_expr type
        granularity = "hour"
        if "Day" in str(type(bucket_expr)):
            granularity = "day"
        elif "Month" in str(type(bucket_expr)):
            granularity = "month"
        
        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)

        rows = qs.annotate(bucket=bucket_expr).values("bucket").annotate(
            total_input=models.Sum("input_token_cnt"),
            cache_hit=models.Sum("final_prefix_cache")
        ).order_by("bucket")
        
        result = {}
        for row in rows:
            total_input = row["total_input"] or 0
            cache_hit = row["cache_hit"] or 0
            cache_miss = total_input - cache_hit
            # Convert bucket datetime to formatted string for lookup
            bucket_key = format_bucket(row["bucket"], granularity)
            result[bucket_key] = {
                "total_input": total_input,
                "cache_hit": cache_hit,
                "cache_miss": cache_miss
            }
        return result

    @staticmethod
    def sum_output_tokens_by_bucket(
        start: datetime,
        end: datetime,
        bucket_expr,
        model_id: int | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> dict:
        """Calculate the sum of output_token_cnt grouped by time bucket.

        Args:
            start: Start datetime
            end: End datetime
            bucket_expr: Django Trunc expression for bucketing
            model_id: Optional model ID to filter by. If None, returns sum for all models.

        Returns:
            Dict mapping formatted bucket string to total output tokens
        """
        qs = RequestRepository.external_requests().filter(
            send_time__gte=start,
            send_time__lte=end,
            task_status="success"
        )
        if model_id is not None:
            qs = qs.filter(model_id=model_id)

        # Determine granularity from bucket_expr type
        granularity = "hour"
        if "Day" in str(type(bucket_expr)):
            granularity = "day"
        elif "Month" in str(type(bucket_expr)):
            granularity = "month"

        if zone:
            qs = qs.filter(zone__iexact=zone)
        qs = filter_by_provider(qs, provider)

        return {
            format_bucket(row["bucket"], granularity): row["total_output"]
            for row in qs.annotate(bucket=bucket_expr)
            .values("bucket")
            .annotate(total_output=models.Sum("output_token_cnt"))
            .order_by("bucket")
        }

    @staticmethod
    def summarize_success_by_employee_and_ip(
        start: datetime,
        end: datetime,
        dept1: str | None = None,
        dept2: str | None = None,
        dept3: str | None = None,
        dept4: str | None = None,
        employee_no: list[str] | None = None,
        user_name: list[str] | None = None,
        ip: list[str] | None = None,
        zone: str | None = None,
        provider: str | None = None,
    ) -> list[dict]:
        """
        聚合成功请求的token用量，按 <employee_no, ip> 作为分组键（issue #295）。

        employee_no 的解析优先级：
        1. 请求所用 apikey 对应 user_ips 行的 employee_no
           （请求的 user_ip_id 指向 apikey 行；行不存在或为空则降级）
        2. 请求 IP 对应 user_ips 行的 employee_no
        3. 仍缺失时用 "stale"

        每行同时返回 ip_employee_no（IP 的 employee_no），用于核对
        apikey 与 IP 是否属于同一人。

        Args:
            start: 开始时间
            end: 结束时间
            dept1: 一级部门，"all"表示所有
            dept2: 二级部门，"all"表示所有
            dept3: 三级部门，"all"表示所有
            dept4: 四级部门，"all"表示所有
            employee_no: 工号过滤列表（匹配解析后的 employee_no，可选）
            user_name: 用户名过滤列表（可选）
            ip: IP地址过滤列表（可选）

        Returns:
            按 (employee_no, ip) 聚合的字典列表，包含 access_count、
            prefix_cache、input_token、output_token、ip_employee_no，
            以及 employee_no 所属用户的 user_name、user_charge、dept1-4。
            access_count = 成功请求数
            prefix_cache = final_prefix_cache 的总和（前缀缓存命中 token）
            input_token = input_token_cnt 的总和
            output_token = output_token_cnt 的总和
        """
        groups = RequestRepository._success_groups_by_credential_and_ip(start, end, zone, provider)
        if not groups:
            return []

        directory = _OwnerDirectory.load(groups)
        merged = _merge_success_groups(groups, directory)
        directory.load_departments(entry["owner"] for entry in merged.values())

        filters = _SuccessFilters(
            dept1=dept1, dept2=dept2, dept3=dept3, dept4=dept4,
            employee_no=employee_no, user_name=user_name, ip=ip,
        )
        results = []
        for entry in merged.values():
            owner = entry["owner"]
            dept = directory.department_of(owner)
            if not filters.matches(entry, owner, dept):
                continue
            results.append(_finalize_success_entry(entry, owner, dept))

        # 按访问次数从高到低排序
        results.sort(key=lambda x: x["access_count"], reverse=True)

        return results

    @staticmethod
    def _success_groups_by_credential_and_ip(
        start: datetime, end: datetime, zone: str | None, provider: str | None
    ) -> list[dict]:
        """按 (user_ip_id, ip_id) 聚合成功请求：user_ip_id 是请求时使用的凭证行
        （带 apikey 请求指向 apikey 行），ip_id 是真实客户端 IP。"""
        qs = (
            RequestRepository.external_requests()
            .filter(
                send_time__gte=start,
                send_time__lte=end,
                task_status="success",
                ip_id__isnull=False,
            )
            .values("user_ip_id", "ip_id")
            .annotate(
                access_count=models.Count("id"),
                prefix_cache=models.Sum("final_prefix_cache"),
                input_token=models.Sum("input_token_cnt"),
                output_token=models.Sum("output_token_cnt"),
            )
        )
        if zone:
            qs = qs.filter(zone__iexact=zone)
        return list(filter_by_provider(qs, provider))
