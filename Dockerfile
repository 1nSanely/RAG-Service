ARG PYTHON_IMAGE=python:3.11-slim-bookworm
FROM ${PYTHON_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RAG_HOST=0.0.0.0 \
    RAG_PORT=8000 \
    RAG_DATA_DIR=/data \
    RAG_SOFFICE_PATH=/usr/bin/soffice

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends fonts-noto-cjk libreoffice-impress libreoffice-writer \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY rag_service/ ./rag_service/
RUN --mount=type=cache,target=/root/.cache/pip pip install --disable-pip-version-check . \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin rag \
    && install -d -o rag -g rag /data

ENV RAG_MAX_UPLOAD_MB=256 \
    RAG_MAX_OFFICE_UNPACKED_MB=512

USER rag
EXPOSE 8000
CMD ["python", "-m", "rag_service"]
