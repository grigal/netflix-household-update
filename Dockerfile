FROM python:3.11-slim

WORKDIR /app

RUN mkdir -p /app/metrics /app/creds

COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --no-cache-dir .

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN mkdir -p /ms-playwright && \
    playwright install --with-deps chromium && \
    chmod -R 755 /ms-playwright

RUN mkdir -p /app/metrics && chmod 777 /app/metrics

ENV PYTHONUNBUFFERED=1
ENV LOG_LEVEL=INFO

RUN useradd -m -u 1000 appuser && \
    chown -R appuser:appuser /app
USER appuser

CMD ["python", "-m", "src.main"]
