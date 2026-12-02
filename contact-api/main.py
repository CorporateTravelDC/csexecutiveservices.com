"""
CS Executive Services — Contact Form API
POST /api/contact → email notification → JSON response.
Runs on port 8002; nginx proxy_pass from /api/contact.
"""
import hashlib, os, smtplib, subprocess, sys, tempfile, time, logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr, formatdate, make_msgid
from datetime import datetime, timezone
from pathlib import Path
from fastapi import BackgroundTasks, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("contact-api")

_APP_DIR = Path(__file__).resolve().parent
_SELF_MANIFEST_KEY = "contact-api/main.py"


def _verify_self() -> None:
    """Signed-manifest integrity self-check, run before the app object even
    exists. See security/ + scripts/verify-manifest.sh at this repo's root,
    and ctdi-dispatch-internal's docs/COMPLIANCE_SECURITY.md "Signed
    Manifest Integrity" for the full design this mirrors. This service does
    real, credentialed SMTP relay through ProtonMail Bridge on a
    public-facing endpoint (POST /api/contact) -- the same "public trigger +
    real side effect" pattern that made the honeypot's fail2ban actions
    worth protecting the same way.

    Doesn't shell out to scripts/verify-manifest.sh -- that script assumes
    the manifest's path key matches the file's cwd-relative on-disk
    location, but main.py is deliberately flattened to /app/main.py here
    (not /app/contact-api/main.py): "contact-api" has a hyphen and can't be
    a Python package name for uvicorn's "main:app" target. Does the same two
    checks directly instead: GPG-verify MANIFEST.sha256's signature against
    the baked-in public key, then compare this file's own hash against its
    "contact-api/main.py" entry in that manifest.
    """
    manifest = _APP_DIR / "MANIFEST.sha256"
    signature = _APP_DIR / "MANIFEST.sha256.asc"
    pubkey = _APP_DIR / "trusted-signing-key.pub.asc"
    for f in (manifest, signature, pubkey):
        if not f.exists():
            print(f"contact-api: INTEGRITY CHECK FAILED -- missing {f}", file=sys.stderr)
            sys.exit(1)

    with tempfile.TemporaryDirectory() as gnupghome:
        os.chmod(gnupghome, 0o700)
        env = {**os.environ, "GNUPGHOME": gnupghome}
        subprocess.run(["gpg", "--quiet", "--import", str(pubkey)],
                        env=env, capture_output=True)
        verify = subprocess.run(
            ["gpg", "--quiet", "--verify", str(signature), str(manifest)],
            env=env, capture_output=True, text=True,
        )
        if verify.returncode != 0:
            print(f"contact-api: INTEGRITY CHECK FAILED -- signature invalid: {verify.stderr.strip()}",
                  file=sys.stderr)
            sys.exit(1)

    expected_hash = None
    for line in manifest.read_text().splitlines():
        h, _, path = line.partition("  ")
        if path == _SELF_MANIFEST_KEY:
            expected_hash = h
            break
    if expected_hash is None:
        print(f"contact-api: INTEGRITY CHECK FAILED -- {_SELF_MANIFEST_KEY} not in signed manifest",
              file=sys.stderr)
        sys.exit(1)

    actual_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if actual_hash != expected_hash:
        print(f"contact-api: INTEGRITY CHECK FAILED -- main.py hash mismatch "
              f"(expected {expected_hash}, got {actual_hash})", file=sys.stderr)
        sys.exit(1)


_verify_self()

app = FastAPI(title="csexec-contact", docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://www.csexecutiveservices.com",
        "https://csexecutiveservices.com",
    ],
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

SMTP_HOST   = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT   = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER   = os.getenv("SMTP_USER", "")
SMTP_PASS   = os.getenv("SMTP_PASS", "")
NOTIFY_TO   = os.getenv("NOTIFY_TO", "reservations@csexecutiveservices.com")
NOTIFY_FROM = os.getenv("NOTIFY_FROM", SMTP_USER)
# 2026-12-02 (operator: "I'm not getting responses when I reply"): the enquiry used to arrive From the same
# mailbox it was sent To (NOTIFY_FROM == NOTIFY_TO), and a mail client answers its own message to the original
# recipient -- the firm's own inbox -- not to Reply-To, so replies never reached the client. FORM_FROM is a
# separate sending identity on the same account (default webmaster@, a published address) so Reply goes to the
# client; if the relay refuses it, the send falls back to NOTIFY_FROM, so it never sends less than before.
FORM_FROM   = os.getenv("FORM_FROM", "webmaster@csexecutiveservices.com")


class ContactRequest(BaseModel):
    name:      str
    email:     str
    phone:     str = ""
    service:   str = ""
    message:   str
    preferred: str = ""


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "csexec-contact"}


def _one_line(v: str) -> str:
    """Header values come from the public form: no CR/LF (header injection), bounded length."""
    return " ".join(str(v).split())[:200]


def _send_enquiry(subject: str, body: str, name: str, email: str) -> None:
    subject, name, email = _one_line(subject), _one_line(name), _one_line(email)
    if not (SMTP_USER and SMTP_PASS):
        log.warning("SMTP not configured — submission logged only")
        return
    senders = [FORM_FROM] + ([NOTIFY_FROM] if NOTIFY_FROM and NOTIFY_FROM != FORM_FROM else [])
    for attempt in range(3):
        for sender in senders:
            msg = MIMEMultipart()
            msg["From"]       = formataddr((f"{name} via csexecutiveservices.com", sender))
            msg["To"]         = NOTIFY_TO
            msg["Subject"]    = subject
            msg["Reply-To"]   = formataddr((name, email))
            msg["Date"]       = formatdate(localtime=False)
            msg["Message-ID"] = make_msgid(domain="csexecutiveservices.com")
            msg.attach(MIMEText(body, "plain"))
            try:
                with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as srv:
                    srv.ehlo()
                    srv.starttls()
                    srv.login(SMTP_USER, SMTP_PASS)
                    srv.sendmail(sender, [NOTIFY_TO], msg.as_string())
                log.info("Notification sent to %s (from %s)", NOTIFY_TO, sender)
                return
            except smtplib.SMTPSenderRefused as e:
                log.error("SMTP refused sender %s (%s); trying the next sender", sender, e.smtp_code)
            except Exception as e:
                log.error("SMTP error on attempt %d (submission still logged): %s", attempt + 1, e)
                break
        time.sleep(10 * (attempt + 1))
    log.error("Notification NOT sent after 3 attempts: %s", subject)


@app.post("/api/contact")
async def contact(req: ContactRequest, background: BackgroundTasks):
    log.info("Contact form submission — name=%s email=%s service=%s",
             req.name, req.email, req.service)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = f"[CS Executive Services] New enquiry from {req.name}"
    body = (
        f"New contact form submission — {ts}\n\n"
        f"Name:      {req.name}\n"
        f"Email:     {req.email}\n"
        f"Phone:     {req.phone or '(not provided)'}\n"
        f"Service:   {req.service or '(not specified)'}\n"
        f"Reply via: {req.preferred or '(not specified)'}\n\n"
        f"Message:\n{req.message}\n"
        f"---\nSubmitted via csexecutiveservices.com"
    )

    # 2026-12-02: the mail goes out AFTER the response. Sent inline, the Bridge round trip (STARTTLS, login,
    # DATA relayed on to Proton) could pass the Cloudflare Worker's 3 s timeout, so the visitor saw "The Online
    # Enquiry Service Is Temporarily Unavailable" while the enquiry was in fact delivered.
    background.add_task(_send_enquiry, subject, body, req.name, req.email)
    return {
        "status": "received",
        "message": (
            "Your enquiry has been received and will be attended to in confidence. "
            "A member of the firm will be in contact by your preferred means "
            "at the earliest suitable moment."
        ),
    }
