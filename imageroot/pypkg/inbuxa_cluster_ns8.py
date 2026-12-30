"""Run RC cluster preflights and apply settings that belong to one NS8 member."""

import json
import os
import re
import subprocess
from uuid import UUID

import agent
import inbuxa_cluster as cluster
from inbuxa_jmap import InbuxaError
from inbuxa_ns8 import (ADMIN, PRIVATE, SETTINGS, STATE, UNITS, announce, command, local_ports,
                        read_json, start, systemctl, vpn, write_private)
from inbuxa_settings import enabled_ports


PROFILE = STATE / "cluster.json"
STORE = STATE / "cluster-store.json"
CONFIG_SECRET = "cluster-store"
SEED_SECRET = "cluster-seed"
FILE_NAMES = (*cluster.PRIVATE_FILES, CONFIG_SECRET, SEED_SECRET)
TIMER = "inbuxa-cluster.timer"


def member():
    return str(UUID(os.environ["MODULE_UUID"]))


def profile():
    return cluster.validate_profile(read_json(PROFILE))


def secrets_for(config):
    return ("pg-password", "nats-password", *(
        ("s3-access-key", "s3-secret-key") if config["blobs"] == "s3" else ()))


def pg(config, *, initialize=False):
    network, _ = vpn()
    a = member()
    with agent.redis_connect(use_replica=True) as rdb:
        records = agent.list_service_providers(rdb, "postgresql19c", "tcp")
    endpoints = cluster.postgres_endpoints(records, config, network, os.environ["NODE_ID"])
    if not endpoints:
        raise InbuxaError("No VPN read-write endpoint for the selected PostgreSQL 19 cluster")
    password = (PRIVATE / "pg-password").read_text()
    profile_id = cluster.profile_key(config)
    sql = cluster.reserve_sql(config["id"], a, profile_id) if initialize else cluster.membership_sql(a)
    for endpoint in endpoints:
        try:
            answer = cluster.query(config, endpoint, password, sql)
        except subprocess.TimeoutExpired:
            continue
        if not answer:
            continue
        identity, owner, ready, stored_profile = answer.split("|")
        if identity != config["id"] or (initialize and owner != a):
            raise InbuxaError("The PostgreSQL database belongs to another Inbuxa cluster")
        if stored_profile != profile_id:
            raise InbuxaError("Shared Inbuxa PostgreSQL, NATS or blob settings differ from the cluster")
        if ready == "true" or initialize:
            return endpoint, ready == "true", owner
    raise InbuxaError("Inbuxa cluster database is unreachable or this module UUID is not admitted")


def nats(config):
    network, _ = vpn()
    with agent.redis_connect(use_replica=True) as rdb:
        records = agent.list_service_providers(rdb, "nats", "tcp", {"module_id": config["nats_module"]})
    if len(records) != 1 or records[0].get("tls") != "0":
        raise InbuxaError("No VPN endpoint for the selected NATS module")
    endpoint = cluster.vpn_endpoint(records[0], network)
    if not endpoint:
        raise InbuxaError("Invalid NATS VPN endpoint")
    return endpoint


def mount(name):
    return f"--secret=inbuxa-{name},target={name},uid=2000,gid=2000,mode=0600"


def stage(name, path):
    command("podman", "secret", "create", "--replace", f"inbuxa-{name}", str(path))


def install_store(config, endpoint):
    write_private(STORE, json.dumps(cluster.store_config(config, endpoint)))
    stage(CONFIG_SECRET, STORE)


def one_shot(operation, config, *args, extra_mounts=(), timeout=75):
    env = (f"--env=INBUXA_LISTENER_PORTS={cluster.SEED_LISTENERS}",) if operation == "--seed" else ()
    return subprocess.run(
        ["podman", "run", "--rm", f"--timeout={timeout}", "--entrypoint=/usr/local/bin/inbuxa",
         *env, *(mount(name) for name in (*secrets_for(config), CONFIG_SECRET, *extra_mounts)),
         os.environ["INBUXA_SERVER_IMAGE"], operation, *args, "--config", "/run/secrets/cluster-store"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", timeout=timeout + 10,
    )


def check_runtime(config, endpoint):
    install_store(config, endpoint)
    if one_shot("--upgrade-plan", config).returncode:
        raise InbuxaError("Cluster startup refused: check the store layout before rolling this image")
    probe = one_shot("--check", config)
    if probe.returncode or "ok    coordinator: NATS " not in probe.stdout:
        raise InbuxaError("Inbuxa cluster dependency check failed (PostgreSQL, blob store or NATS)")
    sql_blobs = "ok    blob store: kept in the data store" in probe.stdout
    if sql_blobs != (config["blobs"] == "sql"):
        raise InbuxaError("Inbuxa registry blob storage does not match the cluster profile")


def mark_ready(config, endpoint):
    result = cluster.query(config, endpoint, (PRIVATE / "pg-password").read_text(), f"""
UPDATE ns8_inbuxa.identity SET ready = true
WHERE cluster_id = '{config['id']}' AND owner_id = '{member()}' RETURNING ready;
""")
    if result != "t":
        raise InbuxaError("Could not mark the initialized Inbuxa database ready")


def initialize(config, settings, endpoint, nats_endpoint, certificates):
    if not (PRIVATE / "seed-admin").is_file():
        raise InbuxaError("Stage the initial administrator password before initializing the cluster")
    install_store(config, endpoint)
    seed = PRIVATE / "cluster-seed.json"
    write_private(seed, json.dumps(cluster.seed_request(config, settings, nats_endpoint,
                                                        certificate=bool(certificates))))
    stage(SEED_SECRET, seed)
    stage("seed-admin", PRIVATE / "seed-admin")
    try:
        if one_shot("--seed", config, "/run/secrets/cluster-seed",
                    extra_mounts=(SEED_SECRET, "seed-admin", *certificates), timeout=180).returncode:
            raise InbuxaError("Inbuxa seed failed; the reserved database remains fenced")
        check_runtime(config, endpoint)
        mark_ready(config, endpoint)
    finally:
        seed.unlink(missing_ok=True)
        command("podman", "secret", "rm", f"inbuxa-{SEED_SECRET}", "inbuxa-seed-admin",
                check=False, stderr=subprocess.DEVNULL)
    (PRIVATE / "seed-admin").unlink()


def prepare_import(*, finish=False):
    config = profile()
    if config["admission"] != "initialize" or config["blobs"] != "sql" or SETTINGS.exists() or ADMIN.exists():
        raise InbuxaError("Import requires a fresh cluster initializer with SQL blob storage")
    for name in secrets_for(config):
        stage(name, PRIVATE / name)
    endpoint, ready, _ = pg(config, initialize=True)
    if ready:
        raise InbuxaError("Cannot import into an initialized Inbuxa database")
    install_store(config, endpoint)
    if finish:
        check_runtime(config, endpoint)
        mark_ready(config, endpoint)


def prepare_runtime():
    if not PROFILE.exists():
        if os.environ.get("INBUXA_DEPLOYMENT") == "cluster":
            raise InbuxaError("The protected Inbuxa cluster profile is missing")
        return
    config = profile()
    endpoint, _, _ = pg(config)
    check_runtime(config, endpoint)


def reconcile_endpoint():
    if not PROFILE.exists() or systemctl("is-active", "--quiet", UNITS[1], check=False).returncode:
        return
    config = profile()
    endpoint, _, _ = pg(config)
    if cluster.store_config(config, endpoint) != read_json(STORE):
        systemctl("restart", UNITS[1])


def configure(settings, *, route=True):
    config = profile()
    if ADMIN.exists():
        raise InbuxaError("This instance owns standalone data; prepare a separate cluster instance")
    if settings["features"]["ldap_integration"] or settings["features"]["oidc_integration"]:
        raise InbuxaError("Manage shared directories in Inbuxa Admin when using a cluster profile")
    if settings["features"]["cluster_relay"] or settings["smarthost"]["mode"] != "none":
        raise InbuxaError("Set shared relay policies in Inbuxa Admin when using a cluster profile")
    if not all((PRIVATE / name).is_file() for name in ("webmail", "cluster-webmail-staged")):
        raise InbuxaError("Stage the shared Webmail client secret on every member before joining")
    for name in secrets_for(config):
        if not (PRIVATE / name).is_file():
            raise InbuxaError(f"Stage the protected {name} file before using the Inbuxa cluster")
        stage(name, PRIVATE / name)
    nats_endpoint = nats(config)
    certificates = ("mail-cert.pem", "mail-key.pem")
    if not all((PRIVATE / name).is_file() for name in certificates):
        if enabled_ports(settings):
            raise InbuxaError("Stage the cluster mail certificate and key before publishing mail ports")
        certificates = ()
    for name in certificates:
        stage(name, PRIVATE / name)
    endpoint, ready, _ = pg(config, initialize=config["admission"] == "initialize" and not SETTINGS.exists())
    if not ready:
        initialize(config, settings, endpoint, nats_endpoint, certificates)
    try:
        start(settings, "normal", (*secrets_for(config), *certificates), cluster_runtime=True)
        if route and settings["cluster_role"] != "core":
            result = agent.set_route({
                "instance": os.environ["MODULE_ID"], "url": f"http://127.0.0.1:{local_ports()[0]}",
                "host": settings["host"], "http2https": settings["http2https"],
                "lets_encrypt": settings["lets_encrypt"], "lets_encrypt_check": True,
                "lets_encrypt_cleanup": True,
            }, error_passthrough=False)
            if result["exit_code"]:
                raise InbuxaError("Traefik could not apply the Inbuxa route")
        public = set(enabled_ports(settings).values())
        if public:
            if not agent.add_public_service(os.environ["MODULE_ID"], [f"{port}/tcp" for port in sorted(public)],
                                            replace_ports=True):
                raise InbuxaError("NS8 could not publish the configured mail ports")
        else:
            agent.remove_public_service(os.environ["MODULE_ID"])
        write_private(SETTINGS, json.dumps(settings))
        agent.set_env("INBUXA_DEPLOYMENT", "cluster")
        agent.set_env("INBUXA_MAIL_PORTS", ",".join(map(str, enabled_ports(settings).values())))
        systemctl("enable", UNITS[0])
        systemctl("enable", "--now", TIMER)
        announce(settings if settings["cluster_role"] != "core" else None)
    except Exception:
        systemctl("stop", *UNITS, check=False)
        raise


def set_member(action, peer):
    config = profile()
    endpoint, _, owner = pg(config)
    if owner != member() or peer == owner:
        raise InbuxaError("Only the initializer may admit or remove other Inbuxa members")
    with agent.redis_connect() as rdb:
        installed = any(re.fullmatch(r"inbuxa[1-9][0-9]*", module) and value == peer
                        for module, value in rdb.hgetall("cluster/module_uuid").items())
    if action in ("approve", "transfer") and not installed:
        raise InbuxaError("Install the Inbuxa peer on NS8 before approving its UUID")
    if action == "remove" and installed:
        raise InbuxaError("Remove the NS8 peer before clearing its cluster admission")
    if action == "approve":
        sql = f"INSERT INTO ns8_inbuxa.members VALUES ('{peer}') ON CONFLICT DO NOTHING;"
    elif action == "remove":
        sql = f"DELETE FROM ns8_inbuxa.members WHERE module_uuid = '{peer}';"
    else:
        sql = f"""
UPDATE ns8_inbuxa.identity SET owner_id = '{peer}' WHERE owner_id = '{member()}'
AND EXISTS (SELECT FROM ns8_inbuxa.members WHERE module_uuid = '{peer}') RETURNING owner_id;
"""
        if cluster.query(config, endpoint, (PRIVATE / "pg-password").read_text(), sql) != peer:
            raise InbuxaError("Transfer requires an approved Inbuxa member")
        return
    if cluster.query(config, endpoint, (PRIVATE / "pg-password").read_text(), sql) is None:
        raise InbuxaError("Could not update the Inbuxa membership list")
