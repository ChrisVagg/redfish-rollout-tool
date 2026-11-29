# The site's Python services, with requirements.txt: the exporter (poller.py exporter) and the rollout worker
# (pipeline.py worker). The repo itself is mounted at /app (site/docker-compose.yaml). git, for the plan's record of the
# commit each catalog file was approved in: the repository is mounted read-only and owned by another account
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* && \
    git config --system --add safe.directory /app
COPY requirements.txt /tmp/
RUN pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /app
ENTRYPOINT ["python", "poller.py", "exporter"]
