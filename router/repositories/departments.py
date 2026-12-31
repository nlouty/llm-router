from __future__ import annotations

from datetime import datetime
from django.utils import timezone

from router.models import Department


class DepartmentRepository:
    @staticmethod
    def get(department_id: int | None) -> Department | None:
        if department_id is None:
            return None
        return Department.objects.filter(id=department_id, deleted_at__isnull=True).first()

    @staticmethod
    def get_by_manager(manager: str) -> Department | None:
        return Department.objects.filter(manager=manager, deleted_at__isnull=True).first()

    @staticmethod
    def get_or_create(
        dept1: str = "",
        dept2: str = "",
        dept3: str = "",
        dept4: str = "",
    ) -> tuple[Department, bool]:
        now = timezone.now()
        return Department.objects.get_or_create(
            dept1=dept1,
            dept2=dept2,
            dept3=dept3,
            dept4=dept4,
            defaults={"created_at": now, "updated_at": now},
        )

    @staticmethod
    def get_cascade(
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict:
        """
        获取部门级联数据。

        Args:
            start: 开始时间（可选，用于筛选有时间范围内访问记录的部门）
            end: 结束时间（可选，用于筛选有时间范围内访问记录的部门）

        Returns:
            级联部门数据，格式为：
            {
                "options": [
                    {
                        "value": "技术部",
                        "label": "技术部",
                        "children": [
                            {
                                "value": "研发中心",
                                "label": "研发中心",
                                "children": [...]
                            }
                        ]
                    }
                ]
            }
        """
        departments = DepartmentRepository._cascade_departments(start, end)
        tree = _cascade_tree(departments.values("dept1", "dept2", "dept3", "dept4"))
        return {"options": _cascade_options(tree)}

    @staticmethod
    def _cascade_departments(start: datetime | None, end: datetime | None):
        """所有有效部门；给定时间范围时只保留该范围内有成功请求的 IP 所属的部门。"""
        from router.models import UserIP
        from router.repositories.requests import RequestRepository

        queryset = Department.objects.filter(deleted_at__isnull=True)
        if start and end:
            # 时间范围内有成功请求的 IP，及其（有效 user_ips 行）所属部门
            ip_ids_with_requests = (
                RequestRepository.external_requests()
                .filter(
                    send_time__gte=start,
                    send_time__lte=end,
                    task_status="success",
                    ip_id__isnull=False,
                    ip_id__gt=0,
                )
                .values_list("ip_id", flat=True)
                .distinct()
            )
            dept_ids = (
                UserIP.objects.filter(
                    ip_id__in=ip_ids_with_requests,
                    is_valid=True,
                    deleted_at__isnull=True,
                    department_id__isnull=False,
                )
                .values_list("department_id", flat=True)
                .distinct()
            )
            queryset = queryset.filter(id__in=dept_ids)
        return queryset


def _cascade_tree(departments) -> dict:
    """按 dept1..dept4 逐级嵌套的字典 ``{dept1: {dept2: {dept3: {dept4: {}}}}}``；
    名称为空的层级及其下级不出现。"""
    tree: dict = {}
    for dept in departments:
        node = tree
        for name in (dept["dept1"], dept["dept2"], dept["dept3"], dept["dept4"]):
            name = name or ""
            if not name:
                break
            node = node.setdefault(name, {})
    return tree


def _cascade_options(tree: dict, depth: int = 0) -> list[dict]:
    """把 ``_cascade_tree`` 的嵌套字典转为 ``{"value", "label", "children"}`` 列表。
    dept1..dept3 按名称排序；dept4 是叶子，不带 children，按首次出现的顺序排列。"""
    items = sorted(tree.items()) if depth < 3 else tree.items()
    options = []
    for name, children in items:
        option = {"value": name, "label": name}
        if depth < 3:
            option["children"] = _cascade_options(children, depth + 1)
        options.append(option)
    return options
