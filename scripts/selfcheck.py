#!/usr/bin/env python3
"""对正在运行的服务做端到端关键场景自检（仅用标准库）。

用法:
    python3 scripts/selfcheck.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

覆盖：蓝票录入、乱序报送与补录重算、最大余数拆分与同余项目号升序、
序号冲突/红票号重复/累计超冲退回且数据不变、按红票号更正后后续分项更新、
HTTP 并发报送不超冲、同序号并发只有一张成功、查询快照恒等式与 422/404，
以及晚到红票的已入账登记、重算差异闸门（changed/missing）、确认清单完全相符校验、
确认后票据/分项/登记一起更新与移除分项登记注销。

退出码 0 表示全部通过，非 0 表示有失败项。
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
RUN = uuid.uuid4().hex[:8]

passed = 0
failed = 0
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        failures.append(f"{name} :: {detail}")
        print(f"  FAIL  {name}  {detail}")


def call(method: str, path: str, body: dict | None = None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}
    except URLError as exc:
        raise SystemExit(f"无法连接 {BASE}: {exc.reason}（请先启动服务，例如 docker compose up --build）")


def split_of(red_doc: dict) -> dict:
    return {i["project_no"]: i for i in red_doc["split_items"]}


def reds_of(blue_doc: dict) -> dict:
    return {r["red_no"]: r for r in blue_doc["red_invoices"]}


def wait_for_health() -> None:
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            status, body = call("GET", "/health")
            if status == 200 and body and body.get("status") == "ok":
                print(f"服务健康: {BASE}  (run={RUN})\n")
                return
        except SystemExit:
            raise
        time.sleep(0.5)
    raise SystemExit("健康检查超时")


def main() -> int:
    wait_for_health()

    # ---------- 场景 1：主流程 + 余数补分 + 补录 ----------
    print("[1] 蓝票录入 / 乱序报送 / 补录早开红票 / 最大余数拆分")
    blue_no = f"BLUE-{RUN}"
    items = [
        {"project_no": "P01", "amount_cents": 40000},
        {"project_no": "P02", "amount_cents": 35000},
        {"project_no": "P03", "amount_cents": 25000},
    ]
    status, body = call("POST", "/api/blue-invoices", {"blue_no": blue_no, "items": items})
    check("录入蓝票返回 201", status == 201, f"status={status} body={body}")
    check("蓝票总额 100000 分", body and body.get("total_cents") == 100000, str(body)[:200])

    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"RED2-{RUN}", "blue_no": blue_no, "seq": 2, "amount_cents": 20000})
    check("先报 seq=2 返回 201", status == 201, f"status={status} body={body}")
    s2 = split_of(reds_of(body)[f"RED2-{RUN}"])
    check("seq2 首次拆分 [8000,7000,5000]",
          [s2[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [8000, 7000, 5000],
          str([s2[p]["allocated_cents"] for p in ("P01", "P02", "P03")]))

    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"RED3-{RUN}", "blue_no": blue_no, "seq": 3, "amount_cents": 30000})
    check("再报 seq=3 返回 201", status == 201, f"status={status}")

    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"RED1-{RUN}", "blue_no": blue_no, "seq": 1, "amount_cents": 12345})
    check("补录 seq=1 早开红票返回 201", status == 201, f"status={status} body={body}")
    doc = body
    check("红票按 seq 升序 [1,2,3]", [r["seq"] for r in doc["red_invoices"]] == [1, 2, 3],
          str([r["seq"] for r in doc["red_invoices"]]))
    m1 = split_of(reds_of(doc)[f"RED1-{RUN}"])
    check("RED1 拆分 [4938,4321,3086]（P02 余数最大补 1 分）",
          [m1[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [4938, 4321, 3086],
          str([m1[p]["allocated_cents"] for p in ("P01", "P02", "P03")]))
    check("RED1 P02 基础 4320/余数 75000/补分 1",
          (m1["P02"]["base_cents"], m1["P02"]["remainder_cents"], m1["P02"]["bonus_cents"]) == (4320, 75000, 1),
          str(m1["P02"]))
    m2 = split_of(reds_of(doc)[f"RED2-{RUN}"])
    check("补录后 RED2 重算 [8000,7000,5000] 且 P02 补分",
          [m2[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [8000, 7000, 5000]
          and m2["P02"]["bonus_cents"] == 1 and m2["P02"]["base_cents"] == 6999,
          str(m2))
    m3 = split_of(reds_of(doc)[f"RED3-{RUN}"])
    check("补录后 RED3 重算 [12000,10500,7500] 且 P02 补分",
          [m3[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [12000, 10500, 7500]
          and m3["P02"]["bonus_cents"] == 1,
          str(m3))
    bals = {b["project_no"]: b["balance_cents"] for b in doc["project_balances"]}
    check("各项目余额 [15062,13179,9414]", bals == {"P01": 15062, "P02": 13179, "P03": 9414}, str(bals))
    check("累计冲减 62345 / 总余额 37655",
          doc["total_offset_cents"] == 62345 and doc["total_balance_cents"] == 37655,
          f"{doc['total_offset_cents']}/{doc['total_balance_cents']}")

    print("[2] 序号冲突 / 红票号重复 / 累计超冲 退回且原数据不变")
    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"BADSEQ-{RUN}", "blue_no": blue_no, "seq": 1, "amount_cents": 100})
    check("同序号冲突 -> 409 SEQ_CONFLICT",
          status == 409 and body["error"]["code"] == "SEQ_CONFLICT"
          and body["error"]["details"]["existing_red_no"] == f"RED1-{RUN}",
          f"{status} {body}")

    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"RED1-{RUN}", "blue_no": blue_no, "seq": 9, "amount_cents": 100})
    check("红票号重复 -> 409 RED_NO_CONFLICT",
          status == 409 and body["error"]["code"] == "RED_NO_CONFLICT", f"{status} {body}")

    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"BADOVER-{RUN}", "blue_no": blue_no, "seq": 4, "amount_cents": 90000})
    check("累计超冲 -> 409 CUMULATIVE_OFFSET_EXCEEDED",
          status == 409 and body["error"]["code"] == "CUMULATIVE_OFFSET_EXCEEDED"
          and body["error"]["details"]["new_total_offset_cents"] == 152345
          and body["error"]["details"]["limit_exceeded_cents"] == 52345,
          f"{status} {body}")

    status, after = call("GET", f"/api/blue-invoices/{blue_no}")
    check("拒绝后查询仍为同一已提交结果（revision=4，3 张红票）",
          status == 200 and after["revision"] == 4
          and [r["red_no"] for r in after["red_invoices"]] == [f"RED1-{RUN}", f"RED2-{RUN}", f"RED3-{RUN}"],
          f"rev={after.get('revision')} reds={[r['red_no'] for r in after.get('red_invoices', [])]}")
    check("拒绝后明细/余额与拒绝前一致",
          after["project_balances"] == doc["project_balances"]
          and after["red_invoices"] == doc["red_invoices"],
          "snapshot mismatch")

    print("[3] 按红票号更正金额，后续分项随之更新")
    status, body = call("PUT", f"/api/red-invoices/RED1-{RUN}", {"amount_cents": 12346})
    check("更正返回 200", status == 200, f"status={status} body={body}")
    doc2 = body
    m1b = split_of(reds_of(doc2)[f"RED1-{RUN}"])
    check("更正后 RED1 变为 [4938,4321,3087]，补分迁到 P03",
          [m1b[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [4938, 4321, 3087]
          and m1b["P03"]["bonus_cents"] == 1 and m1b["P02"]["bonus_cents"] == 0,
          str(m1b))
    m2b = split_of(reds_of(doc2)[f"RED2-{RUN}"])
    check("后续 RED2 随之重算（P03 补分）",
          (m2b["P02"]["base_cents"], m2b["P02"]["bonus_cents"], m2b["P03"]["base_cents"], m2b["P03"]["bonus_cents"])
          == (7000, 0, 4999, 1), str(m2b))
    bals2 = {b["project_no"]: b["balance_cents"] for b in doc2["project_balances"]}
    check("更正后余额 P03=9413、总冲减 62346",
          bals2 == {"P01": 15062, "P02": 13179, "P03": 9413} and doc2["total_offset_cents"] == 62346,
          str(bals2))

    print("[4] 同余按项目号升序（专用小场景）")
    tie_blue = f"TIE-{RUN}"
    status, _ = call("POST", "/api/blue-invoices", {"blue_no": tie_blue, "items": [
        {"project_no": "B", "amount_cents": 200}, {"project_no": "A", "amount_cents": 200}]})
    check("录入同额两项目蓝票", status == 201, f"status={status}")
    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"RTIE-{RUN}", "blue_no": tie_blue, "seq": 1, "amount_cents": 1})
    check("1 分红票返回 201", status == 201, f"status={status}")
    tm = split_of(reds_of(body)[f"RTIE-{RUN}"])
    check("同余时 1 分补给项目号较小的 A（B=0,A=1）",
          tm["B"]["allocated_cents"] == 0 and tm["A"]["allocated_cents"] == 1, str(tm))

    print("[5] 更正早票导致后续红票分项改变（紧凑精确场景）")
    corr_blue = f"CORR-{RUN}"
    call("POST", "/api/blue-invoices", {"blue_no": corr_blue, "items": [
        {"project_no": "P1", "amount_cents": 400},
        {"project_no": "P2", "amount_cents": 300},
        {"project_no": "P3", "amount_cents": 300}]})
    call("POST", "/api/red-invoices", {
        "red_no": f"RC1-{RUN}", "blue_no": corr_blue, "seq": 1, "amount_cents": 1})
    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"RC2-{RUN}", "blue_no": corr_blue, "seq": 2, "amount_cents": 2})
    before = body
    c2_before = [i["allocated_cents"] for i in reds_of(before)[f"RC2-{RUN}"]["split_items"]]
    check("更正前 seq2 拆分为 [1,1,0]", c2_before == [1, 1, 0], str(c2_before))
    status, body = call("PUT", f"/api/red-invoices/RC1-{RUN}", {"amount_cents": 2})
    check("更正 RC1 金额 1->2 返回 200", status == 200, f"status={status}")
    c1_after = [i["allocated_cents"] for i in reds_of(body)[f"RC1-{RUN}"]["split_items"]]
    c2_after = [i["allocated_cents"] for i in reds_of(body)[f"RC2-{RUN}"]["split_items"]]
    check("更正后 RC1 = [1,1,0]", c1_after == [1, 1, 0], str(c1_after))
    check("后续 RC2 由 [1,1,0] 变为 [1,0,1]", c2_after == [1, 0, 1], f"after={c2_after}")

    print("[6] HTTP 并发报送不得超冲")
    conc_blue = f"CONC-{RUN}"
    call("POST", "/api/blue-invoices", {"blue_no": conc_blue, "items": [
        {"project_no": "P1", "amount_cents": 60000}, {"project_no": "P2", "amount_cents": 40000}]})

    def conc_post(i: int):
        return call("POST", "/api/red-invoices", {
            "red_no": f"HC-{RUN}-{i:02d}", "blue_no": conc_blue, "seq": i + 1,
            "amount_cents": 5000})

    with ThreadPoolExecutor(max_workers=24) as pool:
        conc_results = list(pool.map(conc_post, range(24)))
    ok_n = sum(1 for s, _ in conc_results if s == 201)
    over_n = sum(1 for s, b in conc_results if s == 409 and b.get("error", {}).get("code") == "CUMULATIVE_OFFSET_EXCEEDED")
    check("24 笔并发（合计需求 120000 > 100000）恰有 20 笔成功", ok_n == 20, f"ok={ok_n}")
    check("恰有 4 笔因超冲被退回", over_n == 4, f"over={over_n}")
    status, cdoc = call("GET", f"/api/blue-invoices/{conc_blue}")
    check("并发后累计冲减恰好 100000、余额全 0",
          status == 200 and cdoc["total_offset_cents"] == 100000
          and all(b["balance_cents"] == 0 for b in cdoc["project_balances"]),
          f"offset={cdoc.get('total_offset_cents')} balances={cdoc.get('project_balances')}")

    print("[7] 并发同序号竞争只有一张成功")
    seq_blue = f"SEQ-{RUN}"
    call("POST", "/api/blue-invoices", {"blue_no": seq_blue, "items": [
        {"project_no": "P1", "amount_cents": 100000}]})

    def seq_post(i: int):
        return call("POST", "/api/red-invoices", {
            "red_no": f"SQ-{RUN}-{i:02d}", "blue_no": seq_blue, "seq": 7, "amount_cents": 100})

    with ThreadPoolExecutor(max_workers=10) as pool:
        seq_results = list(pool.map(seq_post, range(10)))
    seq_ok = sum(1 for s, _ in seq_results if s == 201)
    seq_conf = sum(1 for s, b in seq_results if s == 409 and b.get("error", {}).get("code") == "SEQ_CONFLICT")
    check("10 笔同序号并发：1 成功 9 序号冲突", seq_ok == 1 and seq_conf == 9,
          f"ok={seq_ok} conflict={seq_conf}")
    status, sdoc = call("GET", f"/api/blue-invoices/{seq_blue}")
    check("该蓝票下只有 1 张 seq=7 红票",
          status == 200 and len(sdoc["red_invoices"]) == 1 and sdoc["red_invoices"][0]["seq"] == 7,
          str(sdoc.get("red_invoices")))

    print("[8] 查询接口与入参校验")
    status, body = call("GET", f"/api/red-invoices/RED1-{RUN}")
    check("单张红票查询 200 且拆分与蓝票快照一致",
          status == 200 and body["split_items"] == reds_of(doc2)[f"RED1-{RUN}"]["split_items"],
          f"status={status}")
    status, _ = call("GET", "/api/blue-invoices/NO-SUCH-BLUE-999")
    check("查询不存在蓝票 -> 404 BLUE_NOT_FOUND", status == 404, f"status={status}")
    status, _ = call("POST", "/api/blue-invoices", {"blue_no": f"BAD-{RUN}", "items": [
        {"project_no": "P1", "amount_cents": 1.5}]})
    check("小数金额被拒 -> 422", status == 422, f"status={status}")
    status, _ = call("POST", "/api/red-invoices", {
        "red_no": f"BADR-{RUN}", "blue_no": blue_no, "seq": 5, "amount_cents": 0})
    check("红票冲减额 0 被拒 -> 422", status == 422, f"status={status}")
    status, listing = call("GET", "/api/blue-invoices")
    check("蓝票列表 200 且包含本次数据",
          status == 200 and any(r["blue_no"] == blue_no for r in listing), f"status={status}")

    print("[9] 晚到红票：已入账登记 / 差异闸门 / 确认清单 / 移除注销")
    book_blue = f"BOOK-{RUN}"
    call("POST", "/api/blue-invoices", {"blue_no": book_blue, "items": [
        {"project_no": "P1", "amount_cents": 400},
        {"project_no": "P2", "amount_cents": 300},
        {"project_no": "P3", "amount_cents": 300}]})
    status, body = call("POST", "/api/red-invoices", {
        "red_no": f"BR1-{RUN}", "blue_no": book_blue, "seq": 1, "amount_cents": 100})
    check("登记场景红票 100 拆分 [40,30,30]", status == 201
          and [split_of(reds_of(body)[f"BR1-{RUN}"])[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [40, 30, 30],
          str(body)[:200])

    status, body = call("PUT", f"/api/red-invoices/BR1-{RUN}/bookings/P1", {"booked_cents": 40})
    check("登记 P1=40 成功", status == 200 and body["booked_items"][0]["booked_cents"] == 40,
          f"{status} {body}")
    status, _ = call("PUT", f"/api/red-invoices/BR1-{RUN}/bookings/P2", {"booked_cents": 30})
    check("登记 P2=30 成功", status == 200, f"status={status}")
    status, body = call("PUT", f"/api/red-invoices/BR1-{RUN}/bookings/P3", {"booked_cents": 99})
    check("登记额与现行拆分不符 -> 409 BOOKING_AMOUNT_MISMATCH",
          status == 409 and body["error"]["code"] == "BOOKING_AMOUNT_MISMATCH"
          and body["error"]["details"]["current_allocated_cents"] == 30,
          f"{status} {body}")
    status, body = call("PUT", f"/api/red-invoices/BR1-{RUN}/bookings/NOPE", {"booked_cents": 1})
    check("登记不存在的项目 -> 404 BOOKING_ITEM_NOT_FOUND",
          status == 404 and body["error"]["code"] == "BOOKING_ITEM_NOT_FOUND", f"{status}")
    status, before_book = call("GET", f"/api/blue-invoices/{book_blue}")
    status, body = call("PUT", f"/api/red-invoices/BR1-{RUN}", {"amount_cents": 101})
    check("重算改变已登记分项且未确认 -> 409 BOOKING_DIFF_PENDING",
          status == 409 and body["error"]["code"] == "BOOKING_DIFF_PENDING", f"{status} {body}")
    diffs = body["error"]["details"]["diffs"]
    check("差异清单精确为 P1 40->41 changed（未变/未登记分项不出现）",
          diffs == [{"red_no": f"BR1-{RUN}", "project_no": "P1",
                     "old_amount_cents": 40, "new_amount_cents": 41, "status": "changed"}],
          str(diffs))
    status, after_book = call("GET", f"/api/blue-invoices/{book_blue}")
    check("退回后继续供原数据（快照逐字段不变）", after_book == before_book, "snapshot changed")

    status, body = call("PUT", f"/api/red-invoices/BR1-{RUN}", {
        "amount_cents": 101,
        "confirmations": [{"red_no": f"BR1-{RUN}", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 99}]})
    check("确认清单金额对不上 -> 409 CONFIRMATION_MISMATCH（附 expected_diffs）",
          status == 409 and body["error"]["code"] == "CONFIRMATION_MISMATCH"
          and body["error"]["details"]["expected_diffs"] == diffs, f"{status} {body}")
    status, body = call("PUT", f"/api/red-invoices/BR1-{RUN}",
                        {"amount_cents": 101, "confirmations": diffs})
    check("带权威差异确认 -> 200，票据/分项/登记一起更新", status == 200, f"{status} {body}")
    red1 = reds_of(body)[f"BR1-{RUN}"]
    check("确认后拆分 [41,30,30]，P1 登记更新为 41、P2 保留 30",
          [split_of(red1)[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [41, 30, 30]
          and {b["project_no"]: b["booked_cents"] for b in red1["booked_items"]} == {"P1": 41, "P2": 30},
          str(red1))

    # 移除分项标 missing，确认后注销登记
    rep_blue = f"REP-{RUN}"
    call("POST", "/api/blue-invoices", {"blue_no": rep_blue, "items": [
        {"project_no": "P1", "amount_cents": 500}, {"project_no": "P2", "amount_cents": 500}]})
    call("POST", "/api/red-invoices", {
        "red_no": f"BRR-{RUN}", "blue_no": rep_blue, "seq": 1, "amount_cents": 200})
    call("PUT", f"/api/red-invoices/BRR-{RUN}/bookings/P1", {"booked_cents": 100})
    call("PUT", f"/api/red-invoices/BRR-{RUN}/bookings/P2", {"booked_cents": 100})
    status, body = call("PUT", f"/api/blue-invoices/{rep_blue}",
                        {"items": [{"project_no": "P1", "amount_cents": 1000}]})
    check("蓝票替换移除 P2 -> 409 且差异含 missing",
          status == 409 and body["error"]["code"] == "BOOKING_DIFF_PENDING"
          and any(d["status"] == "missing" and d["project_no"] == "P2"
                  and d["new_amount_cents"] is None for d in body["error"]["details"]["diffs"]),
          f"{status} {body}")
    rep_diffs = body["error"]["details"]["diffs"]
    status, body = call("PUT", f"/api/blue-invoices/{rep_blue}",
                        {"items": [{"project_no": "P1", "amount_cents": 1000}],
                         "confirmations": rep_diffs})
    check("确认替换 -> 200，移除分项登记同步注销", status == 200, f"{status} {body}")
    redr = reds_of(body)[f"BRR-{RUN}"]
    check("替换后仅 P1=200，登记只剩 P1",
          [i["project_no"] for i in redr["split_items"]] == ["P1"]
          and {b["project_no"] for b in redr["booked_items"]} == {"P1"}
          and redr["booked_items"][0]["booked_cents"] == 200, str(redr))

    print(f"\n==== 自检结果: {passed} 通过, {failed} 失败 ====")
    if failures:
        print("失败项:")
        for f in failures:
            print(" -", f)
        return 1
    print("全部关键场景通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
