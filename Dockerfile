# ─────────────────────────────────────────────
#  As3ad Platform - Router SMS Tester
#  Production image (Render-ready)
# ─────────────────────────────────────────────
FROM python:3.11-slim

# Prevent Python from writing pyc files & buffering stdout
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=10000

WORKDIR /app

# Install OS deps first (small set, keeps image lean)
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

# Install Python deps first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the app
COPY app.py .

# Files created at runtime (targets.txt, sms_checked.txt, ...) live here.
# On Render, mount a persistent disk at /app/data if you want them to survive.
RUN mkdir -p /app/data

EXPOSE 10000

# Healthcheck (optional but useful on Render)
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${PORT}/login > /dev/null || exit 1

# IMPORTANT:
#   workers=1  → single process (shared in-memory job state)
#   threads=8  → concurrent HTTP + ThreadPoolExecutor friendly
#   timeout    → long enough for a big batch before a request drops
CMD ["sh", "-c", "gunicorn app:app \
    --bind 0.0.0.0:${PORT} \
    --workers 1 \
    --threads 8 \
    --timeout 300 \
    --access-logfile - \
    --error-logfile -"]
