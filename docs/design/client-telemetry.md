# Client IP, user agent and referer in OData request events

Status (2026-12-12): capture is live (`opteryx-shared-services` 0.3.10).
`ops.odata_events` carries `client_ip`, `referer`, country/ASN/hosting flags,
`is_crawler`, `is_bot` and `geo_db_version`, filled by the ingest task from
`opteryx.reference.ip_ranges` (DB-IP Lite, IPv4 only, monthly; "IP geolocation by
DB-IP.com", CC BY 4.0). Not built: IPv6 geo, region, VPN/proxy, `ip_hash`, and
the retention job is written (`provision_odata_ip_retention`, xb500) but must
not be armed yet; see Retention.

## Pipeline

`odata.opteryx` -> `AuditMiddleware` (AUDIT line on stdout) -> `ops.audit_log`
-> `ops.odata_events_ingest` task (xb500) -> `ops.odata_events`.

## Capture (built)

Per request the audit record now carries:

| field | meaning |
|---|---|
| `client_ip` | originating client, IPv4 or IPv6 in canonical text form; `null` if it cannot be established |
| `peer_ip` | the socket peer (behind Cloud Run: `169.254.169.126`) |
| `from` | raw `X-Forwarded-For`, verbatim. Untrusted. |
| `user_agent` | as received, capped at 4096 chars |
| `referer` | scheme, host, port and path only. Query, fragment and userinfo removed; non-http(s) dropped |

Authorization, cookies, request bodies and query strings are never recorded
(the audit record has never held them; `path` excludes the query string).

### Why `client_ip` cannot be spoofed by a header

A caller can send any `X-Forwarded-For`, but each proxy appends the peer it saw.
Cloud Run's front end appends exactly one entry; observed in
`odata-opteryx-app-git` logs on 2026-12-12, e.g. `from = "213.19.114.247,3.16.127.98"`
(a caller-claimed address, then the AWS host Google actually saw). `client_ip`
is read from the RIGHT: `OPTERYX_TRUSTED_PROXY_HOPS` entries (default 1) are
trusted, and entries in `OPTERYX_TRUSTED_PROXY_CIDRS` (for example Cloudflare)
are skipped leftward. A shorter or malformed header falls back to `peer_ip`.
Consequence: a caller behind a proxy we have not listed is recorded as that
proxy, not as the person behind it. That is accurate, not a gap.

Missing or private/link-local addresses are recorded as-is and never fail the
request; enrichment must treat them as "no data".

## To build next

- **Enrichment in the ingest task, never on the request path.** Country, region
  (coarse), ASN, ASN org from a local copy of a database (DB-IP Lite or MaxMind
  GeoLite2: choose and record the licence). No latitude/longitude is stored.
  `is_hosting_provider` from ASN/cloud-range lists; `is_vpn_or_proxy` only where
  the source states it, otherwise null. Record the database build date used in
  each row (`geo_db_version`) so results are reproducible; refresh monthly.
- **Derived flags** in the same task: `is_crawler` (known crawler tokens, the
  existing `crawler` client), `is_bot` (broader: scripts, hosting-provider ASN,
  empty UA), `client_type` stays the existing `client` column. Best-effort
  signals, not identification of a person or organisation.
- **Columns** on `ops.odata_events`: `client_ip`, `ip_hash`, `referer`,
  `country_code`, `region_code`, `asn`, `asn_org`, `is_hosting_provider`,
  `is_vpn_or_proxy`, `is_crawler`, `is_bot`, `geo_db_version`. All nullable
  additions, so existing consumers are unaffected. Coordinate with
  `docs/INCREMENTAL_TASK_WINDOWS.md` in xb500, which also rewrites this task.

## Retention

STATE (2026-12-13): `ip_hash` is live (shared-services 0.3.11, key in Secret
Manager `odata-ip-hash-key`, attached as `OPTERYX_IP_HASH_KEY`). The nulling task
for `odata_events` and the scrub tasks below are written and tested in xb500 but
NOT registered or armed. Nothing is eligible before 2027-03-12.

Every place the raw client address is persisted, and what bounds it:

| store | holds | bound |
|---|---|---|
| Cloud Logging `_Default` | everything | 30 days (platform) |
| `gs://mabel_logs` sink | stdout, requests | 60 days (bucket retention policy beats the 7 day lifecycle rule) |
| bronze `raw_logs.*` | verbatim lines | 183 days, deliberately (silver rebuild window) |
| `ops.audit_log`, `ops.stdout_log` | `from`, `client_ip` in `json_payload` | none, until `provision_log_ip_scrub` |
| `ops.request_log` | `remote_ip`: Cloud Run's request log names the REAL caller | none, until `provision_log_ip_scrub` |
| `ops.odata_events` | `client_ip` | none, until `provision_odata_ip_retention` |

`provision_log_ip_scrub` overwrites the value with `-` in the three silver tables
for rows older than 90 days (the field stays, other fields and `ip_hash` are
untouched, the old Python-repr copy in `message` is scrubbed too). It is
idempotent and has no lower bound. The first run is a backlog from 2026-07-20, so
run each statement once by hand before scheduling. The dialect has no JSON key
removal, so it is a chain of constant-pattern `REGEXP_REPLACE`.

DECIDED 2026-12-13: raw logs are kept for up to 90 days. Bronze `raw_logs.*`
retention is now 90 days (was 183; `provision_raw_log_retention`, registered, the
oldest bronze row is 2026-10-02 so nothing is deleted before about 2026-12-31).
Silver keeps its rows with addresses scrubbed after 90 days. The silver backlog
(everything before 2026-09-14) was scrubbed on 2026-12-13. Table snapshots may
still hold the originals until they expire; not yet checked.

### Proposed policy

- Raw `client_ip`: **90 days**, then nulled by a scheduled rewrite. Raw IPs also
  live in `ops.audit_log` and the raw log tables, whose own retention must be no
  longer than this.
- `ip_hash = HMAC-SHA256(key, client_ip)`, hex truncated to 32 chars, kept
  indefinitely for unique and returning-client counts. The key lives in Secret
  Manager, is never stored beside the data, and rotating it deliberately breaks
  continuity. Hash IPv6 by /64 prefix so privacy-extension churn does not inflate
  uniques. A hash of an IP is still personal data under GDPR; the 90 day raw
  limit does not make the hash anonymous.
- Country, ASN and the flags are coarse and kept with the row.
