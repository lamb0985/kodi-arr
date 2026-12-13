FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 CONFIG_DIR=/config PUID=1000 PGID=100
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && apt-get update && apt-get install -y --no-install-recommends gosu tzdata && rm -rf /var/lib/apt/lists/*
COPY app.py .
COPY templates/ templates/
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh
EXPOSE 18790
VOLUME ["/config"]
ENTRYPOINT ["/app/entrypoint.sh"]
