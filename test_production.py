"""Run: python test_production.py   (offline: no network calls; exits non-zero on failure)"""
import copy
import datetime as dt
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

import yaml

from production import REQUIRED_SIGNOFFS, Config, VerifiedDirectory, build_production_service, readiness

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


NOW = dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc).timestamp()
clock = lambda: NOW
day = lambda n: (dt.datetime(2026, 12, 7) - dt.timedelta(days=n)).date().isoformat()
D = Path(tempfile.mkdtemp())

# ---------------------------------------------------------------- a complete, fully signed-off config
lib = yaml.safe_load(open("script_library.yaml", encoding="utf-8"))
approved = copy.deepcopy(lib)
for s in approved["scripts"]:
    s["status"], s["reviewed_by"] = "approved", ["Test Reviewer"]
    s["text"] = s["text"].replace("[PRIVACY SUMMARY: written by counsel per jurisdiction]", "the privacy page")
yaml.safe_dump(approved, open(D / "scripts.yaml", "w", encoding="utf-8"), allow_unicode=True, sort_keys=False)

(D / "risk").mkdir()
json.dump({"lang": "en", "reviewed_by": ["t"], "reviewed_at": "2026-01-01",
           "rules": [{"id": "en-001", "regex": "test-only-risk-phrase", "floor": "HIGH"}]}, open(D / "risk/en.json", "w"))
(D / "method").mkdir()
json.dump({"lang": "en", "reviewed_by": ["t"], "reviewed_at": "2026-01-01",
           "rules": [{"id": "en-m-1", "regex": "test-only-method-phrase"}]}, open(D / "method/en.json", "w"))

res = lambda name, contact, **kw: {"jurisdiction_id": "KE", "name": name, "contact": contact, "hours_24_7": True,
                                   "languages": ["en"], "may_involve_authorities": False, "status": "verified",
                                   "last_verified_at": day(10), "verification_interval_days": 90, **kw}
directory = {"exported_at": day(1),
             "jurisdictions": {"KE": {"criminalized": "no", "emergency_number": "999", "emergency_verified_at": day(5),
                                      "reviewed_by_counsel": "Test LLP", "reviewed_at": day(30)}},
             "resources": [res("Fresh line", "0800 111 222"),
                           res("Stale line", "0800 333 444", last_verified_at=day(120)),
                           res("Draft line", "0800 555 666", status="draft"),
                           res("Swahili line", "0800 777 888", languages=["sw"])]}
json.dump(directory, open(D / "dir.json", "w"))
with_fake = copy.deepcopy(directory); with_fake["resources"].append(res("Fake line", "PLACEHOLDER-000"))
json.dump(with_fake, open(D / "dir_fake.json", "w"))
KEY = "secret-key-1"
json.dump({"partners": [{"id": "p1", "languages": {"en": "native_staff"}, "agreement_id": "AG-1"}],
           "responders": [{"id": "r1", "partner_id": "p1", "key_sha256": hashlib.sha256(KEY.encode()).hexdigest()}]},
          open(D / "resp.json", "w"))
signoff = {k: {"approved_by": "Dr Test", "date": "2026-11-30"} for k in REQUIRED_SIGNOFFS}
signoff["language:en"] = {"approved_by": "Dr Test", "date": "2026-11-30"}
json.dump(signoff, open(D / "signoff.json", "w"))

FULL = {"ANTHROPIC_API_KEY": "test-key", "SCRIPT_LIBRARY": str(D / "scripts.yaml"), "RISK_LEXICON_DIR": str(D / "risk"),
        "METHOD_LEXICON_DIR": str(D / "method"), "RESOURCE_DIRECTORY": str(D / "dir.json"),
        "RESPONDERS_FILE": str(D / "resp.json"), "SIGNOFF_FILE": str(D / "signoff.json"),
        "LANGUAGE_TIERS": '{"en": 1}', "SUPPORTED_JURISDICTIONS": "KE", "AUDIT_LOG_PATH": str(D / "audit.jsonl"),
        "STATE_DB": str(D / "state.db"), "STATE_KEY": __import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode()}

# ---------------------------------------------------------------- the gate
b, w = readiness(Config({}), clock)
check("empty config is blocked on every missing piece",
      all(any(x in m for m in b) for x in ["ANTHROPIC_API_KEY", "RISK_LEXICON_DIR", "METHOD_LEXICON_DIR",
                                            "RESOURCE_DIRECTORY", "RESPONDERS_FILE", "SIGNOFF_FILE", "SUPPORTED_JURISDICTIONS"]))
check("no state database or key is blocked",
      any("STATE_DB is not set" in m for m in b) and any("STATE_KEY" in m for m in b))
check("today's draft scripts are blocked", any("not approved by a named reviewer" in m for m in b))
b, w = readiness(Config(FULL), clock)
check("complete config passes the gate", b == [])
if b:
    print("   blockers:", b)

env = dict(FULL); so = dict(signoff); so.pop("risk_thresholds"); json.dump(so, open(D / "so2.json", "w"))
env["SIGNOFF_FILE"] = str(D / "so2.json")
check("a missing sign-off is named", any("sign-off missing: risk_thresholds" in m for m in readiness(Config(env), clock)[0]))
env = dict(FULL, LANGUAGE_TIERS='{"en": 1, "sw": 1}')
b = readiness(Config(env), clock)[0]
check("Tier 1 language without a partner is blocked", any("sw is Tier 1 but no partner" in m for m in b))
check("Tier 1 language needs its own sign-off", any("language:sw" in m for m in b))
check("Tier 1 language needs reviewed lexicons and approved scripts",
      any("risk lexicon [sw]" in m for m in b) and any("scripts [sw]" in m for m in b))
bad = copy.deepcopy(approved); bad["scripts"][0]["text"] += " [PRIVACY SUMMARY: to do]"
yaml.safe_dump(bad, open(D / "bad.yaml", "w", encoding="utf-8"), allow_unicode=True, sort_keys=False)
check("approved script with placeholder text is blocked",
      any("placeholder text" in m for m in readiness(Config(dict(FULL, SCRIPT_LIBRARY=str(D / "bad.yaml"))), clock)[0]))
check("unknown jurisdiction is blocked",
      any("jurisdiction XX" in m for m in readiness(Config(dict(FULL, SUPPORTED_JURISDICTIONS="KE,XX")), clock)[0]))
check("placeholder contacts in the directory block the launch",
      any("placeholder contacts" in m for m in readiness(Config(dict(FULL, RESOURCE_DIRECTORY=str(D / "dir_fake.json"))), clock)[0]))
check("a placeholder contact is never served even if marked verified",
      "Fake line" not in [r.name for r in VerifiedDirectory(D / "dir_fake.json", clock).lookup("KE", "en").resources])

# ---------------------------------------------------------------- verified directory
vd = VerifiedDirectory(D / "dir.json", clock)
info = vd.lookup("KE", "en")
names = [r.name for r in info.resources]
check("only verified, in-date, real contacts are served", sorted(names) == ["Fresh line", "Swahili line"])
check("the person's language comes first", vd.lookup("KE", "sw").resources[0].name == "Swahili line")
check("verified emergency number and legal status are passed on", info.emergency_number == "999" and info.criminalized == "no")
later = VerifiedDirectory(D / "dir.json", lambda: NOW + 100 * 86400)
check("everything stops being served once past its verification window",
      later.lookup("KE", "en").resources == [] and later.lookup("KE", "en").emergency_number is None)
check("unknown jurisdiction: no resources, legal status unknown",
      vd.lookup("ZZ", "en").resources == [] and vd.lookup("ZZ", "en").criminalized == "unknown")

# ---------------------------------------------------------------- building the service
for k, v in FULL.items():
    os.environ[k] = v
svc = build_production_service(Config(FULL), clock)
check("service builds with dev features off", svc.dev_mode is False and svc.dev_clf is None)
check("production guards include the method detector", svc.orch.guards.method is not None and svc.orch.guards.method.configured)
check("responder key works through its hash only", svc.auth_responder(KEY) == "r1" and svc.responder_keys == {})
try:
    svc.auth_responder("wrong"); check("wrong responder key refused", False)
except Exception as e:
    check("wrong responder key refused", getattr(e, "status", None) == 401)
check("responders start offline until they sign in", svc.handoff.responders["r1"].status == "offline")
try:
    build_production_service(Config({}), clock); check("build refuses without the gate", False)
except RuntimeError as e:
    check("build refuses without the gate", "launch gate failed" in str(e))

check("production service saves its state", svc.store is not None)
check("the page offers exactly the supported countries", svc.capabilities()["jurisdictions"] == ["KE"])
from cryptography.fernet import Fernet
check("a key that cannot read the existing state database is blocked",
      any("cannot decrypt" in m for m in readiness(Config(dict(FULL, STATE_KEY=Fernet.generate_key().decode())), clock)[0]))

# ---------------------------------------------------------------- HTTP hardening
from api_wsgi import make_app

app = make_app(svc, [], sessions_per_ip_per_min=2)


def post_session(ip):
    data = json.dumps({"consent": {"accepted": True, "version": "v1"}, "locale": "en", "jurisdiction": "KE"}).encode()
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/sessions", "QUERY_STRING": "", "REMOTE_ADDR": ip,
           "CONTENT_LENGTH": str(len(data)), "wsgi.input": io.BytesIO(data)}
    st = []
    out = json.loads(b"".join(app(env, lambda s, h: st.append(s))))
    return int(st[0].split()[0]), out


codes = [post_session("10.0.0.1")[0] for _ in range(3)]
st, body = post_session("10.0.0.1")
check("new sessions are limited per visitor", codes == [200, 200, 429] and st == 429)
check("a limited visitor still gets verified resources", body["error"]["resources"]["resources"][0]["contact"] == "0800 111 222")
check("other visitors are not affected", post_session("10.0.0.2")[0] == 200)
hd = {}
b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "", "wsgi.input": io.BytesIO(b"")},
             lambda s, h: hd.update(dict(h))))
check("page is served with a content security policy and mic-only permissions",
      "default-src 'self'" in hd.get("Content-Security-Policy", "") and "microphone=(self)" in hd.get("Permissions-Policy", ""))
hd2, st2 = {}, []
page = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": "/responder", "QUERY_STRING": "", "wsgi.input": io.BytesIO(b"")},
                    lambda s, h: (st2.append(s), hd2.update(dict(h)))))
check("responder console is served with the same protections",
      st2[0].startswith("200") and b"Responder console" in page and hd2.get("X-Frame-Options") == "DENY")
check("pages load nothing from third parties", all("http" not in "".join(l for l in Path(f).read_text(encoding="utf-8").splitlines()
      if "src=" in l or "href=" in l) for f in ("app.html", "responder.html")))
check("page loads nothing from third parties", "googleapis" not in Path("app.html").read_text(encoding="utf-8"))
svc.orch.audit({"level": "LOW", "mode": "llm_chat", "reasons": ["clf"]})
check("audit is written to the JSONL file", json.loads((D / "audit.jsonl").read_text().splitlines()[-1])["level"] == "LOW")

print(f"\n{len(failures)} failure(s)")
raise SystemExit(1 if failures else 0)
