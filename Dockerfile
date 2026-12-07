# ---- 观己 gaze ----
# 容器内默认监听 0.0.0.0（由 GAZE_ALLOW_LAN=1 驱动），端口 8787。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    GAZE_DATA_DIR=/app/data \
    GAZE_ALLOW_LAN=1 \
    GAZE_PORT=8787 \
    TZ=Asia/Shanghai

# ffmpeg 用于抽帧/音频切片（不装也能跑，只是画面采样与转写不可用）
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN mkdir -p /app/config /app/data

COPY pyproject.toml README.md LICENSE ./
COPY gaze ./gaze

RUN pip install --no-cache-dir httpx tzdata

EXPOSE 8787
VOLUME ["/app/data"]

# 配置与数据都通过挂载进来；没挂 config.toml 时使用内置默认值
CMD ["python", "-m", "gaze.cli", "serve"]
