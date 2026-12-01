FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    WHISPER_CACHE_DIR=/cache/whisper \
    WHISPER_LOCAL_FILES_ONLY=1

RUN pip install --no-cache-dir 'faster-whisper>=1.0' 'av>=12.0' 'numpy>=1.26' 'fastapi>=0.115' 'uvicorn[standard]>=0.30' 'python-multipart>=0.0.9' \
    && useradd --system --user-group asr \
    && install -d -o asr -g asr /cache/whisper

COPY openpacs/asr/ /app/openpacs/asr/

USER asr
EXPOSE 8150
CMD ["uvicorn", "openpacs.asr.app:app", "--host", "0.0.0.0", "--port", "8150"]
