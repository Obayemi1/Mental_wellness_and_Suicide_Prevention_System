"""
Production wiring and launch gate (v0.1).

    python production.py --check    readiness report: lists every blocker, starts nothing
    python production.py            starts the server ONLY if there are no blockers

The gate exists because this service talks to people who may be suicidal. Code can check that the
safety pieces are present, reviewed and signed off; it cannot create them. Every blocker below names
something a clinician, lawyer, partner organization or operator has to supply. See
PRODUCTION_READINESS.md for who owns each one.

Configuration (environment variables)
  ANTHROPIC_API_KEY        required
  SCRIPT_LIBRARY           script_library.yaml (served in production mode: approved + reviewed only)
  RISK_LEXICON_DIR         reviewed risk lexicons, one JSON per language (risk_pipeline format)
  METHOD_LEXICON_DIR       reviewed method-content lexicons (output_guards format)
  RESOURCE_DIRECTORY       JSON export of v_servable_resources + legal profiles (format: VerifiedDirectory)
  RESPONDERS_FILE          JSON: partner organizations and responders, keys stored as SHA-256 hashes
  SIGNOFF_FILE             JSON: named human approvals for each clinical, legal and policy component
  LANGUAGE_TIERS           JSON, e.g. {"en": 1, "sw": 2}; anything not listed is Tier 3 (safe fallback only)
  SUPPORTED_JURISDICTIONS  comma list offered in the app, e.g. "KE,NG" (each needs verified resources)
  ALLOWED_ORIGINS          comma list for CORS (empty = same origin only)
  HOST, PORT               default 127.0.0.1:8080 (put TLS and the public address on a reverse proxy)
  TRUST_PROXY              "1" if a reverse proxy sets X-Forwarded-For (used for per-visitor limits)
  AUDIT_LOG_PATH           JSONL audit file (levels, modes and reason codes only, never message text)
  SESSIONS_PER_IP_PER_MIN  default 10
  ENABLE_VOICE             "1" to turn on server speech-to-text / text-to-speech (voice_io.py)
  STATE_DB                 SQLite file for sessions, open handoff cases and responder status (state_store.py)
  STATE_KEY                Fernet key that encrypts STATE_DB (keep it in a secrets manager)
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("production")
ROOT = Path(__file__).resolve().parent

# Approvals the gate requires. Each is a decision a named person must make and record.
REQUIRED_SIGNOFFS = {
    "scripts": "clinical board approved every script served (all locales offered)",
    "risk_lexicons": "native-speaking clinicians reviewed the risk keyword rules",
    "method_lexicons": "clinicians reviewed the method-content rules",
    "risk_thresholds": "clinical board set the classifier thresholds and trajectory rules in risk_pipeline.py",
    "classifier_validation": "risk classifier validated on clinician-labeled data (eval_harness.py) per Tier 1/2 language",
    "conversation_evals": "conversation evals reviewed by a clinician (failures and a sample of passes)",
    "handoff_policy": "SLAs, wellbeing limits and retention in handoff_policy.yaml agreed with partners",
    "language_tier_policy": "language tiers and recall thresholds in language_tier_policy.yaml set by the board",
    "privacy_and_legal": "counsel approved the privacy notice, consent text, data retention and each jurisdiction",
    "incident_response": "an on-call owner and incident process exist for missed-risk and outage events",
}
PLACEHOLDER_RE = re.compile(r"PLACEHOLDER|\[[A-Z][A-Z ]+:|\bTODO\b|\bTBD\b")
CRIMINALIZED_VALUES = {"yes", "no", "partial", "unknown"}


# ============================================================ verified resource directory
class VerifiedDirectory:
    """Reads a JSON export of the resource directory (resource_directory_schema.sql). Only resources that
    are status 'verified' AND inside their verification window are ever returned, checked again at every
    lookup, so an export that ages past the window stops serving stale numbers by itself.

    {"exported_at": "2026-12-01T00:00:00Z",
     "jurisdictions": {"KE": {"criminalized": "no", "emergency_number": "999",
                              "emergency_verified_at": "2026-11-20", "reviewed_by_counsel": "Firm X",
                              "reviewed_at": "2026-10-01"}},
     "resources": [{"jurisdiction_id": "KE", "name": "...", "contact": "...", "hours_24_7": true,
                    "hours": null, "languages": ["en", "sw"], "cost": "free",
                    "may_involve_authorities": false, "is_emergency_number": false,
                    "status": "verified", "last_verified_at": "2026-11-15", "verification_interval_days": 90}]}
    """

    def __init__(self, path: str | Path, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        self.jurisdictions: dict = self.data.get("jurisdictions", {})
        self.resources: list = self.data.get("resources", [])

    @staticmethod
    def _ts(value) -> Optional[float]:
        if not value:
            return None
        try:
            d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()

    def servable(self, r: dict) -> bool:
        ts = self._ts(r.get("last_verified_at"))
        days = int(r.get("verification_interval_days") or 90)
        return (r.get("status") == "verified" and ts is not None
                and self.clock() - ts < days * 86400
                and not PLACEHOLDER_RE.search(str(r.get("contact", ""))))

    def lookup(self, jurisdiction_id, lang):
        from chat_orchestrator import JurisdictionInfo
        from script_renderer import Resource
        j = self.jurisdictions.get(jurisdiction_id or "", {})
        crim = j.get("criminalized", "unknown")
        crim = crim if crim in CRIMINALIZED_VALUES else "unknown"
        rows = [r for r in self.resources if r.get("jurisdiction_id") == jurisdiction_id and self.servable(r)]
        base = (lang or "").split("-")[0]
        rows.sort(key=lambda r: 0 if base and base in (r.get("languages") or []) else 1)   # their language first
        res = lambda topic: [Resource(r["name"], r["contact"], bool(r.get("hours_24_7")), r.get("hours"),
                                      r.get("languages"), r.get("cost"), r.get("may_involve_authorities"),
                                      bool(r.get("is_emergency_number")), r.get("link"))
                             for r in rows if r.get("topic", "crisis") == topic]
        em = j.get("emergency_number")
        em_ts = self._ts(j.get("emergency_verified_at"))
        if not em or em_ts is None or self.clock() - em_ts > 90 * 86400 or PLACEHOLDER_RE.search(str(em)):
            em = None                                               # unverified emergency numbers are never shown
        return JurisdictionInfo(res("crisis"), em, crim, abuse_resources=res("abuse"))


# ============================================================ configuration + gate
class Config:
    def __init__(self, env=None):
        e = os.environ if env is None else env
        self.env = e
        self.api_key = e.get("ANTHROPIC_API_KEY", "")
        self.script_library = e.get("SCRIPT_LIBRARY", str(ROOT / "script_library.yaml"))
        self.risk_lexicon_dir = e.get("RISK_LEXICON_DIR", "")
        self.method_lexicon_dir = e.get("METHOD_LEXICON_DIR", "")
        self.resource_directory = e.get("RESOURCE_DIRECTORY", "")
        self.responders_file = e.get("RESPONDERS_FILE", "")
        self.signoff_file = e.get("SIGNOFF_FILE", "")
        try:
            self.tiers = {k: int(v) for k, v in json.loads(e.get("LANGUAGE_TIERS", "{}")).items()}
        except (ValueError, AttributeError):
            self.tiers = None
        self.jurisdictions = [j.strip() for j in e.get("SUPPORTED_JURISDICTIONS", "").split(",") if j.strip()]
        self.origins = [o.strip() for o in e.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
        self.host, self.port = e.get("HOST", "127.0.0.1"), int(e.get("PORT", "8080"))
        self.trust_proxy = e.get("TRUST_PROXY") == "1"
        self.audit_path = e.get("AUDIT_LOG_PATH", "")
        self.sessions_per_ip = int(e.get("SESSIONS_PER_IP_PER_MIN", "10"))
        self.voice = e.get("ENABLE_VOICE") == "1"
        self.state_db = e.get("STATE_DB", "")
        self.state_key = e.get("STATE_KEY", "")


def _json(path: str):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def readiness(cfg: Config, clock=time.time) -> tuple[list[str], list[str]]:
    """(blockers, warnings). Blockers stop the launch; warnings are reported."""
    B, W = [], []
    if not cfg.api_key:
        B.append("ANTHROPIC_API_KEY is not set")
    if cfg.tiers is None:
        B.append("LANGUAGE_TIERS is not valid JSON, e.g. {\"en\": 1}")
        tiers = {}
    else:
        tiers = cfg.tiers
        if not tiers:
            W.append("LANGUAGE_TIERS is empty: every language is Tier 3 (scripted help only, no chat)")
        bad = {k: v for k, v in tiers.items() if v not in (1, 2, 3)}
        if bad:
            B.append(f"LANGUAGE_TIERS has invalid tiers: {bad}")
    langs = sorted(tiers) or ["en"]

    # ---- scripts: approved, reviewed, linted, no placeholders, every scenario in every offered locale
    try:
        import yaml
        from script_renderer import ScriptLibrary
        raw = yaml.safe_load(open(cfg.script_library, encoding="utf-8"))
        ScriptLibrary(cfg.script_library, "production")                 # also runs the safe-messaging lint
        needed = sorted({(s["scenario"], s["variant"]) for s in raw["scripts"]})
        for lang in langs:
            ok = {(s["scenario"], s["variant"]) for s in raw["scripts"]
                  if s["locale"].split("-")[0] == lang and s["status"] == "approved" and s.get("reviewed_by")}
            missing = [f"{a}/{b}" for a, b in needed if (a, b) not in ok]
            if missing:
                B.append(f"scripts [{lang}]: {len(missing)} of {len(needed)} not approved by a named reviewer "
                         f"(e.g. {', '.join(missing[:3])})")
            if lang not in raw.get("fragments", {}):
                B.append(f"scripts [{lang}]: no fragments (resource lines, plan headings) for this language")
        for s in raw["scripts"]:
            if s["status"] == "approved" and PLACEHOLDER_RE.search(s["text"]):
                B.append(f"script {s['id']} is approved but still contains placeholder text")
    except Exception as ex:
        B.append(f"script library failed to load: {type(ex).__name__}: {ex}")

    # ---- risk lexicons: reviewed, for every language (the keyword backstop applies to all tiers)
    if not cfg.risk_lexicon_dir or not Path(cfg.risk_lexicon_dir).is_dir():
        B.append("RISK_LEXICON_DIR is not set or missing (clinician-reviewed risk keyword rules)")
    else:
        from risk_pipeline import LexiconBackstop
        have = LexiconBackstop(cfg.risk_lexicon_dir).rules
        for lang in langs:
            if not have.get(lang):
                B.append(f"risk lexicon [{lang}]: no reviewed rules")

    # ---- method-content detector (GuardSuite refuses production without it)
    from output_guards import MethodContentDetector
    if not cfg.method_lexicon_dir or not MethodContentDetector(cfg.method_lexicon_dir).configured:
        B.append("METHOD_LEXICON_DIR is not set or has no reviewed method-content rules")

    # ---- verified resource directory and legal profiles
    if not cfg.jurisdictions:
        B.append("SUPPORTED_JURISDICTIONS is empty (which countries the app offers)")
    if not cfg.resource_directory or not Path(cfg.resource_directory).is_file():
        B.append("RESOURCE_DIRECTORY is not set or missing (verified crisis resources)")
    else:
        try:
            d = VerifiedDirectory(cfg.resource_directory, clock)
            for j in cfg.jurisdictions:
                if not [r for r in d.resources if r.get("jurisdiction_id") == j and d.servable(r)]:
                    B.append(f"jurisdiction {j}: no verified, in-date crisis resource")
                prof = d.jurisdictions.get(j)
                if not prof:
                    B.append(f"jurisdiction {j}: no legal profile")
                else:
                    if prof.get("criminalized") not in CRIMINALIZED_VALUES:
                        B.append(f"jurisdiction {j}: legal profile has no 'criminalized' status")
                    if not prof.get("reviewed_by_counsel"):
                        B.append(f"jurisdiction {j}: legal profile not reviewed by counsel")
            if any(PLACEHOLDER_RE.search(str(r.get("contact", ""))) for r in d.resources):
                B.append("resource directory contains placeholder contacts")
        except Exception as ex:
            B.append(f"resource directory failed to load: {type(ex).__name__}: {ex}")

    # ---- human responders
    if not cfg.responders_file or not Path(cfg.responders_file).is_file():
        B.append("RESPONDERS_FILE is not set or missing (partner organizations and responders for HIGH risk)")
    else:
        try:
            rf = _json(cfg.responders_file)
            partners, responders = rf.get("partners", []), rf.get("responders", [])
            if not partners:
                B.append("responders: no partner organization")
            if not responders:
                B.append("responders: no responders")
            for r in responders:
                if not re.fullmatch(r"[0-9a-f]{64}", str(r.get("key_sha256", ""))):
                    B.append(f"responder {r.get('id')}: key_sha256 must be a SHA-256 hex digest")
            for p in partners:
                if not p.get("agreement_id"):
                    B.append(f"partner {p.get('id')}: no signed agreement id")
            covered = {lang for p in partners for lang, s in p.get("languages", {}).items()}
            for lang, tier in tiers.items():
                if tier == 1 and lang not in covered:
                    B.append(f"language {lang} is Tier 1 but no partner covers it (human handoff is a Tier 1 requirement)")
        except Exception as ex:
            B.append(f"responders file failed to load: {type(ex).__name__}: {ex}")

    # ---- named human sign-offs
    if not cfg.signoff_file or not Path(cfg.signoff_file).is_file():
        B.append("SIGNOFF_FILE is not set or missing (named approvals for clinical, legal and policy items)")
    else:
        try:
            so = _json(cfg.signoff_file)
            needed = dict(REQUIRED_SIGNOFFS)
            for lang, tier in tiers.items():
                if tier in (1, 2):
                    needed[f"language:{lang}"] = f"board approved {lang} at Tier {tier} (validation evidence on file)"
            for key, what in needed.items():
                e = so.get(key) or {}
                if not (e.get("approved_by") and e.get("date")):
                    B.append(f"sign-off missing: {key} ({what})")
                elif VerifiedDirectory._ts(e.get("date")) is None:
                    B.append(f"sign-off {key}: date is not a valid ISO date")
        except Exception as ex:
            B.append(f"sign-off file failed to load: {type(ex).__name__}: {ex}")

    # ---- persistent state: a restart must not drop an open crisis case
    from state_store import StateKeyError, StateStore, valid_key
    if not cfg.state_db:
        B.append("STATE_DB is not set: sessions and open human-handoff cases would be lost on restart")
    elif not Path(cfg.state_db).resolve().parent.is_dir():
        B.append(f"STATE_DB folder does not exist: {Path(cfg.state_db).resolve().parent}")
    if not valid_key(cfg.state_key):
        B.append("STATE_KEY is missing or not a valid Fernet key (it encrypts the stored state)")
    elif cfg.state_db and Path(cfg.state_db).is_file():
        try:
            st = StateStore(cfg.state_db, cfg.state_key)
            try:
                st.load("handoff")
            finally:
                st.close()
        except StateKeyError:
            B.append("STATE_KEY cannot decrypt the existing STATE_DB (wrong key?)")
        except Exception as ex:
            B.append(f"STATE_DB failed to open: {type(ex).__name__}: {ex}")

    # ---- operational warnings
    if not cfg.audit_path:
        W.append("AUDIT_LOG_PATH not set: the audit trail will only go to the process log")
    if cfg.host not in ("127.0.0.1", "localhost") and not cfg.trust_proxy:
        W.append("serving on a public interface without a reverse proxy: put TLS (https) in front of this server")
    if cfg.voice:
        try:
            import faster_whisper  # noqa: F401
        except ImportError:
            W.append("ENABLE_VOICE=1 but faster-whisper is not installed: voice input will be off")
    return B, W


# ============================================================ build + serve
class JsonlAudit:
    """Append-only audit sink. Records come from risk_pipeline.audit_record: levels, modes, reason codes,
    pseudonymous ids. Message text is never written."""

    def __init__(self, path: Optional[str]):
        self.path, self.lock = path, threading.Lock()

    def __call__(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False)
        if not self.path:
            log.info("audit %s", line)
            return
        with self.lock, open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def build_production_service(cfg: Config, clock=time.time):
    blockers, _ = readiness(cfg, clock)
    if blockers:
        raise RuntimeError("launch gate failed:\n  - " + "\n  - ".join(blockers))
    from api_service import ApiService, LanguageRegistry
    from chat_orchestrator import ChatOrchestrator
    from handoff_system import HandoffManager, Partner, Responder
    from llm_claude import ClaudeLlm, ClaudeRiskClassifier
    from output_guards import GuardSuite, MethodContentDetector
    from risk_pipeline import LexiconBackstop, Risk, RiskEngine
    from script_renderer import ScriptLibrary

    directory = VerifiedDirectory(cfg.resource_directory, clock)
    scripts = ScriptLibrary(cfg.script_library, "production")
    engine = RiskEngine(LexiconBackstop(cfg.risk_lexicon_dir), ClaudeRiskClassifier())
    guards = GuardSuite(MethodContentDetector(cfg.method_lexicon_dir), production=True)
    audit = JsonlAudit(cfg.audit_path)
    orch = ChatOrchestrator(engine, scripts, directory, ClaudeLlm(), None, audit, guards)

    rf = _json(cfg.responders_file)
    partners = [Partner(p["id"], p["languages"], set(p.get("jurisdictions", [])),
                        Risk[p.get("accepts_min_level", "MODERATE")], p["agreement_id"]) for p in rf["partners"]]
    far = clock() + 3650 * 86400                     # availability is driven by responder status, not this
    responders = [Responder(r["id"], r["partner_id"], far, status="offline") for r in rf["responders"]]
    handoff = HandoffManager(str(ROOT / "handoff_policy.yaml"), partners, responders, clock)
    orch.handoff = handoff
    svc = ApiService(orch, directory, handoff, scripts, LanguageRegistry(cfg.tiers), {}, clock, dev_mode=False)
    svc.responder_key_hashes = {r["key_sha256"]: r["id"] for r in rf["responders"]}
    svc.jurisdictions = list(cfg.jurisdictions)      # the page offers exactly the countries with verified resources
    if cfg.voice:
        from api_wsgi import _local_voice
        svc.stt, svc.tts = _local_voice()
    from state_store import StateStore
    svc.store = StateStore(cfg.state_db, cfg.state_key)
    svc.restore()
    return svc


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    argv = sys.argv[1:] if argv is None else argv
    cfg = Config()
    blockers, warnings = readiness(cfg)
    if "--check" in argv or blockers:
        print(f"Launch readiness: {'NOT READY' if blockers else 'READY'}  "
              f"({len(blockers)} blocker(s), {len(warnings)} warning(s))\n")
        for b in blockers:
            print("  BLOCKER  " + b)
        for w in warnings:
            print("  warning  " + w)
        if blockers:
            print("\nSee PRODUCTION_READINESS.md for who supplies each item.")
        return 1 if blockers else 0

    from waitress import serve
    from api_wsgi import make_app
    svc = build_production_service(cfg)

    def loop():
        while True:
            time.sleep(2)
            try:
                svc.tick()
            except Exception:
                log.exception("tick failed")      # escalation timers must keep running

    threading.Thread(target=loop, daemon=True).start()
    if svc.stt:
        threading.Thread(target=svc.stt.load, daemon=True).start()
    app = make_app(svc, cfg.origins, sessions_per_ip_per_min=cfg.sessions_per_ip, trust_proxy=cfg.trust_proxy)
    log.info("serving on http://%s:%d (production)", cfg.host, cfg.port)
    serve(app, host=cfg.host, port=cfg.port, threads=16, url_scheme="https" if cfg.trust_proxy else "http")
    return 0


if __name__ == "__main__":
    sys.exit(main())
