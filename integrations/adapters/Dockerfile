FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir fastapi 'uvicorn[standard]' pydantic 'psycopg[binary]' httpx pyyaml cryptography pydicom jsonschema
COPY hilum/__init__.py hilum/
COPY hilum/protocol hilum/protocol
COPY hilum/sdk hilum/sdk
COPY integrations integrations
COPY data/seed data/seed
COPY apps/shared/clinical-strings.ts apps/shared/
USER 65534:65534
EXPOSE 8170 2575
CMD ["uvicorn", "integrations.adapters.app:app", "--host", "0.0.0.0", "--port", "8170", "--no-access-log"]
