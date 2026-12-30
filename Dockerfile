FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/app/data/afde.db

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Non-root user; /app/data is the persistent volume (SQLite DB, caches, uploads).
RUN useradd --create-home --uid 10001 afde \
    && mkdir -p /app/data \
    && chown -R afde:afde /app/data
USER afde

EXPOSE 5000

# python:slim has no curl — use the stdlib for the healthcheck.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/health', timeout=4).status == 200 else 1)"

# ONE gunicorn worker with threads, on purpose: SSE progress queues
# (features/streaming.py) and the rate limiter live in process memory, so the
# request that runs an analysis and the /stream request that watches it must
# hit the same process. Threads give concurrency; long timeout covers ~90s runs.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--worker-class", "gthread", \
     "--threads", "8", "--timeout", "300", "--access-logfile", "-", "app:app"]
