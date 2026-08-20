# The scan worker, for running somewhere that is always on.
#
# The board can be deployed anywhere that runs Next.js; this is the other half.
# The two never talk to each other — they meet in Postgres — so this container
# needs no inbound network, no public URL, and no exposed port. It only makes
# outbound connections: Supabase, Gmail, Gemini.
#
# Built from the REPO ROOT, not from scanner/, because db.init_db looks for
# migrations one level above the package:
#
#   docker build -t taskflow-worker -f scanner/Dockerfile .
#   docker run -d --restart unless-stopped --env-file scanner/.env taskflow-worker
#
# Note what is not here: no credentials.json, no token.json, no inbox of its
# own. Every account's Gmail grant comes from the database, encrypted, and the
# OAuth client from GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET. That is what makes
# this image identical on a laptop and on a server.

FROM python:3.13-slim

# Never write .pyc, never buffer stdout. The second matters: without it Python
# block-buffers when stdout is a pipe, so `docker logs` stays empty and a
# working worker is indistinguishable from a hung one.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so editing code does not reinstall them.
COPY scanner/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY scanner/taskflow/ ./taskflow/

# taskflow sits at /app/taskflow, so SCANNER_ROOT is /app and db.py resolves
# migrations to /migrations. The layout is preserved rather than flattened so
# `init-db` works from inside the container too.
COPY migrations/ /migrations/

# Not root: this process holds a decryption key and database credentials.
RUN useradd --create-home --uid 10001 worker && chown -R worker /app
USER worker

CMD ["python", "-m", "taskflow", "worker"]
