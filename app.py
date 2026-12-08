"""
Entry point for Hugging Face Spaces (Gradio SDK). DEV build, for testers only.

The Space is used only as a host: this does not build a Gradio interface. It runs the
app's own server (app.html, the API and the responder console, unchanged) on the port
Spaces serves, 7860. Web-sourced (not call-tested) help lines, draft scripts, simulated risk enabled.

Secrets, set in the Space's Settings -> Variables and secrets:
  ANTHROPIC_API_KEY    Claude replies (without it the server gives a canned dev reply)
  DEV_RESPONDER_KEY    key for the responder console at /responder
"""
import os

os.environ.setdefault("HOST", "0.0.0.0")
os.environ.setdefault("PORT", "7860")
os.environ.setdefault("TRUST_PROXY", "1")               # the Spaces proxy sets X-Forwarded-For
os.environ.setdefault("SESSIONS_PER_IP_PER_MIN", "5")   # limits how fast one visitor can start chats

from api_wsgi import serve_dev  # noqa: E402  (settings above must be in place first)

serve_dev()
