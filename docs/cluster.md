# Inbuxa 27.1 cluster mode

Inbuxa instances can share one PostgreSQL database, one NATS coordinator,
and either PostgreSQL blobs or one S3 bucket. Without a staged cluster
profile, the module uses its local RocksDB datastore. Updating a standalone
module does not enroll it in a cluster or move its data.

## Providers and credentials

1. Use a quorum-capable [NS8 PostgreSQL 19 cluster][pg]: two data nodes and
   a witness, or three data nodes. Inbuxa reads `srv/tcp/postgresql19c`,
   selects records with the configured `cluster_id` and `ha_mode=cluster`,
   and uses the read-write `port` over WireGuard. It prefers a provider on
   its own node and checks other endpoints for the same identity if that
   one is down. Use a dedicated database and a different login per Inbuxa
   module, with all clients working as the database's common owner role.
2. Dedicate an [NS8 NATS module][nats] to each Inbuxa cluster. All members
   use the same NATS username and password in this provider. Give that
   login publish and subscribe on `stwt.agora` only. This is **Core NATS**,
   not a JetStream stream. Inbuxa does not namespace the subject by
   cluster ID. Do not authorize any unrelated NATS client on the subject.
3. For S3, provision a dedicated bucket in [NS8 Garage][garage] (or a
   compatible S3 service) and issue bucket-scoped read/write keys. Use a
   HTTPS endpoint trusted by the image's CA store and the provider's region; Inbuxa uses path-style
   requests. Garage's admin token and `s3-backup-config` are not application
   credentials. For SQL blobs, no second datastore is needed: `BlobStore:
   Default` uses the same PostgreSQL store and the same connection pool.

The PostgreSQL and NATS grant actions normally return passwords in
Redis-backed task output. Do not run credential-producing tasks for this
deployment. On the provider's NS8 node, an administrator can run the
provider's installed provisioning step directly under `runagent`, with
stdout redirected to a new private file. The following examples refer to
the reviewed provider revisions at the end of this page. Run as a trusted
NS8 administrator; keep file creation under `umask 077`.

```bash
# In a root-only directory on the PostgreSQL provider's node:
umask 077
runagent -m postgresql19c1 sh -c 'exec "$AGENT_INSTALL_DIR/actions/grant-database/20grant"' \
  > pg-inbuxa1.json <<'JSON'
{"client_id":"inbuxa1","database":"mail_example"}
JSON

# Repeat for each added Inbuxa module, with a unique client_id and "share":true.
# On the NATS provider's node, once for the cluster:
runagent -m nats1 sh -c 'exec "$AGENT_INSTALL_DIR/actions/grant-client/20grant"' \
  > nats-mail-example.json <<'JSON'
{"client_id":"mail_example","publish":["stwt.agora"],"subscribe":["stwt.agora"]}
JSON
```

These scripts rotate credentials when rerun; copy the passwords to each
intended node using the site's approved private transfer or vault. Remove
the temporary JSON files after staging. Never paste passwords into
`api-cli` input. On each Inbuxa node, stage the necessary private values
using stdin, for example:

```bash
jq -r .password pg-inbuxa1.json | runagent -m inbuxa1 inbuxa-stage-secret pg-password
jq -r .password nats-mail-example.json | runagent -m inbuxa1 inbuxa-stage-secret nats-password
runagent -m inbuxa1 inbuxa-stage-secret webmail < /root/inbuxa-webmail-secret
runagent -m inbuxa1 inbuxa-stage-secret seed-admin < /root/inbuxa-initial-admin
```

Share the **same Webmail client secret** across the Server members and
their paired Webmail. `seed-admin` is only needed on a fresh initializer
and is removed after a successful seed. With S3, stage `s3-access-key`
and `s3-secret-key`. Before publishing TLS mail ports, stage
`mail-cert.pem` and `mail-key.pem` on all members that use the registry
certificate. For a cluster initialized without those files, first set a
default certificate referencing `/run/secrets/mail-cert.pem` and
`/run/secrets/mail-key.pem` in the shared registry. Traefik's certificate
is for the HTTPS route; it is not
automatically copied to mail listeners. Follow the certificate renewal
procedure for every member that uses the files.

## Initialize and add members

On a fresh, unconfigured Inbuxa instance:

```bash
runagent -m inbuxa1 inbuxa-cluster stage <<'JSON'
{
  "id":"24786163-c950-41de-8b95-1de3313843ca",
  "admission":"initialize",
  "postgres_cluster":"postgresql19c1",
  "database":"mail_example",
  "pg_user":"inbuxa1",
  "nats_module":"nats1",
  "nats_user":"mail_example",
  "blobs":"sql",
  "pool":16
}
JSON
```

Generate your own cluster UUID. To use Garage, set `"blobs":"s3"` and add
`s3_endpoint` (such as `https://s3.example.org`), `s3_region`, and `s3_bucket`.
The profile is immutable for the lifetime of that installed module.
Changing providers or the storage type requires a planned data move.

Then save Settings. The first save reserves an empty database, seeds the
shared registry, and requires Inbuxa's data/blob/NATS checks to succeed
before marking the cluster ready. If a seed partially fails, the pending
database remains fenced. For an unused setup, investigate the failure and
retry the same seed; where upstream refuses a partial seed, have the DBA
replace **only the dedicated empty-test database** and retry. Do not reuse
this procedure on a database that may contain mail.

For a peer, install another Inbuxa Server on a different NS8 node. Get its
UUID from `runagent -m inbuxa2 printenv MODULE_UUID`, then on the
initializer run `runagent -m inbuxa1 inbuxa-cluster approve <peer-uuid>`.
Stage the same profile on the peer, changing `admission` to `join` and
`pg_user` to the peer's dedicated login. Save the peer's local ingress
settings. It refuses an empty, pending, different, or unapproved cluster.
The node's upstream lease hostname derives from its NS8 module UUID.

Roles select background work:

- **All tasks** runs all upstream work.
- **Front** accepts client protocols and leaves background work to other members.
- **MTA** accepts enabled mail ports and runs outbound delivery.
- **Core** runs other background work, leaves outbound delivery to MTA
  or All, and publishes neither a Traefik route nor mail ports. Clear the
  local JMAP and mail selections for a Core member.

Keep at least one eligible member for each type of work; for redundancy
keep at least two. The shared registry owns actual listeners, domains,
directory and relay policy. Local Settings controls the member's port
publications and role. Automatic NS8 LDAP/IdP and smarthost reconciliation
belongs to standalone mode; use the shared Native Inbuxa Admin controls
for those settings in cluster mode. Admin and Webmail remain the existing
separate modules.

## Traffic and failure boundaries

The NS8 HTTPS backend binds on loopback; only a public-role member gets
a Traefik route. For a shared hostname use an external health-aware
load balancer or managed ingress in front of those members. Check
`/healthz/ready` on the backends. Plan SMTP MX, client port placement,
certificates, PTR and outbound SPF separately. One service can own a
standard mail port per NS8 host. Keep client IPs intact; the module does
not provision a PROXY v2 listener or automatically grant cluster SMTP relay.

The database is the durable authority, not Redis or NATS. With working
quorum, Patroni/HAProxy handles primary promotion; existing SQL sessions
can fail while the primary changes. The Inbuxa timer checks for another
usable read-write endpoint and restarts only the affected local member
when the endpoint changes. NATS reconnects, but Core NATS messages
published while disconnected are not replayed. `ns8-nats` as reviewed is
a singleton and remains a coordination failure point. A single Garage
node is also a storage failure point. Membership and leases do not
provide load balancing or protect an external storage service.

Use `pool` to budget PostgreSQL connections: sum each configured member's
pool against the provider's `max_connections`, and keep headroom for
preflight probes, rolling starts, DBA jobs, and other clients. Do not use
`ro_port` with this integration. RC.74 exposes a pool for every configured
read replica, tests that each is a standby in recovery, compares lag and
identity, and falls back to the primary. The provider's `ro_port` may
select the primary and can change its backend between connections; it is
not a fixed read replica. No replica routes are configured by this module.

Before removing a member, drain its ingress, stop it and remove it from
NS8. Transfer the initializer's authority first if it is being removed:
`runagent -m inbuxa1 inbuxa-cluster transfer <approved-successor-uuid>`.
On the remaining owner, clear the removed UUID using `inbuxa-cluster
remove <peer-uuid>`. Disable the removed member's PostgreSQL login
(the provider handles matching NS8 client IDs on `module-removed`), and
revoke its S3 key if it had a unique one. If a node is lost, fence its
access to the provider before trusting its removal. NATS credentials are
shared: rotate across remaining members as one change if a removed node
is not trusted. The module does not delete the database, mailbox objects,
or shared NATS user on removal. Upstream reports stale leases after
roughly three minutes and cleans up inactive leases after a day.

## Backup, updates and migration

For cluster backups, drain writes and stop every Server member before
taking a PostgreSQL backup and, if used, a matching Garage snapshot.
Save the per-member profiles and credentials in the private backup
system. Record the PostgreSQL cluster identity and W/R endpoints, NS8
member UUIDs, member roles, and the NATS endpoint/user. Before restoration
or a store-layout change, disable the members' systemd units as well, so
a host reboot cannot restart them against a partially restored database. The NS8
module dump/restore/clone workflow is for standalone data only; it does
not back up a shared datastore. For disaster recovery, restore into
isolated providers first; restore the recorded membership and cluster
identity together with the application database. With replacement NS8
UUIDs, have the DBA verify the original cluster UUID and update
`ns8_inbuxa.identity.owner_id` and the allowlist in `ns8_inbuxa.members`
together in a transaction while no Server member is running. Repoint
traffic only after verifying mail and readiness.

Keep the PostgreSQL cluster ID, NATS module ID and (for S3) the bucket
name and endpoint stable during recovery. Replacing those provider
identities changes the profile checked against the database, and requires
an offline re-enrollment rather than an unattended restore.

For a rolling update, take a coordinated backup and drain/restart one
member at a time. `--upgrade-plan` on the new image must report no layout
change for automatic cluster startup. If it reports a layout change,
take the cluster down, fence all members, acknowledge the upstream plan
and run `--upgrade-store` once from an isolated container with the new
image and the prepared store configuration. Verify the result before
restarting members. If an older image cannot read the new layout, restore
the coordinated pre-update snapshot before rolling back.

**Move existing RocksDB data with an offline export/import, not a settings
change.** Take and verify the normal NS8 snapshot. Drain traffic and stop the
standalone instance, preserving its volumes, configuration, and all
credentials. With the pinned RC, run `inbuxa --export /transfer --config
/etc/inbuxa/config.json` in a one-shot container using the standalone
config/data volumes and a protected writable transfer volume. Verify that
`/transfer/export.json` exists and that `/transfer/export.unfinished` does
not. Transfer the whole directory, preserving the manifest and file
permissions. Provision a separate, empty PostgreSQL database;
stage a fresh initializer with SQL blobs and use `inbuxa-cluster
reserve-import` instead of saving Settings. It prepares the protected
`inbuxa-cluster-store` and PostgreSQL password Podman secrets without
starting or seeding a server.

Run the **same RC** in a one-shot container with the transfer mounted
read-only, both destination secrets mounted as the `inbuxa` user
(UID/GID 2000), and `--import /transfer --config
/run/secrets/cluster-store`. The upstream importer refuses data in the
target key ranges; never import onto a live/seeded cluster. With ingress
still fenced, start one temporary container against the imported database
with its HTTP port published to loopback only and the transferred
Webmail/directory/certificate secret files available. Sign in using an
imported administrator account; check domains, accounts, queued messages,
sample messages and blobs, and registry file references. Set the shared
NATS `Coordinator` and create the `ns8-front`, `ns8-mta`, and `ns8-core`
roles (or start the first member with All). Stop the temporary server.
`inbuxa-cluster finish-import` checks the shared dependencies and marks
the reserved store ready; then save the initializer's Settings and add
peers. Inbuxa rebuilds the search index after import. Check messages
by listing the mailbox and downloading attachments; a subject search
can miss imported mail until indexing finishes on a member that runs
background tasks. Keep the migrated deployment on SQL blobs. A subsequent
blob move needs a separately rehearsed migration and profile transition.

For cutover, switch DNS/ingress only after verifying authentication, mail
protocols, client redirects and a new message on more than one member.
Keep the old instance stopped until recovery is no longer required. Before
the target takes writes, rollback is to stop the target and restore the
old ingress and instance. After target writes, rolling back to the old
RocksDB data loses those writes unless they are exported or reconciled.

## Verified references

- Inbuxa Server source: `v27.1-rc.74` (`2d56124`); matching image tag is
  `27.1-rc.74`, index `sha256:e37e273984cd3ea1c76fa83ca8161a4fb3ca41d30bcfb0eb187fdc77f6fdcbae`
  (Linux amd64/arm64).
- [Official Inbuxa charts][charts] (`f1d9e29`), whose release suite pins
  an earlier Server RC, describe role groups, a one-time seed, preflight
  dependency checks, serialized layout updates, and S3 exports. Exact
  settings here are from the RC.74 source/schema.
- [PostgreSQL 19][pg] `3a10502`, [NATS][nats] `f64851a`, [Garage][garage]
  `abaab17`; Carbonio `6200aac` and KumoMTA `0af8a24` are the references
  for local role placement, provider boundaries, and membership lifecycle.

[charts]: https://github.com/inbuxa/inbuxa-charts
[pg]: https://github.com/geniusdynamics/ns8-postgresql19c
[nats]: https://github.com/geniusdynamics/ns8-nats
[garage]: https://github.com/geniusdynamics/ns8-garage
