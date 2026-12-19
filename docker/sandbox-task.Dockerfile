FROM python:3.12.6-slim
COPY core/sandbox/worker/task_supervisor.py core/sandbox/worker/workspace_bundle.py /opt/sandbox/
