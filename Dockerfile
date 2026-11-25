# Trading portal + trading framework. Build: docker build -t trading-portal .
# Run with docker compose (docker-compose.yml) - see docs/framework/DEPLOYMENT.md.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/New_York \
    STATE_DIR=/app/state

RUN apt-get update && apt-get install -y --no-install-recommends tzdata tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 trader

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x deploy/docker-entrypoint.sh && mkdir -p /app/state && chown -R trader:trader /app

USER trader
EXPOSE 8765
VOLUME ["/app/state"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/usage', timeout=5)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "deploy/docker-entrypoint.sh"]
# Default: the web portal (all strategy pages + /framework). The headless framework runner is:
#   python -m app.services.framework run
CMD ["python", "main.py", "--host", "0.0.0.0", "--no-browser"]
