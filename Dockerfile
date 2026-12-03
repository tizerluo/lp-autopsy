# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
      openssl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY config ./config
COPY config.example ./config.example

RUN uv pip install --system --no-cache .

RUN useradd --create-home --shell /usr/sbin/nologin lpbot \
    && mkdir -p /data/state \
    && chown -R lpbot:lpbot /app /data

USER lpbot

ENTRYPOINT ["lpbot"]
CMD ["--help"]
