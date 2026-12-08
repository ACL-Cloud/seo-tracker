FROM python:3.12-slim

# curl + gzip + mawk stream the Common Crawl graph without storing it
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl mawk ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY seo_tracker ./seo_tracker
RUN pip install --no-cache-dir ".[test]"
COPY tests ./tests
COPY examples ./examples

ENV SEO_DB_PATH=/data/seo.db SEO_DATA_DIR=/data PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2
RUN useradd -r -u 10001 -d /data app && mkdir -p /data && chown app /data
USER app
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=8).status == 200 else 1)"
CMD ["seo-tracker", "serve", "--host", "0.0.0.0", "--port", "8000"]
