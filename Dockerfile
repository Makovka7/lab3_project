# Один Dockerfile для всех сервисов и моков: какой процесс запускает образ, задаёт аргумент сборки SERVICE_MODULE.
# В CI для каждого сервиса собирается свой образ (см. .github/workflows/ci-cd.yml), в docker-compose.yml команда задана явно.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services ./services
COPY mocks ./mocks
COPY api ./api
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
ARG SERVICE_MODULE=services.gateway.main
ENV SERVICE_MODULE=${SERVICE_MODULE}
CMD ["sh", "-c", "python -m ${SERVICE_MODULE}"]
