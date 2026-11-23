"""notify_email.py against a fake SMTP server: nothing here touches the network or a real credential.

  python3 -m unittest discover -s tests -v
"""
import json
import os
import smtplib
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notify_email  # noqa: E402

SECRET = "SG.not-a-real-key"
CREDS = f"""SENDGRID_SMTP_HOST: smtp.sendgrid.net
SENDGRID_SMTP_PORT: 587
SENDGRID_SMTP_USERNAME: apikey
SENDGRID_SMTP_PASSWORD: {SECRET}
SENDGRID_FROM_NAME: GEM OPM
SENDGRID_FROM_EMAIL: opm@example.org
"""


class FakeSmtp:
    """Records what a connection does; `fail_hosts` refuse to connect."""
    log = []
    fail_hosts = set()

    def __init__(self, host, port, timeout=0):
        if host in FakeSmtp.fail_hosts:
            raise OSError("connection refused")
        self.host, self.port, self.steps, self.sent = host, port, [], None
        FakeSmtp.log.append(self)

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def ehlo(self): self.steps.append("ehlo")
    def has_extn(self, name): return False
    def starttls(self): self.steps.append("starttls")
    def login(self, user, password): self.steps.append(("login", user, password))
    def send_message(self, msg): self.sent = msg


class NotifyEmailTests(unittest.TestCase):
    def setUp(self):
        FakeSmtp.log, FakeSmtp.fail_hosts = [], set()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.creds = os.path.join(self.tmp.name, "creds")
        with open(self.creds, "w") as f:
            f.write(CREDS)
        self.env = {"NOTIFY_EMAIL": "a@example.org, b@example.org", "SENDGRID_CREDENTIALS_FILE": self.creds}

    def send(self, env=None):
        return notify_email.send("Upload failed", "Details here", env or self.env, FakeSmtp)

    def test_sends_through_sendgrid_with_tls_and_login_and_the_sendgrid_sender(self):
        sent, how = self.send()
        self.assertEqual((sent, how), (True, "SendGrid"))
        conn = FakeSmtp.log[0]
        self.assertEqual((conn.host, conn.port), ("smtp.sendgrid.net", 587))
        self.assertLess(conn.steps.index("starttls"), conn.steps.index(("login", "apikey", SECRET)))   # TLS first
        self.assertEqual(conn.sent["To"], "a@example.org, b@example.org")
        self.assertEqual(conn.sent["Subject"], "[REF pipeline] Upload failed")
        self.assertIn("opm@example.org", conn.sent["From"])

    def test_falls_back_to_the_relay_when_sendgrid_is_down_and_says_so(self):
        FakeSmtp.fail_hosts = {"smtp.sendgrid.net"}
        sent, how = self.send()
        self.assertTrue(sent)
        self.assertIn("relay mail.spc.int", how)
        self.assertIn("SendGrid failed", how)
        relay = FakeSmtp.log[-1]
        self.assertEqual(relay.sent["From"], "opm@spc.int")           # the relay has no SendGrid sender
        self.assertFalse([s for s in relay.steps if isinstance(s, tuple)])   # and never sees the key

    def test_uses_the_relay_alone_when_no_credentials_are_configured(self):
        env = {"NOTIFY_EMAIL": "a@example.org"}
        sent, how = self.send(env)
        self.assertEqual((sent, how), (True, "relay mail.spc.int"))
        self.assertEqual(len(FakeSmtp.log), 1)

    def test_reports_failure_without_raising_when_nothing_works(self):
        FakeSmtp.fail_hosts = {"smtp.sendgrid.net", "mail.spc.int"}
        sent, how = self.send()
        self.assertFalse(sent)
        self.assertIn("relay mail.spc.int failed", how)

    def test_sends_nothing_without_recipients(self):
        sent, how = self.send({"SENDGRID_CREDENTIALS_FILE": self.creds})
        self.assertEqual((sent, how, FakeSmtp.log), (False, "NOTIFY_EMAIL is not set", []))

    def test_the_key_never_appears_in_what_is_reported(self):
        FakeSmtp.fail_hosts = {"smtp.sendgrid.net", "mail.spc.int"}
        _, how = self.send()
        self.assertNotIn(SECRET, how)

    def test_a_credentials_file_without_a_password_is_treated_as_not_configured(self):
        with open(self.creds, "w") as f:
            f.write("SENDGRID_FROM_EMAIL: opm@example.org\n")
        sent, how = self.send()
        self.assertEqual((sent, how), (True, "relay mail.spc.int"))

    def test_a_missing_credentials_file_falls_back_quietly(self):
        env = dict(self.env, SENDGRID_CREDENTIALS_FILE=os.path.join(self.tmp.name, "nope"))
        sent, how = self.send(env)
        self.assertEqual((sent, how), (True, "relay mail.spc.int"))


TEAMS_URL = "https://example.invalid/workflows/abc/triggers/manual/paths/invoke?sig=NOT-A-REAL-SIG"


class FakeResponse:
    def __init__(self, status): self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): return False


class FakeOpener:
    """Stands in for urllib.request.urlopen: records the request, answers `status` or raises `error`."""
    def __init__(self, status=202, error=None): self.status, self.error, self.requests = status, error, []
    def __call__(self, req, timeout=0):
        self.requests.append(req)
        if self.error: raise self.error
        return FakeResponse(self.status)


class NotifyTeamsTests(unittest.TestCase):
    ENV = {"TEAMS_WEBHOOK_URL": TEAMS_URL}

    def test_posts_an_adaptive_card_with_the_subject_and_body(self):
        op = FakeOpener()
        sent, how = notify_email.send_teams("Upload failed", "line1\nline2", self.ENV, op)
        self.assertEqual((sent, how), (True, "Teams (HTTP 202)"))
        req = op.requests[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Content-type"), "application/json")
        card = json.loads(req.data)["attachments"][0]["content"]
        self.assertEqual((card["type"], card["version"]), ("AdaptiveCard", "1.4"))
        self.assertEqual(card["body"][0]["text"], "[REF pipeline] Upload failed")
        self.assertEqual(card["body"][1]["text"], "line1\n\nline2")

    def test_does_nothing_when_no_url_is_set(self):
        op = FakeOpener()
        self.assertEqual(notify_email.send_teams("s", "b", {}, op), (False, "TEAMS_WEBHOOK_URL is not set"))
        self.assertEqual(op.requests, [])

    def test_refuses_a_url_that_is_not_https(self):
        op = FakeOpener()
        sent, _ = notify_email.send_teams("s", "b", {"TEAMS_WEBHOOK_URL": "http://example.invalid/x"}, op)
        self.assertFalse(sent)
        self.assertEqual(op.requests, [])

    def test_a_failure_is_reported_without_raising_and_without_the_url(self):
        for err in (urllib.error.URLError(f"cannot reach {TEAMS_URL}"),
                    urllib.error.HTTPError(TEAMS_URL, 403, "no", {}, None), OSError(TEAMS_URL)):
            sent, how = notify_email.send_teams("s", "b", self.ENV, FakeOpener(error=err))
            self.assertFalse(sent)
            self.assertNotIn("NOT-A-REAL-SIG", how)
            self.assertNotIn("example.invalid", how)

    def test_a_non_2xx_answer_counts_as_not_sent(self):
        sent, how = notify_email.send_teams("s", "b", self.ENV, FakeOpener(status=500))
        self.assertEqual((sent, how), (False, "Teams (HTTP 500)"))

    def test_the_url_is_never_in_the_result_of_a_good_post(self):
        _, how = notify_email.send_teams("s", "b", self.ENV, FakeOpener())
        self.assertNotIn("NOT-A-REAL-SIG", how)


if __name__ == "__main__":
    unittest.main()
