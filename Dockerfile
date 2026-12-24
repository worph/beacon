FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY src/ src/

# Install exactly the versions (and hashes) recorded in uv.lock, then the
# project itself without letting pip resolve anything from PyPI.
RUN uv export --frozen --no-dev --no-emit-project --format requirements-txt -o /tmp/requirements.txt \
    && pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt \
    && pip install --no-cache-dir --no-deps . \
    && rm /tmp/requirements.txt

# Run unprivileged. The UID/GID are fixed because operators have to chown the
# bind-mounted data directory to them (see "Data Directory" in README.md).
RUN groupadd --gid 1000 beacon \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin beacon \
    && mkdir -p /app/data \
    && chown beacon:beacon /app/data

USER beacon

EXPOSE 9099/tcp
EXPOSE 9099/udp
EXPOSE 3000

CMD ["python", "-m", "mcp_aggregator.main"]
