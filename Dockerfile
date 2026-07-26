FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --gid 1000 botuser \
    && useradd --uid 1000 --gid botuser --create-home botuser

COPY requirements.txt .
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY --chown=botuser:botuser . .
RUN mkdir -p /app/data /app/logs /app/backups \
    && chown -R botuser:botuser /app/data /app/logs /app/backups

USER botuser

HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
    CMD ["python", "healthcheck.py"]

STOPSIGNAL SIGTERM

CMD ["python", "main.py"]
