# S = 7402
FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
# Migrations run on start so a fresh `docker compose up` yields a usable schema.
# Gunicorn supervises the uvicorn workers. uvicorn's own multi-worker mode killed any worker that
# missed a 5 s health ping, which under load turned busy workers into connection resets (Stage 9).
# Gunicorn's worker timeout is configurable. No access log: each ingest request writes one JSON line.
CMD ["sh", "-c", "alembic upgrade head && exec gunicorn app.main:app -k uvicorn_worker.UvicornWorker -w ${WEB_CONCURRENCY:-4} -b 0.0.0.0:8000 --timeout 60 --graceful-timeout 30"]
