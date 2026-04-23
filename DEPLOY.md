# Deploy to Railway

One-time setup so the app is live on your custom domain with password gate,
auto-generated room PDF, and Resend email.

## 1. Files already in this repo

- `Procfile` — runs `gunicorn` against `app:app`
- `runtime.txt` — pins Python 3.12
- `requirements.txt` — includes Flask, reportlab, gunicorn, google-genai, Drive libs
- `recipients.json` — edit with your fixed estimator list (name + email)

## 2. Push to a repo

```bash
cd "/Users/ahmadashrah/Desktop/Measurments Ai agent "
git init
git add .
git commit -m "Initial: measurement extractor web app"
# then create a GitHub repo and:
git branch -M main
git remote add origin git@github.com:<you>/measurement-extractor.git
git push -u origin main
```

## 3. Create the Railway service

1. https://railway.app → New Project → Deploy from GitHub.
2. Pick the repo. Railway auto-detects `Procfile` and builds.
3. Add a persistent volume: Service → **Volumes** → New Volume, mount path `/data`.
4. Set these environment variables in Railway (Service → Variables):

| Var | Value |
|-----|-------|
| `APP_PASSWORD` | the team password (anything strong) |
| `APP_SECRET_KEY` | a random string — `openssl rand -hex 32` |
| `APP_URL` | your final HTTPS URL, e.g. `https://measure.yourdomain.com` |
| `JOBS_DIR` | `/data/web_jobs` (uses the volume) |
| `GEMINI_API_KEY` | your Gemini key |
| `RESEND_API_KEY` | your Resend key |
| `RESEND_FROM` | the verified sending address, e.g. `reports@yourdomain.com` |

5. Deploy — first build takes 2–4 minutes.

## 4. Attach your custom domain

1. Railway → Service → **Settings → Networking → Custom domain** → add
   `measure.yourdomain.com` (or whatever subdomain you want).
2. Railway gives you a `CNAME` target (e.g. `xxx.up.railway.app`).
3. In your domain registrar, add a `CNAME` record:
   - Host: `measure`
   - Value: the Railway `CNAME` target
4. Wait for DNS + HTTPS provisioning (usually < 5 min).
5. Visit `https://measure.yourdomain.com` — you should see the password page.

## 5. Resend setup

1. https://resend.com → Domains → add `yourdomain.com` → set the DNS records
   (SPF / DKIM / DMARC / MX if needed). Resend will verify within minutes.
2. API Keys → create one with "Send emails" permission → set as `RESEND_API_KEY`.
3. `RESEND_FROM` must match the verified domain, e.g. `reports@yourdomain.com`
   or `Measurement Bot <reports@yourdomain.com>`.

## 6. Google Drive OAuth (optional — for the "Browse Google Drive" button)

The app reuses `~/.lumi/credentials.json` if it exists. On Railway the home
directory is ephemeral, so upload those OAuth files once you have a volume:

1. In Google Cloud Console → your OAuth 2.0 Client → Authorized redirect URIs,
   add `https://measure.yourdomain.com/api/drive/callback`.
2. Place `credentials.json` and (optionally) `token.json` at
   `/data/.lumi/credentials.json`, then set env var
   `HOME=/data` so the app finds them under `~/.lumi/`.

If you skip this, the Drive button returns a clear error and local upload still works.

## 7. Recipient list

Edit `recipients.json` in the repo — each entry is either a string or
`{"name": "...", "email": "..."}`. Commit + push; Railway redeploys automatically.

```json
[
  { "name": "Sasha (Lumi)",          "email": "sasha@yourdomain.com" },
  { "name": "Ops Intake (Procore)",  "email": "ingest@procore.yourdomain.com" },
  { "name": "Estimating Team",       "email": "estimators@yourdomain.com" }
]
```

The third line shows how to deliver to "other software" — many SaaS tools
(Procore, Buildertrend, Jobber, etc.) give you a dedicated inbox email for
automated uploads.

## 8. Smoke test

```bash
curl -s https://measure.yourdomain.com/healthz   # → ok
```

Then sign in, upload a PDF, wait for extraction, hit **Send report** with one
of the saved recipients picked. Check the recipient's inbox; the attachment
filename will be `<original>.report.pdf`.

## Troubleshooting

- **401 on every API call after deploy** — you forgot to sign in from the
  browser first; a valid session cookie is required.
- **Email returns 502 "Resend error"** — usually the From address isn't on a
  verified domain, or the key is wrong.
- **Drive picker says "credentials not found"** — expected on Railway until
  you follow step 6.
- **Job disappears after redeploy** — you skipped the volume in step 3.
- **Uploads > 200 MB** — bump `MAX_CONTENT_LENGTH` in `app.py` and restart.
