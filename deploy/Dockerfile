FROM ghcr.io/astral-sh/uv:0.11.3 AS uv-bin

# Fixed Rust toolchain for the optional native text kernel. Only the assembled
# wheel crosses into the runtime image; the toolchain never does.
FROM rust:1.98.1-bookworm AS kernel-toolchain


FROM python:3.11-slim AS kernel-build

COPY --from=kernel-toolchain /usr/local/cargo /usr/local/cargo
COPY --from=kernel-toolchain /usr/local/rustup /usr/local/rustup
ENV PATH="/usr/local/cargo/bin:${PATH}" \
    RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /kernel
COPY crates ./crates

# maturin is the only wheel builder (the pyo3 crate's pyproject.toml already
# declares it as build backend). Same source and revision as the runtime
# image: the wheel embeds this commit via the compile-time env var the core
# crate reads. A plain source build may say "unknown"; the production
# delivery always passes the real SHA and verifies it in the image label.
ARG SOURCE_COMMIT=unknown
RUN pip install --no-cache-dir "maturin==1.16.0" \
    && WUWATERM_KERNEL_SOURCE_COMMIT="$SOURCE_COMMIT" maturin build --locked --release \
        --manifest-path crates/wuwaterm-text-kernel-py/Cargo.toml \
        --interpreter python --out /kernel/dist

# Only the wheel leaves this stage: the delivery chain builds it as a
# temporary image, copies the wheel out with `docker cp`, and seals it beside
# the runtime image. The release workflow may override this stage with a
# prebuilt wheel build context (`--build-context kernel-wheel=...`, the wheel
# built once from this same stage by the native-wheels job and sha256
# verified) so image builds do not compile Rust again; without the override
# this stage always builds the wheel from source above, which is the default
# for every plain source, compose and delivery build.
FROM scratch AS kernel-wheel
COPY --from=kernel-build /kernel/dist/*.whl /wheels/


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
# The native text kernel is bundled by default: the wheel comes from the
# kernel-wheel stage above (which the release workflow may satisfy with its
# sha256-verified prebuilt wheel instead of recompiling), so no entry point
# stages it and the runtime never needs a Rust toolchain.
COPY --from=kernel-wheel /wheels/*.whl /tmp/wheels/
RUN uv sync --locked --no-dev --no-editable --extra api --no-cache \
    && uv pip install --no-index --no-deps /tmp/wheels/*.whl \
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
# The extension must import and carry the source commit being built: the
# delivered image proves which Rust tree it loads.
RUN python -c "import os, _wuwaterm_text_kernel as kernel; expected = os.environ.get('SOURCE_COMMIT', ''); assert expected, 'SOURCE_COMMIT is required'; assert kernel.SOURCE_COMMIT == expected, (kernel.SOURCE_COMMIT, expected)" \
    && python -I -B /app/scripts/install_probe.py --product core --dist wuwaterm \
        --dist wuwaterm-text-kernel --extra-file /entrypoint.sh \
        --out /usr/local/share/wuwaterm/install-probe.json

ENTRYPOINT ["/entrypoint.sh"]
CMD ["api"]


FROM python-base AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=kernel-wheel /wheels/*.whl /tmp/wheels/
RUN uv sync --locked --no-dev --no-editable --extra build --no-cache \
    && uv pip install --no-index --no-deps /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels \
    && python -c "from pathlib import Path; import shutil; [shutil.rmtree(p) for p in Path('/app/.venv').rglob('__pycache__') if p.is_dir()]"

COPY deploy/builder-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
CMD ["verify-db"]
