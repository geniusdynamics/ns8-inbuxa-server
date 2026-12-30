# Inbuxa Server for NethServer 8

Inbuxa provides mail, calendars, contacts and files through JMAP, DAV and
optional mail listeners. This rootless module requires NS8 core 3.20.1 or newer
and runs the pinned Inbuxa 27.1 RC. Standalone uses embedded RocksDB.
For a shared PostgreSQL, NATS, and SQL or S3 deployment, see the
[cluster setup and migration guide](docs/cluster.md).

## Install and configure

Install **Inbuxa Server** from the Software Center and open **Settings**.
Set the public JMAP hostname, primary email domain and SMTP hostname. Point
public DNS at the node and request a Traefik certificate or install one in
NS8. Keep browser clients on HTTPS. The first save bootstraps Inbuxa on a
separate loopback port before publishing the route or mail listeners.

The initial administrator record is in `state/private/admin.json` in the
module's home. Retrieve it using privileged node access and store it in a
password manager. Create regular mail accounts and manage mail domains, DKIM,
spam policy and advanced directories in Inbuxa Admin.
Before assigning an external directory to the primary domain, provision a
working administrator sign-in for that directory. Assigning the directory
changes password authentication for the bootstrap administrator's domain.

Mail listeners are opt-in. Host port `0` leaves a listener unpublished; an
override changes the **host** port, not the protocol or the container port.
SMTP mail delivery uses port 25. Submission uses 465 (implicit TLS) or 587
(STARTTLS); IMAP and POP3 use implicit TLS. Install a mail TLS certificate
covering the SMTP hostname before opening these services to clients. The
Traefik HTTPS certificate is managed independently. Stage mail certificate
and key files with `inbuxa-stage-secret mail-cert.pem` and
`inbuxa-stage-secret mail-key.pem`, then save Settings. Repeat on renewal.
The Traefik certificate action returns the private key through task output,
so this module does not call it.

For public mail delivery configure MX, PTR, SPF, DKIM and DMARC with your DNS
provider. To use the server as the NS8 notification smarthost, enable SMTP on
host port 25 and enable **Accept NS8 cluster notifications**. The module
limits unauthenticated relay to the cluster subnet and publishes the NS8
relay service only if an unauthenticated SMTP recipient probe from the
node's VPN address succeeds. Public SMTP is still available for delivery to
local domains. Do not expose cluster VPN addresses on public interfaces.

To set an authenticated manual outbound relay, stage its password locally
using `inbuxa-stage-secret relay`, then save Settings. Require STARTTLS or
implicit TLS. Cluster mode uses the existing NS8 smarthost configuration.

## Admin and Webmail pairing

Set the approved HTTPS Admin and Webmail origins in Server Settings. Inbuxa
registers the first-party OAuth callbacks at startup (`/oauth/callback` for
Admin and `/api/auth/callback` for Webmail). Use the public server URL as Admin's
API base URL.

Configure Webmail with the same confidential client credential as the server.
Use a password manager or an approved protected file transfer and install the
same value with the node-local helpers for each module. For example, on the
server node (the input file must be protected and supplied via stdin):

```bash
runagent -m inbuxa1 inbuxa-stage-secret webmail < /secure/path/webmail-client-secret
```

Save Server Settings to activate the staged credential. This workflow applies
whether the modules run on the same node or different nodes. No credential
travels in an NS8 task, Redis service record, or browser form.

When enabled, `module/<id>/srv/http/jmap` contains `module_id`, `module_uuid`,
`node`, `mail_hostname`, `mail_domain`, `url` (public origin), `host` (public
DNS name), `port` (`443` or `80`), `oauth_client_id` (`ihasmail-inbuxa`), and
`admin_url` (empty if unset). The public origin is the reachable endpoint;
the backend port is loopback only. Consumers can refresh on `jmap-changed`
and `mail-settings-changed`.

`get-webmail-client-config` returns `module_uuid`, `url`, `mail_domain`,
`admin_url`, `webmail_url`, `oauth_client_id` and
`has_webmail_client_secret`. The `pairing` role (`inbuxa@any:pairing`) allows
`register-webmail-client` with `{"webmail_url":"https://…"}`. It confirms the
origin already approved by the operator and returns the same public metadata.
It cannot set callbacks, transfer credentials or delegate ownership.

## Identity and compatibility

Select **NS8 account domain** to bind the module to LDAP through NS8's local
proxy. Active Directory and RFC2307 mappings are provided. For an NS8 OIDC
provider, register the client on the provider and enter its audience in
Server Settings. The NS8 `register-client` action returns its client secret
in task output, so the server does not invoke it. Inbuxa's OIDC directory
validates bearer tokens; it does not implement a federated browser sign-in
redirect. External directories and advanced mappings are managed in Admin.
Configure one NS8-managed directory for the primary domain.

Inbuxa Webmail cannot connect to an NS6 IMAP/SMTP-only mailbox server. NS6
can exchange SMTP mail with Inbuxa in the ordinary way; an IMAP client can
connect to Inbuxa when IMAP over TLS is enabled and it has a supported
Inbuxa credential, such as an app password. There is no NS6 mailbox
migration, shared identity, or automatic SOGo/WebTop/Roundcube integration.
The module does not advertise NS8 IMAP service records or expose master
credentials. Use the CalDAV/CardDAV overrides when another client stack
supplies calendars or contacts.

## Backup, restore, and removal

Configure an NS8 backup job. The backup stops the pod while copying the two
volumes, then starts it again. It includes configuration, mail data and
credentials that must survive a restore, so protect the backup repository.
Restore keeps the configured host but disables automatic Let's Encrypt
issuance until DNS is ready. If the bound account domain is unavailable, a
restore can start with local authentication; reapply settings when the
domain returns. In a same-node replacement, the restored instance prepares
its datastore and waits for NS8 to remove the original instance before
rechecking and reclaiming its hostname and mail ports. Check the restored
instance's status after the restore task completes. A clone copies server
data but starts unconfigured: approve
a new public host, mail ports and OAuth origins before starting it.

Remove the instance through the Software Center. For diagnostics inspect
the NS8 Tasks and System Logs pages and the container health endpoints
`/healthz/live` and `/healthz/ready`. Module administrators can use
`runagent -m inbuxa1 systemctl --user status inbuxa-server.service`.
