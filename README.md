# 红字发票项目拆分服务（FastAPI + SQLite + Docker Compose）

财务数仓收到的红字发票只有总额，需要按原蓝票的项目权重拆成项目明细。
本服务实现：

- **先录蓝票项目金额**（整数分）；
- **再按原票号报红票**：红票号、该原票下的开票序号 `seq`、冲减额（正数，整数分）；
- 按开票顺序（`seq` 升序），用**各项目当前剩余金额作权重**逐张拆分；
- 每张红票**先向下取整**，差额按**余数从大到小**补一分，**同余按项目号升序**；
- 支持**补录早开的红票**、**按红票号更正金额**，该蓝票全部后续分项自动重算；
- **序号冲突**或**累计冲减超过蓝票金额**一律 `409` 退回，事务回滚，查询仍返回上一个已提交结果；
- 进程写锁 + SQLite `BEGIN IMMEDIATE` + 唯一约束，**并发报送也不会超冲**；
- `GET /api/blue-invoices/{blue_no}` 一次返回**逐张红票的项目明细**与**各项目余额**，
  二者取自同一个已提交快照（WAL 读事务），补报期间查询不阻塞、不错配。

所有金额均为 JSON 整数「分」，入口拒绝小数、字符串、布尔值。

---

## 1. 用 Docker Compose 启动（推荐）

```bash
# 在本目录（含 docker-compose.yml / Dockerfile）执行
docker compose up --build

# 看到 "Application startup complete" / 容器健康后：
#   API 基址     http://localhost:8000
#   交互式文档   http://localhost:8000/docs   (Swagger UI，可直接发请求)
#   健康检查     http://localhost:8000/health
```

- 数据保存在命名卷 `fin-dw-red-invoice-data`（容器内 `/data/fin_dw.sqlite`），
  `docker compose restart` / `up --build` 后数据保留；
- 停止：`docker compose down`；连数据一起清除：`docker compose down -v`；
- 端口映射 `8000:8000`，如端口被占用可改 `docker-compose.yml` 左侧端口。

> 本仓库的开发自测环境没有 Docker 守护进程，因此 Compose 未在该沙箱内实际运行；
> 应用代码已用与 `requirements.txt` 完全相同的依赖版本（FastAPI 0.115.6 / Uvicorn 0.34.0）
> 以原生 uvicorn 跑通全部场景，详见第 6 节实测结果。

### 本地直接运行（不用 Docker）

```bash
python3 -m venv .venv            # 若系统缺 ensurepip，可用 pip 直接装到用户环境
. .venv/bin/activate
pip install -r requirements.txt  # 自测还需：pip install -r requirements-dev.txt

# 数据库路径由 FIN_DW_DB 指定，默认 ./data/fin_dw.sqlite
FIN_DW_DB=./data/fin_dw.sqlite uvicorn app.main:app --host 0.0.0.0 --port 8000
```

---

## 2. 拆分算法（与代码 `app/money.py` 一致）

对某张红票，设蓝票各项目在它之前的**剩余金额**为 `w_i`（分），
权重合计 `W = Σ w_i`，红票总额 `R`（分）：

1. 基础分配（向下取整）：`base_i = floor(R * w_i / W)`，
   余数 `r_i = (R * w_i) mod W`；
2. 需补分数量：`L = R - Σ base_i`（必有 `0 ≤ L < 项目数`）；
3. 把项目按 `(-r_i, project_no)` 排序（余数降序；同余按项目号**字符串字典序升序**），
   前 `L` 个项目各 `+1` 分，得到 `allocated_i = base_i + bonus_i`；
4. 处理下一张红票时，`w_i` 替换为 `w_i - allocated_i`。

全程 Python 整数运算 + SQLite INTEGER，无浮点。

### 手算示例（README 演示数据）

蓝票 `BLUE-DEMO-001`：`P01=40000, P02=35000, P03=25000`（合计 100000 分）。
序号 1 的红票 `RED-DEMO-001` 金额 `12345`：

| 项目 | `R*w_i/W` | base（向下取整） | 余数 r_i | 补分 | 最终 |
|---|---:|---:|---:|---:|---:|
| P01 | 4938.0 | 4938 | 0 | 0 | **4938** |
| P02 | 4320.75 | 4320 | 75000 | 1（余数最大） | **4321** |
| P03 | 3086.25 | 3086 | 25000 | 0 | **3086** |

合计 12345。补录的序号 1 插入后，序号 2、3 会基于新的剩余权重重新拆分
（例如序号 2 的 P02 变为 `base=6999, 余数=82655, 补 1 分 → 7000`）。

同余示例：蓝票项目 `B=200, A=200`，红票 1 分 → 两项目余数都是 200，
按项目号升序，**A 得 1 分、B 得 0 分**。

---

## 3. 可试的 API 请求（复制即可运行）

以下命令面向 `http://localhost:8000`（与 `scripts/demo.sh` 相同，
可直接 `BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh` 观看完整带状态码输出）。
金额单位均为**分**。

### 3.1 录入蓝票项目金额

```bash
curl -sS -X POST http://localhost:8000/api/blue-invoices \
  -H 'Content-Type: application/json' \
  -d '{
    "blue_no": "BLUE-DEMO-001",
    "items": [
      {"project_no": "P01", "amount_cents": 40000},
      {"project_no": "P02", "amount_cents": 35000},
      {"project_no": "P03", "amount_cents": 25000}
    ]
  }' | python3 -m json.tool
# → 201；total_cents=100000，revision=1，project_balances 初始等于蓝票金额
```

### 3.2 先报序号 2、3 的红票（模拟红票先到、小序号早票后补）

```bash
curl -sS -X POST http://localhost:8000/api/red-invoices \
  -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-002","blue_no":"BLUE-DEMO-001","seq":2,"amount_cents":20000}'

curl -sS -X POST http://localhost:8000/api/red-invoices \
  -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-003","blue_no":"BLUE-DEMO-001","seq":3,"amount_cents":30000}'
```

### 3.3 补录序号 1 的早开红票（触发按序全量重算与余数补分）

```bash
curl -sS -X POST http://localhost:8000/api/red-invoices \
  -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-001","blue_no":"BLUE-DEMO-001","seq":1,"amount_cents":12345}' \
  | python3 -m json.tool
```

关键结果（实测）：

```json
"red_invoices": [
  {"red_no":"RED-DEMO-001","seq":1,"amount_cents":12345,
   "split_items":[{"project_no":"P01","allocated_cents":4938,"bonus_cents":0},
                  {"project_no":"P02","allocated_cents":4321,"base_cents":4320,"remainder_cents":75000,"bonus_cents":1},
                  {"project_no":"P03","allocated_cents":3086,"bonus_cents":0}]},
  {"red_no":"RED-DEMO-002","seq":2,"amount_cents":20000,
   "split_items":[{"project_no":"P01","allocated_cents":8000},
                  {"project_no":"P02","allocated_cents":7000,"base_cents":6999,"remainder_cents":82655,"bonus_cents":1},
                  {"project_no":"P03","allocated_cents":5000}]},
  {"red_no":"RED-DEMO-003","seq":3,"amount_cents":30000,
   "split_items":[{"project_no":"P01","allocated_cents":12000},
                  {"project_no":"P02","allocated_cents":10500,"base_cents":10499,"remainder_cents":60155,"bonus_cents":1},
                  {"project_no":"P03","allocated_cents":7500}]}
],
"project_balances": [
  {"project_no":"P01","blue_amount_cents":40000,"offset_cents":24938,"balance_cents":15062},
  {"project_no":"P02","blue_amount_cents":35000,"offset_cents":21821,"balance_cents":13179},
  {"project_no":"P03","blue_amount_cents":25000,"offset_cents":15586,"balance_cents":9414}
],
"total_offset_cents": 62345,
"total_balance_cents": 37655
```

### 3.4 三类退回（均为 409，且不改变已提交数据）

```bash
# 序号冲突：(BLUE-DEMO-001, seq=1) 已属于 RED-DEMO-001
curl -sS -i -X POST http://localhost:8000/api/red-invoices \
  -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-BAD-SEQ","blue_no":"BLUE-DEMO-001","seq":1,"amount_cents":100}'
# HTTP/1.1 409
# {"error":{"code":"SEQ_CONFLICT",
#   "details":{"blue_no":"BLUE-DEMO-001","seq":1,"existing_red_no":"RED-DEMO-001"}}}

# 红票号重复（更正请走 PUT）
curl -sS -X POST http://localhost:8000/api/red-invoices \
  -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-001","blue_no":"BLUE-DEMO-001","seq":9,"amount_cents":100}'
# → 409 RED_NO_CONFLICT

# 累计超冲：当前累计 62345 + 90000 = 152345 > 蓝票 100000
curl -sS -X POST http://localhost:8000/api/red-invoices \
  -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-BAD-OVER","blue_no":"BLUE-DEMO-001","seq":4,"amount_cents":90000}'
# → 409 CUMULATIVE_OFFSET_EXCEEDED，details 给出 blue_total / existing / new_total / 超出分
```

### 3.5 按红票号更正金额（后续分项随之更新）

```bash
curl -sS -X PUT http://localhost:8000/api/red-invoices/RED-DEMO-001 \
  -H 'Content-Type: application/json' \
  -d '{"amount_cents":12346}' | python3 -m json.tool
```

实测更正后（12345 → 12346）：RED-001 的补分由 P02 迁到 P03
（`P03=3087`），RED-002 / RED-003 的补分也同步迁到 P03；
余额变为 `P01=15062, P02=13179, P03=9413`，累计冲减 `62346`。
若更正后累计超过蓝票总额，同样 `409` 并**整体回滚到更正前**。

### 3.6 同余按项目号升序

```bash
curl -sS -X POST http://localhost:8000/api/blue-invoices -H 'Content-Type: application/json' \
  -d '{"blue_no":"BLUE-DEMO-TIE","items":[{"project_no":"B","amount_cents":200},{"project_no":"A","amount_cents":200}]}'

curl -sS -X POST http://localhost:8000/api/red-invoices -H 'Content-Type: application/json' \
  -d '{"red_no":"RED-DEMO-TIE-1","blue_no":"BLUE-DEMO-TIE","seq":1,"amount_cents":1}'
# → 拆分保持蓝票录入顺序 [B,A]：B=0(余数200,未补分)，A=1(余数200,补1分)
```

### 3.7 查询

```bash
# 按蓝票号：逐张红票项目明细 + 各项目余额（同一快照）
curl -sS http://localhost:8000/api/blue-invoices/BLUE-DEMO-001 | python3 -m json.tool

# 蓝票列表（红票数 / 累计冲减 / 总余额）
curl -sS http://localhost:8000/api/blue-invoices | python3 -m json.tool

# 单张红票明细
curl -sS http://localhost:8000/api/red-invoices/RED-DEMO-002 | python3 -m json.tool

# 健康检查 / 交互式文档
curl -sS http://localhost:8000/health          # {"status":"ok","db":"ok"}
# 浏览器打开 http://localhost:8000/docs
```

也可以直接运行带断言的自检（会随机生成票号，可重复运行）：

```bash
python3 scripts/selfcheck.py http://127.0.0.1:8000   # 仅用标准库 + 服务在跑
# 或 bash scripts/demo.sh                              # 人类可读的 curl 演示
```

---

## 4. API 一览

| 方法 | 路径 | 说明 | 成功码 | 主要错误 |
|---|---|---|---|---|
| GET | `/health` | 健康/DB 检查 | 200 | 503 |
| POST | `/api/blue-invoices` | 录入蓝票+项目金额 | 201 | 409 `BLUE_ALREADY_EXISTS`；400 `DUPLICATE_PROJECT`/`INVALID_BLUE_DATA`；422 |
| PUT | `/api/blue-invoices/{blue_no}` | 整体替换蓝票项目并重算 | 200 | 404；409 超冲回滚；400/422 |
| GET | `/api/blue-invoices` | 蓝票汇总列表 | 200 | — |
| GET | `/api/blue-invoices/{blue_no}` | 蓝票快照：逐红票明细+项目余额 | 200 | 404 `BLUE_NOT_FOUND` |
| POST | `/api/red-invoices` | 报送红票（red_no/blue_no/seq/amount_cents） | 201 | 404；409 `RED_NO_CONFLICT`/`SEQ_CONFLICT`/`CUMULATIVE_OFFSET_EXCEEDED`；422 |
| PUT | `/api/red-invoices/{red_no}` | 按红票号更正冲减额并重算 | 200 | 404 `RED_NOT_FOUND`；409 超冲回滚；422 |
| GET | `/api/red-invoices/{red_no}` | 单张红票拆分 | 200 | 404 `RED_NOT_FOUND` |

错误体统一为：

```json
{"error": {"code": "SEQ_CONFLICT", "message": "…", "details": { … }}}
```

请求校验失败（金额不是整数分、序号非正、缺字段等）返回 FastAPI 标准 `422`。

---

## 5. 数据模型与并发/一致性

```
blue_invoices(blue_no PK, total_cents, revision, created_at, updated_at)
blue_items(blue_no FK, project_no, amount_cents, item_sort, PK(blue_no, project_no))
red_invoices(red_no PK, blue_no FK, seq, amount_cents, created_at, updated_at,
             UNIQUE(blue_no, seq))          -- 红票号全局唯一；同蓝票序号唯一
red_allocations(red_no FK, blue_no FK, project_no, item_sort,
                base_cents, remainder_cents, bonus_cents, allocated_cents,
                PK(red_no, project_no))     -- 重算结果落库，可审计取整过程
```

- **重算策略**：任何红票新增/更正或蓝票明细替换，都在同一事务内
  删除该蓝票旧 `red_allocations`，按 `seq` 升序用最新剩余权重重算全部红票，
  并把 `blue_invoices.revision + 1`。因此补录/更正后「后续分项随之更新」是确定性的全量结果。
- **原子退回**：序号/红票号冲突在写入前显式检查，数据库还有 `UNIQUE` 兜底；
  累计超冲在重算时权威校验，失败抛领域异常 → `ROLLBACK`，
  已插入/更新的红票与旧分项全部恢复，查询继续返回旧提交结果（测试中逐字段比对快照相等）。
- **并发不超冲（两层防护）**：
  1. 进程内 `threading.RLock` 包住「校验→写入→重算」临界区（FastAPI 同步端点走线程池）；
  2. 每个写事务 `BEGIN IMMEDIATE` 持有 SQLite 写锁 + `busy_timeout=15s`，
     即使多进程/多连接并发，后到事务也在前者提交后读到最新累计额再判定；
     外加 `UNIQUE(blue_no, seq)` 防止同序号并发插入。
- **补报期间可查且快照一致**：数据库开 `WAL`，读事务在首次读时固定快照；
  蓝票详情在**同一个读事务**里读取蓝票、项目、红票、分项并在内存中汇总余额，
  所以「明细和余额取同一已提交结果」。

---

## 6. 自测与实测结果

### 自动化测试（pytest，96 项全部通过）

```bash
pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
# 96 passed in ~4s
```

覆盖：

- `tests/test_allocation.py`：手算对拍（含 12345 演示用例）、最大余数补分、
  同余项目号升序（含录入顺序与排序分离）、零权重项目不补分、
  60 组随机权重不变量（合计精确、不超剩余、补分数正确）、确定性与非法输入；
- `tests/test_api_flow.py`：蓝票录入/重复、红票依赖蓝票、乱序报送+补录的全部精确数值、
  三类 409 退回且快照逐字段不变、恰好冲满边界与再超 1 分、
  按红票号更正后下游变化的精确断言、更正超冲回滚、同余 API 场景、
  蓝票明细替换与失败回滚、单红票/列表/404、金额与序号严格整数校验；
- `tests/test_concurrency.py`：24 笔并发（需求合计 120000 > 100000）恰 20 成功 4 超冲；
  10 笔同序号并发恰 1 成功 9 冲突；HTTP(TestClient) 并发同结论；
  两个独立 `Database` 句柄指向同一文件模拟多连接/多进程，仍不超冲。

### 真实 HTTP 端到端自检（uvicorn + 标准库脚本，39 项全部通过）

在沙箱内用与容器相同的依赖版本启动 `uvicorn app.main:app`（SQLite 文件库），
运行 `python3 scripts/selfcheck.py`：

```
==== 自检结果: 39 通过, 0 失败 ====
全部关键场景通过 ✅
```

其中包括 24 线程真实 HTTP 并发报送、10 线程同序号竞争，以及第 3 节全部精确数值。
`bash scripts/demo.sh` 也在全新数据库上完整跑通：10 个 2xx 响应与 3 个预期 409，
输出数值与手算一致（已核对最终 `GET /api/blue-invoices/BLUE-DEMO-001`
的三张红票分项与 `[15062, 13179, 9413]` 余额）。

> 说明：本沙箱未安装 Docker/Compose 且无 `/var/run/docker.sock`（已在禁用沙箱后复核），
> 因此 `docker compose up --build` 这一步未能在本机实际执行；
> `docker-compose.yml` 已通过 YAML 解析校验，Dockerfile 基于 `python:3.11-slim`，
> 依赖版本与本地实测环境一致。

---

## 7. 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 应用、路由、统一错误处理、create_app(db)
│   ├── schemas.py     # Pydantic 模型；金额/序号严格整数分校验
│   ├── service.py     # 入仓/报送/更正/快照查询、全量重算编排
│   ├── db.py          # SQLite schema、WAL、写事务/读事务、进程锁
│   ├── money.py       # 最大余数拆分纯函数（整数分）
│   └── errors.py      # 领域错误码 -> HTTP 状态
├── tests/             # 96 个 pytest 用例（算法/API/并发）
├── scripts/
│   ├── selfcheck.py   # 对运行中服务的 39 项断言式端到端自检（标准库）
│   └── demo.sh        # 可试 curl 请求演示
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt       # 运行依赖（容器使用）
├── requirements-dev.txt  # 额外测试依赖
├── pytest.ini
├── Makefile
└── README.md
```

环境变量：`FIN_DW_DB`（SQLite 路径，容器内为 `/data/fin_dw.sqlite`，
本地默认 `data/fin_dw.sqlite`）。

---

## 8. 设计取舍与未完成项

- **项目号排序按字符串字典序**（需求原文“项目号升序”）。若项目号是纯数字且希望按数值排序，
  建议使用等宽编号（`01`、`02`、`10`）；如确需数值排序可在 `app/money.py` 的排序键中调整。
- **更正接口仅更正冲减额**（需求明确的更正对象）；红票号、原票号、`seq` 不支持通过 PUT 修改，
  当前也未提供红票删除接口。若后续需要改序号或作废红票，可新增 `DELETE /api/red-invoices/{red_no}`
  并复用同一套事务内全量重算逻辑。
- 服务为**单实例**设计（Compose 中一个 uvicorn 进程）；SQLite + 立即事务在多进程下也安全，
  但未做水平扩展与鉴权/多租户；生产使用建议前置网关与认证，并定期备份 `/data` 卷。
- 未接入真实发票/税务系统，数据通过本 API 入仓；时间戳为 UTC ISO-8601。
- 本沙箱无 Docker，Compose 启动与镜像构建未在此环境实测（应用本体已用同等依赖原生验证）。
