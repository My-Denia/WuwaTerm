FROM ghcr.io/astral-sh/uv:0.11.3 AS uv-bin


FROM python:3.11-slim AS python-base

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY --from=uv-bin /uv /uvx /usr/local/bin/
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY scripts ./scripts


FROM python-base AS runtime

ARG SOURCE_COMMIT=unknown
LABEL org.opencontainers.image.revision=$SOURCE_COMMIT

# The runtime image serves the Core HTTP API. The data-build toolchain stays out
# of it entirely.
#
# Optional native text kernel wheel, staged in deploy/wheels by the delivery
# chain. An empty directory keeps the pure-Python path for self-host builds
# without a Rust toolchain; production delivery always provides one.
COPY deploy/wheels/ /tmp/wheels/
RUN uv sync --locked --no-dev --no-editable --extra api --no-cache \
    && if ls /tmp/wheels/*.whl >/dev/null 2>&1; then \
        uv pip install --no-index --no-deps /tmp/wheels/*.whl; \
    fi \
    && rm -rf /tmp/wheels \
    && python -c "from pathlib import Path; import shutil; [shutil.rmtree(p) for p in Path('/app/.venv').rglob('__pycache__') if p.is_dir()]" \
    && rm -f /usr/local/bin/uv /usr/local/bin/uvx

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# The installed-file probe must stay the last filesystem-changing step: its
# layer may add only the report below. Acquisition rebuilds the image
# filesystem offline and recomputes every value instead of trusting it.
# A staged wheel must carry the source commit being built, so the delivered
# image proves which Rust tree it loads.
RUN probe_args=""; \
    if python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('_wuwaterm_text_kernel') is None)"; then \
        if [ "${SOURCE_COMMIT}" != "unknown" ]; then \
            python -c "import _wuwaterm_text_kernel as kernel; assert kernel.SOURCE_COMMIT == '${SOURCE_COMMIT}', (kernel.SOURCE_COMMIT, '${SOURCE_COMMIT}')"; \
        fi; \
        probe_args="--dist wuwaterm-text-kernel"; \
    fi; \
    python -I -B /app/scripts/install_probe.py --product core --dist wuwaterm $probe_args \
        --extra-file /entrypoint.sh --out /usr/local/share/wuwaterm/install-probe.json

ENTRYPOINT ["/entrypoint.sh"]
CMD ["api"]


FROM python-base AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN uv sync --locked --no-dev --no-editable --extra build --no-cache \
    && python -c "from pathlib import Path; import shutil; [shutil.rmtree(p) for p in Path('/app/.venv').rglob('__pycache__') if p.is_dir()]"

COPY deploy/builder-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
CMD ["verify-db"]
