FROM ghcr.io/astral-sh/uv:0.9.21 AS uv
FROM python:3.12.8-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
ARG INSTALL_DEV=false
RUN if [ "$INSTALL_DEV" = "true" ]; then uv sync --locked; else uv sync --locked --no-dev; fi
COPY Dockerfile compose.yaml compose.test.yaml Makefile ./
COPY scripts ./scripts
COPY nimbus ./nimbus
COPY configs ./configs
COPY prompts ./prompts
COPY infra/schema.sql ./infra/schema.sql
COPY data ./data
COPY eval ./eval
COPY tests ./tests
COPY tools/validate_data.py ./tools/validate_data.py
RUN mkdir -p /app/reports/runs && useradd --uid 10001 --create-home nimbus && chown -R nimbus:nimbus /app
USER nimbus
ENV PATH="/app/.venv/bin:$PATH"
CMD ["uvicorn", "nimbus.api:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
