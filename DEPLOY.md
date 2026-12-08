# Deploying

This guide puts the app on a server. The server will refuse to start until the launch gate passes,
which needs the reviewed content and approvals described in `PRODUCTION_READINESS.md`. You can do
steps 1, 2 and 4 now and step 3 as the content arrives.

## 1. Server
- A small Linux VM is enough for a pilot: 2 vCPUs and 4 GB RAM without voice, 4 vCPUs and 8 GB with voice.
- If the law in a country you serve requires health data to be stored in that country, host it there.
- You need a domain name, e.g. `support.yourorg.org`, with its DNS pointing at the server.
- Install Python 3.12 and Caddy (https://caddyserver.com/docs/install).

```sh
sudo useradd --system --home /opt/wellness wellness
sudo mkdir -p /opt/wellness /etc/wellness /var/lib/wellness /var/log/wellness
sudo chown wellness: /var/lib/wellness /var/log/wellness
# copy the project files into /opt/wellness, then:
cd /opt/wellness
sudo python3.12 -m venv venv
sudo venv/bin/pip install -r requirements.txt
sudo venv/bin/pip install -r requirements-voice.txt   # only if you will set ENABLE_VOICE=1
```

## 2. Settings and secrets
```sh
sudo cp deploy/env.example /etc/wellness/env
sudo chmod 600 /etc/wellness/env
sudo nano /etc/wellness/env        # fill in ANTHROPIC_API_KEY, STATE_KEY and the rest
```
Generate `STATE_KEY` once and keep a copy in a password manager. Without it, saved
conversations and open cases cannot be read.

## 3. Reviewed content
Start from the files in `deploy/templates/`. Each one explains its own format in a `_how_to` field.
Copy them to `/etc/wellness/` and fill them in. These are filled in by the people named in
`PRODUCTION_READINESS.md`, not by developers.

| File | Filled in by |
|------|-------------|
| `risk_lexicons/<lang>.json` | Native-speaking clinicians |
| `method_lexicons/<lang>.json` | Clinicians |
| `resource_directory.json` | Resource team, who call every number, plus counsel for the legal profile |
| `responders.json` | Partner organization. Create keys with `python deploy/new_responder.py <id> <partner>` |
| `signoff.json` | Clinical board, counsel and operations |
| `script_library.yaml` | Clinical board, who set each script to `status: approved` with `reviewed_by` |

Unfilled templates are always blocked by the gate. Check progress at any time:
```sh
sudo -u wellness bash -c 'set -a; . /etc/wellness/env; cd /opt/wellness; venv/bin/python production.py --check'
```

## 4. https and start-up
```sh
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile     # change support.example.org to your domain first
sudo systemctl reload caddy
sudo cp deploy/wellness.service /etc/systemd/system/
sudo systemctl enable --now wellness
journalctl -u wellness -f                         # shows READY, or the blockers left
```
- People use `https://<your domain>/`.
- Responders use `https://<your domain>/responder`.

## 5. Running it
- **Monitoring:** point an uptime monitor (UptimeRobot, Better Stack or similar) at `https://<domain>/healthz`.
  - It should alert the on-call person by phone, not only by email.
  - Also alert on any log line containing `PERSISTENCE FAILURE`.
- **Backups:** take a nightly copy of `/var/lib/wellness/state.db` using `sqlite3 state.db ".backup backup.db"`.
  - Store the copies encrypted and off the server.
  - Test a restore monthly.
  - Keep `STATE_KEY` separate from the backups.
- **Updates:** copy the new files, run `production.py --check`, then `sudo systemctl restart wellness`.
  - Open cases and conversations survive the restart.
- **Audit log:** `/var/log/wellness/audit.jsonl` holds risk levels and reason codes, never message text.
  - Review it daily during the pilot.
- **One server process only** until the state store moves to Postgres.
