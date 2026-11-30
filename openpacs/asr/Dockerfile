# syntax=docker/dockerfile:1
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    WHISPER_CACHE_DIR=/cache/whisper \
    WHISPER_LOCAL_FILES_ONLY=1

RUN pip install --no-cache-dir faster-whisper av numpy fastapi 'uvicorn[standard]' python-multipart \
    && useradd --system --user-group asr \
    && install -d -o asr -g asr /cache/whisper

COPY openpacs/asr/ /app/openpacs/asr/
# Support the namespace package and copy the package initializer if present.
RUN --mount=type=bind,source=openpacs,target=/source \
    if [ -f /source/__init__.py ]; then cp /source/__init__.py /app/openpacs/; fi

USER asr
EXPOSE 8150
CMD ["uvicorn", "openpacs.asr.app:app", "--host", "0.0.0.0", "--port", "8150"]
