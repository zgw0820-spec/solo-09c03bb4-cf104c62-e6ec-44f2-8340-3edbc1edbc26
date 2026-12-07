# HLS 边缘切流服务镜像：FastAPI 边缘 + 值班网页
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

ENV EDGE_PORT=8000 \
    EDGE_DATA_DIR=/data/segments \
    TZ=Asia/Shanghai

# 已发布分片落盘目录（Compose 挂载命名卷，容器重建后仍可核对）
RUN mkdir -p /data/segments
VOLUME ["/data/segments"]

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=6s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
