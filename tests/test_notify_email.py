"""notify_email.py against a fake SMTP server: nothing here touches the network or a real credential.

  python3 -m unittest discover -s tests -v
"""
import os
import smtplib
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
