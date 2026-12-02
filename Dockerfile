FROM python:3.12-slim
# uv pinned to an exact version (not :latest) so builds are reproducible
COPY --from=ghcr.io/astral-sh/uv:0.12.12 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
# Run as an unprivileged user; the entrypoint fixes /data ownership and then drops root.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && sed -i 's/\r$//' /app/scripts/entrypoint.sh \
 && chmod 0755 /app/scripts/entrypoint.sh
ENV MCP_TRANSPORT=http DATA_DIR=/data PORT=8000 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
ENTRYPOINT ["/app/scripts/entrypoint.sh"]
CMD ["/app/.venv/bin/python", "server.py"]
