#!/usr/bin/env python3
"""Isolated two-member test of the pinned upstream images (requires Podman)."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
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
GARAGE = "docker.io/dxflrs/garage:v2.6.0"
NGINX = "docker.io/library/nginx:1.27.5-alpine"
PREFIX = f"inbuxa-lab-{uuid4().hex[:10]}"
NAMES = []
SECRETS = []
VOLUMES = []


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


def mount(identifier, target):
    return f"--secret={identifier},target={target},uid=2000,gid=2000,mode=0600"


def garage_mounts():
    config = secret("garage-config", f"""
metadata_dir = "/tmp/meta"
data_dir = "/tmp/data"
db_engine = "lmdb"
replication_factor = 1
rpc_bind_addr = "0.0.0.0:3901"
rpc_secret = "{'1' * 64}"
[s3_api]
api_bind_addr = "0.0.0.0:3900"
s3_region = "garage"
""")
    garage = launch("garage", GARAGE, options=("--network-alias", "garage",
                                                "--secret", f"{config},target=/etc/garage.toml"))

    def command(*args):
        return podman("exec", garage, "/garage", *args)

    def ready():
        return not podman("exec", garage, "/garage", "node", "id", check=False).returncode

    eventually(ready, "Garage process")
    node = command("node", "id", "-q").stdout.strip().split("@")[0]
    command("layout", "assign", "-z", "lab", "-c", "1GB", node)
    command("layout", "apply", "--version", "1")
    command("bucket", "create", "inbuxa-blobs")
    credentials = command("key", "create", "inbuxa-lab").stdout
    access = re.search(r"(?m)^Key ID:\s*(\S+)", credentials)[1]
    key = re.search(r"(?m)^Secret key:\s*(\S+)", credentials)[1]
    command("bucket", "allow", "--read", "--write", "inbuxa-blobs", "--key", "inbuxa-lab")

    with tempfile.TemporaryDirectory(prefix="inbuxa-garage-") as work:
        ca, ca_key, cert, key_file, csr, ext = (
            Path(work) / name for name in ("ca.pem", "ca-key.pem", "cert.pem", "key.pem", "s3.csr", "s3.ext"))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-noenc", "-days", "1",
                        "-subj", "/CN=Inbuxa S3 lab CA", "-keyout", ca_key, "-out", ca],
                       check=True, capture_output=True)
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-noenc",
                        "-subj", "/CN=s3.example.org", "-keyout", key_file, "-out", csr],
                       check=True, capture_output=True)
        ext.write_text("basicConstraints=CA:FALSE\nsubjectAltName=DNS:s3.example.org\n")
        subprocess.run(["openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key,
                        "-CAcreateserial", "-days", "1", "-extfile", ext, "-out", cert],
                       check=True, capture_output=True)
        trust = secret("s3-ca", ca.read_text())
        certificate = secret("s3-cert", cert.read_text())
        tls_key = secret("s3-tls-key", key_file.read_text())
    proxy = secret("s3-proxy", """
events {}
http {
  server {
    listen 443 ssl;
    ssl_certificate /run/secrets/s3-cert;
    ssl_certificate_key /run/secrets/s3-key;
    location / {
      proxy_set_header Host $http_host;
      proxy_pass http://garage:3900;
    }
  }
}
""")
    launch("s3", NGINX, options=("--network-alias", "s3.example.org",
                                 "--secret", f"{proxy},target=/etc/nginx/nginx.conf",
                                 "--secret", f"{certificate},target=s3-cert",
                                 "--secret", f"{tls_key},target=s3-key"))
    return (mount(secret("s3-access-key", access), "s3-access-key"),
            mount(secret("s3-secret-key", key), "s3-secret-key"),
            mount(trust, "/etc/ssl/certs/ca-certificates.crt"))


def postgres_replica(primary, password_secret):
    volume = f"{PREFIX}-replica"
    VOLUMES.append(volume)
    podman("volume", "create", volume)
    podman("exec", primary, "sh", "-ec",
           "printf '\\nhost replication postgres all scram-sha-256\\n' >> \"$PGDATA/pg_hba.conf\"")
    podman("exec", primary, "psql", "-U", "postgres", "-c", "SELECT pg_reload_conf()")
    options = ("--volume", f"{volume}:/var/lib/postgresql",
               "--secret", f"{password_secret},target=pg")
    podman("run", "--rm", "--network", PREFIX, *options, "--entrypoint=/bin/sh", PG, "-ec", """
install -d -o postgres -g postgres -m 0700 "$PGDATA"
export PGPASSWORD="$(cat /run/secrets/pg)"
gosu postgres pg_basebackup -h db -U postgres -D "$PGDATA" -R -X stream
printf 'primary_conninfo = %s\\n' "'host=db user=postgres passfile=/run/secrets/pgpass'" \
    >> "$PGDATA/postgresql.auto.conf"
""")
    # A passfile supplies the replication login after pg_basebackup exits.
    pgpass = secret("pgpass", "db:5432:replication:postgres:lab-password-for-disposable-postgres\n")
    replica = launch("db-replica", PG, "-c", "fsync=off", options=(
        *options, "--network-alias", "db-replica",
        "--secret", f"{pgpass},target=pgpass,uid=999,gid=999,mode=0600"))
    return replica


def main(s3=False, promotion=False):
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
    s3_mounts = ()
    if s3:
        s3_mounts = garage_mounts()
        config.update(blobs="s3", s3_endpoint="https://s3.example.org",
                      s3_region="garage", s3_bucket="inbuxa-blobs")
    first, second, stranger = (str(uuid4()) for _ in range(3))

    def sql(text, instance=pg):
        return podman("exec", "-i", instance, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                      "-d", "inbuxa", data=text).stdout.strip()

    profile_id = profile_key(config)
    pending = f"{config['id']}|{first}|false|{profile_id}"
    admitted = f"{config['id']}|{first}|true|{profile_id}"
    assert sql(reserve_sql(config["id"], first, profile_id)) == pending
    assert sql(reserve_sql(str(uuid4()), stranger, profile_id)) == pending
    assert not sql(membership_sql(second))
    store = secret("store", json.dumps(store_config(config, ("db", 5432))))
    seed = secret("seed", json.dumps(seed_request(
        config, merge({"hostname": "mail.example.org", "mail_domain": "example.org",
                       "features": {"smtp": True, "imap": True}}), ("nats", 4222))))
    admin = secret("admin", "a-synthetic-admin-password-for-the-smoke-test")
    webmail = secret("webmail", "a-synthetic-webmail-key-for-the-smoke-test")

    mounts = (mount(pg_secret, "pg-password"), mount(nats_password, "nats-password"),
              mount(store, "config.json"), mount(webmail, "webmail"), *s3_mounts)

    def run_cli(*args, extra=(), container_mounts=mounts):
        return podman("run", "--rm", "--network", PREFIX, *container_mounts, *extra, IMAGE,
                      *args, "--config", "/run/secrets/config.json")

    run_cli("--seed", "/run/secrets/seed.json", extra=(mount(seed, "seed.json"), mount(admin, "seed-admin"),
                                                    f"--env=INBUXA_LISTENER_PORTS={SEED_LISTENERS}"))
    run_cli("--upgrade-plan")
    probes = run_cli("--check").stdout
    assert "ok    coordinator: NATS" in probes
    if s3:
        assert "wrote, read and deleted a test object" in probes
    sql("UPDATE ns8_inbuxa.identity SET ready = true;")
    sql(f"INSERT INTO ns8_inbuxa.members VALUES ('{second}');")
    assert sql(membership_sql(second)) == admitted
    assert not sql(membership_sql(stranger))

    def server(name, role, container_mounts=mounts):
        return launch(name, IMAGE, "--config", "/run/secrets/config.json", options=(
            *container_mounts, "--sysctl=net.ipv4.ip_unprivileged_port_start=0",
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
    assert sql(CHECK_IDENTITY) == admitted
    print(f"Two RC members ready ({config['blobs']} blobs), one survived peer stop, "
          "peer rejoined, NATS probe recovered.")
    if promotion:
        replica = postgres_replica(pg, pg_secret)
        eventually(lambda: not podman(
            "exec", replica, "pg_isready", "-U", "postgres", "-h", "127.0.0.1", check=False).returncode,
            "PostgreSQL replica ready")
        assert sql("SELECT pg_is_in_recovery();", replica) == "t"
        assert not sql(CHECK_IDENTITY, replica)
        assert sql("SELECT ready FROM ns8_inbuxa.identity;", replica) == "t"
        podman("stop", "--time=10", pg)
        podman("exec", "-u", "postgres", replica, "sh", "-ec", 'pg_ctl -D "$PGDATA" promote')
        assert sql("SELECT pg_is_in_recovery();", replica) == "f"
        assert sql(CHECK_IDENTITY, replica) == admitted
        promoted = secret("promoted-store", json.dumps(store_config(config, ("db-replica", 5432))))
        after = (*mounts[:2], mount(promoted, "config.json"), *mounts[3:])
        run_cli("--check", container_mounts=after)
        switched = server("switched", "ns8-front", after)
        eventually(lambda: ready(switched), "Inbuxa ready against promoted PostgreSQL")
        print("The pinned Inbuxa image read and served the store on the promoted PostgreSQL replica.")


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--s3", action="store_true", help="use Garage behind verified HTTPS")
parser.add_argument("--pg-promotion", action="store_true", help="promote an isolated streaming PostgreSQL replica")
try:
    args = parser.parse_args()
    main(args.s3, args.pg_promotion)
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
    if VOLUMES:
        podman("volume", "rm", *VOLUMES, check=False)
    podman("network", "rm", PREFIX, check=False)
