FROM node:22-bookworm-slim AS codex-build

ARG CODEX_VERSION=latest

RUN npm install --global "@openai/codex@${CODEX_VERSION}" \
    && codex --version


FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/tokenhol \
    CODEX_HOME=/home/tokenhol/.codex

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libstdc++6 \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=codex-build /usr/local/bin/node /usr/local/bin/node
COPY --from=codex-build /usr/local/lib/node_modules/@openai/ /usr/local/lib/node_modules/@openai/

RUN ln -s /usr/local/lib/node_modules/@openai/codex/bin/codex.js \
        /usr/local/bin/codex \
    && codex --version

RUN groupadd --gid 10001 tokenhol \
    && useradd --uid 10001 --gid 10001 \
        --create-home --shell /usr/sbin/nologin tokenhol

WORKDIR /app

COPY pyproject.toml README.md LICENSE tokenhol.py yandex_notify.py ./

RUN pip install --no-cache-dir . \
    && install -d -m 0700 -o tokenhol -g tokenhol \
        /home/tokenhol/.codex /app/data \
    && printf 'cli_auth_credentials_store = "file"\n' \
        > /home/tokenhol/.codex/config.toml \
    && chown tokenhol:tokenhol /home/tokenhol/.codex/config.toml \
    && chmod 600 /home/tokenhol/.codex/config.toml

USER tokenhol

CMD ["python", "-m", "tokenhol", "--monitor"]
