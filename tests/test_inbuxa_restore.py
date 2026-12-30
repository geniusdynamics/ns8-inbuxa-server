from contextlib import nullcontext
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from inbuxa_settings import merge


class RestoreTest(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "AGENT_STATE_DIR": state, "MODULE_ID": "inbuxa2", "NODE_ID": "1",
            "MODULE_UUID": "a", "TCP_PORT": "17000", "TCP_PORTS": "17000,17001",
        }))
        agent = Mock()
        self.enterContext(patch.dict("sys.modules", {"agent": agent}))
        import inbuxa_ns8
        self.ns8 = inbuxa_ns8
        self.enterContext(patch.object(inbuxa_ns8, "agent", agent))
        self.redis = Mock()
        agent.redis_connect.return_value = nullcontext(self.redis)
        self.redis.hgetall.side_effect = lambda key: {
            "cluster/module_uuid": {"inbuxa1": "a", "inbuxa2": "a", "postal1": "b"},
            "cluster/module_node": {"inbuxa1": "1", "inbuxa2": "1", "postal1": "1"},
            "module/inbuxa1/environment": {"IMAGE_URL": "ghcr.io/example/inbuxa:ci",
                                           "INBUXA_MAIL_PORTS": "25250"},
            "module/postal1/environment": {"IMAGE_URL": "ghcr.io/example/postal:ci",
                                           "POSTAL_SMTP_PORT": "25251"},
        }.get(key, {})
        self.redis.hget.return_value = "25250"
        agent.tasks.run.return_value = {"exit_code": 0, "output": [
            {"host": "mail.example.org", "instance": "inbuxa1"},
        ]}
        self.enterContext(patch.object(inbuxa_ns8, "systemctl", return_value=SimpleNamespace(returncode=1)))
        self.bound = self.enterContext(patch.object(inbuxa_ns8, "port_in_use", return_value=True))
        self.settings = merge({
            "host": "mail.example.org", "hostname": "mail.example.org", "mail_domain": "example.org",
            "features": {"smtp": True}, "mail_ports": {"smtp": 25250},
        })

    def test_replacement_ignores_only_the_confirmed_predecessor_during_preflight(self):
        source, ports = self.ns8.replacement_source({"replace": True, "environment": {"MODULE_UUID": "a"}})
        self.assertEqual((source, ports), ("inbuxa1", {25250}))
        self.assertEqual(self.ns8.check_settings(self.settings, source=source, source_ports=ports), [])
        self.bound.assert_not_called()
        self.assertEqual(len(self.ns8.check_settings(self.settings)), 2)

    def test_unrelated_route_and_reserved_port_still_block_replacement(self):
        self.ns8.agent.tasks.run.return_value["output"].append(
            {"host": "mail.example.org", "instance": "postal1"}
        )
        settings = merge(self.settings, {"mail_ports": {"smtp": 25251}})
        errors = self.ns8.check_settings(settings, source="inbuxa1", source_ports={25250})
        self.assertEqual({item["error"] for item in errors},
                         {"domain_already_used_in_traefik", "port_in_use"})

    def test_non_replacing_or_mismatched_uuid_does_not_exempt_reservations(self):
        for request in ({"environment": {"MODULE_UUID": "a"}},
                        {"replace": True, "environment": {"MODULE_UUID": "b"}}):
            self.assertEqual(self.ns8.replacement_source(request), ("", ()))

    def test_inactive_instance_does_not_exempt_a_stale_self_reservation(self):
        self.ns8.agent.tasks.run.return_value["output"] = [
            {"host": "mail.example.org", "instance": "inbuxa2"},
        ]
        with patch.dict(os.environ, {"INBUXA_MAIL_PORTS": "25250"}):
            errors = self.ns8.check_settings(self.settings)
        self.assertEqual([item["error"] for item in errors], ["port_in_use"])
