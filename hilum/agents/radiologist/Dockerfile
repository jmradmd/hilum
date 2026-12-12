FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir 'fastapi>=0.115' 'uvicorn[standard]>=0.30' 'pydantic>=2.8' 'psycopg[binary]>=3.2' 'cryptography>=43' 'jsonschema>=4.23' 'referencing>=0.35' 'pyyaml>=6.0.2' 'websockets>=13' 'httpx>=0.27' 'pydicom>=3'
COPY packages/hilum-core /tmp/hilum-core
RUN pip install --no-cache-dir --no-deps /tmp/hilum-core && rm -rf /tmp/hilum-core
COPY hilum/__init__.py hilum/__init__.py
COPY hilum/protocol hilum/protocol
COPY hilum/sdk hilum/sdk
COPY hilum/llm hilum/llm
COPY hilum/relay/__init__.py hilum/relay/crypto.py hilum/relay/jcs.py hilum/relay/errors.py hilum/relay/
COPY hilum/agents/runner.py hilum/agents/traces.py hilum/agents/
COPY hilum/agents/tumor_board hilum/agents/tumor_board
COPY hilum/agents/radiologist hilum/agents/radiologist
COPY openpacs/hanging openpacs/hanging
COPY config config
COPY apps/shared/clinical-strings.ts apps/shared/clinical-strings.ts
COPY data/seed data/seed
COPY data/replay data/replay
RUN install -d -m 0700 -o 65534 -g 65534 /var/lib/radiologist-agent
ENV RAD_AGENT_KEY_PATH=/var/lib/radiologist-agent/identity.jwk
VOLUME ["/var/lib/radiologist-agent"]
USER 65534:65534
EXPOSE 8110
CMD ["uvicorn", "hilum.agents.radiologist.app:app", "--host", "0.0.0.0", "--port", "8110"]
