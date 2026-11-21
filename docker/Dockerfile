# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
# Placeholders for the artefact-store contexts. The build host's build script
# passes chatterbox-model
# (ResembleAI/chatterbox at the revision below) and pkuseg-model (the PKUSEG
# archive), both fetched once and sha256-verified by its tools/artifact-store.
# Without them these empty stages stand in and the bake steps stop with that hint.
FROM scratch AS chatterbox-model
FROM scratch AS pkuseg-model

FROM python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y \
    git curl build-essential ffmpeg libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir \
      torch==2.7.0 torchvision==0.22.0 torchaudio==2.7.0 \
      --index-url https://download.pytorch.org/whl/cu128

COPY docker/chatterbox-dependencies.txt /tmp/chatterbox-dependencies.txt
RUN pip install --no-cache-dir -r /tmp/chatterbox-dependencies.txt && \
    pip install --no-cache-dir \
      fastapi uvicorn[standard] pydantic python-dotenv python-multipart \
      requests psutil pydub sse-starlette prometheus-client==0.26.0 \
      nvidia-ml-py==13.610.43

COPY docker/chatterbox-upstream.txt /tmp/chatterbox-upstream.txt
RUN pip install --no-cache-dir --no-deps -r /tmp/chatterbox-upstream.txt
COPY scripts/patch_chatterbox_metadata.py /usr/local/bin/patch_chatterbox_metadata.py
RUN python /usr/local/bin/patch_chatterbox_metadata.py
RUN pip check

COPY scripts/bake_pkuseg_model.py /usr/local/bin/bake_pkuseg_model.py
RUN --mount=type=bind,from=pkuseg-model,target=/store/pkuseg \
    python /usr/local/bin/bake_pkuseg_model.py --archive /store/pkuseg/spacy_ontonotes.zip

COPY scripts/bake_chatterbox_v3.py /usr/local/bin/bake_chatterbox_v3.py
ARG BAKE_CHATTERBOX_MODEL=true
# HF revision: 5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18
# t3_mtl23ls_v3.safetensors SHA-256: 5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953
RUN --mount=type=bind,from=chatterbox-model,target=/store/chatterbox \
    /bin/bash -c 'set -euo pipefail; \
      mkdir -p /opt/chatterbox-models/v3; \
      if [ "${BAKE_CHATTERBOX_MODEL}" = "true" ]; then \
        python /usr/local/bin/bake_chatterbox_v3.py \
          --source-dir /store/chatterbox \
          --local-dir /opt/chatterbox-models/v3 \
          --revision 5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18 \
          --expected-sha256 5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953; \
      else \
        echo "[chatterbox-build] BAKE_CHATTERBOX_MODEL=false; model omitted"; \
      fi'

COPY app/ ./app/
COPY main.py ./
COPY assets/default-voices/ ./assets/default-voices/
COPY voice-sample.mp3 ./voice-sample.mp3
RUN mkdir -p /cache /voices /data/long_text_jobs

ENV PORT=4123
ENV EXAGGERATION=0.5
ENV CFG_WEIGHT=0.5
ENV TEMPERATURE=0.8
ENV VOICE_SAMPLE_PATH=/app/voice-sample.mp3
ENV MAX_CHUNK_LENGTH=280
ENV MAX_TOTAL_LENGTH=3000
ENV DEVICE=auto
ENV MODEL_CACHE_DIR=/cache
ENV CHATTERBOX_MODEL_DIR=/opt/chatterbox-models/v3
ENV PKUSEG_HOME=/opt/pkuseg
ENV VOICE_LIBRARY_DIR=/voices
ENV HOST=0.0.0.0
ENV LONG_TEXT_DATA_DIR=/data/long_text_jobs
ENV LONG_TEXT_MAX_LENGTH=100000
ENV LONG_TEXT_CHUNK_SIZE=2500
ENV LONG_TEXT_SILENCE_PADDING_MS=200
ENV LONG_TEXT_JOB_RETENTION_DAYS=7
ENV LONG_TEXT_MAX_CONCURRENT_JOBS=3
# The running service never opens an internet connection: weights load from
# the baked directory, no Hugging Face download, no telemetry. app/__init__.py
# forces the same switches before any import.
ENV HF_HUB_OFFLINE=1
ENV TRANSFORMERS_OFFLINE=1
ENV HF_DATASETS_OFFLINE=1
ENV HF_HUB_DISABLE_TELEMETRY=1
ENV DO_NOT_TRACK=1

EXPOSE ${PORT}
HEALTHCHECK --interval=30s --timeout=30s --start-period=5m --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1
CMD ["python", "main.py"]
