# 本地双源 HLS 源站镜像：Python + ffmpeg（真实 H.264/AAC 两秒分片）
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

# ffmpeg 用于生成 testsrc/testsrc2 + 正弦音的 2 秒 MPEG-TS 分片
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY media.py server.py ./

# 由 Compose 按服务覆盖 SOURCE_ID / LABEL / AUDIO_FREQ 等
ENV SOURCE_ID=a \
    PORT=8000 \
    MEDIA_BACKEND=ffmpeg \
    FFMPEG_BIN=ffmpeg \
    PROGRAM_BASE=2026-12-06T00:00:00Z

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=6s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "server.py"]
