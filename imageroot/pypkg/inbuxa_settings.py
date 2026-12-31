"""Public settings and validation, independent of the NS8 agent."""

from copy import deepcopy
import re
from urllib.parse import urlsplit


# Setting, published feature, Inbuxa listener name, protocol, implicit TLS.
LISTENERS = {
    "smtp": ("smtp", "smtp", "smtp", False, 25),
    "submissions": ("submission", "submissions", "smtp", True, 465),
    "submission": ("submission", "submission", "smtp", False, 587),
    "imaps": ("imap", "imaps", "imap", True, 993),
    "pop3s": ("pop3", "pop3s", "pop3", True, 995),
    "sieve": ("sieve", "sieve", "manageSieve", False, 4190),
}
FEATURES = {
    "jmap": True, "imap": False, "smtp": False, "submission": False,
    "pop3": False, "sieve": False, "caldav": True, "carddav": True,
    "webdav": True, "cluster_relay": False, "ldap_integration": False,
    "oidc_integration": False,
}
DEFAULTS = {
    "host": "", "http2https": True, "lets_encrypt": False,
    "mail_domain": "", "hostname": "", "admin_url": "", "webmail_url": "", "cluster_role": "all",
    "features": FEATURES,
    "mail_ports": {name: definition[-1] for name, definition in LISTENERS.items()},
    "disable_caldav": False, "disable_carddav": False, "ldap_source": "none",
    "oidc_source": "none", "user_domain": "", "oidc_provider": "",
    "oidc_audience": "",
    "smarthost": {"mode": "none", "host": "", "port": 587,
                  "username": "", "tls": "starttls"},
}
HOSTNAME = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


def merge(*documents):
    """Apply partial edits without persisting unknown fields or credentials."""
    settings = deepcopy(DEFAULTS)
    for document in documents:
        for key, value in document.items():
            if key not in settings:
                continue
            if isinstance(settings[key], dict):
                settings[key].update({name: item for name, item in value.items()
                                      if name in settings[key]})
            else:
                settings[key] = value
    for key in ("host", "hostname", "mail_domain", "user_domain"):
        settings[key] = settings[key].strip().lower()
    return settings


def enabled_ports(settings):
    return {name: settings["mail_ports"][name] for name, definition in LISTENERS.items()
            if settings["features"][definition[0]] and settings["mail_ports"][name]}


def origin_ok(value):
    if not value or any(character.isspace() for character in value):
        return False
    try:
        parts = urlsplit(value)
        return (parts.scheme == "https" and HOSTNAME.fullmatch(parts.hostname or "")
                and not parts.username and not parts.password
                and parts.netloc == (parts.hostname + (f":{parts.port}" if parts.port else ""))
                and not parts.path and not parts.query and not parts.fragment)
    except ValueError:
        return False


def validate(settings, reserved=()):
    def error(field, code):
        errors.append({"field": field, "parameter": field, "error": code})

    errors = []
    for field in ("host", "mail_domain", "hostname"):
        if not HOSTNAME.fullmatch(settings[field]):
            error(field, "host_format")
    for field in ("admin_url", "webmail_url"):
        if settings[field] and not origin_ok(settings[field]):
            error(field, "origin_format")

    ports = enabled_ports(settings)
    for name, port in ports.items():
        if port < 23 or port > 65535 or port in reserved:
            error(f"mail_ports.{name}", "invalid_port")
        elif list(ports.values()).count(port) > 1:
            error(f"mail_ports.{name}", "duplicate_port")
    features = settings["features"]
    if features["cluster_relay"] and ports.get("smtp") != 25:
        error("features.cluster_relay", "relay_requires_port_25")
    ldap = features["ldap_integration"] and settings["ldap_source"]
    oidc = features["oidc_integration"] and settings["oidc_source"]
    if (ldap == "ns8_account_domain" or oidc == "ns8_idp") and not HOSTNAME.fullmatch(settings["user_domain"]):
        error("user_domain", "host_format")
    if ldap == "ns8_account_domain" and oidc == "ns8_idp":
        error("oidc_source", "one_managed_directory")
    if oidc == "ns8_idp" and not (settings["oidc_provider"] and settings["oidc_audience"]):
        error("oidc_audience", "oidc_registration_required")
    if settings["smarthost"]["mode"] == "manual":
        if not HOSTNAME.fullmatch(settings["smarthost"]["host"]):
            error("smarthost.host", "host_format")
        if settings["smarthost"]["username"] and settings["smarthost"]["tls"] == "none":
            error("smarthost.tls", "relay_credentials_require_tls")
    return errors
