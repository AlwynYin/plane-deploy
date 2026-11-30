FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    PORT=8080

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY bridge ./bridge

# State (SQLite) lives in DATA_DIR; mount a volume there in production.
# Runs as root on purpose: Railway volumes are root-owned.
EXPOSE 8080
CMD ["python", "-m", "bridge"]
