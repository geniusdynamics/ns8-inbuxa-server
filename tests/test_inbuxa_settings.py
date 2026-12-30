import unittest

from inbuxa_settings import enabled_ports, merge, origin_ok, validate


def settings(*updates):
    return merge({"host": "mail.example.org", "hostname": "mail.example.org",
                  "mail_domain": "example.org"}, *updates)


class SettingsTest(unittest.TestCase):
    def test_partial_changes_dont_replace_unrelated_values_or_copy_secret_fields(self):
        original = settings({"features": {"imap": True}, "smarthost": {"mode": "manual"}})
        updated = merge(original, {"features": {"smtp": True}, "webmail_client_secret": "fixture",
                                   "smarthost": {"port": 465, "password": "fixture"}})
        self.assertTrue(updated["features"]["imap"])
        self.assertEqual(updated["smarthost"]["mode"], "manual")
        self.assertNotIn("password", updated["smarthost"])
        self.assertNotIn("webmail_client_secret", updated)
        self.assertFalse(original["features"]["smtp"])

    def test_ports_only_apply_to_enabled_listeners_and_zero_disables_one(self):
        config = settings({"features": {"submission": True}, "mail_ports": {"submissions": 0}})
        self.assertEqual(enabled_ports(config), {"submission": 587})
        self.assertEqual(validate(config), [])

    def test_duplicate_and_reserved_ports_report_fields(self):
        config = settings({"features": {"smtp": True, "imap": True, "sieve": True},
                           "mail_ports": {"smtp": 25, "imaps": 25, "sieve": 8082}})
        errors = {(item["parameter"], item["error"]) for item in validate(config, [8081, 8082])}
        self.assertEqual(errors, {("mail_ports.smtp", "duplicate_port"),
                                  ("mail_ports.imaps", "duplicate_port"),
                                  ("mail_ports.sieve", "invalid_port")})

    def test_relay_requires_an_enabled_port_25(self):
        config = settings({"features": {"cluster_relay": True}})
        self.assertEqual(validate(config)[0]["error"], "relay_requires_port_25")
        self.assertEqual(validate(merge(config, {"features": {"smtp": True}})), [])

    def test_origin_rejects_paths_credentials_and_empty_port(self):
        self.assertTrue(origin_ok("https://webmail.example.org:8443"))
        for origin in ("https://webmail.example.org/", "https://user@example.org",
                       "https://example.org:", "http://webmail.example.org"):
            with self.subTest(origin=origin):
                self.assertFalse(origin_ok(origin))

    def test_authenticated_smarthost_requires_tls(self):
        config = settings({"smarthost": {"mode": "manual", "host": "smtp.example.org",
                                        "username": "fixture", "tls": "none"}})
        self.assertEqual(validate(config)[0]["error"], "relay_credentials_require_tls")
