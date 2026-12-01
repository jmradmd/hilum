FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir 'fastapi>=0.115' 'uvicorn[standard]>=0.30' 'pydantic>=2.8' 'psycopg[binary]>=3.2' 'cryptography>=43' 'jsonschema>=4.23' 'pyyaml>=6.0.2' 'websockets>=13'
COPY hilum/__init__.py hilum/__init__.py
COPY hilum/protocol hilum/protocol
COPY hilum/relay hilum/relay
COPY deploy/postgres/demo-journals.sql deploy/postgres/demo-journals.sql
COPY config/question-library config/question-library
COPY config/institution.yaml config/institution.yaml
RUN install -d -m 0700 -o 65534 -g 65534 /var/lib/hilum-relay
ENV RELAY_SIGNING_KEY_FILE=/var/lib/hilum-relay/signing.jwk
VOLUME ["/var/lib/hilum-relay"]
USER 65534:65534
EXPOSE 8100
CMD ["uvicorn", "hilum.relay.app:app", "--host", "0.0.0.0", "--port", "8100"]
