"""API 请求/响应模型。

金额一律为 JSON 整数“分”：拒绝小数、字符串和布尔值，从入口杜绝浮点金额。
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, BeforeValidator


def _normalize_code(value: object) -> str:
    """发票号/项目号：接受字符串或整数编号，统一为去空白后的字符串。"""
    if isinstance(value, bool):
        raise ValueError("编号不能是布尔值")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        code = value.strip()
        if not code:
            raise ValueError("编号不能为空")
        return code
    raise ValueError("编号必须是字符串或整数")


def _validate_cents(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("金额必须是整数分（JSON integer），不接受小数或字符串")
    return value


def _validate_seq(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("开票序号必须是正整数")
    return value


Code = Annotated[str, BeforeValidator(_normalize_code)]
Cents = Annotated[int, BeforeValidator(_validate_cents)]
Seq = Annotated[int, BeforeValidator(_validate_seq)]


# ---------------- 请求模型 ----------------


class BlueItemIn(BaseModel):
    project_no: Code = Field(max_length=64, description="项目号，如 P01 / 1")
    amount_cents: Cents = Field(ge=0, description="蓝票该项目金额，整数分")


class BlueInvoiceIn(BaseModel):
    blue_no: Code = Field(max_length=64, description="蓝票号（原票号），全局唯一")
    items: list[BlueItemIn] = Field(min_length=1, description="蓝票项目金额明细")


class BlueItemsUpdate(BaseModel):
    items: list[BlueItemIn] = Field(min_length=1)
    confirmations: list[AllocationDiffIn] | None = Field(
        default=None,
        description="已入账登记分项被重算改变时的财务确认清单，须与返回的差异清单完全相符",
    )


class RedInvoiceIn(BaseModel):
    red_no: Code = Field(max_length=64, description="红票号，全局唯一")
    blue_no: Code = Field(max_length=64, description="原蓝票号")
    seq: Seq = Field(ge=1, le=1_000_000_000, description="该原票下的开票序号，同蓝票内唯一")
    amount_cents: Cents = Field(gt=0, description="冲减额，整数分，填正数")
    confirmations: list[AllocationDiffIn] | None = Field(
        default=None,
        description="已入账登记分项被重算改变时的财务确认清单，须与返回的差异清单完全相符",
    )


class AllocationDiffIn(BaseModel):
    """确认清单项：结构与服务端 409 返回的 diffs 逐项一致。"""

    red_no: Code = Field(max_length=64)
    project_no: Code = Field(max_length=64)
    old_amount_cents: Cents = Field(ge=0, description="重算前已登记/已入仓的金额")
    new_amount_cents: Cents | None = Field(
        default=None,
        description="重算后的新金额；分项被移除（missing）时为 null",
    )


class RedAmountUpdate(BaseModel):
    amount_cents: Cents = Field(gt=0, description="更正后的红票冲减额，整数分，正数")
    confirmations: list[AllocationDiffIn] | None = Field(
        default=None,
        description="已入账登记分项被重算改变时的财务确认清单，须与返回的差异清单完全相符",
    )


class BookingItemIn(BaseModel):
    booked_cents: Cents = Field(
        ge=0, description="数仓已入账冲减额，整数分；必须与该红票该项目现行拆分额相符"
    )


# ---------------- 响应模型 ----------------


class SplitItemOut(BaseModel):
    project_no: str
    base_cents: int = Field(description="向下取整后的基础分配")
    remainder_cents: int = Field(description="取整余数，用于补分排序")
    bonus_cents: int = Field(description="本次是否补到 1 分（0/1）")
    allocated_cents: int = Field(description="最终分到该项目的冲减额")


class RedInvoiceOut(BaseModel):
    red_no: str
    blue_no: str
    seq: int
    amount_cents: int
    created_at: str
    updated_at: str
    split_items: list[SplitItemOut]
    split_total_cents: int
    booked_items: list["BookingItemOut"] = Field(
        default_factory=list, description="数仓已入账登记分项（按项目号升序）"
    )


class ProjectBalanceOut(BaseModel):
    project_no: str
    blue_amount_cents: int
    offset_cents: int
    balance_cents: int


class BlueInvoiceOut(BaseModel):
    blue_no: str
    total_cents: int
    revision: int
    created_at: str
    updated_at: str
    items: list[BlueItemOut]
    red_invoices: list[RedInvoiceOut]
    project_balances: list[ProjectBalanceOut]
    total_offset_cents: int
    total_balance_cents: int


class BlueItemOut(BaseModel):
    project_no: str
    amount_cents: int


class BlueSummaryOut(BaseModel):
    blue_no: str
    total_cents: int
    revision: int
    red_count: int
    total_offset_cents: int
    total_balance_cents: int
    created_at: str
    updated_at: str


class RedDetailOut(BaseModel):
    red_no: str
    blue_no: str
    seq: int
    amount_cents: int
    created_at: str
    updated_at: str
    split_items: list[SplitItemOut]
    split_total_cents: int
    booked_items: list["BookingItemOut"] = Field(default_factory=list)


class BookingItemOut(BaseModel):
    red_no: str
    project_no: str
    booked_cents: int = Field(description="已入账登记冲减额")
    current_allocated_cents: int = Field(description="登记/查询时点的现行拆分额")
    created_at: str
    updated_at: str


class BookingListOut(BaseModel):
    red_no: str
    blue_no: str
    booked_items: list[BookingItemOut]


class AllocationDiffOut(BaseModel):
    red_no: str
    project_no: str
    old_amount_cents: int = Field(description="重算前已登记的金额（即旧入仓额）")
    new_amount_cents: int | None = Field(
        description="重算后的新金额；为 null 且 status=missing 表示该分项已被移除"
    )
    status: str = Field(description="changed=金额变更；missing=分项移除，登记将注销")


class HealthOut(BaseModel):
    status: str
    db: str
