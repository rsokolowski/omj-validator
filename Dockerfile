# Backend Dockerfile for FastAPI
FROM python:3.12-slim

WORKDIR /app

# Install system dependencies. The upgrade pulls Debian security fixes the
# python:slim tag has not picked up yet; build-and-push.sh passes the date as
# APT_REFRESH so this layer is rebuilt at least once a day instead of cached forever.
ARG APT_REFRESH
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY app/ ./app/
COPY alembic/ ./alembic/
COPY alembic.ini .
COPY prompts/ ./prompts/
# OMJ materials are not in the repository (see NOTICE). Both directories exist
# but hold only a .gitkeep on a fresh clone, so this COPY always succeeds - the
# image simply ships without the PDFs/statements unless the machine running the
# build fetched them first (python download_tasks.py --all-etaps).
COPY tasks/ ./tasks/
COPY data/task_content/ ./data/task_content/
COPY data/tasks/ ./data/tasks/
COPY data/skills.json ./data/skills.json
COPY static/ ./static/
COPY templates/ ./templates/

# Create data directories
RUN mkdir -p /app/data/uploads /app/data/submissions

# Create non-root user matching host uid for bind-mount compatibility
RUN adduser --system --uid 1000 appuser && \
    chown -R appuser /app
USER appuser

# Expose port (non-standard for Nginx proxy)
EXPOSE 8100

# Run with gunicorn
# Single worker required - progress_manager uses in-memory state (see app/websocket/progress.py)
# Scale horizontally via container replicas with sticky sessions instead
# --no-control-socket: gunicorn 26 otherwise tries to create $HOME/.gunicorn/gunicorn.ctl
# for its admin CLI, which we don't use - appuser's HOME is /nonexistent, so it logs
# "Control server error: Permission denied" on every start.
CMD ["sh", "-c", "alembic upgrade head && gunicorn app.main:app --workers 1 --worker-class uvicorn.workers.UvicornWorker --bind 0.0.0.0:8100 --no-control-socket"]
