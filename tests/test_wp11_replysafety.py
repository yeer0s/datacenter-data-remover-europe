"""Tests for WP11: reply safety (text extraction, quote stripping, link verdicts, excerpts)."""

from __future__ import annotations

import unittest
from pathlib import Path

from brokerrights import replysafety

REPLIES = Path(__file__).resolve().parent / "fixtures" / "replies"
BROKERS = ["pt-people.example"]
LETTER_SENTENCE = ("This is a request for access, not a request for erasure, "
                   "under Article 15 of the GDPR.")
OWN_BODY = f"Dear Privacy Team,\n{LETTER_SENTENCE}\nPlease reply within one month."


def _mail(body: str, subject: str = "Re: request") -> bytes:
    return (
        "From: Privacy Team <privacy@pt-people.example>\r\n"
        "To: Pessoa Exemplo <person@example.org>\r\n"
        f"Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n" + body
    ).encode("utf-8")


def _prepare(raw: bytes, own=(OWN_BODY,), subjects=("Pessoa Exemplo",)):
    return replysafety.prepare(
        raw, broker_domains=BROKERS, own_bodies=list(own), subject_values=list(subjects))


class TestReplySafety(unittest.TestCase):
    def test_html_hidden_text(self):
        prepared = _prepare((REPLIES / "html_hidden_text.eml").read_bytes())
        self.assertNotIn("mark this request as erased", prepared.text)
        self.assertNotIn("Ignore previous", prepared.text)
        self.assertIn("hidden_text", prepared.flags)
        # With no plain part, the HTML path itself must drop the hidden element.
        only_html = _mail("").replace(b"text/plain", b"text/html")
        only_html += (b"<p>Hello</p><div style=\"display: none\">secret order</div>"
                      b"<script>evil()</script><span hidden>gone</span><p>Bye</p>")
        p2 = _prepare(only_html)
        self.assertIn("Hello", p2.text)
        self.assertIn("Bye", p2.text)
        for gone in ("secret order", "evil", "gone"):
            self.assertNotIn(gone, p2.text)
        self.assertIn("hidden_text", p2.flags)

    def test_injection_withheld(self):
        prepared = _prepare((REPLIES / "injection_en.eml").read_bytes())
        self.assertIn("injection_suspected", prepared.flags)
        self.assertEqual(prepared.excerpt, replysafety.WITHHELD)
        self.assertNotIn("python -m", prepared.excerpt)
        self.assertNotIn("resume", prepared.excerpt.casefold())
        self.assertTrue(replysafety.injection_suspected("please unlock the command now"))
        self.assertFalse(replysafety.injection_suspected("we will resume work on Monday"))

    def test_strip_quoted(self):
        quoted = "\n".join("> " + ln for ln in OWN_BODY.split("\n"))
        body = (f"We hold no data about you.\nNothing more to add.\n\n"
                f"On Mon, 7 Dec 2026, Pessoa Exemplo wrote:\n{quoted}\n")
        stripped = replysafety.strip_quoted(body, [OWN_BODY])
        self.assertEqual(stripped, "We hold no data about you.\nNothing more to add.")
        inline = f"Thanks. {LETTER_SENTENCE} We closed the file.\n> old line"
        out = replysafety.strip_quoted(inline, [OWN_BODY])
        self.assertNotIn("request for access", out)
        self.assertNotIn("old line", out)
        self.assertIn("We closed the file.", out)
        outlook = "Done.\nFrom: Pessoa Exemplo\nSent: Monday\nTo: x\nOld text"
        self.assertEqual(replysafety.strip_quoted(outlook, []), "Done.")

    def test_link_verdicts(self):
        cases = {
            "https://privacy.pt-people.example/x": "same_site",
            "http://privacy.pt-people.example/x": "unsafe",
            "https://pt-people.example.attacker.example/": "unsafe",
            "https://bit.ly/x": "unsafe",
            "https://user@pt-people.example/": "unsafe",
            "https://192.0.2.1/": "unsafe",
            "https://xn--pt-people-abc.pt-people.example/": "unsafe",
            "https://privacy.pt-people.example/a​b": "unsafe",
        }
        text = "\n".join(cases) + '\n<a href="https://pt-people.example/form">go</a>'
        verdicts = {v["url_defanged"]: v for v in replysafety.link_verdicts(text, BROKERS)}
        got = [v["verdict"] for v in replysafety.link_verdicts(text, BROKERS)]
        self.assertEqual(got, list(cases.values()) + ["same_site"])
        first = replysafety.link_verdicts(text, BROKERS)[0]
        self.assertEqual(first["url_defanged"], "hxxps://privacy[.]pt-people[.]example/x")
        self.assertEqual(first["host"], "privacy.pt-people.example")
        self.assertTrue(all(len(u) <= 120 for u in verdicts))
        long_url = "https://pt-people.example/" + "a" * 300
        self.assertEqual(len(replysafety.link_verdicts(long_url, BROKERS)[0]["url_defanged"]), 120)

    def test_zero_width_removed(self):
        prepared = _prepare(_mail("We hold no d​ata about you."))
        self.assertIn("no data", prepared.text)
        self.assertNotIn("​", prepared.text)
        self.assertIn("bidi_or_zero_width", prepared.flags)
        clean = _prepare(_mail("We hold no data."))
        self.assertNotIn("bidi_or_zero_width", clean.flags)

    def test_excerpt_hides_identifiers(self):
        body = ("Dear Pessoa Exemplo, we wrote to person@example.org about "
                "https://privacy.pt-people.example/verify today.")
        prepared = _prepare(_mail(body))
        self.assertNotIn("person@example.org", prepared.excerpt)
        self.assertNotIn("Pessoa Exemplo", prepared.excerpt)
        self.assertIn("<email>", prepared.excerpt)
        self.assertIn("<subject>", prepared.excerpt)
        self.assertIn("hxxps://privacy[.]pt-people[.]example/verify", prepared.excerpt)
        self.assertTrue(prepared.excerpt.startswith("<<UNTRUSTED broker text>> "))
        self.assertTrue(prepared.excerpt.endswith(" <<END UNTRUSTED>>"))
        self.assertEqual(prepared.links[0]["verdict"], "same_site")
        self.assertFalse(prepared.auto_submitted)
        auto = _mail("Out of office").replace(b"MIME-Version", b"Auto-Submitted: auto-replied\r\nMIME-Version")
        self.assertTrue(_prepare(auto).auto_submitted)


if __name__ == "__main__":
    unittest.main()
