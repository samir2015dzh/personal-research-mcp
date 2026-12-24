# Base image pinned by digest (python:3.12-slim as of 2026-12-23, multi-arch index), so the
# same commit always builds on the same base. To update: pull the tag, read the new digest
# with `docker buildx imagetools inspect python:3.12-slim`, replace it here, rebuild and
# run the restore drill.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# git: only for the GitHub Reader's wiki exception (shallow clone of
# {owner}/{repo}.wiki.git, app/github/github_wiki.py). Nothing else shells out.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# requirements.lock pins every package (direct and transitive) with hashes; pip refuses
# anything that is not listed or does not match. Regenerate it from requirements.txt
# (the command is in the file's first lines) whenever a pin there changes.
COPY requirements.lock .
RUN pip install --require-hashes -r requirements.lock

COPY app ./app

RUN useradd --system --uid 10001 --home /srv prm \
    && mkdir -p /srv/data /srv/logs \
    && chown -R prm:prm /srv/data /srv/logs
USER prm

ENV MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    DATA_DIR=/srv/data \
    LOG_DIR=/srv/logs

EXPOSE 8000 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "app.main"]
