FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 CONFIG_DIR=/config PUID=1000 PGID=100 UMASK=002
LABEL org.opencontainers.image.title="kodi-arr" org.opencontainers.image.source="https://github.com/lamb0985/kodi-arr" net.unraid.docker.icon="https://raw.githubusercontent.com/lamb0985/kodi-arr/main/static/icon.png"
ARG BUILD_REVISION=unknown
LABEL org.opencontainers.image.revision=$BUILD_REVISION
WORKDIR /app
RUN printf "%s\n" "$BUILD_REVISION" > /app/build-revision
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && apt-get update && apt-get install -y --no-install-recommends gosu tzdata && rm -rf /var/lib/apt/lists/*
COPY app.py .
COPY templates/ templates/
COPY static/ static/
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh
EXPOSE 18790
VOLUME ["/config"]
ENTRYPOINT ["/app/entrypoint.sh"]
