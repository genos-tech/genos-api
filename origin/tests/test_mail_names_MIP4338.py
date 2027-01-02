"""`mail_names.without_link`: names a notice email prints (MIP-4338). The rule for web addresses is
covered through the support cut-off email (`test_operator_cutoff_notify.AppNameInCopyTests`)."""

from django.test import SimpleTestCase

from origin.services.mail_names import without_link


class WriteOrCallTests(SimpleTestCase):
    def test_mail_and_phone_words_are_not_left_as_links(self):
        for name, written in (
            ("mailto:help@intranet", "mailto[:]help@intranet"),
            ("Call TEL:+1-555-0100 now", "Call TEL[:]+1-555-0100 now"),
            ("(tel:0120)", "(tel[:]0120)"),
            ("mailto:a@example.com", "mailto[:]a@example[.]com"),
        ):
            with self.subTest(name=name):
                self.assertEqual(without_link(name), written)

    def test_ordinary_names_are_left_as_they_are(self):
        for name in ("Hotel: Tokyo", "Intel:lab", "tel: ask Ben", "Claude", "Helper 2.1"):
            with self.subTest(name=name):
                self.assertEqual(without_link(name), name)
