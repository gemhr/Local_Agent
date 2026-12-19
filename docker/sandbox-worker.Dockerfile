FROM python:3.12.6-slim
WORKDIR /opt/agentcore
RUN pip install --no-cache-dir fastapi==0.139.2 httpx==0.28.1 uvicorn==0.51.0
COPY core/sandbox/worker/*.py core/sandbox/worker/
ENTRYPOINT ["python", "-m", "core.sandbox.worker"]
