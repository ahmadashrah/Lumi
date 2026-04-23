"""Flask web UI for the measurement extractor.

Wraps extract_gemini.py as a subprocess so the CLI and web paths stay in lockstep.
Each upload becomes a Job with its own working dir, log buffer, and subprocess.

Production config (all optional — set as env vars on Railway or local .env):
  APP_PASSWORD        Single shared password; omit to disable auth (dev only).
  APP_SECRET_KEY      Flask session secret (any random string).
  APP_URL             Public base URL, e.g. https://measure.yourdomain.com.
                      Used for Google Drive OAuth callback. Derived from the
                      request host if unset.
  JOBS_DIR            Where to persist jobs. Default: <base>/web_jobs.
                      On Railway, set to /data/web_jobs and mount a volume.
  RESEND_API_KEY      API key for https://resend.com — enables the Email button.
  RESEND_FROM         From address; must be on a verified Resend domain.
  RECIPIENTS_FILE     Path to JSON file with recipient list (default
                      recipients.json in project root).
"""
import io
import json
import os
import pathlib
import shlex
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from functools import wraps

from flask import (
    Flask, jsonify, request, send_file, render_template, abort, redirect,
    url_for, session, make_response,
)

BASE_DIR = pathlib.Path(__file__).parent.resolve()

# Jobs directory is overridable so Railway can mount persistent storage.
_jobs_env = os.environ.get("JOBS_DIR", "").strip()
JOBS_DIR = pathlib.Path(_jobs_env) if _jobs_env else (BASE_DIR / "web_jobs")
JOBS_DIR.mkdir(parents=True, exist_ok=True)

RECIPIENTS_FILE = pathlib.Path(
    os.environ.get("RECIPIENTS_FILE") or (BASE_DIR / "recipients.json")
)

# Google Drive config — reuse Lumi's OAuth client + cached token if present.
DRIVE_CONFIG_DIR = pathlib.Path.home() / ".lumi"
DRIVE_CREDENTIALS_FILE = DRIVE_CONFIG_DIR / "credentials.json"
DRIVE_TOKEN_FILE = DRIVE_CONFIG_DIR / "token.json"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
app.secret_key = os.environ.get("APP_SECRET_KEY") or os.urandom(32).hex()
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 200 MB uploads
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("APP_URL", "").startswith("https://"):
    app.config["SESSION_COOKIE_SECURE"] = True

drive_sessions: dict[str, dict] = {}
DRIVE_LOCK = threading.Lock()


# ─────────────────────────────────────────────
#  Password gate
# ─────────────────────────────────────────────

PUBLIC_PATHS = {"/login", "/logout", "/healthz", "/api/drive/callback"}


def _authed():
    return not APP_PASSWORD or session.get("auth") == APP_PASSWORD


@app.before_request
def _require_auth():
    if _authed():
        return None
    p = request.path
    if p in PUBLIC_PATHS or p.startswith("/static/"):
        return None
    if p.startswith("/api/"):
        return jsonify({"error": "Not authenticated"}), 401
    return redirect(url_for("login", next=request.path))


@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PASSWORD:
        return redirect(url_for("index"))
    err = ""
    if request.method == "POST":
        if request.form.get("password", "").strip() == APP_PASSWORD:
            session["auth"] = APP_PASSWORD
            session.permanent = True
            return redirect(request.args.get("next") or url_for("index"))
        err = "Incorrect password."
    return render_template("login.html", error=err)


@app.route("/logout")
def logout():
    session.pop("auth", None)
    return redirect(url_for("login"))


@app.route("/healthz")
def healthz():
    return "ok", 200


# ─────────────────────────────────────────────
#  Recipients config
# ─────────────────────────────────────────────

def _load_recipients():
    if RECIPIENTS_FILE.exists():
        try:
            raw = json.loads(RECIPIENTS_FILE.read_text())
            if isinstance(raw, list):
                # Support both ["a@b.com", ...] and [{"name":"...","email":"..."}, ...]
                out = []
                for r in raw:
                    if isinstance(r, str):
                        out.append({"name": r, "email": r})
                    elif isinstance(r, dict) and r.get("email"):
                        out.append({"name": r.get("name") or r["email"], "email": r["email"]})
                return out
        except Exception:
            pass
    return []


@app.route("/api/recipients")
def api_recipients():
    return jsonify({"recipients": _load_recipients()})


# ─────────────────────────────────────────────
#  Job state
# ─────────────────────────────────────────────

@dataclass
class Job:
    id: str
    pdf_name: str
    status: str = "queued"  # queued | running | done | error
    log: list = field(default_factory=list)
    result_json_path: str = ""
    result_summary_path: str = ""
    report_pdf_path: str = ""
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    proc: subprocess.Popen = None

    def to_public(self):
        return {
            "id": self.id,
            "pdf_name": self.pdf_name,
            "status": self.status,
            "log": self.log,
            "error": self.error,
            "has_json": bool(self.result_json_path and os.path.exists(self.result_json_path)),
            "has_summary": bool(self.result_summary_path and os.path.exists(self.result_summary_path)),
            "has_report": bool(self.report_pdf_path and os.path.exists(self.report_pdf_path)),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def _generate_room_pdf(job: Job, job_dir: pathlib.Path):
    """Call json_to_pdf.build_pdf to produce the per-room report."""
    try:
        import json_to_pdf
        out_pdf = job_dir / "report.pdf"
        json_to_pdf.build_pdf(pathlib.Path(job.result_json_path), out_pdf, all_views=False)
        job.report_pdf_path = str(out_pdf)
        job.log.append(f"[report] wrote {out_pdf.name}")
    except Exception as e:
        job.log.append(f"[report] failed: {e}")


def run_job(job: Job, pdf_path: pathlib.Path, job_dir: pathlib.Path, form):
    """Run extract_gemini.py as a subprocess and stream its stdout into job.log."""
    job.status = "running"
    job.started_at = time.time()

    out_json = job_dir / "result.json"
    out_md = job_dir / "result.md"
    job.result_json_path = str(out_json)
    job.result_summary_path = str(out_md)

    cmd = [
        sys.executable,
        str(BASE_DIR / "extract_gemini.py"),
        str(pdf_path),
        "--output", str(out_json),
        "--summary", str(out_md),
        "--effort", form.get("effort", "high"),
        "--dpi", str(form.get("dpi", "200")),
        "--hi-dpi", str(form.get("hi_dpi", "220")),
    ]
    if form.get("pages", "").strip():
        cmd += ["--pages", form["pages"].strip()]
    if form.get("no_critic"):
        cmd += ["--no-critic"]
    if form.get("no_recrop"):
        cmd += ["--no-recrop"]
    if form.get("instructions", "").strip():
        cmd += ["--instructions", form["instructions"].strip()]

    job.log.append(f"$ {' '.join(shlex.quote(c) for c in cmd)}")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        job.proc = proc
        for line in proc.stdout:
            job.log.append(line.rstrip("\n"))
        proc.wait()

        if proc.returncode != 0:
            tail = "\n".join(job.log[-12:]) if job.log else "(no output)"
            job.status = "error"
            job.error = f"extract_gemini.py exited with code {proc.returncode}\n\nLast output:\n{tail}"
        else:
            # Job text complete — now build the room PDF for email.
            if os.path.exists(job.result_json_path):
                _generate_room_pdf(job, job_dir)
            job.status = "done"
    except Exception as e:
        job.status = "error"
        job.error = str(e)
        job.log.append(f"[exception] {e}")
    finally:
        job.finished_at = time.time()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/analyze", methods=["POST"])
def analyze():
    if "pdf" not in request.files:
        return jsonify({"error": "No PDF uploaded (field name: 'pdf')"}), 400
    f = request.files["pdf"]
    if not f.filename:
        return jsonify({"error": "Empty filename"}), 400
    if not f.filename.lower().endswith(".pdf"):
        return jsonify({"error": "Only .pdf files are accepted"}), 400

    job_id = uuid.uuid4().hex[:12]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    safe_name = pathlib.Path(f.filename).name
    pdf_path = job_dir / safe_name
    f.save(str(pdf_path))

    form = {
        "effort": request.form.get("effort", "high"),
        "pages": request.form.get("pages", ""),
        "instructions": request.form.get("instructions", ""),
        "dpi": request.form.get("dpi", "200"),
        "hi_dpi": request.form.get("hi_dpi", "220"),
        "no_critic": request.form.get("no_critic") in ("1", "true", "on"),
        "no_recrop": request.form.get("no_recrop") in ("1", "true", "on"),
    }

    job = Job(id=job_id, pdf_name=safe_name)
    with JOBS_LOCK:
        JOBS[job_id] = job

    t = threading.Thread(target=run_job, args=(job, pdf_path, job_dir, form), daemon=True)
    t.start()

    return jsonify({"job_id": job_id}), 202


@app.route("/api/job/<job_id>")
def job_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        abort(404)
    since = int(request.args.get("since", 0))
    data = job.to_public()
    data["log"] = job.log[since:]
    data["log_total"] = len(job.log)
    return jsonify(data)


@app.route("/api/job/<job_id>/json")
def job_json(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job or not job.result_json_path or not os.path.exists(job.result_json_path):
        abort(404)
    with open(job.result_json_path, "r", encoding="utf-8") as f:
        return jsonify(json.load(f))


@app.route("/api/job/<job_id>/summary")
def job_summary(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job or not job.result_summary_path or not os.path.exists(job.result_summary_path):
        abort(404)
    return send_file(job.result_summary_path, mimetype="text/markdown; charset=utf-8")


@app.route("/api/job/<job_id>/download/<kind>")
def job_download(job_id, kind):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        abort(404)
    if kind == "json":
        path = job.result_json_path
        name = pathlib.Path(job.pdf_name).with_suffix(".measurements.json").name
    elif kind == "summary":
        path = job.result_summary_path
        name = pathlib.Path(job.pdf_name).with_suffix(".summary.md").name
    elif kind == "report":
        path = job.report_pdf_path
        name = pathlib.Path(job.pdf_name).with_suffix(".report.pdf").name
    else:
        abort(400)
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=name)


# ─────────────────────────────────────────────
#  Resend email
# ─────────────────────────────────────────────

def _send_via_resend(*, to, subject, html, attachment_path, attachment_name):
    """POST to Resend's API to send a single email with one PDF attachment.
    Returns (ok: bool, info: str)."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_addr = os.environ.get("RESEND_FROM", "").strip()
    if not api_key or not from_addr:
        return False, "Email is not configured on the server (RESEND_API_KEY / RESEND_FROM)."

    try:
        import base64
        import urllib.request
    except Exception as e:
        return False, f"Python stdlib unavailable: {e}"

    try:
        pdf_bytes = pathlib.Path(attachment_path).read_bytes()
    except Exception as e:
        return False, f"Could not read attachment: {e}"

    payload = {
        "from": from_addr,
        "to": to if isinstance(to, list) else [to],
        "subject": subject,
        "html": html,
        "attachments": [{
            "filename": attachment_name,
            "content": base64.b64encode(pdf_bytes).decode("ascii"),
        }],
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return True, data.get("id") or "sent"
    except Exception as e:
        try:
            err_body = e.read().decode("utf-8") if hasattr(e, "read") else ""
        except Exception:
            err_body = ""
        return False, f"Resend error: {e} {err_body}"


@app.route("/api/job/<job_id>/email", methods=["POST"])
def api_email_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Unknown job"}), 404
    if job.status != "done":
        return jsonify({"error": f"Job is not done (status: {job.status})"}), 409
    if not job.report_pdf_path or not os.path.exists(job.report_pdf_path):
        return jsonify({"error": "Report PDF has not been generated yet"}), 409

    data = request.get_json(silent=True) or {}
    raw_emails = data.get("to") or []
    if isinstance(raw_emails, str):
        raw_emails = [e.strip() for e in raw_emails.replace(";", ",").split(",") if e.strip()]
    emails = [e.strip() for e in raw_emails if e.strip()]
    if not emails:
        return jsonify({"error": "At least one recipient is required"}), 400

    note = (data.get("note") or "").strip()
    subject = (data.get("subject") or f"Measurement report — {job.pdf_name}").strip()

    totals_line = ""
    try:
        totals = json.loads(pathlib.Path(job.result_json_path).read_text()).get("document_totals", {})
        totals_line = (
            f"<p style='color:#555;margin:4px 0;'>"
            f"{totals.get('pages_processed','?')} pages • "
            f"{totals.get('total_measurements','?')} measurements</p>"
        )
    except Exception:
        pass

    html = f"""
<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:14px;color:#111;">
  <p>Hi,</p>
  <p>Attached is the measurement extraction report for <b>{job.pdf_name}</b>.</p>
  {totals_line}
  {('<p>'+note.replace(chr(10),'<br/>')+'</p>') if note else ''}
  <p style="color:#888;margin-top:24px;font-size:12px;">Sent automatically by the Measurement Extractor.</p>
</div>
"""
    ok, info = _send_via_resend(
        to=emails,
        subject=subject,
        html=html,
        attachment_path=job.report_pdf_path,
        attachment_name=pathlib.Path(job.pdf_name).with_suffix(".report.pdf").name,
    )
    if not ok:
        return jsonify({"error": info}), 502
    return jsonify({"ok": True, "id": info, "to": emails})


# ─────────────────────────────────────────────
#  Google Drive integration
# ─────────────────────────────────────────────

def _drive_redirect_uri():
    """Compute the OAuth callback URL. Prefer APP_URL env var; fall back to request host."""
    app_url = os.environ.get("APP_URL", "").rstrip("/")
    if app_url:
        return f"{app_url}/api/drive/callback"
    # Derived from current request — works locally and on proxied hosts.
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{scheme}://{host}/api/drive/callback"


def _get_drive_creds(session_id: str | None = None):
    """Return valid Google credentials from session or the cached token file."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError:
        return None

    with DRIVE_LOCK:
        if session_id and session_id in drive_sessions:
            creds = drive_sessions[session_id].get("creds")
            if creds and creds.valid:
                return creds

        if DRIVE_TOKEN_FILE.exists():
            try:
                creds = Credentials.from_authorized_user_file(str(DRIVE_TOKEN_FILE), DRIVE_SCOPES)
                if creds and creds.valid:
                    return creds
                if creds and creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                    with open(DRIVE_TOKEN_FILE, "w") as f:
                        f.write(creds.to_json())
                    return creds
            except Exception:
                return None
    return None


@app.route("/api/drive/auth")
def drive_auth():
    if not DRIVE_CREDENTIALS_FILE.exists():
        return jsonify({
            "error": f"Google Drive credentials not found at {DRIVE_CREDENTIALS_FILE}. "
                     "Place your OAuth client JSON there (same file Lumi uses).",
        }), 503

    session_id = request.args.get("session_id") or uuid.uuid4().hex[:8]
    creds = _get_drive_creds(session_id)
    if creds:
        with DRIVE_LOCK:
            drive_sessions[session_id] = {"status": "connected", "creds": creds}
        return jsonify({"status": "connected", "session_id": session_id})

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(str(DRIVE_CREDENTIALS_FILE), DRIVE_SCOPES)
        flow.redirect_uri = _drive_redirect_uri()
        auth_url, _ = flow.authorization_url(prompt="consent", state=session_id)
        with DRIVE_LOCK:
            drive_sessions[session_id] = {"status": "pending", "flow": flow}
        return jsonify({"auth_url": auth_url, "session_id": session_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/drive/callback")
def drive_callback():
    state = request.args.get("state")
    code = request.args.get("code")
    with DRIVE_LOCK:
        session = drive_sessions.get(state) if state else None
    if not session or "flow" not in session:
        return "Invalid session.", 400
    try:
        flow = session["flow"]
        flow.fetch_token(code=code)
        creds = flow.credentials
        DRIVE_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(DRIVE_TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
        with DRIVE_LOCK:
            drive_sessions[state] = {"status": "connected", "creds": creds}
        return """<html><body style="font-family:sans-serif;text-align:center;padding:40px;background:#0f1419;color:#e8ecef;">
<h2 style="color:#4f8cff;">Connected to Google Drive</h2>
<p>You can close this window.</p>
<script>if(window.opener){window.opener.postMessage('drive_connected','*');setTimeout(()=>window.close(),1200);}</script>
</body></html>"""
    except Exception as e:
        return f"<pre>Error: {e}</pre>", 500


@app.route("/api/drive/status")
def drive_status():
    session_id = request.args.get("session_id")
    creds = _get_drive_creds(session_id)
    if creds:
        return jsonify({"status": "connected"})
    with DRIVE_LOCK:
        s = drive_sessions.get(session_id or "", {})
    return jsonify({"status": s.get("status", "not_connected")})


@app.route("/api/drive/browse")
def drive_browse():
    session_id = request.args.get("session_id")
    folder_id = request.args.get("folder_id", "root")
    creds = _get_drive_creds(session_id)
    if not creds:
        return jsonify({"error": "Not connected to Google Drive"}), 401
    try:
        from googleapiclient.discovery import build
        service = build("drive", "v3", credentials=creds)

        folders = service.files().list(
            q=f"'{folder_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
            fields="files(id,name)",
            orderBy="name",
            pageSize=200,
        ).execute().get("files", [])

        files = service.files().list(
            q=f"'{folder_id}' in parents and mimeType='application/pdf' and trashed=false",
            fields="files(id,name,mimeType,size,modifiedTime)",
            orderBy="name",
            pageSize=200,
        ).execute().get("files", [])

        parent_id = None
        parent_name = None
        if folder_id != "root":
            try:
                info = service.files().get(fileId=folder_id, fields="id,name,parents").execute()
                parent_name = info.get("name")
                parents = info.get("parents") or []
                parent_id = parents[0] if parents else "root"
            except Exception:
                pass

        return jsonify({
            "folder_id": folder_id,
            "folder_name": parent_name,
            "parent_id": parent_id,
            "folders": folders,
            "files": files,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/drive/analyze", methods=["POST"])
def drive_analyze():
    data = request.json or {}
    session_id = data.get("session_id")
    file_id = data.get("file_id")
    file_name = data.get("file_name") or "drive.pdf"
    creds = _get_drive_creds(session_id)
    if not creds:
        return jsonify({"error": "Not connected to Google Drive"}), 401
    if not file_id:
        return jsonify({"error": "file_id is required"}), 400
    if not file_name.lower().endswith(".pdf"):
        file_name += ".pdf"

    job_id = uuid.uuid4().hex[:12]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    safe_name = pathlib.Path(file_name).name
    pdf_path = job_dir / safe_name

    try:
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaIoBaseDownload
        service = build("drive", "v3", credentials=creds)
        req = service.files().get_media(fileId=file_id)
        with io.FileIO(pdf_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, req)
            done = False
            while not done:
                _, done = downloader.next_chunk()
    except Exception as e:
        return jsonify({"error": f"Drive download failed: {e}"}), 500

    form = {
        "effort": data.get("effort", "high"),
        "pages": data.get("pages", ""),
        "instructions": data.get("instructions", ""),
        "dpi": str(data.get("dpi", "200")),
        "hi_dpi": str(data.get("hi_dpi", "220")),
        "no_critic": bool(data.get("no_critic")),
        "no_recrop": bool(data.get("no_recrop")),
    }

    job = Job(id=job_id, pdf_name=safe_name)
    with JOBS_LOCK:
        JOBS[job_id] = job
    job.log.append(f"[drive] downloaded {safe_name} from Google Drive")

    t = threading.Thread(target=run_job, args=(job, pdf_path, job_dir, form), daemon=True)
    t.start()
    return jsonify({"job_id": job_id}), 202


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    host = os.environ.get("HOST", "127.0.0.1")
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    print(f"Measurement Extractor web UI on http://{host}:{port}")
    if APP_PASSWORD:
        print("Password protection: ENABLED")
    else:
        print("Password protection: DISABLED (set APP_PASSWORD to enable)")
    app.run(host=host, port=port, debug=debug, threaded=True)
