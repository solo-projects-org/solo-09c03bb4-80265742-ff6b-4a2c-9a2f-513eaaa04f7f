"""FastAPI 入口：红字发票项目拆分入仓与查询服务。

启动（本地）：
    FIN_DW_DB=./data/fin_dw.sqlite uvicorn app.main:app --host 0.0.0.0 --port 8000
容器内由 Dockerfile/compose 启动；交互式文档见 /docs。
"""

from __future__ import annotations

import logging
import os
import sqlite3

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .db import Database
from .errors import ConstraintConflict, DomainError
from .schemas import (
    BlueInvoiceIn,
    BlueInvoiceOut,
    BlueItemsUpdate,
    BlueSummaryOut,
    BookingItemIn,
    BookingListOut,
    HealthOut,
    RedAmountUpdate,
    RedDetailOut,
    RedInvoiceIn,
)

logger = logging.getLogger("fin_dw")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

DEFAULT_DB_PATH = os.environ.get("FIN_DW_DB", "data/fin_dw.sqlite")


def create_app(db: Database | None = None) -> FastAPI:
    app = FastAPI(
        title="红字发票项目拆分服务",
        description=(
            "先录蓝票项目金额（整数分），再按原票号报送红票（红票号、开票序号、冲减额正数）。\n\n"
            "系统按开票序号顺序，以各项目剩余金额为权重拆分每张红票：先向下取整，"
            "差额按余数降序、同余按项目号升序每项补一分。支持补录早开红票与按红票号更正金额，"
            "序号冲突或累计超冲整体退回且不影响已提交数据；并发报送由写事务串行化保证不超冲。\n\n"
            "晚到红票场景：可按红票号+项目号登记数仓已入账冲减额（须与现行拆分额相符）。"
            "重算若改变已登记分项，先整体退回并列出差异（红票号/项目号/旧新金额，移除标 missing）；"
            "财务带与差异完全相符的 confirmations 清单重报，票据、拆分明细与登记额才一起更新，"
            "移除分项同步注销登记。"
        ),
        version="1.1.0",
    )
    app.state.db = db or Database(DEFAULT_DB_PATH)

    def get_db() -> Database:
        return app.state.db

    # ---------------- 异常处理 ----------------

    @app.exception_handler(DomainError)
    async def domain_error_handler(_request: Request, exc: DomainError) -> JSONResponse:
        logger.info("业务拒绝 %s: %s details=%s", exc.code, exc.message, exc.details)
        return JSONResponse(status_code=exc.status_code, content={"error": exc.to_payload()})

    @app.exception_handler(sqlite3.IntegrityError)
    async def integrity_error_handler(_request: Request, exc: sqlite3.IntegrityError) -> JSONResponse:
        logger.warning("数据库约束冲突: %s", exc)
        err = ConstraintConflict(f"数据约束冲突，请求未生效: {exc}")
        return JSONResponse(status_code=err.status_code, content={"error": err.to_payload()})

    @app.exception_handler(Exception)
    async def unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未处理异常: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "INTERNAL_ERROR", "message": "服务内部错误"}},
        )

    # ---------------- 基础 ----------------

    @app.get("/", tags=["meta"])
    def root() -> dict[str, str]:
        return {
            "service": "fin-dw-red-invoice-splitter",
            "docs": "/docs",
            "health": "/health",
            "api": "/api/blue-invoices",
        }

    @app.get("/health", response_model=HealthOut, tags=["meta"])
    def health(db: Database = Depends(get_db)) -> HealthOut:
        try:
            ok = db.ping()
            return HealthOut(status="ok" if ok else "degraded", db="ok" if ok else "error")
        except sqlite3.Error:
            return JSONResponse(
                status_code=503,
                content={"status": "error", "db": "error"},
            )  # type: ignore[return-value]

    # ---------------- 蓝票 ----------------

    @app.post(
        "/api/blue-invoices",
        response_model=BlueInvoiceOut,
        status_code=201,
        tags=["blue-invoice"],
        summary="录入蓝票及其项目金额（整数分）",
    )
    def create_blue(
        payload: BlueInvoiceIn, db: Database = Depends(get_db)
    ) -> dict:
        return service.create_blue_invoice(db, payload)

    @app.put(
        "/api/blue-invoices/{blue_no}",
        response_model=BlueInvoiceOut,
        tags=["blue-invoice"],
        summary="更正蓝票项目明细（整体替换并重算红票分项）",
    )
    def update_blue(
        blue_no: str,
        payload: BlueItemsUpdate,
        db: Database = Depends(get_db),
    ) -> dict:
        return service.replace_blue_items(db, blue_no, payload)

    @app.get(
        "/api/blue-invoices",
        response_model=list[BlueSummaryOut],
        tags=["blue-invoice"],
        summary="蓝票列表（含累计冲减与余额汇总）",
    )
    def list_blue(db: Database = Depends(get_db)) -> list[dict]:
        return service.list_blue_invoices(db)

    @app.get(
        "/api/blue-invoices/{blue_no}",
        response_model=BlueInvoiceOut,
        tags=["blue-invoice"],
        summary="按蓝票号查询逐张红票的项目明细与各项目余额（同一提交快照）",
    )
    def get_blue(blue_no: str, db: Database = Depends(get_db)) -> dict:
        return service.get_blue_invoice(db, blue_no)

    # ---------------- 红票 ----------------

    @app.post(
        "/api/red-invoices",
        response_model=BlueInvoiceOut,
        status_code=201,
        tags=["red-invoice"],
        summary="按原票号报送红票：红票号、开票序号、冲减额（正数，整数分）",
    )
    def post_red(
        payload: RedInvoiceIn, db: Database = Depends(get_db)
    ) -> dict:
        return service.report_red_invoice(db, payload)

    @app.put(
        "/api/red-invoices/{red_no}",
        response_model=BlueInvoiceOut,
        tags=["red-invoice"],
        summary="按红票号更正冲减额，该蓝票全部后续分项随之重算",
    )
    def put_red(
        red_no: str,
        payload: RedAmountUpdate,
        db: Database = Depends(get_db),
    ) -> dict:
        return service.correct_red_amount(db, red_no, payload)

    @app.get(
        "/api/red-invoices/{red_no}",
        response_model=RedDetailOut,
        tags=["red-invoice"],
        summary="查询单张红票的项目拆分明细与已入账登记",
    )
    def get_red(red_no: str, db: Database = Depends(get_db)) -> dict:
        return service.get_red_invoice(db, red_no)

    # ---------------- 已入账登记（数仓侧） ----------------

    @app.put(
        "/api/red-invoices/{red_no}/bookings/{project_no}",
        response_model=BookingListOut,
        tags=["booking"],
        summary="按红票号+项目号登记已入账冲减额（金额须与现行拆分额相符）",
    )
    def put_booking(
        red_no: str,
        project_no: str,
        payload: BookingItemIn,
        db: Database = Depends(get_db),
    ) -> dict:
        return service.register_booking(db, red_no, project_no, payload)

    @app.get(
        "/api/red-invoices/{red_no}/bookings",
        response_model=BookingListOut,
        tags=["booking"],
        summary="查询单张红票的全部已入账登记分项",
    )
    def get_bookings(red_no: str, db: Database = Depends(get_db)) -> dict:
        return service.list_bookings(db, red_no)

    return app


# uvicorn app.main:app
app = create_app()
