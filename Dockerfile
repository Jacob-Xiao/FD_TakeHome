# syntax=docker/dockerfile:1
#
# Safco Dental catalog agent - batch CLI image (FR-35 / NFR-13, ADR-0026).
#
# Build:
#   docker build -t safco-agent:0.1.0 .
# Run (data/ and runs/ receive the SQLite DB and exported samples):
#   docker run --rm \
#     -v "$PWD/data:/app/data" \
#     -v "$PWD/runs:/app/runs" \
#     safco-agent:0.1.0
#
# Provider credentials are injected at run time through the environment and are
# never copied into the image (NFR-04 / NFR-12).
FROM python:3.11-slim-bookworm

# Deterministic, non-interactive Python. Browsers live in a shared path so the
# non-root runtime user can read them.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# README.md is required by pyproject.toml's `readme` field, so it must be
# present before the package is installed.
COPY pyproject.toml README.md ./
COPY safco_agent ./safco_agent
COPY config ./config
# Installed non-editably for its dependency closure; `python -m safco_agent`
# resolves /app/safco_agent, whose bytes are identical to the installed wheel at
# build time (/app is the runtime authority).
RUN python -m pip install --no-cache-dir .

# Chromium plus the Debian libraries Playwright needs. `libatomic1` is required
# by Playwright's bundled Node driver before `--with-deps` can run inside
# python:3.11-slim-bookworm; `--with-deps` then installs the remaining browser
# libraries, and the browser build lands in $PLAYWRIGHT_BROWSERS_PATH.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright

# Drop privileges and pre-create the volume mount points with the same owner.
# Least privilege: the runtime user owns only the two volume mount points;
# application code and config stay root-owned and read-only to the crawler.
# uid/gid are pinned numerically so the runtime identity is unambiguous.
RUN groupadd --gid 10001 safco \
    && useradd --create-home --uid 10001 --gid 10001 safco \
    && mkdir -p /app/data /app/runs \
    && chown -R 10001:10001 /app/data /app/runs

USER 10001:10001

ENTRYPOINT ["python", "-m", "safco_agent"]
CMD ["crawl", "--config", "config/crawl.yaml"]
