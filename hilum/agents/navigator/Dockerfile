FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir 'fastapi>=0.115' 'uvicorn[standard]>=0.30' 'pydantic>=2.8' 'psycopg[binary]>=3.2' \
    'cryptography>=43.0' 'jsonschema>=4.23' 'referencing>=0.35' 'pyyaml>=6.0.2' 'websockets>=13.0' 'httpx>=0.27'
COPY packages/hilum-core /tmp/hilum-core
RUN pip install --no-cache-dir --no-deps /tmp/hilum-core && rm -rf /tmp/hilum-core
COPY hilum/__init__.py hilum/
COPY hilum/protocol hilum/protocol
COPY hilum/sdk hilum/sdk
COPY hilum/llm hilum/llm
COPY hilum/relay/__init__.py hilum/relay/crypto.py hilum/relay/jcs.py hilum/relay/errors.py hilum/relay/
COPY hilum/agents/runner.py hilum/agents/traces.py hilum/agents/
COPY hilum/agents/tumor_board hilum/agents/tumor_board
COPY hilum/agents/radiologist/delivery.py hilum/agents/radiologist/
COPY hilum/agents/patient/gateway.py hilum/agents/patient/
COPY hilum/agents/navigator hilum/agents/navigator
COPY config config
COPY data/seed /app/data/seed
COPY data/replay /app/data/replay
COPY apps/shared/clinical-strings.ts apps/shared/
RUN install -d -m 0700 -o 65534 -g 65534 /var/lib/hilum-navigator
ENV NAVIGATOR_STATE_DIR=/var/lib/hilum-navigator
VOLUME ["/var/lib/hilum-navigator"]
USER 65534:65534
EXPOSE 8160
CMD ["uvicorn", "hilum.agents.navigator.app:app", "--host", "0.0.0.0", "--port", "8160"]
