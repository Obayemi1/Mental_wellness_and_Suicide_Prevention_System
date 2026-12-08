---
title: Wellness Companion (dev)
emoji: 🌱
colorFrom: green
colorTo: blue
sdk: docker
app_port: 8000
pinned: false
short_description: AI wellness companion - dev build for testers
---

# AI-powered Mental Wellness and Suicide Prevention System

A supportive chat companion with risk detection, scripted crisis responses, a safety-plan tool
and hand-off to human responders.

## This deployment is a DEV build, for testers only

- Crisis resources are **placeholders**, not real support lines.
- Safety scripts are **drafts** that have not been clinically approved.
- Simulated risk levels are enabled for testing.

If you are in crisis, please contact your local emergency number or a crisis line you trust.

Production use requires the clinical, legal and operational sign-offs in
[PRODUCTION_READINESS.md](PRODUCTION_READINESS.md); see [DEPLOY.md](DEPLOY.md) for production hosting.

## Running locally

```
python -m pip install -r requirements.txt
python api_wsgi.py
```

Set `ANTHROPIC_API_KEY` for Claude replies. Open http://127.0.0.1:8080.

## Hosted dev (Hugging Face Spaces)

Built from the `Dockerfile` (port 8000). Set these in the Space's **Settings → Variables and secrets**:

- `ANTHROPIC_API_KEY` (secret)
- `DEV_RESPONDER_KEY` (secret): key for the responder console at `/responder`

The app refuses to be embedded in other pages, so open it at its direct `*.hf.space` address.
