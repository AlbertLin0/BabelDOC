# ========== 基础阶段 ==========
FROM python:3.11-slim AS base

# 防止 Python 写 pyc，开启无缓冲模式
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ========== 依赖构建阶段 ==========
FROM base AS builder

# 安装编译型依赖所需的系统包
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    g++ \
    cmake \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# 先只拷贝依赖声明文件，利用 Docker 缓存
COPY pyproject.toml ./

# 构建 wheel 包
RUN pip install build && \
    python -m build --wheel --outdir /dist && \
    pip wheel --no-cache-dir --wheel-dir /dist .

# ========== 运行阶段 ==========
FROM base AS runtime

# 安装运行时系统依赖（opencv、pymupdf、hyperscan 等需要）
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxrender1 \
    libxext6 \
    libssl3 \
    libxml2 \
    libxslt1.1 \
    libleptonica-dev \
    tesseract-ocr \
    fonts-wqy-zenhei \
    fonts-wqy-microhei \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 从 builder 阶段拷贝 wheel 并安装
COPY --from=builder /dist/*.whl /tmp/wheels/

# 安装项目和依赖
RUN pip install /tmp/wheels/*.whl && \
    pip install fastapi uvicorn[standard] aiofiles && \
    rm -rf /tmp/wheels

# 拷贝项目源码（.dockerignore 会排除 _app.py 和其他无关文件）
COPY babeldoc/ ./babeldoc/

# 创建数据目录
RUN mkdir -p /app/uploads /app/outputs

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import babeldoc; print('BabelDOC OK')" || exit 1

EXPOSE 38002

# 默认启动 API 服务（可选：改用 babeldoc/api.py 的 38002 端口）
CMD ["uvicorn", "babeldoc.api:app", "--host", "0.0.0.0", "--port", "38002"]