# Courier: static page + carrier lookup service (stdlib HTTP server, requests, and Playwright for Yanwen).
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Dependencies first, so this layer stays cached while only the code changes.
# Chromium and its system libraries are installed as root here, into a path the app user can read.
# Playwright's bundled Node driver needs libatomic1 before `playwright install` can run at all,
# so it is installed explicitly first (--with-deps only adds the rest).
COPY scraper/requirements.txt scraper/requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && pip install -r scraper/requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /ms-playwright

# server.py serves index.html, app.js and styles.css from the folder above scraper/,
# so keep the same layout inside the image.
COPY index.html app.js styles.css ./
COPY icons/ icons/
COPY scraper/ scraper/

# Run as an unprivileged user. The parcel list lives in /app/data (SQLite), which must be writable by that user.
# compose.yaml mounts a named volume there, so the list survives rebuilds.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data && chown app /app/data
USER app

# Default bind is 127.0.0.1:8765 (loopback only, see README). Keep it that way.
CMD ["python", "scraper/server.py"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/carriers', timeout=4)"
