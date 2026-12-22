# Deal Matcher — bundles poppler (PDF text/render) + tesseract (OCR for scanned
# statements) + qpdf (v3.7.0: structural repair of corrupt-flate PDFs before
# declaring them unreadable)
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      poppler-utils tesseract-ocr tesseract-ocr-eng qpdf \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PORT=8000 \
    MAX_UPLOAD_MB=60 \
    MAX_FILES=30 \
    PYTHONUNBUFFERED=1

# One threaded worker by default (v3.7.8): two workers each spawning OCR
# subprocesses + parallel reader calls could together exceed a 2GB instance
# and get the service killed mid-deal. One worker with 8 threads serves the
# same request mix in ~half the peak memory. Set WEB_WORKERS=2 in Render's
# Environment tab only after moving to a 4GB+ instance.
# v3.7.8b: --max-requests recycling REMOVED. With a single worker, each recycle
# opened a no-listener window (Render health check failed 2026-08-20 3:04 PM,
# instance restarted) and could cut off an in-flight deal at the 30s graceful
# timeout. Leak protection is covered by the post-analyze gc sweep in app.py;
# the worker now restarts only on deploys.
CMD ["sh","-c","gunicorn -b 0.0.0.0:${PORT} -w ${WEB_WORKERS:-1} --threads ${WEB_THREADS:-8} --worker-class gthread --timeout 900 --graceful-timeout 30 --worker-tmp-dir /dev/shm app:app"]
