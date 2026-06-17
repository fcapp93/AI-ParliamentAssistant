# AIPA — European Parliament Open Data API
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY apa_service ./apa_service

ENV APA_DB_PATH=/data/aipa.db \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8090

# The API serves the SQLite store. Build/refresh it with:
#   docker compose run --rm aipa python -m apa_service.ingest_opendata --rebuild
CMD ["uvicorn", "apa_service.app:app", "--host", "0.0.0.0", "--port", "8090"]
