"""Local-only Inbuxa registry and front-end API client."""

import base64
import json
import subprocess
import time
from urllib.error import URLError
from urllib.request import HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPHandler, OpenerDirector, Request


CORE = "urn:ietf:params:jmap:core"
REGISTRY = "urn:inbuxa:jmap:registry"


class InbuxaError(RuntimeError):
    pass


class Client:
    def __init__(self, port, *, basic=None, token=None, container=None):
        self.url = f"http://127.0.0.1:{port}"
        self.container = container
        self.authorization = ""
        if basic:
            encoded = base64.b64encode(basic.encode()).decode()
            self.authorization = f"Basic {encoded}"
        if token:
            self.authorization = f"Bearer {token}"

    def request(self, path, payload=None):
        if self.container:
            # Use Inbuxa's maintenance path on the container's own loopback.
            # Curl's config and request body share stdin; neither auth header
            # nor payload is visible in process arguments or Podman metadata.
            config = [f"url = {json.dumps('http://127.0.0.1:8080' + path)}",
                      f"header = {json.dumps('Authorization: ' + self.authorization)}"]
            if payload is not None:
                config.extend(('header = "Content-Type: application/json"',
                               f"data-binary = {json.dumps(json.dumps(payload))}"))
            result = subprocess.run(
                ["podman", "exec", "-i", self.container, "curl", "-fsS", "--noproxy", "*",
                 "--max-time", "10", "--config", "-"],
                input=("\n".join(config) + "\n").encode(), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            if result.returncode:
                raise InbuxaError(f"Inbuxa maintenance request failed at {path}")
            return result.stdout
        # No proxy and no redirect handler: credentials only go to loopback.
        opener = OpenerDirector()
        for handler in (HTTPHandler(), HTTPDefaultErrorHandler(), HTTPErrorProcessor()):
            opener.add_handler(handler)
        headers = {"Content-Type": "application/json"}
        if self.authorization:
            headers["Authorization"] = self.authorization
        data = None if payload is None else json.dumps(payload).encode()
        try:
            with opener.open(Request(self.url + path, data, headers), timeout=10) as response:
                return response.read(8 * 1024 * 1024)
        except (URLError, OSError):
            raise InbuxaError(f"Inbuxa request failed at {path}") from None

    def wait(self, endpoint):
        for _ in range(90):
            try:
                self.request(f"/healthz/{endpoint}")
                return
            except InbuxaError:
                time.sleep(1)
        raise InbuxaError(f"Inbuxa did not become {endpoint}")

    def call(self, method, params, capability=REGISTRY):
        body = self.request("/jmap", {
            "using": [CORE, capability], "methodCalls": [[method, params, "0"]],
        })
        response, result, tag = json.loads(body)["methodResponses"][0]
        if response != method or tag != "0" or any(
            result.get(key) for key in ("notCreated", "notUpdated", "notDestroyed")
        ):
            # Registry error descriptions may echo submitted values.
            raise InbuxaError(f"Inbuxa rejected {method}")
        return result

    def get(self, kind, ids):
        return self.call(f"x:{kind}/get", {"ids": ids})["list"]

    def singleton(self, kind):
        return self.get(kind, ["singleton"])[0]

    def update(self, kind, fields, object_id="singleton"):
        self.call(f"x:{kind}/set", {"update": {object_id: fields}})

    def remove(self, kind, object_id):
        self.call(f"x:{kind}/set", {"destroy": [object_id]})

    def objects(self, kind):
        position = 0
        while True:
            ids = self.call(f"x:{kind}/query", {"position": position, "limit": 100})["ids"]
            if not ids:
                return
            yield from self.get(kind, ids)
            position += len(ids)

    def upsert(self, kind, existing, fields):
        if existing:
            fields = {key: value for key, value in fields.items() if key not in ("name", "@type")}
            self.update(kind, fields, existing["id"])
            return existing["id"]
        return self.call(f"x:{kind}/set", {"create": {"record": fields}})["created"]["record"]["id"]

    def bootstrap(self, hostname, domain):
        self.singleton("Bootstrap")
        result = self.call("x:Bootstrap/set", {"update": {"singleton": {
            "serverHostname": hostname, "defaultDomain": domain,
            "generateDkimKeys": True, "requestTlsCertificate": False,
            "tracer": {"@type": "Stdout", "enable": True, "level": "info",
                       "ansi": False, "multiline": False, "lossy": False,
                       "events": {}, "eventsPolicy": "exclude"},
            "dataStore": {"@type": "RocksDb", "path": "/var/lib/inbuxa"},
        }}})["updated"]["singleton"]
        if not result.get("username") or not result.get("secret"):
            raise InbuxaError("Bootstrap returned no permanent administrator")
        return {key: result[key] for key in ("username", "secret")}

    def create_key(self):
        return self.call("x:ApiKey/set", {"create": {"key": {
            "description": "NS8 local maintenance",
            "allowedIps": {"127.0.0.1/32": True, "::1/128": True},
            "permissions": {"@type": "Inherit"},
        }}})["created"]["key"]
