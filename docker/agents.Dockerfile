# Use official Ollama image to copy the binary
FROM ollama/ollama:latest AS ollama-source

# Use official Python slim base (minimal but sufficient)
FROM python:3.11-slim AS base

# Copy Ollama binary from official image
COPY --from=ollama-source /usr/bin/ollama /usr/local/bin/ollama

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

# Create directories for volumes
RUN mkdir -p /app/data /app/output /app/temp /app/logs

# Expose FastAPI gateway port
EXPOSE 8000

CMD ["python", "async_main.py"]
