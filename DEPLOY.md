# Deploying Leadspot to a VPS (Ubuntu)

A practical runbook for running this on your own Linux server (Hetzner / DigitalOcean).

> **Reality check before you start — read this.**
> - This runs **headless Chromium**, up to **4 instances** at peak (1 collector + 3 workers).
>   Pick a box with **≥ 2 GB RAM** (4 GB is comfortable). On a 1 GB box, lower the worker
>   count (see step 7).
> - **Cloud IPs get blocked by Google more than your home IP.** You may hit the
>   "unusual traffic" page far sooner than you do locally. If that happens a lot, you need
>   residential/rotating **proxies** — that's a separate, paid add-on, not covered here.
> - A scrape takes **minutes** and streams. The server's request timeout **must be disabled**
>   (step 7, `--timeout 0`) or the response gets killed mid-scrape.

---

## 1. Create the server
- **Hetzner** CX22 (2 vCPU / 4 GB, ~€4/mo) is the best value; **DigitalOcean** 2 GB droplet (~$12/mo) also fine.
- Image: **Ubuntu 24.04 LTS**.
- Add your SSH key during creation, then connect:
  ```bash
  ssh root@YOUR_SERVER_IP
  ```

## 2. Install the basics
```bash
apt update && apt upgrade -y
apt install -y python3 python3-venv python3-pip git
```

## 3. Get the project onto the server
Either `git clone` it (if it's on GitHub), or copy from your PC with scp:
```bash
# run this on your Windows PC (Git Bash / PowerShell), not the server:
scp -r "D:/python/lead genrator" root@YOUR_SERVER_IP:/opt/leadspot
```

## 4. Python environment
```bash
cd /opt/leadspot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt gunicorn
```

## 5. Install Chromium + its system libraries
`--with-deps` is the key part — it installs the OS libraries headless Chromium needs on a bare server:
```bash
playwright install --with-deps chromium
```

## 6. Quick smoke test
```bash
gunicorn -w 1 -k gthread --threads 8 --timeout 0 -b 127.0.0.1:8000 app:app
```
In another terminal: `curl -s localhost:8000/` should return the HTML. Stop it with Ctrl+C.

> `--timeout 0` disables the worker timeout — **required**, because a scrape streams for minutes.
> `-w 1` = one process (Playwright is memory-heavy); `gthread` lets it stream while staying responsive.

## 7. Run it forever (systemd)
Create `/etc/systemd/system/leadspot.service`:
```ini
[Unit]
Description=Leadspot GMB scraper
After=network.target

[Service]
WorkingDirectory=/opt/leadspot
ExecStart=/opt/leadspot/venv/bin/gunicorn -w 1 -k gthread --threads 8 --timeout 0 -b 127.0.0.1:8000 app:app
Restart=always
User=root

[Install]
WantedBy=multi-user.target
```
Then:
```bash
systemctl daemon-reload
systemctl enable --now leadspot
systemctl status leadspot      # confirm it's running
```
> **Low on RAM (1 GB box)?** Lower concurrency: in `app.py`, change `scrape_google_maps`'s
> `workers=3` default to `workers=2`, then `systemctl restart leadspot`.

## 8. Expose it safely (HTTPS + password) with Caddy
Running on the open internet with no password means **anyone** can trigger scrapes on your
server. Caddy gives you automatic HTTPS **and** a password in a few lines.

You need a **domain** pointed at the server IP (an A record). Then:
```bash
apt install -y caddy
# generate a password hash (you'll be prompted to type the password):
caddy hash-password
```
Put this in `/etc/caddy/Caddyfile` (replace the domain, user, and pasted hash):
```
leads.yourdomain.com {
    basic_auth {
        admin <PASTE_THE_HASH_HERE>
    }
    reverse_proxy 127.0.0.1:8000
}
```
```bash
systemctl restart caddy
```
Now open `https://leads.yourdomain.com` — it prompts for the password, then loads the app over HTTPS.

### No domain yet?
Skip Caddy and lock the port to **only your home IP** with the firewall:
```bash
ufw allow OpenSSH
ufw allow from YOUR_HOME_IP to any port 8000
ufw enable
```
Change gunicorn's bind in the systemd file to `-b 0.0.0.0:8000`, restart, and use `http://YOUR_SERVER_IP:8000`.
(No HTTPS this way — fine for personal use; add a domain + Caddy when you want it shareable.)

---

## Updating after you change the code
```bash
cd /opt/leadspot
# pull or re-scp the changed files, then:
systemctl restart leadspot
```

## Troubleshooting
| Symptom | Cause / fix |
|---|---|
| Scrape dies after ~30s | Timeout not disabled — make sure `--timeout 0` is in the gunicorn command. |
| "unusual traffic" every search | Google is blocking the cloud IP. Need proxies, or run from a residential connection. |
| Service keeps restarting / OOM | Not enough RAM. Use a 2 GB+ box, or set `workers=2` (step 7). |
| `browser not found` on first run | You skipped `playwright install --with-deps chromium` (step 5). |
