import unittest

from inbuxa_cluster import (blob_config, coordinator_config, postgres_endpoints, profile_key,
                            seed_request, store_config, validate_profile)
from inbuxa_jmap import InbuxaError
from inbuxa_settings import merge


PROFILE = {"id": "24786163-c950-41de-8b95-1de3313843ca", "admission": "initialize",
           "postgres_cluster": "postgresql19c1", "database": "mail_example", "pg_user": "inbuxa1",
           "nats_module": "nats1", "nats_user": "mail_example", "blobs": "sql", "pool": 16}


class ClusterTest(unittest.TestCase):
    def test_shared_profile_compares_store_and_coordinator_not_local_role_or_pool(self):
        original = profile_key(validate_profile(PROFILE))
        peer = {**PROFILE, "admission": "join", "pg_user": "inbuxa2", "pool": 8}
        self.assertEqual(profile_key(validate_profile(peer)), original)
        self.assertNotEqual(profile_key({**peer, "nats_module": "nats2"}), original)

    def test_profile_rejects_inline_credentials_untrusted_s3_and_wrong_values(self):
        s3 = {**PROFILE, "blobs": "s3", "s3_endpoint": "https://s3.example.org",
              "s3_bucket": "inbuxa-blob", "s3_region": "garage"}
        self.assertEqual(validate_profile(s3), s3)
        for invalid in ({**PROFILE, "pg_password": "inline"}, {**PROFILE, "pool": True},
                        {**PROFILE, "database": "x' OR true"},
                        {**s3, "s3_endpoint": "https://user:pass@s3.example.org"},
                        {**s3, "s3_endpoint": "http://s3.example.org"},
                        {**s3, "s3_endpoint": "https://s3.example.org/path"}):
            with self.subTest(invalid=invalid.keys()), self.assertRaises(InbuxaError):
                validate_profile(invalid)
        self.assertEqual(blob_config(s3)["secretKey"], {"@type": "File", "filePath": "/run/secrets/s3-secret-key"})
        self.assertEqual(blob_config(PROFILE), {"@type": "Default"})

    def test_discovery_prefers_local_vpn_and_ignores_other_clusters_and_ro_ports(self):
        endpoint = {"cluster_id": "postgresql19c1", "module_id": "postgresql19c1",
                    "ha_mode": "cluster", "node": "1",
                    "tls": "false", "host": "10.5.4.1", "port": "15432", "ro_port": "15433"}
        records = [endpoint, {**endpoint, "host": "10.5.4.2", "node": "2"},
                   {**endpoint, "host": "192.0.2.1", "node": "2"},
                   {**endpoint, "ha_mode": "standalone", "host": "10.5.4.3"},
                   {**endpoint, "cluster_id": "postgresql19c9", "host": "10.5.4.9"}]
        self.assertEqual(postgres_endpoints(records, PROFILE, "10.5.4.0/24", "2"),
                         [("10.5.4.2", 15432), ("10.5.4.1", 15432)])
        pg = store_config(PROFILE, ("10.5.4.1", 15432))
        self.assertEqual(pg["poolMaxConnections"], 16)
        self.assertNotIn("readReplicas", pg)

    def test_seed_separates_scheduler_delivery_and_client_roles(self):
        nats = ("10.5.4.2", 4222)
        calls = seed_request(PROFILE, merge({"mail_domain": "example.org", "hostname": "mx.example.org"}),
                             nats)["methodCalls"]
        by_kind = {call[0]: call[1] for call in calls}
        roles = by_kind["x:ClusterRole/set"]["create"]
        self.assertEqual(roles["front"]["tasks"], {"@type": "DisableAll"})
        self.assertEqual(roles["mta"]["tasks"], {"@type": "EnableSome", "taskTypes": {"outboundMta": True}})
        self.assertEqual(roles["core"]["listeners"]["@type"], "DisableSome")
        self.assertEqual(by_kind["x:Coordinator/set"]["update"]["singleton"], coordinator_config(PROFILE, nats))
