FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
ENV MCP_TRANSPORT=http DATA_DIR=/data PORT=8000
EXPOSE 8000
CMD ["uv", "run", "--no-dev", "python", "server.py"]
