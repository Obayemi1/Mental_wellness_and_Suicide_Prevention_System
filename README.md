---
title: Wellness Companion (dev)
emoji: 🌱
colorFrom: green
colorTo: blue
sdk: gradio
sdk_version: 6.33.0
python_version: "3.12"
app_file: app.py
pinned: false
short_description: AI wellness companion - dev build for testers
---

# AI-powered Mental Wellness and Suicide Prevention System

A supportive chat companion with risk detection, scripted crisis responses, a safety-plan tool
and hand-off to human responders.

## This deployment is a DEV build, for testers only

- Help lines are real numbers from public sources (see `dev_resources.json`), but have **not
  been call-tested**. In Nigeria only SURPIN is shown, the
  one line confirmed never to involve police; see that file's notes.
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
Server-side voice is optional: also install `requirements-voice.txt`.

## Hosted dev (Hugging Face Spaces)

A Gradio Space runs `app.py`, which starts this app's own server on port 7860 (no Gradio
interface is built; the Space is only the host). Set these in the Space's
**Settings → Variables and secrets**:

- `ANTHROPIC_API_KEY` (secret)
- `DEV_RESPONDER_KEY` (secret): key for the responder console at `/responder`

The app refuses to be embedded in other pages, so open it at its direct `*.hf.space` address.
