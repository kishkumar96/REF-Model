#!/usr/bin/env python3
"""Send one email for the REF watcher, the same way forecast_watchdog.py does, so a failed upload can still
be reported when the Pacific Disaster API (which the old mailer route used) is the thing that is down.

  notify_email.py "<subject>" "<body>"        exit 0 if sent, 1 if not (the reason is printed)

Settings (environment, normally from .env):
  NOTIFY_EMAIL                comma-separated recipients; nothing is sent without it
  SENDGRID_CREDENTIALS_FILE   path to the SendGrid "KEY: value" file the watchdog already uses (read in
                              place: the key is never copied into this repo, .env or a log)
  SMTP_HOST / SMTP_PORT / ALERT_FROM   the unauthenticated relay used if SendGrid is not configured or
                              fails (defaults mail.spc.int, 25, opm@spc.int)

Order: SendGrid (authenticated, TLS required) first, then the relay.
"""
import os
import re
import smtplib
import socket
import sys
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


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    sent, how = send(argv[1], argv[2])
    print(f"email '{argv[1]}': {'sent via ' if sent else 'NOT sent: '}{how}")
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
