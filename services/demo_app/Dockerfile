# Build from the repo root so shared/ is in the context:
#   docker build -f services/demo_app/Dockerfile -t btm-demo:local .
FROM python:3.12-slim

ARG BTM_GIT_SHA=unknown
ENV BTM_GIT_SHA=$BTM_GIT_SHA \
    BTM_SERVICE_NAME=checkout-orders \
    BTM_CAPTURE_ENABLED=true \
    BTM_CAPTURE_DIR=/data/crashes \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app
COPY services/demo_app/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY shared/ /app/shared/
COPY services/demo_app/demo_app/ /app/demo_app/

RUN useradd --create-home --uid 10001 app && mkdir -p /data/crashes && chown app /data/crashes
USER app

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
CMD ["uvicorn", "demo_app.main:app", "--host", "0.0.0.0", "--port", "8000"]
