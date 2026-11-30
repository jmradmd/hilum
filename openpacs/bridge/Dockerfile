FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi 'uvicorn[standard]' pydantic jsonschema websockets httpx
COPY hilum/__init__.py hilum/__init__.py
COPY hilum/protocol hilum/protocol
COPY openpacs/bridge openpacs/bridge
USER 65534:65534
EXPOSE 8130
CMD ["uvicorn", "openpacs.bridge.app:app", "--host", "0.0.0.0", "--port", "8130"]
