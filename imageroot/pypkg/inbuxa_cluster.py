"""Cluster profile, upstream store configuration, and fail-closed admission."""

import hashlib
import ipaddress
import json
import os
import re
import subprocess
from urllib.parse import urlsplit
from uuid import UUID

from inbuxa_jmap import CORE, REGISTRY, InbuxaError
from inbuxa_registry import file_reference
from inbuxa_settings import LISTENERS


SEED_LISTENERS = "smtp=off,submissions=off,imaps=off,pop3s=off,sieve=off,https=off,http=8080"
ROLES = {"all": "", "front": "ns8-front", "mta": "ns8-mta", "core": "ns8-core"}
PRIVATE_FILES = ("pg-password", "nats-password", "s3-access-key", "s3-secret-key", "seed-admin")
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,56}")
MODULE = re.compile(r"(?:postgresql19c|nats)[1-9][0-9]*")
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")


def validate_profile(profile):
    required = {"id", "admission", "postgres_cluster", "database", "pg_user",
                "nats_module", "nats_user", "blobs", "pool"}
    optional = {"s3_endpoint", "s3_region", "s3_bucket"}
    if not isinstance(profile, dict) or not required <= profile.keys() <= required | optional:
        raise InbuxaError("Invalid cluster profile fields")
    try:
        if str(UUID(profile["id"])) != profile["id"]:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise InbuxaError("Cluster id must be a canonical UUID") from None
    if profile["admission"] not in ("initialize", "join"):
        raise InbuxaError("Invalid cluster admission")
    for field, prefix in (("postgres_cluster", "postgresql19c"), ("nats_module", "nats")):
        if not isinstance(profile[field], str) or not profile[field].startswith(prefix) or not MODULE.fullmatch(profile[field]):
            raise InbuxaError(f"Invalid cluster profile field: {field}")
    for field in ("database", "pg_user", "nats_user"):
        if not isinstance(profile[field], str) or not IDENTIFIER.fullmatch(profile[field]):
            raise InbuxaError(f"Invalid cluster profile field: {field}")
    if type(profile["pool"]) is not int or not 2 <= profile["pool"] <= 64:
        raise InbuxaError("Set the PostgreSQL pool size to a value between 2 and 64")
    if profile["blobs"] == "sql" and not optional.intersection(profile):
        return profile
    if profile["blobs"] != "s3" or not optional <= profile.keys():
        raise InbuxaError("Choose SQL blobs or supply all three S3 fields")
    try:
        url = urlsplit(profile["s3_endpoint"])
        if (url.scheme != "https" or url.username or url.password or not url.hostname
                or url.path or url.query or url.fragment
                or not re.fullmatch(r"[a-z0-9.-]+", url.hostname)
                or (url.port is not None and not 1 <= url.port <= 65535)
                or url.netloc != url.hostname + (f":{url.port}" if url.port else "")
                or not re.fullmatch(r"[a-z0-9-]{1,63}", profile["s3_region"])
                or not BUCKET.fullmatch(profile["s3_bucket"])):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise InbuxaError("Invalid S3 endpoint, region or bucket") from None
    return profile


def vpn_endpoint(record, network):
    try:
        host = ipaddress.IPv4Address(record["host"])
        port = int(record["port"])
        if host in ipaddress.ip_network(network) and 1 <= port <= 65535:
            return str(host), port
    except (KeyError, TypeError, ValueError):
        pass
    return None


def postgres_endpoints(records, profile, network, node):
    return list(dict.fromkeys(endpoint for rec in sorted(records, key=lambda rec: rec.get("node") != node)
                              if re.fullmatch(r"postgresql19c[1-9][0-9]*", rec.get("module_id") or "")
                              and rec.get("cluster_id") == profile["postgres_cluster"]
                              and rec.get("ha_mode") == "cluster" and rec.get("tls") == "false"
                              if (endpoint := vpn_endpoint(rec, network))))


def store_config(profile, endpoint):
    host, port = endpoint
    return {"@type": "PostgreSql", "host": host, "port": port, "database": profile["database"],
            "authUsername": profile["pg_user"], "authSecret": file_reference("pg-password"),
            "useTls": False, "timeout": 5_000, "poolMaxConnections": profile["pool"],
            "poolRecyclingMethod": "verified"}


def blob_config(profile):
    if profile["blobs"] == "sql":
        return {"@type": "Default"}
    return {"@type": "S3", "region": {"@type": "Custom", "customEndpoint": profile["s3_endpoint"],
                                     "customRegion": profile["s3_region"]},
            "bucket": profile["s3_bucket"], "accessKey": file_reference("s3-access-key"),
            "secretKey": file_reference("s3-secret-key"), "verifyAfterWrite": True}


def coordinator_config(profile, endpoint):
    host, port = endpoint
    return {"@type": "Nats", "addresses": {f"nats://{host}:{port}": True}, "useTls": False,
            "authUsername": profile["nats_user"], "authSecret": file_reference("nats-password")}


def seed_request(profile, settings, nats, *, certificate=False):
    def update(kind, fields):
        return [f"x:{kind}/set", {"update": {"singleton": fields}}, kind]

    def create(kind, records):
        return [f"x:{kind}/set", {"create": records}, kind]

    def role(name, mode, tasks=(), blocked=()):
        group = {"@type": mode}
        if tasks:
            group["taskTypes"] = dict.fromkeys(tasks, True)
        listeners = {"@type": "DisableSome", "listenerIds": dict.fromkeys(blocked, True)} \
            if blocked else {"@type": "EnableAll"}
        return {"name": ROLES[name], "tasks": group, "listeners": listeners}

    listeners = {}
    for name, (_, listener, protocol, implicit, target) in LISTENERS.items():
        listeners[name] = {"name": listener, "protocol": protocol, "bind": {f"[::]:{target}": True},
                           "useTls": True, "tlsImplicit": implicit}
    system = {"defaultHostname": settings["hostname"], "defaultDomainId": "#domain"}
    certificates = []
    if certificate:
        certificates.append(create("Certificate", {"mailcert": {"certificate": file_reference("mail-cert.pem"),
                                                               "privateKey": file_reference("mail-key.pem")}}))
        system["defaultCertificateId"] = "#mailcert"
    return {"using": [CORE, REGISTRY], "methodCalls": [
        create("Domain", {"domain": {"name": settings["mail_domain"]}}),
        create("Account", {"admin": {"@type": "User", "name": "admin", "domainId": "#domain",
                                      "roles": {"@type": "Admin"},
                                      "credentials": {"0": {"@type": "Password",
                                                            "secret": {"$file": "/run/secrets/seed-admin"}}}}}),
        *certificates,
        update("SystemSettings", system),
        update("Coordinator", coordinator_config(profile, nats)),
        update("BlobStore", blob_config(profile)),
        create("NetworkListener", listeners),
        create("ClusterRole", {"front": role("front", "DisableAll"),
                               "mta": role("mta", "EnableSome", ("outboundMta",)),
                               "core": role("core", "DisableSome", ("outboundMta",),
                                            [f"#{name}" for name in listeners])}),
    ]}


def query(profile, endpoint, password, sql):
    """Send the password and SQL via stdin; suppress driver diagnostics."""
    host, port = endpoint
    image = os.environ["POSTGRESQL_IMAGE"]
    result = subprocess.run([
        "podman", "run", "--rm", "--timeout=15", "-i", "--entrypoint=/bin/sh", image,
        "-ec", 'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -XAtq -w -v ON_ERROR_STOP=1 "$@"',
        "psql", f"host={host} port={port} dbname={profile['database']} user={profile['pg_user']}"
        " sslmode=disable connect_timeout=4",
    ], input=password + "\n" + sql, text=True, capture_output=True, timeout=25)
    return result.stdout.strip() if result.returncode == 0 else None


def profile_key(profile):
    keys = ("postgres_cluster", "database", "nats_module", "nats_user", "blobs",
            "s3_endpoint", "s3_region", "s3_bucket")
    shared = json.dumps([profile.get(key) for key in keys], separators=(",", ":"))
    return hashlib.sha256(shared.encode()).hexdigest()


def reserve_sql(cluster_id, owner, profile_id):
    # Both values were parsed as UUIDs. Only a dedicated and empty database
    # may be claimed; the advisory lock serializes competing first installers.
    return f"""
BEGIN;
DO $$ BEGIN PERFORM pg_advisory_xact_lock(8260917471); END $$;
DO $claim$
BEGIN
  IF to_regclass('ns8_inbuxa.identity') IS NULL THEN
    IF EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'public')
       OR EXISTS (SELECT FROM pg_namespace WHERE nspname NOT IN
                  ('public', 'pg_catalog', 'information_schema', 'pg_toast')) THEN
      RAISE EXCEPTION 'database is not empty';
    END IF;
    CREATE SCHEMA ns8_inbuxa;
    CREATE TABLE ns8_inbuxa.identity (
      singleton boolean PRIMARY KEY CHECK (singleton),
      cluster_id uuid NOT NULL, owner_id uuid NOT NULL, ready boolean NOT NULL,
      profile_id text NOT NULL
    );
    CREATE TABLE ns8_inbuxa.members (module_uuid uuid PRIMARY KEY);
    INSERT INTO ns8_inbuxa.identity VALUES (true, '{cluster_id}', '{owner}', false, '{profile_id}');
    INSERT INTO ns8_inbuxa.members VALUES ('{owner}');
  END IF;
END
$claim$;
COMMIT;
{CHECK_IDENTITY}
"""


IDENTITY = "SELECT cluster_id || '|' || owner_id || '|' || ready || '|' || profile_id FROM ns8_inbuxa.identity"
WRITABLE = "NOT pg_is_in_recovery() AND current_setting('transaction_read_only') = 'off'"
CHECK_IDENTITY = IDENTITY + f" WHERE {WRITABLE};"


def membership_sql(member):
    return f"""
{IDENTITY}
WHERE {WRITABLE}
AND EXISTS (SELECT FROM ns8_inbuxa.members WHERE module_uuid = '{member}');
"""
