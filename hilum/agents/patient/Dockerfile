FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UVICORN_ACCESS_LOG=false
WORKDIR /app
RUN pip install --no-cache-dir 'fastapi>=0.115' 'uvicorn[standard]>=0.30' \
    'pydantic>=2.8' 'psycopg[binary]>=3.2' 'cryptography>=43' 'pyyaml>=6.0.2' 'httpx>=0.27'
COPY hilum/__init__.py hilum/
COPY hilum/relay/__init__.py hilum/relay/jcs.py hilum/relay/
COPY hilum/protocol/__init__.py hilum/protocol/locales.py hilum/protocol/
COPY hilum/agents/patient hilum/agents/patient/
COPY config/question-library config/question-library/
COPY config/institution.yaml config/institution.yaml
COPY config/scenarios config/scenarios/
COPY data/seed data/seed/
USER 65534:65534
EXPOSE 8140
CMD ["uvicorn", "hilum.agents.patient.app:app", "--host", "0.0.0.0", "--port", "8140"]
