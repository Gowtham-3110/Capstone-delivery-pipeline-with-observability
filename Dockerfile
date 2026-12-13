FROM python:3.11-slim

WORKDIR /srv

COPY app/ ./app/
COPY config/ ./config/

ENV PYTHONUNBUFFERED=1 \
    APP_ENV=staging \
    APP_VERSION=0.1.0-docker

EXPOSE 8081 8082

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import os, urllib.request; port = os.getenv('PORT', '8081' if os.getenv('APP_ENV', 'staging') == 'staging' else '8082'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=2)"

CMD ["python", "-m", "app.server"]
