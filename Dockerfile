# ---- 观己 gaze ----
# 容器内默认监听 0.0.0.0（由 GAZE_ALLOW_LAN=1 驱动），端口 8787。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    GAZE_DATA_DIR=/app/data \
    GAZE_PORT=8787 \
    TZ=Asia/Shanghai

# 构建期代理与镜像源（可选）：大陆网络直连 deb.debian.org / pypi.org 常失败，
# 用 build-arg 换成镜像即可，例如
#   --build-arg APT_MIRROR=mirrors.aliyun.com
#   --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG HTTP_PROXY=
ARG HTTPS_PROXY=
ARG http_proxy=
ARG https_proxy=
ARG APT_MIRROR=
ARG PIP_INDEX_URL=
ENV PIP_INDEX_URL=${PIP_INDEX_URL}

# 默认 B 站官方预览图路径不需要 ffmpeg，镜像不安装它。
RUN if [ -n "${APT_MIRROR}" ]; then \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list 2>/dev/null || true; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# 以非 root 运行：容器被攻破时也拿不到宿主机映射目录以外的权限。
# GAZE_ALLOW_LAN 交给 compose 显式传入，镜像本身不再默认监听 0.0.0.0。
RUN groupadd --gid 10001 gaze && useradd --uid 10001 --gid 10001 --no-create-home gaze \
    && mkdir -p /app/config /app/data \
    && chown -R gaze:gaze /app/config /app/data

COPY pyproject.toml README.md LICENSE ./
COPY gaze ./gaze

# 版本对齐 pyproject.toml：加密备份需要 cryptography（懒加载，缺失只影响加密）
RUN pip install --no-cache-dir httpx tzdata "cryptography>=42" "pillow>=10" "segno==1.6.6"

# 独立于数据卷，仅取音子进程加载。版本与按需安装共用同一份锁定值。
ENV GAZE_DOCKER_AUDIO=1
RUN python -m pip install --no-cache-dir --no-deps --no-compile --only-binary=:all: \
        --target /opt/gaze/extractor "yt-dlp==$(python -c 'from gaze.asr.runtime import _PACKAGES; print(_PACKAGES["yt-dlp"])')" \
    && python -c 'from gaze.asr import runtime as r; (r.DOCKER_AUDIO / ".abi").write_text(r._ABI); assert r.bundled_audio()' \
    && PYTHONPATH=/opt/gaze/extractor python -B -s -c 'from yt_dlp.extractor.bilibili import BiliBiliIE'

EXPOSE 8787
VOLUME ["/app/data"]

# 配置与数据都通过挂载进来；没挂 config.toml 时使用内置默认值
USER gaze

CMD ["python", "-m", "gaze.cli", "serve"]
