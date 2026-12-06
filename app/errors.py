"""业务领域异常 -> HTTP 状态码与稳定错误码。"""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    code: str = "DOMAIN_ERROR"
    status_code: int = 400

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class BlueNotFound(DomainError):
    code = "BLUE_NOT_FOUND"
    status_code = 404

    def __init__(self, blue_no: str):
        super().__init__(
            f"原蓝票号不存在: {blue_no}",
            {"blue_no": blue_no},
        )


class RedNotFound(DomainError):
    code = "RED_NOT_FOUND"
    status_code = 404

    def __init__(self, red_no: str):
        super().__init__(
            f"红票号不存在: {red_no}",
            {"red_no": red_no},
        )


class BlueAlreadyExists(DomainError):
    code = "BLUE_ALREADY_EXISTS"
    status_code = 409

    def __init__(self, blue_no: str):
        super().__init__(
            f"蓝票号已存在: {blue_no}；如需更换项目明细请使用 PUT /api/blue-invoices/{{blue_no}}",
            {"blue_no": blue_no},
        )


class RedAlreadyExists(DomainError):
    code = "RED_NO_CONFLICT"
    status_code = 409

    def __init__(self, red_no: str):
        super().__init__(
            f"红票号已存在: {red_no}；更正金额请使用 PUT /api/red-invoices/{{red_no}}",
            {"red_no": red_no},
        )


class SeqConflict(DomainError):
    code = "SEQ_CONFLICT"
    status_code = 409

    def __init__(self, blue_no: str, seq: int, existing_red_no: str):
        super().__init__(
            f"蓝票 {blue_no} 下开票序号 {seq} 已被红票 {existing_red_no} 占用",
            {
                "blue_no": blue_no,
                "seq": seq,
                "existing_red_no": existing_red_no,
            },
        )


class DuplicateProject(DomainError):
    code = "DUPLICATE_PROJECT"
    status_code = 400

    def __init__(self, project_no: str):
        super().__init__(
            f"同一张蓝票内项目号重复: {project_no}",
            {"project_no": project_no},
        )


class InvalidBlueData(DomainError):
    code = "INVALID_BLUE_DATA"
    status_code = 400


class CumulativeOffsetExceeded(DomainError):
    code = "CUMULATIVE_OFFSET_EXCEEDED"
    status_code = 409

    def __init__(
        self,
        blue_no: str,
        blue_total_cents: int,
        existing_offset_cents: int,
        submitted_amount_cents: int,
        new_total_offset_cents: int,
    ):
        super().__init__(
            (
                f"累计冲减 {new_total_offset_cents} 分超过蓝票金额 "
                f"{blue_total_cents} 分（蓝票 {blue_no}）"
            ),
            {
                "blue_no": blue_no,
                "blue_total_cents": blue_total_cents,
                "existing_offset_cents": existing_offset_cents,
                "submitted_amount_cents": submitted_amount_cents,
                "new_total_offset_cents": new_total_offset_cents,
                "limit_exceeded_cents": new_total_offset_cents - blue_total_cents,
            },
        )


class ConstraintConflict(DomainError):
    code = "CONSTRAINT_CONFLICT"
    status_code = 409


class BookingItemNotFound(DomainError):
    code = "BOOKING_ITEM_NOT_FOUND"
    status_code = 404

    def __init__(self, red_no: str, project_no: str):
        super().__init__(
            f"红票 {red_no} 的现行拆分明细中不存在项目 {project_no}，无法登记",
            {"red_no": red_no, "project_no": project_no},
        )


class BookingAmountMismatch(DomainError):
    code = "BOOKING_AMOUNT_MISMATCH"
    status_code = 409

    def __init__(self, red_no: str, project_no: str, booked_cents: int, current_cents: int):
        super().__init__(
            (
                f"登记的已入账冲减额 {booked_cents} 分与红票 {red_no} 项目 {project_no} "
                f"的现行拆分额 {current_cents} 分不符"
            ),
            {
                "red_no": red_no,
                "project_no": project_no,
                "booked_cents": booked_cents,
                "current_allocated_cents": current_cents,
            },
        )


class BookingDiffPending(DomainError):
    """重算将改变已入账登记分项：整体退回，并给出需财务确认的差异清单。"""

    code = "BOOKING_DIFF_PENDING"
    status_code = 409

    def __init__(self, blue_no: str, diffs: list[dict[str, Any]]):
        super().__init__(
            (
                f"本次重算将改变蓝票 {blue_no} 下 {len(diffs)} 个已入账登记分项，"
                "请求已整体退回且未生效；请核对差异清单后带 confirmations 重报"
            ),
            {
                "blue_no": blue_no,
                "diff_count": len(diffs),
                "diffs": diffs,
            },
        )


class ConfirmationMismatch(DomainError):
    """确认清单与本次重算的实际差异不完全相符：拒绝并回滚，附权威差异清单。"""

    code = "CONFIRMATION_MISMATCH"
    status_code = 409

    def __init__(
        self,
        blue_no: str,
        reason: str,
        expected_diffs: list[dict[str, Any]],
        submitted_count: int,
    ):
        super().__init__(
            f"确认清单与本次重算差异不符：{reason}；请求已退回且未生效",
            {
                "blue_no": blue_no,
                "reason": reason,
                "submitted_count": submitted_count,
                "expected_diff_count": len(expected_diffs),
                "expected_diffs": expected_diffs,
            },
        )
