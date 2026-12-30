"""Reconcile the Inbuxa records that are owned by NS8."""

from inbuxa_settings import LISTENERS, enabled_ports


def file_reference(name):
    return {"@type": "File", "filePath": f"/run/secrets/{name}"}


def named(client, kind, field, value):
    return next((obj for obj in client.objects(kind) if obj.get(field) == value), None)


def listeners(client, settings):
    current = {obj["name"]: obj for obj in client.objects("NetworkListener")}
    ports = enabled_ports(settings)
    for name, (_, listener, protocol, implicit_tls, target) in LISTENERS.items():
        existing = current.get(listener)
        if name in ports:
            if existing and existing["protocol"] != protocol:
                client.remove("NetworkListener", existing["id"])
                existing = None
            client.upsert("NetworkListener", existing, {
                "name": listener, "protocol": protocol, "bind": {f"[::]:{target}": True},
                "useTls": True, "tlsImplicit": implicit_tls,
            })
        elif existing:
            client.remove("NetworkListener", existing["id"])


def paths(*prefixes):
    return " || ".join(f"path == '{path}' || starts_with(path, '{path}/')" for path in prefixes)


def endpoint_policy(client, settings):
    features = settings["features"]
    blocked = []
    if not features["jmap"]:
        blocked.extend(("/jmap", "/.well-known/jmap"))
    if not features["caldav"] or settings["disable_caldav"]:
        blocked.extend(("/dav/cal", "/.well-known/caldav"))
    if not features["carddav"] or settings["disable_carddav"]:
        blocked.extend(("/dav/card", "/.well-known/carddav"))
    if not features["webdav"]:
        blocked.extend(("/dav/file", "/dav/collection"))
    if settings["disable_caldav"] or settings["disable_carddav"]:
        blocked.append("/api/dav")
    current = client.singleton("Http")["allowedEndpoints"]
    rules = [rule for rule in current["match"].values()
             if not rule["if"].startswith("('ns8-inbuxa' == 'ns8-inbuxa') && ")]
    if blocked:
        rules.insert(0, {"if": "('ns8-inbuxa' == 'ns8-inbuxa') && "
                         f"({paths(*blocked)})",
                         "then": "403"})
    client.update("Http", {"useXForwarded": True, "allowedEndpoints": {
        "match": {str(index): rule for index, rule in enumerate(rules)},
        "else": current["else"],
    }})


def relay_policy(client, network):
    # The rootless network preserves the TCP source address. Never grant
    # relay based on a proxy header or the rootless gateway's address.
    rules = {}
    if network:
        rules["0"] = {"if": f"listener == 'smtp' && is_ip_in_cidr(remote_ip, '{network}')",
                      "then": "true"}
    client.update("MtaStageRcpt", {"allowRelaying": {
        "match": rules, "else": "!is_empty(authenticated_as)",
    }})


def mail_domain(client, settings):
    name = settings["mail_domain"]
    existing = named(client, "Domain", "name", name)
    if existing:
        domain_id = existing["id"]
    else:
        domain_id = client.upsert("Domain", None, {
            "name": name, "description": "NS8 primary mail domain",
            "dkimManagement": {"@type": "Manual"}, "dnsManagement": {"@type": "Manual"},
            "certificateManagement": {"@type": "Manual"},
        })
    client.update("SystemSettings", {"defaultHostname": settings["hostname"],
                                     "defaultDomainId": domain_id})
    return domain_id


def managed_directory(client, domain_id, config):
    description = "NS8 managed sign-in directory"
    existing = named(client, "Directory", "description", description)
    if config:
        # Directory variants cannot safely be patched into another variant.
        previous = existing
        if existing and existing["@type"] != config["@type"]:
            previous = None
        directory_id = client.upsert("Directory", previous, {"description": description, **config})
        client.update("Domain", {"directoryId": directory_id}, domain_id)
        client.update("Authentication", {"directoryId": directory_id})
        if existing and previous is None:
            client.remove("Directory", existing["id"])
    elif existing:
        directory_id = existing["id"]
        for domain in client.objects("Domain"):
            if domain.get("directoryId") == directory_id:
                client.update("Domain", {"directoryId": None}, domain["id"])
        if client.singleton("Authentication").get("directoryId") == directory_id:
            client.update("Authentication", {"directoryId": None})
        client.remove("Directory", directory_id)


def outbound_relay(client, relay):
    name = "ns8-smarthost"
    route = named(client, "MtaRoute", "name", name)
    strategy = client.singleton("MtaOutboundStrategy")
    routing, tls = strategy["route"], strategy["tls"]
    tls_rules = [entry for entry in tls["match"].values() if entry["then"] != f"'{name}'"]
    if relay:
        client.upsert("MtaRoute", route, {
            "@type": "Relay", "name": name, "address": relay["host"], "port": relay["port"],
            "protocol": "smtp", "allowInvalidCerts": False, "implicitTls": relay["tls"] == "implicit",
            "authUsername": relay["username"] or None,
            "authSecret": file_reference("relay") if relay["username"] else {"@type": "None"},
        })
        routing["else"] = f"'{name}'"
        if relay["tls"] != "implicit":
            strategy_record = named(client, "MtaTlsStrategy", "name", name)
            client.upsert("MtaTlsStrategy", strategy_record, {
                "name": name, "startTls": "require" if relay["tls"] == "starttls" else "disable",
                "allowInvalidCerts": False,
            })
            tls_rules.insert(0, {"if": f"mx == '{relay['host']}'", "then": f"'{name}'"})
    elif routing["else"] == f"'{name}'":
        routing["else"] = "'mx'"
    tls["match"] = {str(index): entry for index, entry in enumerate(tls_rules)}
    client.update("MtaOutboundStrategy", {"route": routing, "tls": tls})
    if not relay and route:
        client.remove("MtaRoute", route["id"])


def mail_certificate(client):
    properties = {"certificate": file_reference("mail-cert.pem"),
                  "privateKey": file_reference("mail-key.pem")}
    existing = next((entry for entry in client.objects("Certificate")
                     if entry.get("certificate") == properties["certificate"]), None)
    certificate_id = client.upsert("Certificate", existing, properties)
    client.update("SystemSettings", {"defaultCertificateId": certificate_id})
