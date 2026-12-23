# Use official Python slim base (minimal but sufficient)
FROM python:3.11-slim AS base

# Set working directory
WORKDIR /app

# Install minimal system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy and install Python dependencies
COPY docker/requirements-agents.txt ./requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY src/ ./src/
COPY async_main.py .

# Create directories for volumes and non-root runtime user (UID/GID 10001)
RUN mkdir -p /app/data /app/output /app/temp /app/logs \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && chmod -R a+rX /app \
    && chown -R 10001:10001 /app/data /app/output /app/temp /app/logs

# Expose FastAPI gateway port
EXPOSE 8000

USER 10001:10001

CMD ["python", "async_main.py"]
