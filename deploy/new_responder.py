"""Create a responder key. Prints the key ONCE (give it to the responder privately) and the JSON entry
for RESPONDERS_FILE, which holds only the key's SHA-256 hash.

    python deploy/new_responder.py <responder_id> <partner_id>
"""
import hashlib
import json
import secrets
import sys

if len(sys.argv) != 3:
    sys.exit(__doc__)
key = secrets.token_urlsafe(32)
print("Key for the responder (shown once, send it privately):\n  " + key + "\n")
print("Add this to the \"responders\" list in RESPONDERS_FILE:")
print("  " + json.dumps({"id": sys.argv[1], "partner_id": sys.argv[2],
                         "key_sha256": hashlib.sha256(key.encode()).hexdigest()}))
