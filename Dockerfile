FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY fleetload ./fleetload
RUN pip install --no-cache-dir . uvloop && useradd --no-create-home --uid 10001 worker
USER 10001
EXPOSE 8800
# Token comes from FLEETLOAD_TOKEN; bind all interfaces inside the container only.
# --allow-any-target is safe here ONLY because the docker() launcher publishes the port on
# 127.0.0.1; swap it for --allow-target patterns if you expose this container elsewhere.
# Publish with -p 127.0.0.1:PORT:8800 unless you really mean to expose it.
CMD ["python", "-m", "fleetload.worker", "--host", "0.0.0.0", "--port", "8800", "--allow-any-target"]
