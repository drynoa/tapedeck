FROM rclone/rclone:1 AS rclone
FROM denoland/deno:bin AS deno

FROM python:3.13-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
COPY --from=deno /deno /usr/local/bin/deno
RUN useradd -m -u 1000 tapedeck \
 && mkdir -p /data /config /import /opt/venv && chown tapedeck:tapedeck /data /import /opt/venv
USER tapedeck
ENV VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 \
    TAPEDECK_DATA=/data TAPEDECK_CONFIG=/config/config.toml TAPEDECK_IMPORT=/import
RUN python -m venv /opt/venv
WORKDIR /app
COPY --chown=tapedeck pyproject.toml README.md ./
COPY --chown=tapedeck tapedeck ./tapedeck
RUN pip install --no-cache-dir . && pip check
COPY --chown=tapedeck docker/entrypoint.sh /entrypoint.sh
VOLUME ["/data"]
EXPOSE 8080
ENTRYPOINT ["tini", "--", "/entrypoint.sh"]
CMD ["worker"]
