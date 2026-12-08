# DEV server for hosted testing (Hugging Face Spaces, or any Docker host), testers only.
# Placeholder crisis resources, draft (unapproved) scripts, simulated risk enabled.
# Not for real users: see PRODUCTION_READINESS.md and DEPLOY.md for production.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    TRUST_PROXY=1 \
    SESSIONS_PER_IP_PER_MIN=5

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt           # no voice packages (requirements-voice.txt): too heavy for free hosts
COPY . .

RUN useradd --create-home --uid 1000 app && chown -R app /app   # Hugging Face Spaces run as uid 1000
USER app

EXPOSE 8000
# Secrets come from the host's settings, never from this file:
#   ANTHROPIC_API_KEY   (required for Claude replies; without it the server gives a canned reply)
#   DEV_RESPONDER_KEY   (key for the responder console; if unset, a new one is printed to the logs)
CMD ["python", "api_wsgi.py"]
