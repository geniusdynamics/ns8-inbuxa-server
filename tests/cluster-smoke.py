#!/usr/bin/env python3
"""Isolated two-member test of the pinned upstream images (requires Podman)."""

import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "imageroot/pypkg"))
from inbuxa_cluster import (CHECK_IDENTITY, SEED_LISTENERS, membership_sql, profile_key, reserve_sql,
                            seed_request, store_config)
from inbuxa_settings import merge


IMAGE = ("registry.coffeylabs.org/inbuxa/inbuxa-server:27.1-rc.74"
         "@sha256:e37e273984cd3ea1c76fa83ca8161a4fb3ca41d30bcfb0eb187fdc77f6fdcbae")
PG = "docker.io/library/postgres:19.0-trixie"
NATS = "docker.io/library/nats:2.15.3-alpine3.22"
PREFIX = f"inbuxa-lab-{uuid4().hex[:10]}"
NAMES = []
SECRETS = []


def podman(*args, data=None, check=True):
    result = subprocess.run(["podman", *args], input=data, capture_output=True, text=True, timeout=180)
    if check and result.returncode:
        raise RuntimeError((args[:3], result.stdout, result.stderr))
    return result


def secret(name, data):
    identifier = f"{PREFIX}-{name}"
    podman("secret", "create", identifier, "-", data=data)
    SECRETS.append(identifier)
    return identifier


def launch(name, image, *args, options=()):
    name = f"{PREFIX}-{name}"
    NAMES.append(name)
    podman("run", "-d", "--name", name, "--network", PREFIX, *options, image, *args)
    return name


def eventually(probe, description):
    for _ in range(60):
        if probe():
            return
        time.sleep(1)
    raise RuntimeError(f"Timed out: {description}")


def main():
    podman("network", "create", PREFIX)
    pg_secret = secret("pg-password", "lab-password-for-disposable-postgres")
    nats_password = secret("nats-password", "lab-password-for-disposable-nats")
    nats_config = secret("nats-conf", """
listen: 0.0.0.0:4222
authorization {
  users: [{user: lab, password: lab-password-for-disposable-nats,
           permissions: {publish: [stwt.agora], subscribe: [stwt.agora]}}]
}
""")
    pg = launch("db", PG, "-c", "fsync=off", options=("--network-alias", "db", "--secret", f"{pg_secret},target=pg",
                                   "-e", "POSTGRES_PASSWORD_FILE=/run/secrets/pg",
                                   "-e", "POSTGRES_DB=inbuxa"))
    nats = launch("nats", NATS, "-c", "/run/secrets/nats.conf",
                  options=("--network-alias", "nats", "--secret", f"{nats_config},target=nats.conf"))
    eventually(lambda: not podman("exec", pg, "pg_isready", "-U", "postgres", "-h", "127.0.0.1",
                                  check=False).returncode,
               "PostgreSQL ready")
    config = {"id": str(uuid4()), "database": "inbuxa", "pg_user": "postgres", "pool": 4,
              "nats_user": "lab", "blobs": "sql"}
    first, second, stranger = (str(uuid4()) for _ in range(3))

    def sql(text):
        return podman("exec", "-i", pg, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                      "-d", "inbuxa", data=text).stdout.strip()

    profile_id = profile_key(config)
    pending = f"{config['id']}|{first}|false|{profile_id}"
    ready = f"{config['id']}|{first}|true|{profile_id}"
    assert sql(reserve_sql(config["id"], first, profile_id)) == pending
    assert sql(reserve_sql(str(uuid4()), stranger, profile_id)) == pending
    assert not sql(membership_sql(second))
    store = secret("store", json.dumps(store_config(config, ("db", 5432))))
    seed = secret("seed", json.dumps(seed_request(
        config, merge({"hostname": "mail.example.org", "mail_domain": "example.org",
                       "features": {"smtp": True, "imap": True}}), ("nats", 4222))))
    admin = secret("admin", "a-synthetic-admin-password-for-the-smoke-test")
    webmail = secret("webmail", "a-synthetic-webmail-key-for-the-smoke-test")

    def mount(identifier, target):
        return f"--secret={identifier},target={target},uid=2000,gid=2000,mode=0600"

    mounts = (mount(pg_secret, "pg-password"), mount(nats_password, "nats-password"),
              mount(store, "config.json"), mount(webmail, "webmail"))

    def run_cli(*args, extra=()):
        return podman("run", "--rm", "--network", PREFIX, *mounts, *extra, IMAGE,
                      *args, "--config", "/run/secrets/config.json")

    run_cli("--seed", "/run/secrets/seed.json", extra=(mount(seed, "seed.json"), mount(admin, "seed-admin"),
                                                    f"--env=INBUXA_LISTENER_PORTS={SEED_LISTENERS}"))
    run_cli("--upgrade-plan")
    run_cli("--check")
    sql("UPDATE ns8_inbuxa.identity SET ready = true;")
    sql(f"INSERT INTO ns8_inbuxa.members VALUES ('{second}');")
    assert sql(membership_sql(second)) == ready
    assert not sql(membership_sql(stranger))

    def server(name, role):
        return launch(name, IMAGE, "--config", "/run/secrets/config.json", options=(
            *mounts, "--sysctl=net.ipv4.ip_unprivileged_port_start=0",
            "-e", f"INBUXA_HOSTNAME={name}.example.org", "-e", f"INBUXA_ROLE={role}",
            "-e", "INBUXA_WEBMAIL_CLIENT_SECRET_FILE=/run/secrets/webmail"))

    def ready(name):
        return podman("exec", name, "curl", "-fsS", "http://127.0.0.1:8080/healthz/ready",
                      check=False).returncode == 0

    core = server("core", "ns8-core")
    mta = server("mta", "ns8-mta")
    eventually(lambda: ready(core) and ready(mta), "both Inbuxa nodes ready")
    podman("stop", "--time=10", core)
    assert ready(mta)
    podman("start", core)
    eventually(lambda: ready(core), "former core ready after restart")
    podman("restart", "--time=10", nats)
    run_cli("--check")
    assert sql(CHECK_IDENTITY) == ready
    print("Two RC members ready, one survived peer stop, peer rejoined, NATS probe recovered.")


try:
    main()
except Exception:
    for name in NAMES:
        logs = podman("logs", "--tail=35", name, check=False)
        print(name, logs.stdout, logs.stderr, file=sys.stderr)
    raise
finally:
    if NAMES:
        podman("rm", "-fv", *NAMES, check=False)
    if SECRETS:
        podman("secret", "rm", *SECRETS, check=False)
    podman("network", "rm", PREFIX, check=False)
