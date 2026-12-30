"""NS8 lifecycle, files, networking, and discovery for Inbuxa."""

from contextlib import contextmanager
import errno
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import smtplib
import socket
import subprocess
import sys
import tempfile

import agent

from inbuxa_jmap import Client, InbuxaError
import inbuxa_registry as registry
from inbuxa_settings import HOSTNAME, LISTENERS, enabled_ports, merge, validate


UNITS = ("inbuxa.service", "inbuxa-server.service")
CONTAINER = "inbuxa-server"
STATE = Path(os.environ["AGENT_STATE_DIR"])
PRIVATE = STATE / "private"
SETTINGS = STATE / "settings.json"
ADMIN = PRIVATE / "admin.json"
MAINTENANCE = PRIVATE / "maintenance.json"
PENDING_RESTORE = STATE / "pending-restore.json"
RESTORE_TIMER = "inbuxa-finish-restore.timer"
POD_SECRETS = ("bootstrap", "webmail", "ldap", "relay", "mail-cert.pem", "mail-key.pem")
SERVICES = {"http/jmap": "jmap-changed", "tcp/submission": "submission-changed"}
MAIL_MODULE_IMAGES = {
    "mail": (25, 110, 143, 465, 587, 993, 995, 4190),
    "mailcow": (25, 110, 143, 465, 587, 993, 995, 4190),
    "postal": (2525,),
}
IDP_IMAGES = {"idp", "keycloak", "lemonldapng"}


def write_private(path, value):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".inbuxa-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


@contextmanager
def locked():
    with (STATE / "inbuxa.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (STATE / "resume-after-backup").exists():
            raise InbuxaError("An Inbuxa backup is in progress")
        yield


def command(*args, check=True, **kwargs):
    return subprocess.run(args, check=check, stdout=subprocess.DEVNULL, **kwargs)


def systemctl(*args, check=True):
    return command("systemctl", "--user", *args, check=check)


def create():
    for name, value in (("bootstrap", f"admin:{secrets.token_urlsafe(36)}"),
                        ("webmail", secrets.token_urlsafe(48))):
        path = PRIVATE / name
        if not path.exists() and (name != "bootstrap" or not ADMIN.exists()):
            write_private(path, value)


def ports_taken_on_node(source=""):
    assigned = set()
    with agent.redis_connect(use_replica=True) as rdb:
        for module_id, node_id in rdb.hgetall("cluster/module_node").items():
            if node_id != os.environ["NODE_ID"] or module_id in (os.environ["MODULE_ID"], source):
                continue
            env = rdb.hgetall(f"module/{module_id}/environment")
            image = env.get("IMAGE_URL", "").rsplit("/", 1)[-1].split(":")[0].split("@")[0]
            allocated = env.get("TCP_PORTS", env.get("TCP_PORT", ""))
            assigned.update(int(port) for port in allocated.split(",") if port.isdecimal())
            keys = {
                "postal": ("POSTAL_SMTP_PORT",),
                "kumomta": ("KUMO_INBOUND_PORT", "KUMO_SUBMISSION_PORT"),
                "inbuxa": ("INBUXA_MAIL_PORTS",),
            }.get(image, ())
            ports = [int(port) for key in keys for port in env.get(key, "").split(",") if port.isdecimal()]
            assigned.update(ports or MAIL_MODULE_IMAGES.get(image, ()))
    return assigned


def port_in_use(port):
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(("", port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return True
            if exc.errno not in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT):
                raise
    return False


def local_ports():
    public = int(os.environ["TCP_PORT"])
    maintenance, = set(map(int, os.environ["TCP_PORTS"].split(","))) - {public}
    return public, maintenance


def check_settings(settings, *, source="", source_ports=()):
    errors = validate(settings, local_ports())
    staged = (STATE / "cluster.json").exists()
    role = settings.get("cluster_role", "all")
    previous = read_json(SETTINGS, {})
    if (not staged and role != "all"
            or staged and bool(previous) and (role == "core") != (previous.get("cluster_role") == "core")
            or role == "core" and (enabled_ports(settings) or settings["features"]["jmap"])):
        errors.append({"parameter": "cluster_role", "error": "invalid_cluster_role"})
    if errors:
        return errors
    routes = agent.tasks.run(
        agent_id=agent.resolve_agent_id("traefik@node"), action="list-routes",
        data={"expand_list": True}, extra={"isNotificationHidden": True},
    )
    if routes["exit_code"]:
        raise InbuxaError("Cannot check which hostnames are already configured in Traefik")
    if role != "core" and any((route.get("host") or "").lower() == settings["host"]
           and route["instance"] not in (os.environ["MODULE_ID"], source) for route in routes["output"]):
        errors.append({"parameter": "host", "error": "domain_already_used_in_traefik"})
    taken = ports_taken_on_node(source)
    # Use the last applied host ports, not a requested configuration snapshot.
    active = systemctl("is-active", "--quiet", UNITS[0], check=False).returncode == 0
    previous = {int(port) for port in os.environ.get("INBUXA_MAIL_PORTS", "").split(",")
                if port.isdecimal()} if active else set()
    for name, port in enabled_ports(settings).items():
        if port in taken or (port not in previous and port not in source_ports and port_in_use(port)):
            errors.append({"parameter": f"mail_ports.{name}", "error": "port_in_use"})
    return errors


def public_url(settings):
    https = any(settings[field] for field in ("http2https", "lets_encrypt", "admin_url", "webmail_url"))
    scheme = "https" if https else "http"
    return f"{scheme}://{settings['host']}"


def vpn():
    with agent.redis_connect(use_replica=True) as rdb:
        return (rdb.get("cluster/network") or "",
                rdb.hget(f"node/{os.environ['NODE_ID']}/vpn", "ip_address") or "")


def oidc_providers():
    with agent.redis_connect(use_replica=True) as rdb:
        providers = agent.list_service_providers(rdb, "oidc", "http")
        return [{key: record.get(key) or "" for key in
                 ("module_id", "module_uuid", "domain", "host", "issuer_url_prefix")}
                for record in providers
                if (rdb.hget(f"module/{record.get('module_id')}/environment", "IMAGE_URL") or "")
                .rsplit("/", 1)[-1].split(":")[0] in IDP_IMAGES]


def rootless_network():
    """Choose a source-preserving backend with an explicit path to ldapproxy."""
    pasta = shutil.which("pasta")
    if pasta:
        help_text = subprocess.run([pasta, "--help"], capture_output=True, text=True)
        if "--map-host-loopback" in help_text.stdout + help_text.stderr:
            return "pasta:--map-host-loopback,169.254.1.3", "169.254.1.3"
    return "slirp4netns:allow_host_loopback=true,port_handler=slirp4netns", "10.0.2.2"


def directory(settings, *, recovering):
    ldap = settings["features"]["ldap_integration"] and settings["ldap_source"] == "ns8_account_domain"
    oidc = settings["features"]["oidc_integration"] and settings["oidc_source"] == "ns8_idp"
    domain = settings["user_domain"]
    if not (ldap or oidc):
        agent.bind_user_domains([])
        return None, ()
    try:
        if not agent.bind_user_domains([domain]):
            raise InbuxaError("NS8 refused to bind the selected account domain")
        if oidc:
            for provider in oidc_providers():
                if provider["module_uuid"] != settings["oidc_provider"]:
                    continue
                host = provider["host"]
                prefix = provider["issuer_url_prefix"]
                if (provider["domain"] in ("", domain) and HOSTNAME.fullmatch(host)
                        and prefix.startswith(f"https://{host}/") and prefix.endswith("/")
                        and "?" not in prefix and "#" not in prefix):
                    return {"@type": "Oidc", "issuerUrl": prefix + domain,
                            "requireAudience": settings["oidc_audience"]}, ()
            raise InbuxaError("The selected OIDC provider does not serve this domain")
        from agent.ldapproxy import Ldapproxy
        info = Ldapproxy().get_domain(domain)
        if not info or info["schema"] not in ("ad", "rfc2307") or not info.get("bind_password"):
            raise InbuxaError("The NS8 account domain is unavailable")
        # ldapproxy binds to the host's loopback.
        host = rootless_network()[1] if info["host"] == "127.0.0.1" else info["host"]
        write_private(PRIVATE / "ldap", info["bind_password"])
        ad = info["schema"] == "ad"
        user_class = "user" if ad else "inetOrgPerson"
        group_class = "group" if ad else "posixGroup"
        login = "(|(mail=?)(userPrincipalName=?)(sAMAccountName=?))" if ad else "(|(mail=?)(uid=?))"
        return {
            "@type": "Ldap", "url": f"ldap://{host}:{int(info['port'])}", "useTls": False,
            "baseDn": info["base_dn"], "bindDn": info["bind_dn"],
            "bindSecret": registry.file_reference("ldap"), "bindAuthentication": True,
            "filterLogin": f"(&(objectClass={user_class}){login})",
            "filterMailbox": f"(|(&(objectClass={user_class})(mail=?))(&(objectClass={group_class})(mail=?)))",
            "attrClass": {"objectClass": True}, "attrDescription": {"cn": True},
            "attrEmail": {"mail": True}, "attrMemberOf": {"memberOf": True},
            "groupClass": group_class,
        }, ("ldap",)
    except Exception:
        if not recovering:
            raise InbuxaError("Cannot configure the selected NS8 account domain or identity provider") from None
        print("NS8 identity provider unavailable; keeping local Inbuxa sign-in", file=sys.stderr)
        return None, ()


def smarthost(settings):
    relay = settings["smarthost"].copy()
    mode = relay["mode"]
    if mode == "none":
        return None
    if mode == "cluster":
        with agent.redis_connect(use_replica=True) as rdb:
            core = agent.get_smarthost_settings(rdb)
        if not core["enabled"]:
            return None
        tls = {"ssl": "implicit", "tls": "implicit", "starttls": "starttls", "none": "none"}
        relay = {"host": core["host"], "port": core["port"], "username": core["username"],
                 "tls": tls.get(core["encrypt_smtp"])}
        # Keep core's existing password separate from an operator's manual relay.
        path = PRIVATE / "cluster-relay"
        if relay["username"] and core["password"]:
            write_private(path, core["password"])
        else:
            path.unlink(missing_ok=True)
    if not HOSTNAME.fullmatch(relay["host"]) and mode != "cluster":
        raise InbuxaError("Invalid relay host")
    try:
        ipaddress.ip_address(relay["host"])
    except ValueError:
        if not HOSTNAME.fullmatch(relay["host"]):
            raise InbuxaError("Invalid cluster relay host") from None
    _, address = vpn()
    if mode == "cluster" and relay["host"] == address and relay["port"] in enabled_ports(settings).values():
        return None  # This instance is the cluster sender; do not route it into itself.
    if relay["tls"] is None or relay["username"] and relay["tls"] == "none":
        raise InbuxaError("The selected relay needs a supported TLS mode")
    if relay["username"] and not (PRIVATE / ("cluster-relay" if mode == "cluster" else "relay")).is_file():
        raise InbuxaError("Stage the outbound relay password in the protected file before saving")
    return relay


def render(settings, phase, mounts, *, cluster_password=False, cluster_runtime=False):
    public, maintenance = local_ports()
    network, host_loopback = rootless_network()
    published = [f"127.0.0.1:{public if phase == 'normal' else maintenance}:8080"]
    if phase == "normal":
        for name, port in enabled_ports(settings).items():
            target = LISTENERS[name][-1]
            published.append(f"0.0.0.0:{port}:{target}")
    env = {
        "INBUXA_PUBLIC_URL": public_url(settings),
        "INBUXA_ADMIN_URL": settings["admin_url"],
        "INBUXA_WEBMAIL_URL": settings["webmail_url"],
        "INBUXA_WEBMAIL_CLIENT_SECRET_FILE": "/run/secrets/webmail",
        "INBUXA_HTTP_USE_FORWARDED": "true",
        "INBUXA_HTTP_TRUSTED_PROXIES": f"{host_loopback}/32,127.0.0.1/32,::1/128",
        "INBUXA_HEALTHCHECK_URL": "http://127.0.0.1:8080/healthz/live",
    }
    if phase == "bootstrap":
        env["INBUXA_RECOVERY_ADMIN_FILE"] = "/run/secrets/bootstrap"
        mounts = (*mounts, "bootstrap")
    elif phase == "basic":
        env["INBUXA_HTTP_BASIC_AUTH"] = "all"
    mounts = (*mounts, "webmail")
    entrypoint = Path(__file__).resolve().parent.parent / "bin/inbuxa-entrypoint"
    options = [f"--volume={entrypoint}:/run/inbuxa-entrypoint:ro,z"]
    if cluster_runtime:
        from inbuxa_cluster import ROLES
        from inbuxa_cluster_ns8 import CONFIG_SECRET, mount, member
        env.update(INBUXA_HOSTNAME=f"ns8-{member()}", INBUXA_ROLE=ROLES[settings["cluster_role"]],
                   INBUXA_CONFIG_PATH="/run/secrets/cluster-store")
        options.append(mount(CONFIG_SECRET))
    for name in mounts:
        source = PRIVATE / ("cluster-relay" if name == "relay" and cluster_password else name)
        command("podman", "secret", "create", "--replace", f"inbuxa-{name}", str(source))
        options.append(f"--secret=inbuxa-{name},target={name},uid=2000,gid=2000,mode=0600")
    write_private(STATE / "inbuxa-ports.env",
                  f"INBUXA_NETWORK={network}\nINBUXA_PUBLISH=" +
                  " ".join(f"--publish={entry}" for entry in published) +
                  "\nINBUXA_MOUNTS=" + " ".join(options) + "\n")
    write_private(STATE / "inbuxa.env", "".join(f"{key}={value}\n" for key, value in env.items()))


def start(settings, phase, mounts=(), **kwargs):
    systemctl("stop", *UNITS)
    render(settings, phase, mounts, **kwargs)
    systemctl("start", *UNITS)
    port = local_ports()[0 if phase == "normal" else 1]
    Client(port).wait("live" if phase == "bootstrap" else "ready")
    return port


def announce(settings=None, relay_address=""):
    agent_id = os.environ["AGENT_ID"]
    metadata = {key.lower(): os.environ[key] for key in ("MODULE_ID", "MODULE_UUID")}
    with agent.redis_connect(privileged=True) as rdb:
        txn = rdb.pipeline()
        for service, event in SERVICES.items():
            key = f"{agent_id}/srv/{service}"
            txn.delete(key)
            if settings:
                common = {**metadata, "node": os.environ["NODE_ID"],
                          "mail_hostname": settings["hostname"], "mail_domain": settings["mail_domain"]}
                if service == "http/jmap" and settings["features"]["jmap"]:
                    url = public_url(settings)
                    txn.hset(key, mapping={**common, "url": url, "host": settings["host"],
                                           "port": "443" if url.startswith("https:") else "80",
                                           "oauth_client_id": "ihasmail-inbuxa",
                                           "admin_url": settings["admin_url"]})
                if service == "tcp/submission" and relay_address:
                    txn.hset(key, mapping={**common, "host": relay_address, "port": "25", "relay_only": "1"})
            txn.publish(f"{agent_id}/event/{event}", json.dumps(metadata))
        txn.publish(f"{agent_id}/event/mail-settings-changed", json.dumps(metadata))
        txn.execute()


def relay_accepts(vpn_address, hostname):
    # Exercise the actual unauthenticated port-25 RCPT policy; do not send DATA.
    try:
        with smtplib.SMTP(vpn_address, 25, local_hostname=hostname, timeout=5,
                          source_address=(vpn_address, 0)) as client:
            client.ehlo()
            code, _ = client.mail("")
            if code != 250:
                return False
            code, _ = client.rcpt("ns8-relay-check@example.net")
            return code in (250, 251)
    except (OSError, smtplib.SMTPException):
        return False


def configure(settings, *, recovering=False, route=True, keep_offline=False):
    if (STATE / "cluster.json").exists():
        from inbuxa_cluster_ns8 import configure as configure_cluster
        return configure_cluster(settings, route=route)
    if os.environ.get("INBUXA_DEPLOYMENT") == "cluster":
        raise InbuxaError("Restore the protected Inbuxa cluster profile before starting")
    create()
    network, address = vpn()
    mesh = ""
    if settings["features"]["cluster_relay"]:
        try:
            cidr = ipaddress.ip_network(network)
            if cidr.prefixlen == 0 or ipaddress.ip_address(address) not in cidr:
                raise ValueError
            mesh = str(cidr)
        except ValueError:
            raise InbuxaError("The cluster relay needs a valid VPN subnet and node address") from None

    config, mounts = directory(settings, recovering=recovering)
    relay = smarthost(settings)
    if relay and relay["username"]:
        mounts = (*mounts, "relay")
    certificate = all((PRIVATE / name).is_file() for name in ("mail-cert.pem", "mail-key.pem"))
    if certificate:
        mounts = (*mounts, "mail-cert.pem", "mail-key.pem")
    kwargs = {"cluster_password": settings["smarthost"]["mode"] == "cluster"}
    if SETTINGS.exists():
        announce()
    try:
        if not ADMIN.exists():
            port = start(settings, "bootstrap")
            admin = Client(port, basic=(PRIVATE / "bootstrap").read_text(), container=CONTAINER).bootstrap(
                settings["hostname"], settings["mail_domain"])
            write_private(ADMIN, json.dumps(admin))
        key = read_json(MAINTENANCE)
        port = start(settings, "maintenance" if key else "basic", mounts, **kwargs)
        if not key:
            admin = read_json(ADMIN)
            basic = Client(port, basic=f"{admin['username']}:{admin['secret']}", container=CONTAINER)
            key = basic.create_key()
            write_private(MAINTENANCE, json.dumps(key))
        client = Client(port, token=key["secret"], container=CONTAINER)
        if key.get("rotate"):
            replacement = client.create_key()
            write_private(MAINTENANCE, json.dumps(replacement))
            client.remove("ApiKey", key["id"])
            client = Client(port, token=replacement["secret"], container=CONTAINER)
        domain_id = registry.mail_domain(client, settings)
        registry.managed_directory(client, domain_id, config)
        registry.listeners(client, settings)
        registry.endpoint_policy(client, settings)
        registry.relay_policy(client, mesh)
        registry.outbound_relay(client, relay)
        if certificate:
            registry.mail_certificate(client)
        domains = sorted(obj["name"] for obj in client.objects("Domain"))
        if keep_offline:
            systemctl("stop", *UNITS)
            write_private(SETTINGS, json.dumps(settings))
            write_private(STATE / "discovery.json", json.dumps(domains))
            return
        start(settings, "normal", mounts, **kwargs)
        if mesh and not relay_accepts(address, settings["hostname"]):
            print("Port 25 did not accept a cluster SMTP relay probe; it will not be advertised",
                  file=sys.stderr)
            address = ""
        if route:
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
        systemctl("enable", UNITS[0])
        agent.set_env("INBUXA_MAIL_PORTS", ",".join(map(str, enabled_ports(settings).values())))
        write_private(SETTINGS, json.dumps(settings))
        write_private(STATE / "discovery.json", json.dumps(domains))
        (PRIVATE / "bootstrap").unlink(missing_ok=True)
        command("podman", "secret", "rm", "inbuxa-bootstrap", check=False, stderr=subprocess.DEVNULL)
        announce(settings, address if mesh else "")
    except Exception:
        # Never leave bootstrap/maintenance authentication or listeners running on failure.
        systemctl("stop", *UNITS, check=False)
        raise


def configuration():
    settings = merge(read_json(SETTINGS, {}))
    return {**settings, "configured": bool(settings["host"]) and not PENDING_RESTORE.exists(),
            "cluster_profile_staged": (STATE / "cluster.json").exists(),
            "has_webmail_client_secret": (PRIVATE / "webmail").is_file(),
            "has_smarthost_password": (PRIVATE / "relay").is_file(),
            "has_mail_certificate": (PRIVATE / "mail-key.pem").is_file(),
            "oidc_providers": oidc_providers()}


def pairing_config(settings):
    return {
        "module_uuid": os.environ["MODULE_UUID"], "url": public_url(settings) if settings["host"] else "",
        "mail_domain": settings["mail_domain"], "admin_url": settings["admin_url"],
        "webmail_url": settings["webmail_url"], "oauth_client_id": "ihasmail-inbuxa",
        "has_webmail_client_secret": (PRIVATE / "webmail").is_file(),
    }


def replacement_source(request):
    """Identify a same-node predecessor verified by the cluster's UUID index."""
    if not request.get("replace"):
        return "", ()
    original = request["environment"]
    uuid = original.get("MODULE_UUID")
    if not uuid or uuid != os.environ["MODULE_UUID"]:
        return "", ()
    with agent.redis_connect() as rdb:
        modules = rdb.hgetall("cluster/module_uuid")
        nodes = rdb.hgetall("cluster/module_node")
        sources = [module for module, value in modules.items()
                   if value == uuid and module != os.environ["MODULE_ID"]
                   and nodes.get(module) == os.environ["NODE_ID"]]
        if not sources:
            return "", ()
        if len(sources) != 1:
            raise InbuxaError("Cannot identify a unique same-node replacement source")
        source = sources[0]
        ports = rdb.hget(f"module/{source}/environment", "INBUXA_MAIL_PORTS") or ""
        return source, {int(port) for port in ports.split(",") if port.isdecimal()}


def finish_restore():
    pending = read_json(PENDING_RESTORE)
    if not pending:
        systemctl("disable", "--now", RESTORE_TIMER)
        return
    with agent.redis_connect() as rdb:
        if rdb.hget("cluster/module_uuid", pending["source"]) == pending["uuid"]:
            return
    settings = merge(read_json(SETTINGS, {}))
    if check_settings(settings):
        # Traefik removes its old route asynchronously. Retry, but never
        # bypass validation after the predecessor has gone.
        print("Restored Inbuxa is waiting for its route and mail ports to be free", file=sys.stderr)
        return
    configure(settings, recovering=True)
    PENDING_RESTORE.unlink()
    systemctl("disable", "--now", RESTORE_TIMER)


def apply_saved(*, restore=None, clone=False, route=True):
    if (restore is not None or clone) and (
            (STATE / "cluster.json").exists() or os.environ.get("INBUXA_DEPLOYMENT") == "cluster"
            or (restore or {}).get("environment", {}).get("INBUXA_DEPLOYMENT") == "cluster"):
        raise InbuxaError("Restore Inbuxa cluster data with the PostgreSQL and blob provider runbook")
    saved = read_json(SETTINGS)
    if not saved:
        return
    settings = merge(saved)
    if clone:
        # A duplicate must not take over the source web host, SMTP ports,
        # outbound credentials, or OAuth callback registrations.
        settings.update(host="", admin_url="", webmail_url="", lets_encrypt=False,
                        ldap_source="none", oidc_source="none", user_domain="")
        for key in ("smtp", "submission", "imap", "sieve", "pop3", "cluster_relay",
                    "ldap_integration", "oidc_integration"):
            settings["features"][key] = False
        settings["smarthost"]["mode"] = "none"
        write_private(SETTINGS, json.dumps(settings))
        write_private(PRIVATE / "webmail", secrets.token_urlsafe(48))
        key = read_json(MAINTENANCE)
        if key:
            write_private(MAINTENANCE, json.dumps({**key, "rotate": True}))
        boot_units = STATE / "default-target.clone-module"
        if boot_units.exists():
            retained = [unit for unit in boot_units.read_text().split() if unit not in UNITS]
            write_private(boot_units, "".join(f"{unit}\n" for unit in retained))
        return
    if not settings["host"]:
        return
    if restore is not None:
        settings["lets_encrypt"] = False
        source, source_ports = replacement_source(restore)
        if check_settings(settings, source=source, source_ports=source_ports):
            raise InbuxaError("Restored settings conflict with this node's routes or ports")
        if source:
            configure(settings, recovering=True, keep_offline=True)
            write_private(PENDING_RESTORE, json.dumps({"source": source, "uuid": os.environ["MODULE_UUID"]}))
            systemctl("enable", "--now", RESTORE_TIMER)
            return
    if PENDING_RESTORE.exists():
        return
    configure(settings, recovering=True, route=route)


def destroy():
    from inbuxa_cluster_ns8 import FILE_NAMES, TIMER
    systemctl("disable", "--now", TIMER, check=False)
    systemctl("stop", "inbuxa-cluster.service", check=False)
    systemctl("disable", "--now", RESTORE_TIMER, check=False)
    systemctl("disable", "--now", UNITS[0], check=False)
    systemctl("stop", *UNITS, check=False)
    announce()
    agent.remove_public_service(os.environ["MODULE_ID"])
    agent.bind_user_domains([])
    for name in (*POD_SECRETS, *FILE_NAMES):
        command("podman", "secret", "rm", f"inbuxa-{name}", check=False, stderr=subprocess.DEVNULL)
