#!/usr/bin/env bash
# 可试 API 演示脚本：在已启动的服务上走一遍完整业务流程（含预期被拒的冲突/超冲）。
# 用法:
#   docker compose up --build            # 另一个终端先启动服务
#   BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

request() {
  local method="$1" path="$2" payload="${3:-}"
  local tmp code
  tmp="$(mktemp)"
  if [ -n "$payload" ]; then
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE_URL$path" \
      -H 'Content-Type: application/json' -d "$payload")"
  else
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE_URL$path")"
  fi
  echo
  echo "========================================================================"
  echo ">>> $method $path"
  [ -n "$payload" ] && echo "    body: $payload"
  echo "<<< HTTP $code"
  if command -v python3 >/dev/null 2>&1; then
    python3 -m json.tool "$tmp" 2>/dev/null || cat "$tmp"
  else
    cat "$tmp"
  fi
  rm -f "$tmp"
}

echo "目标服务: $BASE_URL"
curl -sS "$BASE_URL/health" && echo

# 1) 先录蓝票的项目金额（单位：分；40000=¥400.00）
request POST /api/blue-invoices '{
  "blue_no": "BLUE-DEMO-001",
  "items": [
    {"project_no": "P01", "amount_cents": 40000},
    {"project_no": "P02", "amount_cents": 35000},
    {"project_no": "P03", "amount_cents": 25000}
  ]
}'

# 2) 红票先到的是序号 2、3（演示乱序报送；序号 1 稍后补录）
request POST /api/red-invoices '{
  "red_no": "RED-DEMO-002", "blue_no": "BLUE-DEMO-001",
  "seq": 2, "amount_cents": 20000
}'

request POST /api/red-invoices '{
  "red_no": "RED-DEMO-003", "blue_no": "BLUE-DEMO-001",
  "seq": 3, "amount_cents": 30000
}'

# 3) 补录早开的序号 1 红票 12345 分 -> 全部按开票顺序重算，差额按余数规则补分
request POST /api/red-invoices '{
  "red_no": "RED-DEMO-001", "blue_no": "BLUE-DEMO-001",
  "seq": 1, "amount_cents": 12345
}'

# 4) 序号冲突（同蓝票 seq=1 已属于 RED-DEMO-001）-> 409 退回，数据不变
request POST /api/red-invoices '{
  "red_no": "RED-DEMO-BAD-SEQ", "blue_no": "BLUE-DEMO-001",
  "seq": 1, "amount_cents": 100
}'

# 5) 红票号重复 -> 409
request POST /api/red-invoices '{
  "red_no": "RED-DEMO-001", "blue_no": "BLUE-DEMO-001",
  "seq": 9, "amount_cents": 100
}'

# 6) 累计超冲（已冲 62345，再报 90000 => 152345 > 100000）-> 409 退回
request POST /api/red-invoices '{
  "red_no": "RED-DEMO-BAD-OVER", "blue_no": "BLUE-DEMO-001",
  "seq": 4, "amount_cents": 90000
}'

# 7) 按红票号更正金额 12345 -> 12346，后续分项随之更新
request PUT /api/red-invoices/RED-DEMO-001 '{"amount_cents": 12346}'

# 8) 同余按项目号升序的专用小场景：两个等额项目，1 分红票补给项目号 A
request POST /api/blue-invoices '{
  "blue_no": "BLUE-DEMO-TIE",
  "items": [
    {"project_no": "B", "amount_cents": 200},
    {"project_no": "A", "amount_cents": 200}
  ]
}'
request POST /api/red-invoices '{
  "red_no": "RED-DEMO-TIE-1", "blue_no": "BLUE-DEMO-TIE",
  "seq": 1, "amount_cents": 1
}'

# 9) 按蓝票号查询：逐张红票的项目明细 + 各项目余额（同一已提交快照）
request GET /api/blue-invoices/BLUE-DEMO-001
request GET /api/blue-invoices
request GET /api/red-invoices/RED-DEMO-002

# 10) 晚到红票：登记数仓已入账冲减额（金额须与现行拆分额相符）
#  当前（步骤 7 更正后）RED-DEMO-001 拆分为 P01=4938, P02=4321, P03=3087
request PUT /api/red-invoices/RED-DEMO-001/bookings/P01 '{"booked_cents": 4938}'
request PUT /api/red-invoices/RED-DEMO-001/bookings/P02 '{"booked_cents": 4321}'

# 11) 登记额与现行拆分不符 -> 409 BOOKING_AMOUNT_MISMATCH，不写入
request PUT /api/red-invoices/RED-DEMO-001/bookings/P03 '{"booked_cents": 9999}'

# 12) 查询已入账登记
request GET /api/red-invoices/RED-DEMO-001/bookings

# 13) 再次更正金额（12346 -> 12347），重算将改变已登记的 P01/P02
#     -> 409 BOOKING_DIFF_PENDING，整体退回并列出红票号/项目号/旧新金额
request PUT /api/red-invoices/RED-DEMO-001 '{"amount_cents": 12347}'

# 14) 财务用第 13 步返回的 diffs 作为 confirmations 重报（清单须与差异完全相符）
#     本演示数据下确定性重算差异只有 P01 4938->4939；实际使用时直接取用 409 的 details.diffs 即可
request PUT /api/red-invoices/RED-DEMO-001 '{
  "amount_cents": 12347,
  "confirmations": [
    {"red_no": "RED-DEMO-001", "project_no": "P01", "old_amount_cents": 4938, "new_amount_cents": 4939}
  ]
}'

# 15) 确认后查询：票据金额、拆分明细、登记额已一起更新
request GET /api/red-invoices/RED-DEMO-001/bookings
request GET /api/blue-invoices/BLUE-DEMO-001

echo
echo "演示完成。可运行 python3 scripts/selfcheck.py $BASE_URL 做断言式自检。"
