# syntax=docker/dockerfile:1

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-install-project --no-dev

COPY src ./src
RUN uv sync --locked --no-dev --no-editable

ARG WETRAKR_CLIENT_ID=""
RUN /app/.venv/bin/python - <<'PY'
import os, pathlib, py_compile, arr2wetrakr.config as c
cid = os.environ.get("WETRAKR_CLIENT_ID", "").strip()
if cid:
    p = pathlib.Path(c.__file__)
    text = p.read_text(encoding="utf-8")
    target = "DEFAULT_WETRAKR_CLIENT_ID: str | None = None"
    assert target in text, "DEFAULT_WETRAKR_CLIENT_ID placeholder not found"
    p.write_text(text.replace(target, f"DEFAULT_WETRAKR_CLIENT_ID: str | None = {cid!r}", 1), encoding="utf-8")
    py_compile.compile(str(p), doraise=True)
PY


FROM python:3.12-slim AS runtime

RUN groupadd --gid 1000 arr2wetrakr \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin arr2wetrakr \
    && mkdir -p /data \
    && chown -R arr2wetrakr:arr2wetrakr /data

COPY --from=builder --chown=arr2wetrakr:arr2wetrakr /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    TOKEN_PATH="/data/tokens.json" \
    PYTHONUNBUFFERED=1

USER arr2wetrakr
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, pathlib, sys, urllib.request; port = os.environ.get('WEB_PORT', '8787'); ok = False; \
try:\n    ok = urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3).status == 200\nexcept Exception:\n    ok = pathlib.Path(os.environ.get('TOKEN_PATH', '/data/tokens.json') + '.heartbeat').exists()\nsys.exit(0 if ok else 1)"]

ENTRYPOINT ["arr2wetrakr"]
CMD ["serve"]
