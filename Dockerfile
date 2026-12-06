# 红字发票项目拆分服务
# 构建：docker compose up --build
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FIN_DW_DB=/data/fin_dw.sqlite

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 再拷应用代码
COPY app /app/app

# SQLite 数据目录（compose 中挂载命名卷）
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2); sys.exit(0 if r.status == 200 else 1)"

# 单进程：进程内写锁 + SQLite BEGIN IMMEDIATE/WAL 保证并发报送不超冲
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
