#!/usr/bin/env python3
"""Send one email for the REF watcher, the same way forecast_watchdog.py does, so a failed upload can still
be reported when the Pacific Disaster API (which the old mailer route used) is the thing that is down.

  notify_email.py "<subject>" "<body>" ["<chat text>" ["<icon>" ["<chat title>"]]]
                                              exit 0 if sent, 1 if not (the reason is printed)
  The email gets the full body. Teams gets <chat text> instead when given (a shorter message without
  paths or log lines, since a chat has more readers) and <icon> in front of the title. The Teams title is
  <chat title> when given (written for the chat's readers), else "[REF pipeline] <subject>".

Settings (environment, normally from .env):
  NOTIFY_EMAIL                comma-separated recipients; nothing is sent without it
  SENDGRID_CREDENTIALS_FILE   path to the SendGrid "KEY: value" file the watchdog already uses (read in
                              place: the key is never copied into this repo, .env or a log)
  SMTP_HOST / SMTP_PORT / ALERT_FROM   the unauthenticated relay used if SendGrid is not configured or
                              fails (defaults mail.spc.int, 25, opm@spc.int)
  TEAMS_WEBHOOK_URL           optional: also post to Teams (a Workflows "webhook alerts" URL). The URL is a
                              secret: it is never printed or logged here.

Order: SendGrid (authenticated, TLS required) first, then the relay. Teams is posted in addition, not instead.
"""
import os
import re
import smtplib
import socket
import json
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr

SG_KEYS = ("SENDGRID_SMTP_HOST", "SENDGRID_SMTP_PORT", "SENDGRID_SMTP_USERNAME", "SENDGRID_SMTP_PASSWORD",
           "SENDGRID_FROM_NAME", "SENDGRID_FROM_EMAIL", "SENDGRID_REPLY_TO")


def load_sendgrid(env):
    """SENDGRID_* settings from the credentials file (or the environment); {} when not configured."""
    sg = {}
    path = env.get("SENDGRID_CREDENTIALS_FILE", "")
    if path and os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                m = re.match(r"\s*(SENDGRID_[A-Z_]+)\s*[:=]\s*(.*)", line)
                if m:
                    sg[m.group(1)] = m.group(2).strip().strip("\"'")
    for key in SG_KEYS:
        if env.get(key):
            sg[key] = env[key]
    return sg if sg.get("SENDGRID_SMTP_PASSWORD") and sg.get("SENDGRID_FROM_EMAIL") else {}


def recipients(env):
    return [a.strip() for a in env.get("NOTIFY_EMAIL", "").split(",") if a.strip()]


def build_message(subject, body, to, sg, env):
    msg = EmailMessage()
    if sg:
        msg["From"] = formataddr((sg.get("SENDGRID_FROM_NAME", ""), sg["SENDGRID_FROM_EMAIL"]))
        if sg.get("SENDGRID_REPLY_TO"):
            msg["Reply-To"] = sg["SENDGRID_REPLY_TO"]
    else:
        msg["From"] = env.get("ALERT_FROM", "opm@spc.int")
    msg["To"] = ", ".join(to)
    msg["Subject"] = f"[REF pipeline] {subject}"
    msg.set_content(f"{body}\n\n--\nSent by the REF watcher on {socket.gethostname()}.")
    return msg


def send(subject, body, env=None, smtp_factory=smtplib.SMTP):
    """Returns (sent, how-or-why). Never raises for a mail problem and never puts a secret in the result."""
    env = os.environ if env is None else env
    to = recipients(env)
    if not to:
        return False, "NOTIFY_EMAIL is not set"
    sg = load_sendgrid(env)
    msg = build_message(subject, body, to, sg, env)
    failure = ""
    if sg:
        try:
            with smtp_factory(sg.get("SENDGRID_SMTP_HOST", "smtp.sendgrid.net"),
                              int(sg.get("SENDGRID_SMTP_PORT", "587")), timeout=60) as smtp:
                smtp.ehlo()
                smtp.starttls()           # required: the key is never sent unencrypted
                smtp.ehlo()
                smtp.login(sg.get("SENDGRID_SMTP_USERNAME", "apikey"), sg["SENDGRID_SMTP_PASSWORD"])
                smtp.send_message(msg)
            return True, "SendGrid"
        except (OSError, smtplib.SMTPException) as exc:
            failure = f"SendGrid failed ({type(exc).__name__})"
            msg.replace_header("From", env.get("ALERT_FROM", "opm@spc.int"))
            if "Reply-To" in msg:
                del msg["Reply-To"]
    host = env.get("SMTP_HOST", "mail.spc.int")
    try:
        with smtp_factory(host, int(env.get("SMTP_PORT", "25")), timeout=60) as smtp:
            smtp.ehlo()
            if smtp.has_extn("starttls"):
                try:
                    smtp.starttls()
                    smtp.ehlo()
                except smtplib.SMTPException:
                    pass
            smtp.send_message(msg)
        return True, f"relay {host}" + (f" after: {failure}" if failure else "")
    except (OSError, smtplib.SMTPException) as exc:
        return False, (failure + "; " if failure else "") + f"relay {host} failed ({type(exc).__name__})"


def send_teams(subject, body, env=None, opener=urllib.request.urlopen, icon="", card=None, title=""):
    """Post to Teams if TEAMS_WEBHOOK_URL is set. Returns (sent, how-or-why); never raises, never returns the URL.

    `card` is a ready-made Adaptive Card (the attachment's `content`, as ref_alert.py builds it); without one the
    title (or "[REF pipeline] <subject>") and body are posted as two text blocks."""
    env = os.environ if env is None else env
    url = env.get("TEAMS_WEBHOOK_URL", "").strip()
    if not url:
        return False, "TEAMS_WEBHOOK_URL is not set"
    if not url.startswith("https://"):
        return False, "TEAMS_WEBHOOK_URL must start with https://"
    heading = f"{icon + ' ' if icon else ''}{title or '[REF pipeline] ' + subject}"
    content = card or {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                       "type": "AdaptiveCard", "version": "1.4",
                       "body": [{"type": "TextBlock", "text": heading,
                                 "weight": "Bolder", "size": "Medium", "wrap": True},
                                {"type": "TextBlock", "text": body.replace("\n", "\n\n")[:20000], "wrap": True}]}
    # Where Teams cannot draw the card (phone and desktop pop-ups, the missed-activity email) it shows this text
    # instead of "Card - access it on https://go.skype.com/cards.unsupported"
    content = {"fallbackText": heading, **content}
    message = {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": content}]}
    req = urllib.request.Request(url, data=json.dumps(message).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with opener(req, timeout=30) as resp:
            status = resp.status
    except (urllib.error.URLError, OSError) as exc:
        return False, f"Teams failed ({getattr(exc, 'code', None) or type(exc).__name__})"   # exc text can echo the URL
    return (200 <= status < 300), f"Teams (HTTP {status})"


def main(argv):
    if not 3 <= len(argv) <= 6:
        print(__doc__)
        return 2
    subject, body = argv[1], argv[2]
    chat = (argv[3] if len(argv) > 3 else "") or body      # Teams text; the email always gets the full body
    icon = argv[4] if len(argv) > 4 else ""
    title = argv[5] if len(argv) > 5 else ""
    delivered = False
    if recipients(os.environ):
        sent, how = send(subject, body)
        print(f"email '{subject}': {'sent via ' if sent else 'NOT sent: '}{how}")
        delivered = delivered or sent
    if os.environ.get("TEAMS_WEBHOOK_URL", "").strip():
        sent, how = send_teams(subject, chat, icon=icon, title=title)
        print(f"teams '{subject}': {'sent via ' if sent else 'NOT sent: '}{how}")
        delivered = delivered or sent
    if not delivered and not recipients(os.environ) and not os.environ.get("TEAMS_WEBHOOK_URL", "").strip():
        print("NOT sent: neither NOTIFY_EMAIL nor TEAMS_WEBHOOK_URL is set")
    return 0 if delivered else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
