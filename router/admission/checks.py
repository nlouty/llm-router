from __future__ import annotations

import time
from dataclasses import dataclass
from typing import ClassVar

from django.utils import timezone

from router.config import APP_CONFIG
from router.models import Ips, Model, UserIP
from router.repositories.departments import DepartmentRepository
from router.repositories.requests import RequestRepository
from router.repositories.user_ips import UserIPRepository
from router.repositories.whitelist import WhitelistRepository


@dataclass
class AdmissionResult:
    allowed: bool
    status_code: int = 200
    error_type: str | None = None
    message: str | None = None
    current: int | None = None
    limit: int | None = None


class AdmissionService:
    # model_id -> last_cleanup_timestamp
    _last_cleanup: ClassVar[dict[int, float]] = {}
    _cleanup_throttle_seconds: ClassVar[int] = 10

    def __init__(self):
        admission_config = APP_CONFIG.get("admission", {})
        self.allow_missing_user_info = bool(admission_config.get("allow_when_user_info_missing", True))
        self.missing_user_info_message = admission_config.get(
            "user_info_missing_message", "Access denied, you do not have permission"
        )
        self.stale_minutes = int(APP_CONFIG.get("proxy", {}).get("stale_processing_minutes", 66))
        self.unknown_model_max_tokens = int(APP_CONFIG.get("proxy", {}).get("unknown_model_max_tokens", 20480))
        self.auto_max_tokens = int(APP_CONFIG.get("proxy", {}).get("auto_max_tokens", 65536))

    def check_permission(self, identity) -> AdmissionResult:
        """Permission decision for a non-apikey identity.

        Complete identities (``user_ips`` row with ``employee_no`` and a
        resolvable department) follow the department chain: an allowed
        department passes, otherwise the whitelist decides. Incomplete
        identities (no ``user_ips`` row, no ``employee_no``, or a department
        CMDB could not resolve — NULL or unknown, including the
        whitelist-bypass ``0``) are rescued only by the whitelist, then by
        ``admission.allow_when_user_info_missing``; a denial from that toggle
        carries ``admission.user_info_missing_message``.
        """
        if self._user_info_incomplete(identity):
            if self._whitelist_allows(identity):
                return AdmissionResult(True)
            return (
                AdmissionResult(True)
                if self.allow_missing_user_info
                else self._permission_denied(self.missing_user_info_message)
            )

        department = DepartmentRepository.get(identity.department_id)
        if department is not None and department.is_allowed == 1:
            return AdmissionResult(True)
        if self._whitelist_allows(identity):
            return AdmissionResult(True)
        return self._permission_denied()

    @staticmethod
    def whitelist_rescues(employee_no: str | None, user_charge: str | None) -> bool:
        """Whether an active whitelist entry covers the holder of a ``user_ips`` row.

        Same two matches as the request-time permission chain: ``employee_no``
        against ``whitelist.employee_no``, or ``user_charge`` against
        ``whitelist.user_name`` — only while the entry is allowed and
        unexpired.
        """
        if WhitelistRepository.is_allowed(employee_no):
            return True
        return bool(user_charge) and WhitelistRepository.is_allowed_user_name(user_charge)

    @staticmethod
    def verify_row_authorization(department_id: int | None, employee_no: str | None, user_charge: str | None) -> bool:
        """Whether the holder of a ``user_ips`` row may use the router.

        CMDB reports the holder's ``user_name``/``user_charge``/department but
        does not know whether that department may use the router, so the
        decision is made here: an allowed department passes, otherwise the
        whitelist rescues (:meth:`whitelist_rescues`). A denied or unresolvable
        department (NULL or unknown id) with no whitelist entry fails. Shared
        by the apikey registration gate (:meth:`verify_apikey_registration`)
        and the CMDB refresh (``manage.py refresh_user_info``); the caller
        decides what a failure means for the row.
        """
        department = DepartmentRepository.get(department_id)
        if department is not None and department.is_allowed == 1:
            return True
        return AdmissionService.whitelist_rescues(employee_no, user_charge)

    @staticmethod
    def verify_apikey_registration(user_ip: UserIP) -> bool:
        """Registration-time permission check for a CMDB-synced apikey row.

        CMDB reports the employee's ``user_name``/``user_charge``/department
        but does not know whether that department may use the router, so the
        decision is made here: an allowed department passes, otherwise the
        whitelist rescues — ``user_ips.employee_no`` against
        ``whitelist.employee_no``, or ``user_ips.user_charge`` against
        ``whitelist.user_name`` (only while the entry is allowed and
        unexpired). Both failing means the caller must invalidate the key.
        """
        return AdmissionService.verify_row_authorization(
            user_ip.department_id, user_ip.employee_no, user_ip.user_charge
        )

    @classmethod
    def verify_whitelist_apikey(cls, identity) -> bool:
        """Request-time gate for whitelist-bypass key rows (issue #337).

        A ``department_id = 0`` key row was inserted by the whitelist bypass
        at registration (issue #281): an active whitelist entry is its only
        authorization basis, so every request re-checks that an entry still
        rescues — by ``employee_no``, or by ``user_charge`` against
        ``whitelist.user_name``, and only while the entry is allowed and
        before its ``expire_time``.
        """
        return cls._whitelist_allows(identity)

    @staticmethod
    def _user_info_incomplete(identity) -> bool:
        if identity.user_ip_id == 0:
            # The IP has no user_ips row (CMDB does not know it).
            return True
        if not identity.has_employee:
            return True
        if identity.department_id is None:
            return True
        # A department_id that resolves to no departments row (0 from the
        # whitelist apikey bypass, or a stale id) counts as unresolved too.
        return DepartmentRepository.get(identity.department_id) is None

    @staticmethod
    def _whitelist_allows(identity) -> bool:
        if WhitelistRepository.is_allowed(identity.employee_no):
            return True
        return bool(identity.user_charge) and WhitelistRepository.is_allowed_user_name(identity.user_charge)

    def check_max_tokens(self, requested: int | None, model: Model | None, is_auto: bool = False) -> AdmissionResult:
        if requested is None:
            return AdmissionResult(True)
        if is_auto:
            # The target model is not known until auto routing resolves it, so
            # cap auto requests with a global limit instead of the entrance.
            maximum = self.auto_max_tokens
        else:
            maximum = model.max_tokens if model else self.unknown_model_max_tokens
        if requested > maximum:
            return AdmissionResult(
                False,
                400,
                "invalid_request_error",
                f"The request tries to generate too many tokens: requested {requested}, Max allowed is {maximum}. "
                "Please lower max_completion_tokens, max_tokens, or Max Output Tokens in your client.",
            )
        return AdmissionResult(True)

    def check_concurrency(self, ip: Ips, model: Model | None, is_auto: bool = False, identity=None) -> AdmissionResult:
        if identity is not None and identity.is_vip:
            # A VIP ``user_ips`` row removes the concurrency limit entirely,
            # on any port (issue #301).
            return AdmissionResult(True)

        if model is None and not is_auto:
            return AdmissionResult(True)

        if model is None:
            # Literal "auto" entrance. In-flight records keep model_id = 0
            # before resolution and "auto:..." prefix after, so both map here.
            limit_base = int(APP_CONFIG.get("router", {}).get("auto_concurrent_limit", 8))
            matches_entrance = self._entrance_is_auto
        else:
            # Concrete model by name (whether or not it is also auto=true):
            # the entrance is the requested model. Before resolution records
            # sit at this model_id with a NULL router_result; after resolution
            # they carry a "<name>:..." prefix. Either way they map here.
            limit_base = model.concurrent_limit
            name_cf = model.model_name.casefold()
            matches_entrance = lambda r: self._entrance_matches(r, name_cf, model.id)

        if limit_base is None:
            return AdmissionResult(True)

        # Concurrency cleanup is still keyed by the entrance model_id (0 for auto).
        model_id_for_cleanup = model.id if model else 0
        now = time.time()
        last_run = self._last_cleanup.get(model_id_for_cleanup, 0)
        if now - last_run > self._cleanup_throttle_seconds:
            RequestRepository.cleanup_stale(model_id=model_id_for_cleanup, threshold_minutes=self.stale_minutes)
            self._last_cleanup[model_id_for_cleanup] = now

        limit = self.compute_concurrent_limit(limit_base)

        user_ip_ids, ip_ids = self._concurrency_scope(ip, identity)
        current = self._count_inflight(user_ip_ids, ip_ids, matches_entrance)

        if current >= limit:
            cleaned = RequestRepository.cleanup_stale(
                model_id=model_id_for_cleanup,
                threshold_minutes=self.stale_minutes,
                user_ip_ids=user_ip_ids,
                ip_ids=ip_ids,
            )
            if cleaned > 0:
                current = self._count_inflight(user_ip_ids, ip_ids, matches_entrance)

        if current >= limit:
            return AdmissionResult(
                False,
                429,
                "concurrent_limit_exceeded",
                f"Current concurrency ({current}) has reached the limit ({limit})",
                current,
                limit,
            )
        return AdmissionResult(True)

    @staticmethod
    def off_peak_boost_active(beijing_time=None) -> bool:
        """True during the 4x concurrency boost window.

        22:00–09:00 Beijing time every day, from 19:00 on Wednesdays,
        Fridays and Saturdays, or all day Sunday. ``beijing_time`` defaults
        to the current local time (the project timezone) so callers can pin
        the clock in tests.
        """
        if beijing_time is None:
            beijing_time = timezone.localtime()
        wd = beijing_time.weekday()  # Monday=0 ... Sunday=6
        return (
            beijing_time.hour < 9
            or beijing_time.hour >= 22
            or (wd in (2, 4, 5) and beijing_time.hour >= 19)  # Wednesday, Friday, Saturday
            or wd == 6
        )

    @staticmethod
    def compute_concurrent_limit(limit_base: int | None, beijing_time=None) -> int | None:
        """Effective concurrency ceiling for a model with ``limit_base``.

        The exact formula enforced by :meth:`check_concurrency`: the base
        limit, multiplied by 4 during the off-peak boost window. ``None`` when
        no base limit is set (no ceiling). Shared with the capability endpoint
        so the advertised limit can never drift from what admission enforces.
        """
        if limit_base is None:
            return None
        limit = limit_base
        if AdmissionService.off_peak_boost_active(beijing_time):
            limit *= 4
        return limit

    @staticmethod
    def _concurrency_scope(ip: Ips, identity) -> tuple[list[int], list[int]]:
        """(user_ip_ids, ip_ids) whose in-flight rows count against this request.

        A resolved identity scopes concurrency to the employee (issue #301):
        every active ``user_ips`` row of his ``employee_no`` contributes its
        id and, when IP-backed, its ``ip_id`` — traffic on his apikey and from
        his bound IP share one bucket, while other users behind the same NAT
        keep their own. A key row stored without ``employee_no`` is covered by
        seeding the scope with the identity's own ``user_ip_id`` (its
        ``employee_no`` may have been borrowed from the IP-backed row).
        Anonymous traffic (no ``user_ips`` row) keeps the plain per-IP bucket.
        """
        if identity is None or not identity.user_ip_id:
            return [], [ip.id]

        user_ip_ids = {identity.user_ip_id}
        ip_ids: set[int] = set()
        if identity.employee_no:
            for row in UserIPRepository.list_active_by_employee_no(identity.employee_no):
                user_ip_ids.add(row.id)
                if row.ip_id > 0:
                    ip_ids.add(row.ip_id)
        if not identity.is_apikey:
            # IP-backed identity: the request's IP is by construction his.
            ip_ids.add(ip.id)
        return sorted(user_ip_ids), sorted(ip_ids)

    @staticmethod
    def _count_inflight(user_ip_ids: list[int], ip_ids: list[int], predicate) -> int:
        return sum(
            1
            for row in RequestRepository.list_processing_for_concurrency(user_ip_ids, ip_ids)
            if predicate(row)
        )

    @staticmethod
    def _entrance_name(router_result: str | None) -> str | None:
        if not router_result:
            return None
        return router_result.split(":", 1)[0].casefold()

    @classmethod
    def _entrance_is_auto(cls, row: dict) -> bool:
        prefix = cls._entrance_name(row.get("router_result"))
        if prefix is not None:
            return prefix == "auto"
        # Unresolved auto request: model_id is 0 until resolution.
        return row.get("model_id") == 0

    @classmethod
    def _entrance_matches(cls, row: dict, name_cf: str, model_id: int) -> bool:
        prefix = cls._entrance_name(row.get("router_result"))
        if prefix is not None:
            return prefix == name_cf
        # Unresolved direct request for this model: NULL router_result, its own model_id.
        return row.get("model_id") == model_id

    @staticmethod
    def _permission_denied(message: str = "Access denied, you do not have permission") -> AdmissionResult:
        return AdmissionResult(False, 403, "permission_denied", message)
