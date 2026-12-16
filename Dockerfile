FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PORT=3000 \
    BIND_HOST=0.0.0.0 \
    DATA_DIR=/data

RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app /data \
    && chown -R appuser:appuser /app /data

WORKDIR /app
COPY --chown=appuser:appuser . /app

USER appuser
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:3000/healthz', timeout=4); assert r.status == 200"

CMD ["python3", "server.py"]
