# VoiceScribe —— 单容器交付（用户本地 docker 可选运行方式）
# 设计约束（《01》§2.6 D6）：只暴露 8787 一个端口；数据全部落在 /app/data 卷。
# 构建：docker build -t voicescribe:latest .
# 运行：docker compose up -d   （或见 README「Docker 运行」一节）
FROM python:3.12-slim

# ffmpeg：音视频归一化/切片必需；curl：健康检查用
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# uv：与本地开发一致的依赖解析（锁文件可复现）
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VS_HOST=0.0.0.0 \
    VS_PORT=8787 \
    VS_DATA_DIR=/app/data

# 先装依赖（利用层缓存），再拷代码
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY src ./src
COPY web ./web
COPY scripts ./scripts
COPY README.md ./

# 模型权重与数据：运行时挂载卷（data/models 内含 CAM++ onnx，见 README）
VOLUME ["/app/data"]

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -sf http://127.0.0.1:8787/api/health || exit 1

# 单进程单端口：直接前台跑 uvicorn（容器内不需要 start.sh 的 PID 管理）
CMD ["uv", "run", "python", "-m", "src.main"]

