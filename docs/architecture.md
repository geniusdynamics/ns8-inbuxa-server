# Runtime and provider boundaries

For the shared PostgreSQL, NATS and blob-store topology, see
[cluster mode](cluster.md). The lifecycle below describes standalone.

The module reserves two host TCP ports. The first is published only on
loopback and is the backend of the Traefik route. The second is available only
while the module bootstraps or applies registry settings. At that point the
Traefik backend and all mail bindings are absent. The module provisions a
JMAP maintenance key restricted to the container's loopback. It is stored
with the RocksDB backup so the module can reconfigure or restore even when
the bootstrap administrator's domain uses an unavailable directory. Clones
rotate the key in their own datastore on first configuration.

The settings file contains only public settings. Credentials live under
`state/private` and are mounted into the Inbuxa process with Podman secrets.
Registry file references let Inbuxa read its LDAP bind password, outbound
relay password and optional mail certificate without storing those values in
its registry. Inbuxa 27.1 reads the bootstrap and Webmail credentials
directly from the files named by its `_FILE` environment variables.

Traffic from clients reaches the Inbuxa HTTP listener through Traefik.
Source-preserving rootless networking is required for the port-25 SMTP
relay allowlist: the SMTP server must see the original VPN client source.
The SMTP service provider record advertises only the relay purpose, with
`relay_only=1`. Unmodified NS8 webmail consumers use a separate mail-provider
authorization and credential contract that this module does not implement.

See the [README](../README.md#admin-and-webmail-pairing) for the front-end
discovery contract and [backup and restore](../README.md#backup-restore-and-removal)
for the lifecycle contract.
