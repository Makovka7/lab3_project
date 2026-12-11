# Один образ для всех сервисов и моков; что запускать, задаётся командой в docker-compose.yml
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services ./services
COPY mocks ./mocks
COPY api ./api
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
