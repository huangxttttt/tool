# 使用 uv 官方 Python 3.12 基础镜像
#FROM ghcr.io/astral-sh/uv:python3.12-bookworm
FROM astral/uv:python3.12-bookworm-slim

# 设置工作目录
WORKDIR /app

# 系统依赖
RUN apt-get update -o Acquire::Retries=3 && apt-get install -y --fix-missing \
    poppler-utils \
    tesseract-ocr \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    curl \
    libreoffice \
    libreoffice-writer \
    && rm -rf /var/lib/apt/lists/*

#RUN which soffice && soffice --version

# 先只复制 pyproject.toml，加快构建缓存
COPY pyproject.toml ./

# 使用 uv 安装依赖（根据 pyproject.toml）
# --no-dev：不安装开发依赖（如果你有 dev group）
RUN uv sync --no-dev

# 再复制整个项目（包括 main.py、app/、.env 等）
COPY . .

# 暴露端口（FastAPI 默认 8000）
EXPOSE 8000

# 使用 uv 运行 uvicorn 启动 FastAPI
# main:app 里要有 app = FastAPI(...)
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
