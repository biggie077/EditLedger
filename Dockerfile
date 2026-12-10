FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    EDITLEDGER_DB=/data/editledger.db \
    EDITLEDGER_FRONTEND_DIR=/app/frontend

WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY backend/editledger backend/editledger
COPY frontend frontend

RUN useradd --create-home appuser && mkdir -p /data && chown appuser /data
USER appuser
WORKDIR /app/backend
EXPOSE 8000
CMD ["sh", "-c", "uvicorn editledger.api:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
