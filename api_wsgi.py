"""
WSGI adapter (v0.1). Deploy under any WSGI server (gunicorn, waitress, uWSGI), or run the
dev server:   python api_wsgi.py     (DEV ONLY: web-sourced help lines, simulated risk allowed)

Routes
  GET    /healthz
  GET    /v1/resources?jurisdiction=NG&language=en           public
  GET    /v1/plan-content?locale=en                          public (approved scripts only)
  GET    /v1/consent-text?locale=en                          public (approved scripts only)
  GET    /                                                   the web app (app.html), DEV convenience
  POST   /v1/sessions                 {consent:{accepted,version,share_transcript}, locale, jurisdiction}
  DELETE /v1/session                  header X-Session-Token
  POST   /v1/consent                  {share_transcript}
  POST   /v1/messages                 {text, locale?, language?}
  POST   /v1/screen                   {text, locale?, language?}        plan entries: screened, not stored
  GET    /v1/events?after=N
  Responder (header X-Responder-Key):
  GET    /v1/responder/queue | /v1/responder/notifications | /v1/responder/cases/<id>
  POST   /v1/responder/cases/<id>/accept|decline|close|messages|dispatch
  POST   /v1/responder/status

Failure policy: if /v1/messages or /v1/screen hit an unexpected error, the reply is 503 with the
verified resource list (when obtainable), so a client can always show help.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

from api_service import JURIS_RE, ApiError, ApiService

log = logging.getLogger("api")
MAX_BODY = 16 * 1024
MAX_AUDIO = 3 * 1024 * 1024          # about a minute of recorded speech
SECURITY_HEADERS = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                    ("Referrer-Policy", "no-referrer"), ("Content-Type", "application/json; charset=utf-8")]
STATUS = {200: "200 OK", 400: "400 Bad Request", 401: "401 Unauthorized", 403: "403 Forbidden",
          404: "404 Not Found", 405: "405 Method Not Allowed", 409: "409 Conflict",
          413: "413 Payload Too Large", 429: "429 Too Many Requests",
          500: "500 Internal Server Error", 503: "503 Service Unavailable"}
CASE_ROUTE = re.compile(r"^/v1/responder/cases/([A-Za-z0-9_-]{1,40})(?:/(accept|decline|close|messages|dispatch))?$")


HTML_HEADERS = [
    ("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                "img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; "
                                "base-uri 'none'; form-action 'none'"),
    ("Permissions-Policy", "microphone=(self), camera=(), geolocation=()"),
    ("X-Frame-Options", "DENY"),
]


def make_app(service: ApiService, cors_origins: list[str] | None = None,
             sessions_per_ip_per_min: int | None = None, trust_proxy: bool = False) -> Callable:
    origins = set(cors_origins or [])
    app_html = Path(__file__).with_name("app.html")
    responder_html = Path(__file__).with_name("responder.html")          # console for partner staff
    session_stamps: dict[str, list[float]] = {}
    stamps_lock = threading.Lock()

    def client_ip(environ) -> str:
        if trust_proxy and environ.get("HTTP_X_FORWARDED_FOR"):
            return environ["HTTP_X_FORWARDED_FOR"].split(",")[0].strip()
        return environ.get("REMOTE_ADDR", "")

    def session_rate_ok(environ) -> bool:
        """Limits new sessions per visitor (abuse and model cost). A limited person still gets resources."""
        if not sessions_per_ip_per_min:
            return True
        now, ip = time.time(), client_ip(environ)
        with stamps_lock:
            if len(session_stamps) > 10000:                      # bound memory
                session_stamps.clear()
            s = [t for t in session_stamps.get(ip, []) if now - t < 60]
            ok = len(s) < sessions_per_ip_per_min
            if ok:
                s.append(now)
            session_stamps[ip] = s
        return ok

    def respond(start, status, payload, origin=None, extra=None):
        body = json.dumps(payload, ensure_ascii=False).encode()
        headers = list(SECURITY_HEADERS) + [("Content-Length", str(len(body)))] + (extra or [])
        if origin and origin in origins:
            headers += [("Access-Control-Allow-Origin", origin), ("Vary", "Origin")]
        start(STATUS[status], headers)
        return [body]

    def read_body(environ) -> dict:
        try:
            n = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise ApiError(400, "bad_request")
        if n > MAX_BODY:
            raise ApiError(413, "body_too_large")
        if n == 0:
            return {}
        try:
            data = json.loads(environ["wsgi.input"].read(n))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "bad_json")
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json")
        return data

    def read_audio(environ) -> bytes:
        try:
            n = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise ApiError(400, "bad_request")
        if n <= 0:
            raise ApiError(400, "no_audio")
        if n > MAX_AUDIO:
            raise ApiError(413, "audio_too_large")
        ctype = (environ.get("CONTENT_TYPE") or "").lower()
        if not ctype.startswith(("audio/", "video/webm", "video/mp4", "application/octet-stream")):
            raise ApiError(400, "bad_content_type")
        return environ["wsgi.input"].read(n)

    def route(method, path, query, body, token, rkey):
        s = service
        if path == "/healthz" and method == "GET":
            return {"ok": True, "dev": bool(s.dev_mode)}
        if path == "/v1/capabilities" and method == "GET":
            return s.capabilities()
        if path == "/v1/resources" and method == "GET":
            return s.get_resources(query.get("jurisdiction"), query.get("language"))
        if path == "/v1/plan-content" and method == "GET":
            return s.plan_content(query.get("locale", "en"))
        if path == "/v1/consent-text" and method == "GET":
            return s.consent_text(query.get("locale", "en"))
        if path == "/v1/sessions" and method == "POST":
            return s.create_session(body)
        if path == "/v1/session" and method == "DELETE":
            return s.delete_session(token)
        if path == "/v1/consent" and method == "POST":
            return s.set_consent(token, body)
        if path == "/v1/messages" and method == "POST":
            return s.post_message(token, body)
        if path == "/v1/screen" and method == "POST":
            return s.screen(token, body)
        if path == "/v1/events" and method == "GET":
            try:
                after = int(query.get("after", "0"))
            except ValueError:
                raise ApiError(400, "bad_after")
            return s.get_events(token, after)
        if path.startswith("/v1/responder/"):
            rid = s.auth_responder(rkey)
            if path == "/v1/responder/queue" and method == "GET":
                return s.responder_queue(rid)
            if path == "/v1/responder/notifications" and method == "GET":
                return s.responder_notifications(rid)
            if path == "/v1/responder/status" and method == "POST":
                return s.responder_status(rid, body)
            m = CASE_ROUTE.match(path)
            if m:
                cid, action = m.groups()
                if action is None and method == "GET":
                    return s.responder_case(rid, cid)
                if method == "POST" and action:
                    fn = {"accept": lambda: s.responder_accept(rid, cid),
                          "decline": lambda: s.responder_decline(rid, cid),
                          "close": lambda: s.responder_close(rid, cid, body),
                          "messages": lambda: s.responder_message(rid, cid, body),
                          "dispatch": lambda: s.responder_dispatch(rid, cid, body)}[action]
                    return fn()
        raise ApiError(404, "not_found")

    def app(environ, start_response):
        try:
            return handle(environ, start_response)
        finally:
            service.flush()                                       # saved before the reply leaves (no-op without a store)

    def handle(environ, start_response):
        origin = environ.get("HTTP_ORIGIN")
        method, path = environ["REQUEST_METHOD"], environ.get("PATH_INFO", "")
        if method == "OPTIONS":                                   # CORS preflight
            extra = [("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS"),
                     ("Access-Control-Allow-Headers", "Content-Type, X-Session-Token, X-Responder-Key"),
                     ("Access-Control-Max-Age", "600")]
            return respond(start_response, 200, {}, origin, extra)
        page = {"/": app_html, "/app.html": app_html, "/responder": responder_html}.get(path)
        if method == "GET" and page is not None and page.exists():
            body = page.read_bytes()
            start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                      ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                                      ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")]
                           + HTML_HEADERS)
            return [body]
        query = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
        token = environ.get("HTTP_X_SESSION_TOKEN")
        rkey = environ.get("HTTP_X_RESPONDER_KEY")
        try:
            if method == "POST" and path == "/v1/sessions" and not session_rate_ok(environ):
                try:                                                  # still give their country's verified help
                    b = read_body(environ)
                except ApiError:
                    b = {}
                juris = b.get("jurisdiction") if isinstance(b.get("jurisdiction"), str) and JURIS_RE.match(b["jurisdiction"]) else None
                loc = b.get("locale") if isinstance(b.get("locale"), str) else "en"
                raise ApiError(429, "rate_limited", {"resources": service.resources_payload(juris, loc.split("-")[0])})
            if method == "POST" and path == "/v1/transcribe":        # raw audio in, text out
                return respond(start_response, 200,
                               service.transcribe(token, read_audio(environ), query.get("locale")), origin)
            body = read_body(environ) if method in ("POST", "DELETE") else {}
            if method == "POST" and path == "/v1/speak":             # text in, WAV out
                wav, ctype = service.speak(token, body)
                start_response("200 OK", [("Content-Type", ctype), ("Content-Length", str(len(wav))),
                                          ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")])
                return [wav]
            return respond(start_response, 200, route(method, path, query, body, token, rkey), origin)
        except ApiError as e:
            return respond(start_response, e.status, {"error": {"code": e.code, **e.extra}}, origin)
        except Exception:
            log.exception("unhandled error on %s %s", method, path)   # never log request bodies
            payload = {"error": {"code": "temporarily_unavailable"}}
            if path in ("/v1/messages", "/v1/screen"):                # fail safe: still carry help
                try:
                    rec = service.sessions.get(token or "")
                    payload["error"]["resources"] = service.resources_payload(
                        rec.jurisdiction if rec else None, rec.locale.split("-")[0] if rec else None)
                except Exception:
                    pass
            return respond(start_response, 503 if path in ("/v1/messages", "/v1/screen") else 500,
                           payload, origin)

    return app


# ---------------------------------------------------------------- DEV wiring
def _local_voice():
    """Speech-to-text and text-to-speech that run on this machine, if their libraries are installed."""
    stt = tts = None
    try:
        import faster_whisper  # noqa: F401
        from voice_io import Transcriber
        stt = Transcriber()
    except ImportError:
        log.warning("faster-whisper not installed: server speech-to-text is off")
    try:
        import piper_tts  # noqa: F401
        from voice_io import Speaker
        sp = Speaker(os.environ.get("PIPER_VOICES_DIR") or str(Path.home() / "Downloads" / "piper-voices"))
        tts = sp if sp.languages else None
        if tts is None:
            log.warning("no Piper voice files found: server text-to-speech is off")
    except ImportError:
        log.warning("piper-tts not installed: server text-to-speech is off")
    return stt, tts


def build_dev_service(clock=None, dev_mode: bool = True, use_claude: bool = False,
                      responder_key: str = "dev-responder-key", resources_file: str | None = None):
    """DEV ONLY. Draft scripts, simulated risk. Never deploy this. Help lines are placeholders,
    or, with resources_file, the web-sourced (not call-tested) lines in dev_resources.json."""
    import tempfile
    import time
    from chat_orchestrator import ChatOrchestrator, JurisdictionInfo
    from handoff_system import HandoffManager, Partner, Responder
    from output_guards import GuardSuite
    from risk_pipeline import LexiconBackstop, RiskEngine
    from script_renderer import Resource, ScriptLibrary
    from api_service import DevSimulatedClassifier, LanguageRegistry

    clock = clock or time.time

    class Directory:                                  # production: reads v_servable_resources
        def lookup(self, jurisdiction, lang):
            return JurisdictionInfo(
                [Resource("Example support line", "PLACEHOLDER-000", hours_24_7=True,
                          may_involve_authorities=False)], "PLACEHOLDER-999", "unknown")

    if resources_file:
        data = json.loads(Path(resources_file).read_text(encoding="utf-8"))

        class Directory:                              # noqa: F811  (replaces the placeholder one)
            def lookup(self, jurisdiction, lang):
                j = data["jurisdictions"].get(jurisdiction or "", {})
                crim = j.get("criminalized", "unknown")
                base = (lang or "").split("-")[0]
                rows = [r for r in data["resources"] if r["jurisdiction_id"] == jurisdiction]
                rows.sort(key=lambda r: 0 if base and base in (r.get("languages") or []) else 1)
                res = lambda topic: [Resource(r["name"], r["contact"], bool(r.get("hours_24_7")), r.get("hours"),
                                              r.get("languages"), r.get("cost"), r.get("may_involve_authorities"),
                                              link=r.get("link"))
                                     for r in rows if r.get("topic", "crisis") == topic]
                return JurisdictionInfo(res("crisis"), j.get("emergency_number"),
                                        crim if crim in ("yes", "no", "partial") else "unknown",
                                        abuse_resources=res("abuse"))

    class Llm:
        def generate(self, system, history, text):
            return "That sounds tiring. Want to try a slow breath together?"

    llm, risk_clf = Llm(), None
    if use_claude and os.environ.get("ANTHROPIC_API_KEY"):
        try:
            from llm_claude import ClaudeLlm, ClaudeRiskClassifier
            llm, risk_clf = ClaudeLlm(), ClaudeRiskClassifier()
            log.info("Using Claude: chat %s, risk classifier %s", llm.model, risk_clf.model)
        except Exception:
            log.exception("Claude adapter unavailable; using the canned dev reply")
    clf = DevSimulatedClassifier(fallback=risk_clf)
    scripts = ScriptLibrary("script_library.yaml", "dev")
    engine = RiskEngine(LexiconBackstop(tempfile.mkdtemp()), clf)
    audit: list = []
    orch = ChatOrchestrator(engine, scripts, Directory(), llm, None, audit.append, GuardSuite(production=False))
    handoff = HandoffManager("handoff_policy.yaml",
                             [Partner("p1", {"en": "native_staff", "sw": "native_staff"})],
                             [Responder("r1", "p1", shift_end=clock() + 8 * 3600)], clock)
    orch.handoff = handoff
    svc = ApiService(orch, Directory(), handoff, scripts, LanguageRegistry({"en": 1, "sw": 2, "ha": 3}),
                     {responder_key: "r1"}, clock, dev_mode=dev_mode, dev_classifier=clf)
    svc.audit_log = audit
    svc.jurisdictions = ["NG", "KE", "GB", "US"]
    if use_claude:                                    # real runs only; tests inject fakes
        svc.stt, svc.tts = _local_voice()
        if os.environ.get("STATE_DB") and os.environ.get("STATE_KEY"):   # optional in dev
            from state_store import StateStore
            svc.store = StateStore(os.environ["STATE_DB"], os.environ["STATE_KEY"])
            svc.restore()
    return svc


def build_dev_app():
    """DEV ONLY. The dev service and its WSGI app, configured from the environment:
    DEV_RESPONDER_KEY, SESSIONS_PER_IP_PER_MIN (0 = no limit), TRUST_PROXY ("1").
    Returns (service, app, responder_key)."""
    import secrets
    rkey = os.environ.get("DEV_RESPONDER_KEY") or secrets.token_urlsafe(24)   # never the public default
    svc = build_dev_service(use_claude=True, responder_key=rkey,
                            resources_file=str(Path(__file__).with_name("dev_resources.json")))
    limit = int(os.environ.get("SESSIONS_PER_IP_PER_MIN", "0")) or None   # hosted dev: cap new sessions per visitor
    app = make_app(svc, ["http://localhost:3000"], sessions_per_ip_per_min=limit,
                   trust_proxy=os.environ.get("TRUST_PROXY") == "1")
    return svc, app, rkey


def serve_dev() -> None:                                     # DEV ONLY: python api_wsgi.py
    """Run the DEV server until stopped. HOST (default 127.0.0.1) and PORT (8080) from the
    environment, plus the settings build_dev_app reads."""
    import threading
    import time
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer, make_server

    class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):   # one slow request must not block others
        daemon_threads = True

    logging.basicConfig(level=logging.INFO)
    svc, app, rkey = build_dev_app()

    def loop():
        while True:
            time.sleep(2)
            svc.tick()

    threading.Thread(target=loop, daemon=True).start()
    if svc.stt:                                              # load the model now, not on the first person's voice
        threading.Thread(target=lambda: (svc.stt.load(), log.info("Speech-to-text ready (%s)", svc.stt.model_name)),
                         daemon=True).start()
    host = os.environ.get("HOST", "127.0.0.1")              # hosted dev (Render): HOST=0.0.0.0, PORT set by host
    port = int(os.environ.get("PORT", "8080"))
    print(f"DEV server on http://{host}:{port} (open it in a browser) (web-sourced help lines, not call-tested; simulated risk enabled)")
    if not os.environ.get("DEV_RESPONDER_KEY"):              # a key from the environment is never printed to logs
        print(f"Responder key for this run: {rkey}")
    make_server(host, port, app, server_class=ThreadingWSGIServer).serve_forever()


if __name__ == "__main__":
    serve_dev()