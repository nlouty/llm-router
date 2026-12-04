from __future__ import annotations

import json
import logging
import threading

from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from router.config import APP_CONFIG
from router.admission import (  # noqa: F401  (historical helper names kept importable from router.views)
    admit,
    client_ip as _client_ip,
    configured_normal_port as _configured_normal_port,
    configured_vip_port as _configured_vip_port,
    is_vip_channel as _is_vip_channel,
    models_capability_response as _models_capability_response,
    parse_bind_port as _parse_bind_port,
    request_port as _request_port,
    vip_port_closed_message as _vip_port_closed_message,
)
from router.repositories.whitelist import UNSET, WhitelistRepository
from router.admission.cmdb import CMDBService  # noqa: F401  (tests patch ``router.views.CMDBService``)
from router.admission.identity import IdentityService  # noqa: F401  (tests patch ``router.views.IdentityService``)
from router.forwarding.facade import ProxyService
from router.utils.errors import error_response

logger = logging.getLogger(__name__)


@require_http_methods(["GET"])
def healthy(request):
    try:
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:  # noqa: BLE001
        return JsonResponse({"status": "unhealthy"}, status=503)
    return JsonResponse({"status": "healthy"})


@csrf_exempt
def proxy(request, path: str):
    """``/v1/<path>``: a thin HTTP shell around the forwarding kernel —
    ``admission.admit`` (checks, admission, record) then
    ``ProxyService.forward_admitted`` (dispatch → proxy → path)."""
    admitted = admit(request, path)
    if isinstance(admitted, HttpResponse):
        return admitted
    try:
        return ProxyService().forward_admitted(admitted)
    except Exception:  # noqa: BLE001 — forward_admitted finishes the record itself; this is a last resort
        logger.exception("proxy view: unhandled exception after admission")
        return error_response(502, "502 Bad Gateway", "server_error")


@csrf_exempt
@require_http_methods(["POST"])
def whitelist_update(request):
    data = _request_data(request)
    employee_no = str(data.get("employee_no", "")).strip()
    user_name = data.get("user_name")
    if user_name is not None:
        user_name = str(user_name).strip()
    try:
        is_allowed = int(data.get("is_allowed"))
    except (TypeError, ValueError):
        return JsonResponse({"code": 400, "error": "is_allowed must be 0 or 1"}, status=400)
    if not employee_no or is_allowed not in (0, 1):
        return JsonResponse({"code": 400, "error": "employee_no and is_allowed are required"}, status=400)

    # expire_time: absent keeps the stored value; empty/null clears it (never
    # expires); otherwise an ISO 8601 or "YYYY-MM-DD HH:MM:SS" datetime,
    # interpreted in the local timezone when naive.
    expire_time = UNSET
    raw_expire_time = data.get("expire_time")
    if raw_expire_time is not None and raw_expire_time != "":
        expire_time = parse_datetime(str(raw_expire_time).strip())
        if expire_time is None:
            return JsonResponse(
                {"code": 400, "error": "expire_time must be an ISO 8601 or 'YYYY-MM-DD HH:MM:SS' datetime"},
                status=400,
            )
        if timezone.is_naive(expire_time):
            expire_time = timezone.make_aware(expire_time)
    elif "expire_time" in data:
        expire_time = None

    row, created, changed = WhitelistRepository.upsert(employee_no, is_allowed, user_name, expire_time)
    message = "创建成功" if created else ("更新成功" if changed else "本次修改未生效")
    return JsonResponse(
        {
            "code": 200,
            "message": message,
            "data": {
                "employee_no": row.employee_no,
                "user_name": row.user_name,
                "is_allowed": row.is_allowed,
                "expire_time": timezone.localtime(row.expire_time).strftime("%Y-%m-%d %H:%M:%S") if row.expire_time else None,
                "update_time": timezone.localtime(row.update_time).strftime("%Y-%m-%d %H:%M:%S") if row.update_time else None,
            },
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
def refresh_user_info(request):
    if not APP_CONFIG.get("cmdb", {}).get("enabled", False):
        return JsonResponse({"code": 403, "error": "CMDB is not enabled"}, status=403)
    threading.Thread(target=CMDBService().fetch_all_users, daemon=True).start()
    return JsonResponse({"code": 200, "message": "用户信息刷新任务已启动"})


def _request_data(request) -> dict:
    content_type = request.headers.get("Content-Type", "")
    if "application/json" in content_type:
        try:
            return json.loads(request.body.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}
    return request.POST.dict()


__all__ = [
    "CMDBService",
    "IdentityService",
    "ProxyService",
    "healthy",
    "proxy",
    "refresh_user_info",
    "whitelist_update",
]
