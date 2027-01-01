# Design: odata.opteryx on VMs behind a load balancer

**Status: PARKED (2026-12-07). Revive later; nothing is applied.**

Why parked: cost, at today's traffic. The load balancer and Cloud Armor cost about as much as
the VM again. Odata stays on Cloud Run, unchanged. Approximate list prices, from memory, not
fetched (the Cloud Billing Catalog API returned 403 in `mabeldev`). Re-check before reviving:

| Item | ~/month |
|---|---|
| `c4a-standard-2` Spot (~$65 on-demand; Spot ~60–70% less, variable) | $20–30 |
| 20 GB Hyperdisk Balanced boot disk | $2 |
| LB forwarding rules (first 5 in the project are flat-rate, so 4 rules cost the same as 1) | $18 |
| Cloud Armor Standard: $5 per policy + $1 per rule × 6 | $11 |
| Firewall rules, Certificate Manager (first 100 free), static IPs while in use | $0 |
| Per-use: LB data processing ~$0.008/GB, Armor ~$0.75 per million requests | pennies at ~55k requests/month |

That's about $29/month of fixed edge cost against a ~$25 VM. Cloud Run currently costs about
nothing: 18,408 billable instance-seconds in the 30 days to 2026-12-07, inside the free tier,
because CPU is only allocated during requests. Ways to trim it if revived: drop the four
preview-only WAF rules (−$4), or Armor entirely (−$11, losing the per-IP limit). Removing the
LB means a public IP on the node, which breaks SEC-02.

**What exists, ready to pick up:**

- This design, decided: Spot, not Standard (§1); four in flight per node, enforced by the app (§2).
- `opteryx-infrastructure/odata-terraform/`: written, `terraform validate` passes, and `plan`
  on 2026-12-07 was 37 to add, 0 to change, 0 to destroy. **Never applied, and not
  committed.** Not yet checked against the API: the `*-public` secret condition's `extract()`
  expression, and the URL map's `default_route_action` retry policy alongside
  `default_service`. Re-run `plan` first: IAM, buckets and the subnet may have moved.
- Not started: the node startup script, `/health/ready` with draining, the 4-slot limiter,
  `node_sampled`/`requests_sampled`, the release workflow, the log sink and xb500 changes
  (§6, §7).
- Benchmark leftovers in `mabeldev`, kept so the comparison can be re-run: Cloud Run job
  `odata-bench-x86` (prod image, 4 vCPU / 10 GiB; it costs nothing idle), and image tag
  `odata-opteryx-app-git:bench-arm64-0426072` in `cloud-run-source-deploy`. The benchmark
  VM `odata-bench-arm` was deleted. The in-process script ran
  `app.routes.clickbench._run_one_query` over `STATEMENTS` with
  `access_policies=[{"pattern": "benchmarks.*", "role": "reader"}]`. To re-run on Arm, the VM
  must get registry credentials from the metadata-server token (`docker-credential-gcr` has
  no writable HOME at boot on COS).

**Reasons to revive:** the Arm results below, and the out-of-memory kill. The current Cloud Run
shape couldn't finish ClickBench (killed at q33); the Arm VM finished it on less memory. That
failure is in production now, separate from this move.

**Goal:** run `odata.opteryx.app` on one 2-vCPU Arm VM (`c4a-standard-2`, 8 GB) instead of
Cloud Run, behind a load balancer and Cloud Armor, so more VMs can be added later. Releases go
through the same canary gate as worker.opteryx. Each node takes at most four requests at a
time, as Cloud Run does today. Disk, QPS, CPU and memory are recorded as a dataset that the
platform-health fieldnote reads.

Why move: the engine is tuned for Arm, and Cloud Run runs only x86_64. Benchmark on
2026-12-07, same commit `0426072`, ClickBench 43 queries × 2 iterations:

| | Cloud Run x86, 4 vCPU / 10 GiB | `c4a-standard-2`, 2 vCPU / 8 GB |
|---|---|---|
| Completed | 28 of 43: q21–23 and q28 failed reading storage; out-of-memory kill (exit 137) on q33 | **43 of 43** |
| Peak memory (RSS) | 8.7 GB, then killed | 7.1 GB |
| Sum of fastest times, the 28 queries both finished | 90.5 s | 62.1 s |
| Per-query geometric mean, ARM ÷ x86 | — | 1.17 |

---

## 1. Shape

```
                      odata.opteryx.app  (A / AAAA → global static IPs)
                                  │
              Global external Application Load Balancer (EXTERNAL_MANAGED)
              ├─ HTTPS :443, Certificate Manager cert (DNS-authorised)
              ├─ HTTP  :80 → 301 to HTTPS
              ├─ Cloud Armor policy `odata-edge`  (§4)
              └─ backend service `odata-backend`
                    HTTP to named port http:8080, timeout 900 s, draining 120 s,
                    request logging 100 %, health check GET /health/ready
                                  │
              Regional MIG `odata-nodes` (us-east1, size 1, autohealing)
              └─ node: c4a-standard-2, Debian arm64 image, as the worker uses,
                 subnet fleet-us-east1, NO external IP, SA odata-node@,
                 one container (uvicorn, 1 worker, ≤4 requests in flight)
                                  │ egress
              Private Google Access (Firestore, GCS, Secret Manager, AR)
              Cloud NAT `fleet-nat` → 34.138.0.142 (customer sources, e.g. Aiven Postgres)
```

Decisions, and why:

- **Global external ALB, not regional.** It gives one anycast IP, Google-managed TLS, Cloud
  Armor with edge rate limiting, and a route-level retry policy. Adding nodes or zones later is
  only a MIG size change.
- **Regional MIG of size 1, not a lone VM.** Autohealing, surge updates (§3) and future scaling
  all come from the group. One node at a time means the group's zone distribution is `ANY`.
- **Spot, as the worker fleet is (decided 2026-12-07).** With one node, a preemption is an
  outage until the MIG has a replacement serving. What happens, and what limits it:
  - GCE sends ACPI shutdown with about 30 s' notice. A shutdown script sets the draining flag
    (`/health/ready` goes to 503) and runs `docker stop --time 25`. Requests in flight get those
    25 s. Longer ones are cut, the client gets a reset, and the LB returns 502 for anything
    still arriving.
  - The MIG recreates the node as soon as Spot capacity allows. Boot, image pull, about 15 s of
    startup and preflight come to an estimated 1–2 minutes, which hasn't been measured. The
    LB returns 502 or 503 until the new node passes `/health/ready`.
  - Set `instanceTerminationAction=DELETE`. A stopped Spot VM in a MIG would sit there until
    something deletes it.
  - With `distributionPolicy` across `us-east1-b/c/d` and target shape `ANY`, the group can
    recreate in another zone when one runs out of capacity.
  - Two Spot nodes, once the group grows, make a single preemption invisible to callers. The
    LB's retry policy (§2) resends to the other node. That's the cheapest way to close
    this gap later.
  - Record preemptions: `node_sampled` stops, and the Compute audit log has a
    `compute.instances.preempted` entry. The fieldnote should count them (§7).
- **Subnet `fleet-us-east1`, no public IP.** SEC-02 says no VM in `mabeldev` has a public IP
  (worker `docs/network-and-access.md`). Reusing the fleet subnet puts odata's egress on
  the same NAT IP as the worker, `nat.us-east1.opteryx.app`. Customers already allowlist that
  IP, and today they can't allowlist odata at all, because Cloud Run egresses from shared
  Google IPs.
- **Its own service account, `odata-node@`.** Today the service runs as the default compute
  SA. The new SA gets only odata's roles: Firestore read, GCS data bucket read, the secrets in
  `app/preflight.py`, log and metric writing, and Artifact Registry read. It is then added to
  `deny-private-egress-vms` and to the IAP rules (§5). Cloud Run's `vpc-access-egress:
  private-ranges-only` reaches nothing private today: `app/` has no private host. So the
  egress deny costs nothing.

## 2. The node

Built like `worker.opteryx/deploy/fleet/startup.sh`. It is one idempotent startup script that
writes systemd units and runs the container in the foreground. Copy, then trim:

- **`odata-node.service`** runs `render-env.sh` (metadata `odata-env` plus `odata-secrets` →
  `/etc/odata-node/env`), then `run.sh`:
  ```
  docker run --name odata-node --rm --init --network host \
    --memory 7g \                  # engine sizes its caches from the cgroup; OOM stays in the container
    --env-file /etc/odata-node/env -e LOG_FORMAT=json -e NODE_NAME=<instance> \
    -v /var/cache/opteryx:/cache  "$IMAGE"            # image pinned by digest in instance metadata
  ```
  The CMD is unchanged: `app.preflight && uvicorn ...`, with `WEB_CONCURRENCY=1`.
  `ExecStop=docker stop --time 120`: after SIGTERM, uvicorn finishes in-flight requests. That's
  for a release drain. On preemption the shutdown script gets only about 30 s (§1).
- **`odata-node-logs.service`**: the worker's `ship-logs.py` with the prefix changed to
  `odata-node/{stdout,stderr}`. Cloud Run did this for free; on a VM, BILLING lines go
  nowhere without it (§6).
- **`odata-node-sampler.service`** writes host stats every 60 s (§7).
- **No update timer.** Releases replace the node instead of restarting it in place (§3).

Two app changes:

1. **`GET /health/ready`.** It returns 200 when preflight has passed and the node isn't
   draining, otherwise 503. On SIGTERM the app sets a draining flag and keeps serving what it
   has. The LB stops sending new requests after two failed checks (5 s interval). This must
   stay cheap: `/health` probes Firestore and GCS on every call, and the LB checks from three
   probers every 5 s. `/health/live` stays as is for autohealing.
2. **Four requests at a time, enforced by the app.** On Cloud Run, the platform's own front
   end enforced `containerConcurrency=4`. An LB has no hard per-backend limit: `maxRatePerInstance`
   is only a target. Add an ASGI middleware with `asyncio.Semaphore(MAX_IN_FLIGHT=4)` that
   covers every route except `/health*`. A request that can't get a slot waits up to
   `QUEUE_WAIT_SECONDS=10` (Cloud Run also queues briefly). After that it gets **503 with
   `Retry-After: 1`**. Don't use uvicorn's `--limit-concurrency`: it counts connections,
   health checks included, and rejects immediately. The LB route's retry policy (`retryConditions:
   [gateway-error, connect-failure]`, 1 retry) resends a rejected request to another node once
   there are several. With one node, the client gets the 503.

   Memory is the real risk here, not CPU: ClickBench peaked at 7.1 GB for **one** query, and
   four heavy queries at once won't fit in 8 GB. The engine's chunk cache shrinks under query
   memory only within one process, which this is. The container limit keeps an OOM to one
   container restart (autohealing on `/health/live`, systemd `Restart=always`), not a
   wedged VM. If that happens in practice, change the template's machine type to `c4a-highmem-2`
   (16 GB). Nothing else changes.

Uvicorn also needs `--proxy-headers --forwarded-allow-ips=130.211.0.0/22,35.191.0.0/16` so
the client IP in logs is the real caller, not the Google front end.

## 3. Releases: the worker's canary gate, with a surge promote

`.github/workflows/deploy.yaml` becomes the worker's `release.yaml` with odata's checks.

```
tests ─► build + check (arm64) ─► canary node ─► promote (surge replace) ─► public smoke check
```

1. **tests**: `ci.yml`, unchanged.
2. **build**: native on `ubuntu-24.04-arm`. A `python -m app.release_check` runs inside the
   image (imports, mimalloc loaded, MiniLM files' SHA-256, one statement on built-in data)
   before anything is pushed. Pushed as `node-<sha>` only.
3. **canary**: `scripts/canary_node.sh create` is the worker's script with the group set to
   `odata-nodes` and image metadata pinned to `node-<sha>`. The node is built from the MIG's
   current template, so it can't drift from production. It is **not** added to the backend
   service, so it takes no traffic. The runner reaches it through IAP TCP forwarding:
   ```
   gcloud compute start-iap-tunnel <node> 8080 --local-host-port=localhost:18080 --zone=…
   python scripts/canary_check.py http://localhost:18080
   ```
   `canary_check.py` doesn't change. It already checks the service the way an anonymous client
   would: live, every dependency, service document, `$metadata`, a real read, a pushed-down
   filter, the 404 path. The node is deleted afterwards, pass or fail. On failure,
   `diagnose` prints its serial output and journal.
4. **promote**: the same bits, never a rebuild. Create instance template `odata-node-<sha>`
   from the current one, with only the image digest changed. Then:
   ```
   gcloud compute instance-groups managed rolling-action start-update odata-nodes \
     --version=template=odata-node-<sha> --max-surge=3 --max-unavailable=0 --region=us-east1
   ```
   A regional MIG's fixed surge must be 0 or at least its zone count (3). With one node it
   still only adds one. The MIG adds a new node, waits until the LB health check (`/health/ready`) passes, then
   deletes the old one. The old node drains: `/health/ready` goes to 503, the backend service
   waits out its draining timeout, and uvicorn finishes in-flight requests. The run summary
   records the previous template and the command that restores it (the same `rolling-action`
   with the old template).

   **This is the one difference from the worker.** The worker moves a `fleet` tag, and each
   node restarts in place within two minutes. A pull worker can do that because the job queue
   absorbs the gap. With one serving node, restarting in place is an outage of image pull plus
   about 15 s of startup plus preflight. A surge replace costs about five minutes of a second
   VM per release, and serving never stops.
5. **public smoke check**: `canary_check.py https://odata.opteryx.app` after the rollout. This
   covers the LB, certificate and Armor path, which the IAP tunnel skips. If it fails, the
   workflow rolls back to the previous template.

Needed for the deploy identity `gh-deploy@`: `compute.instanceAdmin.v1` (it may already
hold it for the worker), `iap.tunnelResourceAccessor`, and `iam.serviceAccountUser` on
`odata-node@`.

## 4. Edge: IP, TLS, Cloud Armor

- **IPs:** one global static IPv4 and one IPv6 address (`odata-lb-v4`, `odata-lb-v6`).
- **Certificate:** Certificate Manager, **DNS authorisation** (a `_acme-challenge` CNAME in
  zone `opteryxapp`). The certificate is ACTIVE before DNS moves, so the cutover has no TLS gap.
  The classic load-balancer certificate type only issues after the A record already points at
  the LB, which would cause minutes of TLS errors. The Certificate Manager API isn't enabled
  in `mabeldev` yet.
- **Cloud Armor `odata-edge`**, attached to the backend service. Start narrow, because OData
  query strings look like what WAF rules hunt for (`$filter=Name eq 'O''Brien'`, `contains(...)`):
  1. **Per-IP rate limit:** `throttle` at 600 requests per minute per client IP, then 429.
     Set it from real traffic: the busiest day in the last 30 was 5,693 requests in total.
  2. **Preconfigured WAF rules (`sqli-v33-stable`, `xss-v33-stable`, `lfi`, `rce`) in preview
     mode:** they log what they would have blocked and block nothing. Review them after two
     weeks, then enforce the ones with no false positives, with per-signature exclusions where
     OData syntax trips them.
  3. **No path blocks to start with.** `/internal/clickbench` is already gated on `data_admin`.
     Blocking `/internal/*` at the edge is a one-line rule if wanted later.
  Adaptive Protection needs Cloud Armor Enterprise. Not proposed.
- **Health-check and LB ingress:** a firewall rule `allow-lb-odata` from `130.211.0.0/22` and
  `35.191.0.0/16` to tcp:8080, for SA `odata-node@`. This would be the second ingress rule in
  the project. SEC-02 should know, since its baseline is that `allow-iap-ssh` is the only one.
- **IAP:** extend `allow-iap-ssh` to `odata-node@` (tcp:22), and add tcp:8080 from
  `35.235.240.0/20` for the canary tunnel.

**Where it lives:** a new `opteryx-infrastructure/odata-terraform/`, alongside `network-terraform`.
It owns the SA and its IAM, the IPs, certificate, DNS records, Armor policy, firewall rules,
health checks, backend service, URL map, proxies, forwarding rules and the MIG. The MIG has
`lifecycle { ignore_changes = [version] }`, because the release workflow owns which template
it runs, as it does for the worker. Templates are created per release by the workflow, not by
Terraform.

## 5. Firewall summary

| Rule | From | To | Port |
|---|---|---|---|
| `allow-lb-odata` (new) | `130.211.0.0/22`, `35.191.0.0/16` | SA `odata-node@` | tcp:8080 |
| `allow-iap-ssh` (extend) | `35.235.240.0/20` | + SA `odata-node@` | tcp:22 |
| `allow-iap-odata-canary` (new) | `35.235.240.0/20` | SA `odata-node@` | tcp:8080 |
| `deny-private-egress-vms` (extend) | — | + SA `odata-node@` | all, to private ranges |

## 6. Logs: what has to move with the service

Three log streams feed xb500, and all three are keyed to Cloud Run today:

| Stream | Carries | Today | Change |
|---|---|---|---|
| stdout | **BILLING** and AUDIT records | sinks `log-stream-stdout` and `log-to-bucket` match `run.googleapis.com/stdout` | add `odata-node/stdout` to both filters, as was done for `worker-fleet/stdout` |
| stderr | app logs, events | `log-to-bucket`, plus `raw_logs` `ALSO_LAND` | add `odata-node/stderr` to the bucket filter and `ALSO_LAND["stderr"]` |
| requests | one entry per HTTP request | `run.googleapis.com/requests` | the LB writes `requests` (resource `http_load_balancer`). Add it to `log-stream-requests` and `log-to-bucket`. Change the silver `ops.request_log` parsing to accept that resource's labels (`backend_service_name`, `url_map_name`) as well as Cloud Run's `service_name`. Anything that filters on `service_name = 'odata-opteryx-app-git'`, such as the "OData server errors" tile, needs the LB's name too. |

**Cutover gate:** before DNS moves, a statement sent to the new node through the canary
tunnel must show up as a row in `platform.billing.events`. A BILLING line that never lands is
usage that never gets billed.

## 7. Stats for the platform-health fieldnote

A fieldnote only reads datasets, so stats follow the path the fleet's queue events already
use. The node writes structured events to stderr, then ship-logs, `raw_logs`, `ops.stderr_log`,
and an xb500 task that unpacks them into a typed `ops.*` dataset. The page reads that dataset
with a grant. No content from customers goes in.

Two events, every 60 s:

- **`node_sampled`**, from the host sampler. It keeps reporting while the container is down,
  and a gap in it means the VM itself is gone.
  `node, machine_type, cpu_util` (from `/proc/stat` over the interval), `load1`,
  `mem_total_bytes, mem_used_bytes` (host), `container_mem_bytes, container_mem_limit_bytes`
  (cgroup `memory.current` / `memory.max`), `container_oom_kills` (cgroup `memory.events`),
  `disk_root_used_bytes, disk_root_total_bytes`, `disk_cache_used_bytes` (`/var/cache/opteryx`),
  `disk_read_bytes, disk_write_bytes` (`/proc/diskstats` over the interval), `image_digest`.
- **`requests_sampled`**, from the app itself (a background task next to the semaphore).
  `node, requests` (completed in the interval, so QPS is `requests / 60`), `status_2xx, 4xx,
  5xx`, `rejected_503` (queue wait ran out), `in_flight_max`, `queue_wait_ms_p95`,
  `latency_ms_p50, p95, max`. The app counts what reaches the node. What Armor blocks shows
  up in the LB `requests` log, not here.

These land in **`opteryx.ops.node_samples`** through a new
`xb500.opteryx/app/operations/provision_node_samples.py`, modelled on
`provision_fleet_queue.py`. The column list is the contract, there is a `kind` column, and a
column that a kind doesn't carry is NULL. The worker can emit the same `node_sampled` later
and share the table. Put the sampler in `opteryx_shared_services` so both use one
implementation. That's the follow-up. Then give the fieldnote's readers READ on
`opteryx.ops.node_samples`, as `ops.fleet_queue` needs.

The fieldnote's section 3 ("Is the fleet coping?") currently says "VM fleet only; Cloud Run
not measured". Its intro changes, and it gains a row of odata tiles: QPS (peak per minute),
CPU (p95), memory (peak share of the container limit, with a line at 100 %), disk (root used
share), plus `rejected_503`, `container_oom_kills` and Spot preemptions in **Needs attention**. That's a
change in fieldnotes.opteryx, built on top of this dataset.

The temporary `app/worker_diagnostics.py` memory/OOM sampler has been removed; `node_sampled`
is what covers memory on the VM fleet.

Cloud Monitoring also gets CPU, memory and disk for free if the Ops Agent is installed. It's
worth installing for alerting and for Gunter, whose `monitoring.py` reads Cloud Monitoring.
It's not the fieldnote's source, though.

## 8. Cutover

1. Terraform `odata-terraform`. Start the MIG on the current commit's template. The certificate
   reaches ACTIVE through DNS authorisation.
2. Change the log sink filters and xb500 (§6). Provision `ops.node_samples` (§7).
3. Check with the public smoke check through a hosts-file entry pointing at the LB IP, and the
   billing gate (§6).
4. Lower the TTL on `odata.opteryx.app` to 300 s a day ahead. Delete the Cloud Run domain
   mapping, then set A/AAAA to the LB IPs. The domain mapping must go first, because a
   name can't be both a CNAME to `ghs.googlehosted.com` and an A record.
5. Keep the Cloud Run service (min 0, so it costs nothing idle) for two weeks. To roll back,
   restore the CNAME and domain mapping.
6. Then delete the Cloud Run service. Delete `deploy.yaml`'s Cloud Run steps, the
   `odata-bench-x86` job, the `bench-arm64-*` image tag and the stopped `odata-bench-arm` VM.
   That VM was made with a public IP and the default SA, which breaks SEC-02. Delete it now.

## 9. Open questions

1. **Four in flight on 8 GB.** Is `c4a-standard-2` right, or should it start on
   `c4a-highmem-2` until the memory samples say otherwise? (§2)
2. **Armor rate limit.** Is 600 requests per minute per IP right for BI tools that page through
   `$skip`/`@odata.nextLink`?
3. **Second ingress rule.** Does SEC-02 accept `allow-lb-odata`?
4. **Shared node kit.** `startup.sh`, `ship-logs.py` and the sampler would now exist twice.
   Extract them once worker and odata both run them, or now?
