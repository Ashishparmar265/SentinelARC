FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Minimal dependencies for the Streamlit dashboard only.
COPY docker/requirements-streamlit.txt ./requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Copy the dashboard app + shared backend helpers + theme config + brand assets
COPY src/ ./src/
COPY assets/ ./assets/
COPY streamlit_app.py .
COPY .streamlit/ .streamlit/
RUN mkdir -p /app/data /app/output /app/temp \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && chmod -R a+rX /app \
    && chown -R 10001:10001 /app/data /app/output /app/temp

EXPOSE 8501

# The dashboard talks to the agent API by URL
ENV STREAMLIT_SERVER_ADDRESS=0.0.0.0
ENV STREAMLIT_SERVER_PORT=8501

USER 10001:10001

CMD ["streamlit", "run", "streamlit_app.py", "--server.address=0.0.0.0", "--server.port=8501"]

