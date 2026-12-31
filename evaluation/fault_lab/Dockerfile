FROM python:3.12.11-slim-bookworm
WORKDIR /lab
RUN pip install --no-cache-dir "psycopg[binary]==3.2.13" "redis==6.4.0"
COPY lab.py .
USER 65534:65534
ENV PYTHONUNBUFFERED=1
