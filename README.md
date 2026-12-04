# Redfish firmware rollout

Firmware lifecycle for a server fleet over the standard DMTF [Redfish](https://www.dmtf.org/standards/redfish) API:
read every BMC, bring vendor firmware in safely, and roll it out with a canary, waves behind gates, a health check
after each host and an automatic rollback. Standard Redfish only, no vendor Oem code: one code path for every vendor.

| Site | What it is | What runs there |
|---|---|---|
| **Lab** | 10 emulated OpenBMC BMCs (GB200 NVL build, QEMU in Docker) on one host | every update, rollback and fault scenario |
| **Production** | 21 servers from ASUS, Dell, HPE, Gigabyte and Supermicro, 7 hardware models | read-only: inventory, telemetry, BMC logs, plans, dry runs |

A real run on the lab, `make fault SCENARIO=unhealthy`, recorded from the Pipeline dashboard (8 minutes in 24 s): the canary is updated, fails its post-check and is rolled back; the gate halts, and the other nine BMCs are never touched.

![Lab · Pipeline, live: the canary 127.1.0.1 is updated (no drain: a BMC update leaves the host running), reset, fails its post-check and is rolled back; the gate halts the pipeline and the other nine BMCs are never touched](docs/grafana/lab/unhealthy-live.gif)

[What it does](#what-it-does) · [Architecture](#architecture) · [Built with](#built-with) · [Examples](#examples) ·
[The services](#the-services) · [Lab vs production](#lab-vs-production) · [More docs](#more-docs)

## What it does

### Telemetry: read every BMC, lab and production

Every 5 minutes, each site's **collect** reads every BMC's whole Redfish tree over one reused session and turns it into:

- **metrics** in Prometheus: health of every component, every sensor reading against its thresholds, each firmware
  component's version and how it can be updated (push or pull, apply time, A/B bank), network and PCIe links;
- **logs** in Loki: the new entries of every standard `LogService`, with the BMC's clock skew corrected;
- **events** in Loki (lab): what the BMCs push through their `EventService` subscriptions, in seconds;
- **views** for the terminal: `make health`, `make firmware`, `make inventory`, `make telemetry`, `make diff`.

It is the only process that reads a BMC, and on production it only reads. Grafana shows it per site: the Fleet
manager for the whole fleet, the Host dashboard for one BMC.

### Firmware ingest: from the vendor to the approved store

An image reaches a BMC only after it has been checked and approved, and only from the control plane's store. The
**ingest** downloads the vendor's packages, verifies each in a sandbox with no network against the vendor key pinned in
the repository, waits for a person's approval, then uploads them into the approved store and writes each one's sha256
into the catalog, `images.yaml`, and the approved version into `baseline.yaml`, both in git. NetBox shows that catalog,
read-only.

### Firmware rollout over Redfish

A **pipeline** updates one firmware component on a set of hosts: plan, approval, canary per hardware model, approval,
then growing waves with a gate and a soak after each. Every host goes pre-flight → drain → update → reset →
post-check → undrain, or is rolled back. It runs as a [Temporal](https://temporal.io) workflow, and each host as a
child workflow of its own whose steps are activities: a step that writes to a BMC runs once, one that only reads is
tried again, so a pipeline survives a restart of its worker or of Temporal. Every step is written to an append-only
events table before and after it runs. Writes have three gates: `make update` refuses `SITE=prod`, each stage waits
for a person's `make approve`, and a stage only touches hosts tagged `writable` in NetBox.

From a vendor's package to a verified host, in eight steps; each in depth, with what production adds, in
[lifecycle.md](docs/lifecycle.md):

| # | Step | What happens | In Redfish |
|---|---|---|---|
| 1 | [Ingest](docs/lifecycle.md#1-ingest-download-verify-qualify-promote) | download, verify in the sandbox, approve, promote: the image's sha256 into the catalog | nothing yet: that sha256 is checked again before every push |
| 2 | [Plan](docs/lifecycle.md#2-plan-who-goes-when-and-how-each-host-gets-back) | every BMC read live; canary and waves by `policy.yaml`; a way back per host; the plan frozen, then **approval 1** | `UUID` (the service root), `Model` and `SerialNumber`; `UpdateService`; the firmware inventory |
| 3 | [Pre-flight](docs/lifecycle.md#3-pre-flight-checks) | each host read again just before its turn: **go**, **skip** or **block**, with every reason | `Status.Health`, `Version`, `Updateable`, `LowestSupportedVersion`, `TaskService`, `JobService` |
| 4 | [Drain](docs/lifecycle.md#4-drain) | only when the reset restarts the host; a BMC update never drains | none: the scheduler's API |
| 5 | [Update](docs/lifecycle.md#5-update-push-or-pull) | push or pull the image with an apply time; its Task followed to the end | `MultipartHttpPushUri` or `SimpleUpdate`, `@Redfish.OperationApplyTime`, `TaskService/Tasks/{id}` |
| 6 | [Reset](docs/lifecycle.md#6-reset-activate-the-staged-image) | activate the staged image, graceful first; wait until it answers | `Manager.Reset` or `ComputerSystem.Reset`, or `UpdateService.StartUpdate` |
| 7 | [Post-check](docs/lifecycle.md#7-post-flight-checks) | the target runs, health no worse, no new failed Task; after each wave a soak and a gate, then **approval 2** after the canary | the running `Version`, `Status.Health`, `TaskService` |
| 8 | [Rollback](docs/lifecycle.md#8-rollback) | the version before reinstalled and verified; else `needs_attention`, locked for a person | steps 5 to 7 again, with the older image |

### Safety by design

What the tool guarantees, whoever runs it:

| Guarantee | How |
|---|---|
| Production is never written to | `make update` and `make fault` refuse `SITE=prod`; prod's rollout worker runs only when started for a change window |
| No stage starts without a person | the canary and the waves each wait for `make approve`; an approval with nothing waiting is refused |
| A bad image reaches few hosts | a canary per hardware model, then growing waves, at most `max_per_rack` per rack; a gate after each wave halts on failure |
| Only the approved image reaches a BMC | its signature checked at ingest against a pinned key; its sha256 checked against the catalog before every push |
| The plan is what was approved | the plan freezes its inputs (file sha256s, NetBox entries, each BMC's identity); a stage refuses to start if any changed, or if a host isn't tagged `writable` |
| One actor per host | a PostgreSQL lock per host, taken all-or-nothing per stage; locks never expire, a person releases them, never while the pipeline holding one may still act on its host |
| Nothing is retried blindly | a step that writes to a BMC (push, StartUpdate, reset, drain) is never re-run: a worker lost during one leaves the host `needs_attention`, read again before anything acts on it; only the steps that read are tried again |
| A failed host is never left half-done | rolled back to the version before and verified, or drained, locked and flagged for a person |
| Everything is on record | every step written to an append-only events table before and after it runs; who planned, approved and cancelled; Temporal's history of each pipeline |

### Tests

| Layer | Command | What it proves |
|---|---|---|
| Unit | `make test`: 51 tests, about 11 s, no BMC | the decisions that stop a bad image, on a real lab BMC's recorded Redfish data with one fact changed per case; the workflow in Temporal's time-skipping test server; the workflows replayed against lab histories. `make update` runs it first |
| Mutation | `make mutations`: 99 cases | each safety rule broken the way a careless edit would (a downgrade let through, versions compared as text, a held lock ignored, a stage started unapproved…); the test that guards it must fail. 99 of 99 do |
| Catalog sync | `make catalog-test` | the catalog's sync into NetBox, against NetBox itself, rolled back after |
| Fault injection | `make fault SCENARIO=…`: 7 scenarios | the real pipeline on the lab's BMCs, past the network boundary the unit tests stop at: [Examples](#examples) |

Case by case: [rollout.md](docs/rollout.md#testing).

## Architecture

![The lab, drawn on the production system's layout: the supply chain, the control plane, observability and each site, every connection between them](docs/lab-solution-architecture.svg)

Three parts, one Compose file each, laid out as a distributed system; in the lab they share one host. A **control
plane** per fleet ([control/](control/docker-compose.yaml)), a **site** per data centre, lab or prod
([site/](site/docker-compose.yaml)), and the **hardware**, the lab's ten BMCs ([lab/](lab/docker-compose.yaml)). The
drawing puts each part where production has it; a place left empty is a part the lab doesn't have
([the target](#the-target-architecture)).

| Service | Part | Purpose | Talks to |
|---|---|---|---|
| [NetBox](#netbox) | control | the only inventory: each BMC's address, model, rack, tags (`canary`, `writable`), which account reaches it; shows the firmware catalog read-only | read by the workers over REST, a read-only token each; pulls the catalog from git every minute |
| [Firmware catalog](#firmware-catalog) (YAML in git) | control | `images.yaml`: file and sha256 per model, component and version; `baseline.yaml`: the approved version per model; `policy.yaml` per site | written by the ingest's promote; read by the rollout |
| [Ingest worker + sandbox](#ingest-worker-and-sandbox) | control | downloads vendor firmware, verifies it in a sandbox with no network, waits for an approval, promotes it | Temporal; the store |
| [Approved store](#approved-store) (SeaweedFS) | control | the approved images | filled by the ingest; read by each site's cache |
| [State database](#state-database) (PostgreSQL) | control | plans, the append-only events, one lock per host; the views Grafana and `make report` read | written by the rollout worker |
| [Temporal](#temporal) (server, UI) | control | runs the workflows in two namespaces: `rollout` (pipelines, a workflow per host, subscriptions, ingest; 30 days) and `collect` (the collects and plans; 12 hours); durable timers, approvals, cancels | every worker connects out to it |
| [Prometheus](#prometheus), [Loki](#loki), [Grafana](#grafana) | control | metrics and logs, 30 days; dashboards per site | sites remote-write and push to them; Grafana also reads the state database |
| [Collect worker](#collect-worker) | site | the only reader of the BMCs: the crawl, metrics, logs, snapshots, `make plan` and `make dry-run` | BMCs (GET), NetBox, Loki, Temporal |
| [Rollout worker](#rollout-worker) | site | the only writer to the BMCs: runs pipelines, a workflow per host | BMCs (GET, POST), NetBox, state database, Loki, Temporal, image cache |
| [Prometheus agent](#prometheus) | site | scrapes the workers' `/metrics` | remote-writes to Prometheus |
| [Image cache](#image-cache) (nginx, HTTPS) | site | serves approved images near the BMCs | fetches from the store on a miss |
| [Event receiver](#event-receiver) (Vector) | site, lab | takes the events the BMCs post | pushes to Loki |
| [BMCs](#the-bmcs) (QEMU, OpenBMC) | lab | the hardware under test: bmcweb serves Redfish on `127.1.0.1-10:443` | - |

**How they talk.** A site only connects out: to Temporal for work, to Prometheus and Loki to deliver, to NetBox and
the state database. Nothing connects into a site except the BMCs posting their events to its receiver. The control
plane never reaches a BMC; only the site's two workers do, one read-only, one that writes.

```
BMC ──GET whole tree · 5 min──────────▶ collect worker ──/metrics──▶ agent ──remote write──▶ Prometheus
BMC ──GET LogService entries · 5 min───▶ collect worker ─────────────push────────────────▶ Loki
BMC ◀─GET + POST · during a pipeline─── rollout worker ─────────────INSERT──────────────▶ state database
BMC ──POST each event─────────────────▶ Vector ─────────────────────push────────────────▶ Loki
                    collect, rollout, ingest workers ◀──poll tasks── Temporal
```

The lab in detail: the firmware's way in, the ten BMCs in their racks with the canary and the waves, and the control
plane around them.

![The lab stack: the ingest workflow's steps, NetBox, the collect and the rollout worker, the ten QEMU BMCs in three racks, and the control plane's observability and state database](docs/lab-stack.svg)

## Built with

| Tool | Version | For |
|---|---|---|
| Python | 3.11 | the workers and the commands: `requests`, `rich`, `psycopg`, `prometheus_client`, `PyYAML`, every package pinned in [requirements.txt](requirements.txt) |
| [Temporal](https://temporal.io) | server 1.32.2, UI 2.58.1, Python SDK 1.35.0 | the workflows: a pipeline, a workflow per host, the collect, the ingest, the subscriptions |
| [PostgreSQL](https://www.postgresql.org) | 18 | the state database: plans, events, locks; Temporal's and NetBox's own |
| [NetBox](https://netbox.dev) | 4.7.2, Custom Objects 0.7.2, Valkey 9.1 | the inventory; a read-only copy of the firmware catalog |
| [SeaweedFS](https://github.com/seaweedfs/seaweedfs) | 4.48 | the approved store, over S3 |
| [nginx](https://nginx.org) | 1.27 | each site's HTTPS image cache |
| [Prometheus](https://prometheus.io) | 3.15.0 | metrics, 30 days; an agent per site, by remote write |
| [Loki](https://grafana.com/oss/loki/) | 3.7.8 | the BMCs' logs and events, the rollout's events, 30 days |
| [Grafana](https://grafana.com/oss/grafana/) | 13.2.3 | the dashboards: Fleet manager, Host and Pipeline, per site |
| [Vector](https://vector.dev) | 0.46.1 | each site's receiver for the BMCs' pushed events |
| [OpenBMC](https://github.com/openbmc/openbmc), QEMU | the GB200 NVL build, OpenBMC's prebuilt `qemu-system-arm` | the lab's ten BMCs |
| Docker Compose, GNU make | | the three parts, and every command: `make help` |

## Examples

Every example below is a real run on the lab, made for this page on 2 December 2026 with `ROLLOUT_ACTOR=sre@lab`: the
commands as typed, their output trimmed where `…` says so, and Grafana's screenshots of the same runs. Temporal's UI
shows the same scenarios from runs a day earlier.

### Run it yourself

Ten real OpenBMC firmware images, each running in its own emulated BMC, so the whole lifecycle can be run, broken and
watched on one machine, with nothing at risk.

**Needs** Linux x86-64 with about 26 GB of free RAM (each BMC takes about 2 GiB, the control plane and the site about
5.5 GiB more; built on 16 cores and 32 GB, where a pipeline's resets run close to that), Docker with Compose,
Python 3.10+, `curl` and `openssl`, and Grafana's admin account, which you choose, in
`control/observability/grafana/.grafana.env` (git-ignored):

```sh
GRAFANA_ADMIN_USERNAME=...
GRAFANA_ADMIN_PASSWORD=...
```

**A first session**, about 40 minutes:

```sh
make setup                   # the venv
make test                    # 51 unit tests on recorded Redfish data, no BMC needed
make lab-up                  # control plane, lab site, OpenBMC's two newest builds ingested, the 10 BMCs (~10 min)
make health                  # what the collect read: health per host, everything not OK
make dry-run                 # the plan: canary, waves, what each host would get; read-only
make update                  # start a pipeline: it plans, then waits for you
make approve                 # the canary; when it has passed, once more for the waves
make report                  # the verdict, then every host by wave
make fault SCENARIO=unhealthy   # now a bad update: watch the rollback in Grafana's Pipeline dashboard
```

Then open Grafana (http://127.0.0.1:3000, Lab folder), NetBox (http://127.0.0.1:8000) and Temporal's UI
(http://127.0.0.1:8233). `make help` explains every target.

### Read the fleet

The collect worker reads every BMC every 5 minutes; the views print what it saved, so they cost the BMCs nothing.
On the lab after this page's runs:

```console
$ make health
Health by host
┏━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Host        ┃ Vendor  ┃ Project  ┃ Connection  ┃ Manufacturer  ┃ Model  ┃ HealthRollup ┃ Health - ┃ Health OK ┃ Jobs to check ┃ Failed requests ┃ Collected                 ┃
┡━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 127.1.0.1   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.10  │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.2   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.3   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.4   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.5   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.6   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.7   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.8   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
│ 127.1.0.9   │ NVIDIA  │ lab      │ Connected   │ -             │ -      │ -            │ 6        │ 6         │ 0             │ 0               │ 2026-12-02T23:45:02+00:00 │
└─────────────┴─────────┴──────────┴─────────────┴───────────────┴────────┴──────────────┴──────────┴───────────┴───────────────┴─────────────────┴───────────────────────────┘
Not OK: none
Jobs to check: none
Failed requests: none
```

The same on Grafana: the Fleet manager for every BMC of a site, the Host dashboard for one. Its timeline shows each
BMC's resets during this page's runs as **updating**, not down, as the rollout worker says which host it is updating;
the one red stretch is bmc4 restarted by hand after `hybrid`, a BMC down outside an update.

![Lab · Fleet manager: every BMC answering and OK, a row per host, and Redfish answering over the hours of this page's runs, each update's reset marked updating](docs/grafana/lab/fleet.png)

<details>
<summary>One lab BMC on the Host dashboard, and the hosts per firmware version (2 screenshots)</summary>

![Lab · Host: one emulated BMC, its firmware, how it can be updated, and the health of every component](docs/grafana/lab/host.png)

![Lab · Fleet manager: hosts per firmware version](docs/grafana/lab/fleet-firmware.png)

</details>

The hosts it reads, their racks and tags, come from NetBox, which every tool reads with a read-only token of its own:

![NetBox: the ten lab servers, each with its rack, model and out-of-band IP](docs/netbox/devices.png)

The production fleet, read the same way: [production today](#production-today-read-only).

### A good update: every gate passes

`make fault SCENARIO=success`, the control: a good update to the build the lab doesn't run. The script starts the
pipeline and approves each stage as a person would, through the same commands `make update` and `make approve` run,
then checks how each host ended:

```console
$ make fault SCENARIO=success
━━━ scenario success: 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 → 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 ━━━
22:26:30 pipeline-20261202T222630Z started: the plan, then an approval before each stage (make approve)
22:26:30 pipeline-20261202T222630Z: planning
22:26:33 pipeline-20261202T222630Z: awaiting approval of the canary
…  the report, as it stands
22:26:34 pipeline-20261202T222630Z: the canary approved by sre@lab
22:26:34 pipeline-20261202T222630Z: the canary approved
22:26:37 pipeline-20261202T222630Z: canary: canary, 1 hosts
22:29:59 pipeline-20261202T222630Z: canary: canary's soak, 60s
22:31:00 pipeline-20261202T222630Z: awaiting approval of the waves
…  the report, as it stands
22:31:01 pipeline-20261202T222630Z: the waves approved by sre@lab
22:31:01 pipeline-20261202T222630Z: the waves approved
22:31:04 pipeline-20261202T222630Z: waves: wave 1, 3 hosts
22:35:56 pipeline-20261202T222630Z: waves: wave 1's soak, 60s
22:36:56 pipeline-20261202T222630Z: waves: wave 2, 6 hosts
Rollout pipeline-20261202T222630Z · lab · Manager (BMC)
22:26:32 → 22:41:03 UTC (14m31s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s · apply OnReset
planned by sre@lab · started by sre@lab · canary approved by sre@lab · waves approved by sre@lab · images.yaml
from ab4ebca427 by cvag
PASSED: every wave's gate passed
10 updated
Action needed: none
…  the report's tables, below
✓ 127.1.0.1: updated (expected updated)
…
✓ 127.1.0.10: updated (expected updated)
✓ scenario success: every host ended as expected and the pipeline passed every gate (exit 0): pipeline-20261202T222630Z
```

<details>
<summary>The report's tables: the versions before and after, every host by wave</summary>

```console
Versions
┏━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃   ┃ Version                                      ┃ Role   ┃ Hosts before ┃ Hosts after ┃
┡━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ A │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761  │ target │ 0            │ 10          │
│ B │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 │ -      │ 10           │ 0           │
└───┴──────────────────────────────────────────────┴────────┴──────────────┴─────────────┘
Hosts by wave
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Wave                  ┃ Host       ┃ Result  ┃ Versions ┃ Took  ┃ Why                                      ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ canary                │ 127.1.0.1  │ updated │ B → A    │ 4m22s │ -                                        │
│ passed: 0 of 1 failed │            │         │          │       │                                          │
├───────────────────────┼────────────┼─────────┼──────────┼───────┼──────────────────────────────────────────┤
│ wave 1                │ 127.1.0.2  │ updated │ B → A    │ 5m54s │ -                                        │
│ passed: 0 of 3 failed │            │         │          │       │                                          │
│                       │ 127.1.0.3  │ updated │ B → A    │ 5m54s │ -                                        │
│                       │ 127.1.0.4  │ updated │ B → A    │ 5m54s │ -                                        │
├───────────────────────┼────────────┼─────────┼──────────┼───────┼──────────────────────────────────────────┤
│ wave 2                │ 127.1.0.5  │ updated │ B → A    │ 3m40s │ -                                        │
│ passed: 0 of 6 failed │            │         │          │       │                                          │
│                       │ 127.1.0.6  │ updated │ B → A    │ 3m36s │ -                                        │
│                       │ 127.1.0.7  │ updated │ B → A    │ 3m37s │ -                                        │
│                       │ 127.1.0.8  │ updated │ B → A    │ 3m45s │ -                                        │
│                       │ 127.1.0.9  │ updated │ B → A    │ 4m06s │ -                                        │
│                       │ 127.1.0.10 │ updated │ B → A    │ 3m30s │ -                                        │
└───────────────────────┴────────────┴─────────┴──────────┴───────┴──────────────────────────────────────────┘
```

</details>

![Lab · Pipeline: every gate passed: the canary, then waves of 3 and 6, ten hosts updated and verified](docs/grafana/lab/pipeline-pass.png)

<details>
<summary>Its hosts step by step, one host's every event, the timeline (3 screenshots)</summary>

![Lab · Pipeline: every host's numbered steps, the checks, and the decision log](docs/grafana/lab/pipeline-pass-hosts.png)

![Lab · Pipeline: one host's every event](docs/grafana/lab/pipeline-pass-host-events.png)

![Lab · Pipeline: every host's step over time, the BMCs answering, and the timing of each step](docs/grafana/lab/pipeline-pass-timing.png)

</details>

The same kind of run in Temporal's UI (http://127.0.0.1:8233): the pipeline's timeline, where each host's
`HostUpdate` workflow, the soak timers and the waits for an approval sit side by side.

![Temporal UI · a pipeline's timeline on the ten lab BMCs: the plan, the canary's approval, the canary's host workflow, its soak timer, the second approval, wave 1's three host workflows side by side, a soak, wave 2's six host workflows side by side, the gates and the report](docs/temporal/pipeline-timeline.png)

<details>
<summary>Its ten host workflows, and one BMC's every update across pipelines (2 screenshots)</summary>

![Temporal UI · a pipeline's Relationships: the pipeline and its ten host workflows, 127.1.0.1@site-lab to 127.1.0.10@site-lab, each completed](docs/temporal/pipeline-hosts.png)

![Temporal UI · the workflows with ID 127.1.0.1@site-lab: one HostUpdate run per pipeline that reached this BMC, each completed, with its start and end](docs/temporal/host-updates.png)

</details>

### A bad update, rolled back

`make fault SCENARIO=unhealthy`: the new firmware flashes and boots, then fails its post-check, a fault injected where a
health regression would show. The canary is rolled back to the version before and verified; its gate halts, and the
other nine BMCs are never touched.

```console
$ make fault SCENARIO=unhealthy
━━━ scenario unhealthy: 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 → 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 · --fault unhealthy ━━━
22:41:24 pipeline-20261202T224124Z started: the plan, then an approval before each stage (make approve)
22:41:24 pipeline-20261202T224124Z: planning
22:41:27 pipeline-20261202T224124Z: awaiting approval of the canary
…  the report, as it stands
22:41:28 pipeline-20261202T224124Z: the canary approved by sre@lab
22:41:28 pipeline-20261202T224124Z: the canary approved
22:41:31 pipeline-20261202T224124Z: canary: canary, 1 hosts
Rollout pipeline-20261202T224124Z · lab · Manager (BMC)
22:41:26 → 22:48:53 UTC (7m27s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s · apply OnReset
planned by sre@lab · started by sre@lab · canary approved by sre@lab · images.yaml from ab4ebca427 by cvag
Faults injected (lab testing): * unhealthy
HALTED after canary: 1 of 1 failed, canary may not have a failure; not run: wave 1, wave 2
1 rolled back · 9 untouched
Action needed
┏━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Host      ┃ Wave   ┃ Result      ┃ Why                                ┃ Next                               ┃
┡━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 127.1.0.1 │ canary │ rolled_back │ post-check failed (injected fault: │ back on the version from before,   │
│           │        │             │ the new firmware runs, then the    │ verified: find out why the new one │
│           │        │             │ post-check fails, as a health      │ failed first                       │
│           │        │             │ regression would); rollback        │                                    │
│           │        │             │ post-check passed                  │                                    │
└───────────┴────────┴─────────────┴────────────────────────────────────┴────────────────────────────────────┘
…  the report's tables, below
✓ 127.1.0.1: rolled_back (expected rolled_back)
✓ scenario unhealthy: every host ended as expected and the pipeline stopped at its gate (exit 1): pipeline-20261202T224124Z
```

<details>
<summary>The report's tables: the versions before and after, every host by wave</summary>

```console
Versions
┏━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃   ┃ Version                                      ┃ Role   ┃ Hosts before ┃ Hosts after ┃
┡━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ A │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 │ target │ 0            │ 0           │
│ B │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761  │ -      │ 10           │ 10          │
└───┴──────────────────────────────────────────────┴────────┴──────────────┴─────────────┘
Hosts by wave
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Wave                  ┃ Host       ┃ Result      ┃ Versions ┃ Took  ┃ Why                                  ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ canary                │ 127.1.0.1  │ rolled_back │ B → B    │ 7m23s │ post-check failed (injected fault:   │
│ halted: 1 of 1 failed │            │             │          │       │ the new firmware runs, then the      │
│                       │            │             │          │       │ post-check fails, as a health        │
│                       │            │             │          │       │ regression would); rollback          │
│                       │            │             │          │       │ post-check passed                    │
├───────────────────────┼────────────┼─────────────┼──────────┼───────┼──────────────────────────────────────┤
│ wave 1                │ 127.1.0.2  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│ not run               │            │             │          │       │ started                              │
│                       │ 127.1.0.3  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.4  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
├───────────────────────┼────────────┼─────────────┼──────────┼───────┼──────────────────────────────────────┤
│ wave 2                │ 127.1.0.5  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│ not run               │            │             │          │       │ started                              │
│                       │ 127.1.0.6  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.7  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.8  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.9  │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.10 │ untouched   │ B        │ -     │ halted after canary: its wave never  │
│                       │            │             │          │       │ started                              │
└───────────────────────┴────────────┴─────────────┴──────────┴───────┴──────────────────────────────────────┘
```

</details>

<details>
<summary>The canary's every step with its evidence: <code>make report PIPELINE=pipeline-20261202T224124Z HOST=127.1.0.1</code></summary>

```console
$ make report PIPELINE=pipeline-20261202T224124Z HOST=127.1.0.1
Rollout pipeline-20261202T224124Z · lab · Manager (BMC)
22:41:26 → 22:48:53 UTC (7m27s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s · apply OnReset
planned by sre@lab · started by sre@lab · canary approved by sre@lab · images.yaml from ab4ebca427 by cvag
Faults injected (lab testing): * unhealthy
HALTED after canary: 1 of 1 failed, canary may not have a failure; not run: wave 1, wave 2
1 rolled back · 9 untouched
canary · 127.1.0.1 · rolled_back · 7m23s · service UUID c5bebf41-8b7d-487e-89b3-97992015e273
┏━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Step                ┃ Started (UTC) ┃ Took  ┃ Result    ┃ Detail                                           ┃
┡━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ pre-flight          │ 22:41:30      │ 0s    │ go        │ ✓ live read: the BMC answered                    │
│                     │               │       │           │ ✓ baseline:                                      │
│                     │               │       │           │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302     │
│                     │               │       │           │ approved for - -                                 │
│                     │               │       │           │ ✓ update target: in the firmware inventory       │
│                     │               │       │           │ ✓ running version:                               │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761      │
│                     │               │       │           │ ✓ needs the update:                              │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 →    │
│                     │               │       │           │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302     │
│                     │               │       │           │ ✓ direction: unknown: not dotted integers, so    │
│                     │               │       │           │ their order can't be told; allowed by            │
│                     │               │       │           │ --allow-downgrade                                │
│                     │               │       │           │ ✓ Updateable: yes                                │
│                     │               │       │           │ ✓ nothing staged: f03b0902: image state not      │
│                     │               │       │           │ reported                                         │
│                     │               │       │           │ ✓ image in the catalog:                          │
│                     │               │       │           │ images/gb200nvl-1805.static.mtd.all.tar          │
│                     │               │       │           │ ✓ image sha256:                                  │
│                     │               │       │           │ images/gb200nvl-1805.static.mtd.all.tar: sha256  │
│                     │               │       │           │ matches the catalog                              │
│                     │               │       │           │ ✓ image size: 67123200 bytes, MaxImageSizeBytes  │
│                     │               │       │           │ 209715200                                        │
│                     │               │       │           │ ✓ rollback path: reinstall                       │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 from │
│                     │               │       │           │ images/gb200nvl-1804.static.mtd.all.tar          │
│                     │               │       │           │ ✓ update service: UpdateService: multipart,      │
│                     │               │       │           │ HttpPushUri                                      │
│                     │               │       │           │ ✓ push allowed: yes ·                            │
│                     │               │       │           │ /redfish/v1/UpdateService/update-multipart       │
│                     │               │       │           │ ✓ health: /redfish/v1/Systems/system: OK         │
│                     │               │       │           │ ✓ health: /redfish/v1/Managers/bmc: OK           │
│                     │               │       │           │ ✓ jobs and tasks: none open, none failed         │
│ drain               │ 22:41:30      │ 0s    │ skipped   │ not needed: the reset leaves the host running    │
│ update              │ 22:41:31      │ 37s   │ Completed │ push · MultipartHttpPushUri                      │
│                     │               │       │           │ /redfish/v1/UpdateService/update-multipart       │
│                     │               │       │           │ images/gb200nvl-1805.static.mtd.all.tar (sha256  │
│                     │               │       │           │ c44d6097d1b8…) →                                 │
│                     │               │       │           │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302     │
│                     │               │       │           │ apply OnReset · targets /redfish/v1/Managers/bmc │
│                     │               │       │           │ progress 22:42:03 Running 0% → 22:42:08          │
│                     │               │       │           │ Completed 100%                                   │
│                     │               │       │           │ task /redfish/v1/TaskService/Tasks/0: Completed, │
│                     │               │       │           │ OK, 100%, 22:42:01 → 22:42:02 UTC                │
│                     │               │       │           │   The task with Id '0' has started. OK ×4:       │
│                     │               │       │           │ TaskEvent.1.0.TaskCompletedOK                    │
│ reset               │ 22:42:08      │ 2m50s │ done      │ #Manager.Reset GracefulRestart on                │
│                     │               │       │           │ /redfish/v1/Managers/bmc                         │
│                     │               │       │           │ BMC back after 170s                              │
│ post-check          │ 22:45:01      │ 0s    │ failed    │ ✓ running version:                               │
│                     │               │       │           │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302,    │
│                     │               │       │           │ target                                           │
│                     │               │       │           │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 ·   │
│                     │               │       │           │ self-reported                                    │
│                     │               │       │           │ ✓ health: /redfish/v1/Systems/system: OK, before │
│                     │               │       │           │ OK                                               │
│                     │               │       │           │ ✓ health: /redfish/v1/Managers/bmc: OK, before   │
│                     │               │       │           │ OK                                               │
│                     │               │       │           │ ✓ new jobs and tasks: none                       │
│                     │               │       │           │ ✗ injected fault: the new firmware runs, then    │
│                     │               │       │           │ the post-check fails, as a health regression     │
│                     │               │       │           │ would                                            │
│ rollback            │ 22:45:01      │ 3m50s │ done      │ why: post-check failed (injected fault: the new  │
│                     │               │       │           │ firmware runs, then the post-check fails, as a   │
│                     │               │       │           │ health regression would)                         │
│                     │               │       │           │ reinstall                                        │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761      │
│                     │               │       │           │ ✓ verified back on it                            │
│                     │               │       │           │ rollback post-check passed                       │
│ rollback update     │ 22:45:04      │ 49s   │ Completed │ push · MultipartHttpPushUri                      │
│                     │               │       │           │ /redfish/v1/UpdateService/update-multipart       │
│                     │               │       │           │ images/gb200nvl-1804.static.mtd.all.tar (sha256  │
│                     │               │       │           │ 96914906a6cd…) →                                 │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761      │
│                     │               │       │           │ apply OnReset · targets /redfish/v1/Managers/bmc │
│                     │               │       │           │ progress 22:45:48 Running 0% → 22:45:53          │
│                     │               │       │           │ Completed 100%                                   │
│                     │               │       │           │ task /redfish/v1/TaskService/Tasks/0: Completed, │
│                     │               │       │           │ OK, 100%, 22:45:43 → 22:45:44 UTC                │
│                     │               │       │           │   The task with Id '0' has started. OK ×4:       │
│                     │               │       │           │ TaskEvent.1.0.TaskCompletedOK                    │
│ rollback reset      │ 22:45:53      │ 2m53s │ done      │ #Manager.Reset GracefulRestart on                │
│                     │               │       │           │ /redfish/v1/Managers/bmc                         │
│                     │               │       │           │ BMC back after 173s                              │
│ rollback post-check │ 22:48:51      │ 0s    │ passed    │ ✓ running version:                               │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761,     │
│                     │               │       │           │ target                                           │
│                     │               │       │           │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 ·    │
│                     │               │       │           │ self-reported                                    │
│                     │               │       │           │ ✓ health: /redfish/v1/Systems/system: OK, before │
│                     │               │       │           │ OK                                               │
│                     │               │       │           │ ✓ health: /redfish/v1/Managers/bmc: OK, before   │
│                     │               │       │           │ OK                                               │
│                     │               │       │           │ ✓ new jobs and tasks: none                       │
│ undrain             │ 22:48:51      │ 0s    │ skipped   │ nothing was drained                              │
└─────────────────────┴───────────────┴───────┴───────────┴──────────────────────────────────────────────────┘
before 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 · target 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 ·
after 3.2.0-dev-130-gd5ad07e39b.1795488710.535761
```

</details>

![Lab · Pipeline: the canary rolled back, the pipeline halted, nine hosts not started](docs/grafana/lab/pipeline-rollback.png)

<details>
<summary>The canary's steps and the decision log, the errors (2 screenshots)</summary>

![Lab · Pipeline: the canary's steps, its rollback, and the decision log](docs/grafana/lab/pipeline-rollback-hosts.png)

![Lab · Pipeline: the errors, and the failed check](docs/grafana/lab/pipeline-rollback-errors.png)

</details>

### A fault in one wave

`make fault SCENARIO=hybrid`: the canary passes its soak; then in wave 1, bmc2 updates, bmc3 fails its post-check and
bmc4 refuses the image. A canary can't catch a fault that hits only some hosts; the gate after each wave stops it
spreading. Wave 1 is strict, so wave 2's six BMCs never start, and the fleet is left on two builds for a person to look
at:

```console
$ make fault SCENARIO=hybrid
━━━ scenario hybrid: 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 → 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 · --fault 127.1.0.3=unhealthy --fault 127.1.0.4=rejected ━━━
23:07:19 pipeline-20261202T230719Z started: the plan, then an approval before each stage (make approve)
23:07:19 pipeline-20261202T230719Z: planning
23:07:22 pipeline-20261202T230719Z: awaiting approval of the canary
…  the report, as it stands
23:07:23 pipeline-20261202T230719Z: the canary approved by sre@lab
23:07:23 pipeline-20261202T230719Z: the canary approved
23:07:26 pipeline-20261202T230719Z: canary: canary, 1 hosts
23:10:57 pipeline-20261202T230719Z: canary: canary's soak, 60s
23:11:57 pipeline-20261202T230719Z: awaiting approval of the waves
…  the report, as it stands
23:11:58 pipeline-20261202T230719Z: the waves approved by sre@lab
23:11:58 pipeline-20261202T230719Z: the waves approved
23:12:02 pipeline-20261202T230719Z: waves: wave 1, 3 hosts
Rollout pipeline-20261202T230719Z · lab · Manager (BMC)
23:07:21 → 23:19:17 UTC (11m56s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s · apply OnReset
planned by sre@lab · started by sre@lab · canary approved by sre@lab · waves approved by sre@lab · images.yaml
from ab4ebca427 by cvag
Faults injected (lab testing): 127.1.0.3 unhealthy, 127.1.0.4 rejected
HALTED after wave 1: 2 of 3 failed, wave 1 may not have a failure; not run: wave 2
2 updated · 1 rolled back · 1 failed · 6 untouched
Action needed
┏━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Host      ┃ Wave   ┃ Result      ┃ Why                                ┃ Next                               ┃
┡━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 127.1.0.3 │ wave 1 │ rolled_back │ post-check failed (injected fault: │ back on the version from before,   │
│           │        │             │ the new firmware runs, then the    │ verified: find out why the new one │
│           │        │             │ post-check fails, as a health      │ failed first                       │
│           │        │             │ regression would); rollback        │                                    │
│           │        │             │ post-check passed                  │                                    │
│ 127.1.0.4 │ wave 1 │ failed      │ update Exception:                  │ the old firmware still runs: read  │
│           │        │             │ TaskEvent.1.0.TaskAborted: The     │ the task's messages before trying  │
│           │        │             │ task with Id '0' has completed     │ again; the BMC keeps the failed    │
│           │        │             │ with errors.                       │ task until it restarts, and        │
│           │        │             │                                    │ pre-flight blocks it till then     │
└───────────┴────────┴─────────────┴────────────────────────────────────┴────────────────────────────────────┘
…  the report's tables, below
✓ 127.1.0.1: updated (expected updated)
✓ 127.1.0.2: updated (expected updated)
✓ 127.1.0.3: rolled_back (expected rolled_back)
✓ 127.1.0.4: failed (expected failed)
✓ 127.1.0.5: untouched (expected untouched)
✓ 127.1.0.6: untouched (expected untouched)
✓ 127.1.0.7: untouched (expected untouched)
✓ 127.1.0.8: untouched (expected untouched)
✓ 127.1.0.9: untouched (expected untouched)
✓ 127.1.0.10: untouched (expected untouched)
bmc4 keeps the aborted task until it restarts, and pre-flight blocks it until then: docker compose -f lab/docker-compose.yaml restart bmc4
✓ scenario hybrid: every host ended as expected and the pipeline stopped at its gate (exit 1): pipeline-20261202T230719Z
```

<details>
<summary>The report's tables: the versions before and after, every host by wave</summary>

```console
Versions
┏━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃   ┃ Version                                      ┃ Role   ┃ Hosts before ┃ Hosts after ┃
┡━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ A │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 │ target │ 0            │ 2           │
│ B │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761  │ -      │ 10           │ 8           │
└───┴──────────────────────────────────────────────┴────────┴──────────────┴─────────────┘
Hosts by wave
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Wave                  ┃ Host       ┃ Result      ┃ Versions ┃ Took  ┃ Why                                  ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ canary                │ 127.1.0.1  │ updated     │ B → A    │ 4m33s │ -                                    │
│ passed: 0 of 1 failed │            │             │          │       │                                      │
├───────────────────────┼────────────┼─────────────┼──────────┼───────┼──────────────────────────────────────┤
│ wave 1                │ 127.1.0.2  │ updated     │ B → A    │ 3m30s │ -                                    │
│ halted: 2 of 3 failed │            │             │          │       │                                      │
│                       │ 127.1.0.3  │ rolled_back │ B → B    │ 7m17s │ post-check failed (injected fault:   │
│                       │            │             │          │       │ the new firmware runs, then the      │
│                       │            │             │          │       │ post-check fails, as a health        │
│                       │            │             │          │       │ regression would); rollback          │
│                       │            │             │          │       │ post-check passed                    │
│                       │ 127.1.0.4  │ failed      │ B → B    │ 8s    │ update Exception:                    │
│                       │            │             │          │       │ TaskEvent.1.0.TaskAborted: The task  │
│                       │            │             │          │       │ with Id '0' has completed with       │
│                       │            │             │          │       │ errors.                              │
├───────────────────────┼────────────┼─────────────┼──────────┼───────┼──────────────────────────────────────┤
│ wave 2                │ 127.1.0.5  │ untouched   │ B        │ -     │ halted after wave 1: its wave never  │
│ not run               │            │             │          │       │ started                              │
│                       │ 127.1.0.6  │ untouched   │ B        │ -     │ halted after wave 1: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.7  │ untouched   │ B        │ -     │ halted after wave 1: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.8  │ untouched   │ B        │ -     │ halted after wave 1: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.9  │ untouched   │ B        │ -     │ halted after wave 1: its wave never  │
│                       │            │             │          │       │ started                              │
│                       │ 127.1.0.10 │ untouched   │ B        │ -     │ halted after wave 1: its wave never  │
│                       │            │             │          │       │ started                              │
└───────────────────────┴────────────┴─────────────┴──────────┴───────┴──────────────────────────────────────┘
```

</details>

![Lab · Pipeline: hybrid, halted after wave 1: two updated, one rolled back, one failed, six not started](docs/grafana/lab/pipeline-hybrid.png)

<details>
<summary>Every host's steps and timing, bmc3 and bmc4 on the Host dashboard, the fleet on two builds, bmc4 restarting (6 screenshots)</summary>

![Lab · Pipeline: hybrid, every host's steps and the decision log](docs/grafana/lab/pipeline-hybrid-hosts.png)

![Lab · Pipeline: hybrid, every host's step over time, and the timing of each step](docs/grafana/lab/pipeline-hybrid-timing.png)

bmc3, rolled back: two update Tasks, the target and then the reinstall of the version before, around the failed
post-check, each BMC event beside the rollout's step

![Lab · Host: bmc3's events and the rollout's steps: its update, the failed post-check and the rollback](docs/grafana/lab/host-events-rollback.png)

bmc4, whose BMC refused the image: the rollout judges the Task, not the event

![Lab · Host: bmc4's events and the rollout's steps: the refused image](docs/grafana/lab/host-events-rejected.png)

![Lab · Fleet manager: after hybrid, every BMC answers and is OK, but two Manager (BMC) versions run on one model](docs/grafana/lab/fleet-drift.png)

bmc4 keeps its aborted Task until it restarts, and pre-flight blocks it until then, so it was restarted: a BMC down
outside an update, which the Fleet manager shows red, where a reset during an update shows as updating

![Lab · Fleet manager: bmc4 restarting after hybrid, down at the top of Hosts and red in Redfish answering](docs/grafana/lab/fleet-down.png)

</details>

### Stopped before harm: a refused image, a silent failure, a bad checksum

Three more faults, each caught where a real one would show. The scenario's last lines, then the dashboard:

| Scenario | The bad update | What the rollout does | The canary ends |
|---|---|---|---|
| `rejected` | the BMC refuses the image (cut to 8 MiB on its way): its Task ends in `Exception` | no reset, the old firmware still runs: nothing to roll back | `failed` |
| `silent-fail` | the Task says `Completed`, but the firmware didn't change | the running-version check fails it; the version before is reinstalled | `rolled_back` |
| `bad-checksum` | the image doesn't match the catalog's sha256 | pre-flight blocks every host; no stage runs, no BMC is touched | `blocked` |

One more was caught unscripted: the first try of this page's success run found bmc4 still holding the aborted Task of
an earlier `hybrid`, never restarted. Pre-flight blocked it (`Task 0: Exception, The task with Id '0' has completed
with errors`), the nine others were updated and every gate passed, as a blocked host isn't a failure: the report listed
it under Action needed, "pre-flight blocked it: clear the reasons, then plan again".

```console
$ make fault SCENARIO=rejected
━━━ scenario rejected: 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 → 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 · --fault rejected ━━━
HALTED after canary: 1 of 1 failed, canary may not have a failure; not run: wave 1, wave 2
1 failed · 9 untouched
✓ 127.1.0.1: failed (expected failed)
bmc1 keeps the aborted task until it restarts, and pre-flight blocks it until then: docker compose -f lab/docker-compose.yaml restart bmc1
✓ scenario rejected: every host ended as expected and the pipeline stopped at its gate (exit 1): pipeline-20261202T225622Z
…
$ make fault SCENARIO=silent-fail
━━━ scenario silent-fail: 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 → 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 · --fault silent-fail ━━━
HALTED after canary: 1 of 1 failed, canary may not have a failure; not run: wave 1, wave 2
1 rolled back · 9 untouched
✓ 127.1.0.1: rolled_back (expected rolled_back)
✓ scenario silent-fail: every host ended as expected and the pipeline stopped at its gate (exit 1): pipeline-20261202T224859Z
…
$ make fault SCENARIO=bad-checksum
━━━ scenario bad-checksum: 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 → 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 ━━━
BLOCKED at the plan: every host to update is blocked
10 blocked
✓ no canary, the plan: blocked (expected blocked)
✓ scenario bad-checksum: every host ended as expected and the pipeline stopped at its gate (exit 1): pipeline-20261202T225821Z
```

<details>
<summary>Each on the Pipeline dashboard (5 screenshots)</summary>

`rejected`: the canary's Task ended in `Exception` before any reset

![Lab · Pipeline: rejected, the canary's Task ended in Exception](docs/grafana/lab/pipeline-rejected-hosts.png)

![Lab · Pipeline: rejected, the errors](docs/grafana/lab/pipeline-rejected-errors.png)

`silent-fail`: the Task ended `Completed` and the BMC came back on the old version; the running-version check caught
it, and the rollback reinstalled it

![Lab · Pipeline: silent-fail, the canary's steps, its rollback, and the decision log](docs/grafana/lab/pipeline-silent-fail-hosts.png)

![Lab · Pipeline: silent-fail, the errors and the failed running-version check](docs/grafana/lab/pipeline-silent-fail-errors.png)

`bad-checksum`: halted at the plan, every host blocked

![Lab · Pipeline: bad-checksum, halted at the plan, every host blocked](docs/grafana/lab/pipeline-bad-checksum.png)

</details>

### A host left for a person

`make fault SCENARIO=no-return`: the BMC isn't back within the reset timeout (45 s here, while a boot takes about
3 minutes), and the rollback's reinstall finds it still booting (`Read timed out`), so nothing is verified. The canary
is left `needs_attention`, its lock kept: no pipeline may touch it until a person has looked. The BMC answered again a
minute later, on the new build, unverified.

```console
$ make fault SCENARIO=no-return
━━━ scenario no-return: 3.2.0-dev-130-gd5ad07e39b.1795488710.535761 → 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 · --fault no-return ━━━
22:58:39 pipeline-20261202T225838Z started: the plan, then an approval before each stage (make approve)
22:58:39 pipeline-20261202T225838Z: planning
22:58:42 pipeline-20261202T225838Z: awaiting approval of the canary
…  the report, as it stands
22:58:43 pipeline-20261202T225838Z: the canary approved by sre@lab
22:58:43 pipeline-20261202T225838Z: the canary approved
22:58:46 pipeline-20261202T225838Z: canary: canary, 1 hosts
Rollout pipeline-20261202T225838Z · lab · Manager (BMC)
22:58:41 → 23:00:50 UTC (2m09s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s · apply OnReset
planned by sre@lab · started by sre@lab · canary approved by sre@lab · images.yaml from ab4ebca427 by cvag
Faults injected (lab testing): * no-return
HALTED after canary: 1 of 1 failed, canary may not have a failure; not run: wave 1, wave 2
1 needs attention · 9 untouched
Action needed
┏━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Host      ┃ Wave   ┃ Result          ┃ Why                              ┃ Next                             ┃
┡━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 127.1.0.1 │ canary │ needs_attention │ reset: BMC not back after 45s;   │ not verified: check the BMC      │
│           │        │                 │ rollback update failed:          │ answers and which version it     │
│           │        │                 │ ConnectionError: Read timed out  │ runs, then give it back; its     │
│           │        │                 │                                  │ lock stays until make unlock     │
└───────────┴────────┴─────────────────┴──────────────────────────────────┴──────────────────────────────────┘
…  the report's tables, below
✓ 127.1.0.1: needs_attention (expected needs_attention)
127.1.0.1 keeps its lock, left for a person: make unlock HOST=127.1.0.1 once it answers
✓ scenario no-return: every host ended as expected and the pipeline stopped at its gate (exit 1): pipeline-20261202T225838Z
```

<details>
<summary>The report's tables: the versions before and after, every host by wave</summary>

```console
Versions
┏━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃   ┃ Version                                      ┃ Role   ┃ Hosts before ┃ Hosts after ┃
┡━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ A │ 3.2.0-dev-138-gda6ef3c762.1795747954.7749302 │ target │ 0            │ 0           │
│ B │ 3.2.0-dev-130-gd5ad07e39b.1795488710.535761  │ -      │ 10           │ 9           │
│ C │ unknown                                      │ -      │ 0            │ 1           │
└───┴──────────────────────────────────────────────┴────────┴──────────────┴─────────────┘
Hosts by wave
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Wave                  ┃ Host       ┃ Result          ┃ Versions ┃ Took  ┃ Why                              ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ canary                │ 127.1.0.1  │ needs_attention │ B → ?    │ 2m06s │ reset: BMC not back after 45s;   │
│ halted: 1 of 1 failed │            │                 │          │       │ rollback update failed:          │
│                       │            │                 │          │       │ ConnectionError: Read timed out  │
├───────────────────────┼────────────┼─────────────────┼──────────┼───────┼──────────────────────────────────┤
│ wave 1                │ 127.1.0.2  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│ not run               │            │                 │          │       │ never started                    │
│                       │ 127.1.0.3  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
│                       │ 127.1.0.4  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
├───────────────────────┼────────────┼─────────────────┼──────────┼───────┼──────────────────────────────────┤
│ wave 2                │ 127.1.0.5  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│ not run               │            │                 │          │       │ never started                    │
│                       │ 127.1.0.6  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
│                       │ 127.1.0.7  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
│                       │ 127.1.0.8  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
│                       │ 127.1.0.9  │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
│                       │ 127.1.0.10 │ untouched       │ B        │ -     │ halted after canary: its wave    │
│                       │            │                 │          │       │ never started                    │
└───────────────────────┴────────────┴─────────────────┴──────────┴───────┴──────────────────────────────────┘
```

</details>

![Lab · Pipeline: no-return, the canary needs a person](docs/grafana/lab/pipeline-no-return.png)

<details>
<summary>Its steps and timeline, the errors (3 screenshots)</summary>

![Lab · Pipeline: no-return, the canary's steps and the decision log](docs/grafana/lab/pipeline-no-return-hosts.png)

![Lab · Pipeline: no-return, the canary's steps over time and Redfish answering](docs/grafana/lab/pipeline-no-return-timing.png)

![Lab · Pipeline: no-return, the errors](docs/grafana/lab/pipeline-no-return-errors.png)

</details>

What a person does next, after any halt:

1. **Read the verdict**: `make report`, or Grafana's Pipeline dashboard. It says where the pipeline stopped, why, and
   `action_needed`: the hosts that need a person. `make report HOST=127.1.0.3` shows one host's every step, with the
   Redfish evidence (Task messages, the failed check).
2. **Look at each host left `needs_attention`**: `make state` lists every lock. The Host dashboard shows the BMC's own
   logs and events beside the rollout's steps. A host that didn't come back may return later, unverified: read it
   again live with `make plan HOST=…`, a read-only pre-flight, before trusting it. `make detail HOST=…` prints what
   the last collect saved, up to 5 minutes old: here it still showed bmc1 not answering after it was back.
3. **Fix, then release**: once the host is checked and running a known version, `make unlock HOST=…` gives back its
   lock, with an event naming who did it, which ends the host's steps in its report.
4. **Go on or go back**: `make update` plans again, and pre-flight skips the hosts already on the target (next
   example). To take the fleet back to the old version instead, approve it in `baseline.yaml` and run the same
   pipeline: a downgrade, so it needs `--allow-downgrade` (the lab's `make update` passes it).

`make cancel` stops a running pipeline cleanly: no host starts after it, the hosts under way finish so none is left
mid-flash, the locks go back.

The no-return canary, its lock before and after a person released it:

```console
$ make state                     # the locks first, then every host's latest state and each pipeline's result
   host    | site |         pipeline          | stage  |             since
-----------+------+---------------------------+--------+-------------------------------
 127.1.0.1 | lab  | pipeline-20261202T225838Z | canary | 2026-12-02 22:58:43.944663+00
(1 row)
…
$ make unlock HOST=127.1.0.1
Locks given back
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Host                  ┃ Lock                                                                               ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 127.1.0.1             │ released from pipeline-20261202T225838Z                                            │
└───────────────────────┴────────────────────────────────────────────────────────────────────────────────────┘
$ make state
 host | site | pipeline | stage | since
------+------+----------+-------+-------
(0 rows)
…
```

### Going on after a halt, by hand

After `no-return`, bmc1 runs the new build, unverified, and the nine others the approved one. Once a person has
checked bmc1 and released its lock, they plan again from the approved `baseline.yaml` and approve: pre-flight skips
the nine already on it, so bmc1 alone goes back, as the canary, and with no wave left one approval is the whole
pipeline. `make update` runs `make test` first.

<details>
<summary>First the plan, read-only: <code>make dry-run</code></summary>

```console
$ make dry-run
23:03:21 plan-lab-20261202T230321Z started: in the site's collect worker (make site-up)
10 hosts read live from 23:03:22 UTC · 1 go · 9 skip · 0 block · baseline from
control/catalog/lab/baseline.yaml
Rollout policy (lab/policy.yaml): canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the first 1
strict then halt over 10% failed, 10 at once, soak 1m00s
…  the pre-flight of every host: bmc1 go, the nine others skip, already on the baseline
Plan
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Wave                            ┃ Hosts                       ┃ Members                                    ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ canary                          │ 1                           │ 127.1.0.1                                  │
└─────────────────────────────────┴─────────────────────────────┴────────────────────────────────────────────┘
Versions
┏━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃   ┃ Version                          ┃ Role        ┃ Planned hosts on it ┃ Package in the catalog          ┃
┡━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ A │ 3.2.0-dev-130-gd5ad07e39b.179548 │ target      │ 0                   │ images/gb200nvl-1804.static.mtd │
│   │ 8710.535761                      │             │                     │ .all.tar (sha256 96914906a6cd…) │
│ B │ 3.2.0-dev-138-gda6ef3c762.179574 │ running now │ 1                   │ images/gb200nvl-1805.static.mtd │
│   │ 7954.7749302                     │             │                     │ .all.tar (sha256 c44d6097d1b8…) │
└───┴──────────────────────────────────┴─────────────┴─────────────────────┴─────────────────────────────────┘
…  the actions per host
Dry run: no firmware changes. make update runs it as a pipeline, each stage after an approval.
```

</details>

```console
$ make update
23:03:34 pipeline-20261202T230334Z started: the plan, then an approval before each stage (make approve)
23:03:34 pipeline-20261202T230334Z: planning
23:03:37 pipeline-20261202T230334Z: awaiting approval of the canary
Rollout pipeline-20261202T230334Z · lab · Manager (BMC)
23:03:35 → 23:03:36 UTC (1s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s
planned by sre@lab · images.yaml from ab4ebca427 by cvag · baseline.yaml from 3bd2bb83dc by cvag
AWAITING APPROVAL of the canary: make approve starts it
1 untouched · 9 skipped
Action needed: none
…  the plan's tables: bmc1 the canary, the nine others left out, already on the baseline
$ make approve
23:03:37 pipeline-20261202T230334Z: the canary approved by sre@lab
23:03:37 pipeline-20261202T230334Z: the canary approved
23:03:40 pipeline-20261202T230334Z: canary: canary, 1 hosts
Rollout pipeline-20261202T230334Z · lab · Manager (BMC)
23:03:35 → 23:07:11 UTC (3m36s) · policy: canary 1 per model, waves to 33, 100% of the rest, ≤2 per rack, the
first 1 strict then halt over 10% failed, 10 at once, soak 1m00s · apply OnReset
planned by sre@lab · started by sre@lab · canary approved by sre@lab · images.yaml from ab4ebca427 by cvag ·
baseline.yaml from 3bd2bb83dc by cvag
PASSED: every wave's gate passed
1 updated · 9 skipped
Action needed: none
…
```

### The rollout worker lost mid-update

A host's step that only reads is tried again when its worker is lost; one that writes is not. Here the canary of
`make fault SCENARIO=unhealthy` with its rollout worker killed (`docker kill`) during the BMC's reboot: the wait runs
again (↻ 2) on the restarted worker a minute later, once its heartbeat stopped, and the host goes on to its rollback,
`rolled_back` as without the kill. A step that writes, lost this way, would have left the host `needs_attention`.

![Temporal UI · one host's workflow, 127.1.0.1@site-lab, in the unhealthy scenario with its worker killed: host_update pushes the image, host_reset resets the BMC, the worker is killed during host_wait, whose first attempt fails red a minute later, when its heartbeat stops; attempt 2 runs on the restarted worker; the injected post-check failure, then the rollback's update, reset, wait and post-check, and host_done: rolled back](docs/temporal/host-worker-lost.png)

### Every command

| To | Run |
|---|---|
| start, stop | `make lab-up` · `make lab-down` (each BMC keeps its flash) · `make lab-reset` (wipe the flash: back to the older build) · `make lab-clean` (also the catalog: the next `lab-up` ingests again) |
| run one part | `make control-up` / `control-down` · `make site-up` / `site-logs` / `site-down` |
| look at the fleet | `make health` · `firmware` · `inventory` · `telemetry` · `capabilities` · `diff` · `oem` · `detail HOST=127.1.0.1` |
| plan, read-only | `make plan` · `make dry-run` |
| roll out | `make update` · `make approve` · `make watch` (from a second terminal) · `make report [HOST=127.1.0.3]` · `make cancel` |
| break it on purpose | `make fault SCENARIO=` `silent-fail` · `unhealthy` · `rejected` · `bad-checksum` · `no-return` · `hybrid` · `success` |
| after a failure | `make state` (every lock, every host's last state) · `make unlock HOST=127.1.0.1` once you checked it |
| roll the lab back | swap the commented line in `control/catalog/lab/baseline.yaml`, then `make update` |
| bring in firmware | `make ingest`, then `make approve PIPELINE=ingest` |
| BMC events | `make subscribe` (`lab-up` runs it) · `ARGS=--remove` |
| Temporal | `make temporal ARGS="workflow list"` |
| test the safety rules | `make test` · `make mutations` (99 careless edits, each must fail a test) · `make catalog-test` |

`SITE=prod` points the read-only targets at the real fleet; `make update` and `make fault` refuse it.

## The services

Each service, where it runs, what it does here, and how to look at it. The control plane's ports are on 127.0.0.1
only; a site's services connect out to them.

### NetBox

Control plane, http://127.0.0.1:8000. The only inventory, for both sites: the collect and the rollout read their
site's devices over its REST API, each service with its own read-only token that may only view devices (a write gets
403). A device gives the tools its BMC's address (the out-of-band IP on its management-only interface `bmc`), its
vendor, model, project and rack, its tags (`canary`, and `writable`: only a tag makes a host writable) and, from the
site's and platform's config contexts, how its BMC is reached and the names of the environment variables holding its
account. NetBox also shows the firmware catalog, read-only: a data source clones this repository's git every minute and
a script inside NetBox makes one `firmware_image` object per image and approved version, so an operator sees on each
device which images apply to it, and no tool holds a token that writes to NetBox.

![NetBox: bmc1, its out-of-band IP 127.1.0.1 and its device type GB200 NVL](docs/netbox/device.png)

<details>
<summary>The firmware catalog in NetBox (2 screenshots)</summary>

![NetBox: the lab's two firmware images, each with its file, sha256, approval and the hosts it maps to](docs/netbox/firmware-images.png)

![NetBox: bmc1's Custom Objects tab, the two images that apply to it](docs/netbox/device-firmware.png)

</details>

Detail: [netbox.md](docs/netbox.md) (what the tools read, adding a production host, the catalog's sync).

### Firmware catalog

Control plane, [control/catalog/&lt;site&gt;/](control/catalog/lab/), YAML in git, where a reviewed commit is the
approval: `images.yaml` lists each image per model, component and version with its file in the store and its sha256;
`baseline.yaml` approves one version per model and component. Each site's `policy.yaml` ([lab](lab/policy.yaml),
[prod](prod/policy.yaml)) says how fast a rollout goes. The ingest's promote writes the catalog; every plan freezes the
sha256 of all three and the commit each was approved in, and a stage refuses to start if one changed. The lab's
baseline as committed: rolled back to build 1804 by swapping its commented line, so `make update` takes the lab back
there:

```console
$ cat control/catalog/lab/images.yaml control/catalog/lab/baseline.yaml
# Written by control/ingest/promote-store-fw-package.sh: the lab's firmware images, GB200 NVL whole-flash update
# packages of OpenBMC's Jenkins builds 1804 1805, each at its path in the store
"- -":
  "Manager (BMC)":
    "3.2.0-dev-130-gd5ad07e39b.1795488710.535761": {file: "images/gb200nvl-1804.static.mtd.all.tar", sha256: "96914906a6cdbad7064555d40d75531cf67bb2c158625280137bb1dba5dd8a13"}
    "3.2.0-dev-138-gda6ef3c762.1795747954.7749302": {file: "images/gb200nvl-1805.static.mtd.all.tar", sha256: "c44d6097d1b82e41a2b16f8486588759e616be7597b989ab676dd2edfd00bb74"}
# Written by control/ingest/promote-store-fw-package.sh: the lab's approved firmware. The emulated GB200 NVL reports no
# manufacturer or model, so its model reads "- -". The lab boots build 1804 and this approves build 1805, so make update
# updates it. To roll the lab back and forth, swap which line is commented.
"- -":
  #"Manager (BMC)": "3.2.0-dev-138-gda6ef3c762.1795747954.7749302"  # build 1805
  "Manager (BMC)": "3.2.0-dev-130-gd5ad07e39b.1795488710.535761"  # build 1804, the one the lab boots
```

### Ingest worker and sandbox

Control plane, [control/ingest/](control/ingest/). A Temporal worker with one workflow, `Ingest`, its ID always
`ingest`, so one runs at a time: `download_packages` fetches OpenBMC's two newest GB200 NVL builds into a staging
folder and never opens them; `verify_packages` runs the only code that opens an outside package in the `sandbox`
container (no network, read-only root, `nobody`, no capabilities): only an OpenBMC package's regular files, the
signatures of `MANIFEST`, `publickey` and `image-bmc` against the key pinned in the repository, never the one the
package carries, and a manifest naming the right machine; then it waits for `make approve PIPELINE=ingest`;
`promote_packages` checks each sha256 again, uploads into the store and writes the catalog. It reaches the sandbox and
the store through the host's Docker socket, which is root on the host, so it lives in the control plane, never a site.

```sh
make ingest                      # download, the sandbox's check, then it waits
make approve PIPELINE=ingest     # promote: into the store, the catalog written; commit it
```

Detail: [rollout.md](docs/rollout.md#firmware-supply-chain-the-ingests-scripts).

### Approved store

Control plane, SeaweedFS over S3 on 127.0.0.1:8333, bucket `firmware`: the only copy of every approved image. Anyone
may read an object; nobody may list the bucket, and only the ingest writes:

```console
$ curl -sI http://127.0.0.1:8333/firmware/images/gb200nvl-1805.static.mtd.all.tar | head -1
HTTP/1.1 200 OK
$ curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8333/firmware/      # list the bucket
403
$ curl -s -o /dev/null -w '%{http_code}\n' -X PUT --data x http://127.0.0.1:8333/firmware/images/x
403
```

### State database

Control plane, PostgreSQL on 127.0.0.1:5432, [schema.sql](control/state/schema.sql). The rollout's record, apart from
Temporal's own database: `plans`, each pipeline's frozen plan; `events`, append-only, every step of every host before
and after it runs (the rollout's account may insert, never update or delete); `host_locks`, one per host, taken
all-or-nothing by a stage and never expiring; and the views `host_state`, `pipeline_hosts` and `pipeline_results`, which
Grafana, through an account that may only read, and `make report` read. `make state` shows them; its output is in
[a host left for a person](#a-host-left-for-a-person).

### Temporal

Control plane: the server 1.32.2 on 127.0.0.1:7233 with its own PostgreSQL, the UI on http://127.0.0.1:8233 with its
write actions off. It keeps where each workflow is: a pipeline's stage, its soak timer, a pending approval, each host's
steps; never a BMC's data. Two namespaces, as each keeps closed workflows as long as their use: `rollout`, 30 days, the
pipelines (`Rollout`), a workflow per host (`HostUpdate`), the subscriptions and the ingest; `collect`, 12 hours, the
collect every 5 minutes and the plans, whose results live in Prometheus, Loki and the snapshots. Four task queues, one
worker each; every worker connects out to it.

![Temporal: one server in the control plane, two namespaces (rollout, 30 days: Rollout, HostUpdate, Subscribe, Ingest, the Updates approve and stop; collect, 12 h: Collect), their schedules and task queues; the four workers and their 22 activities; the five workflows step by step, a collect's reads in parallel in one worker, a thread per host; versions and replay](docs/temporal-architecture.svg)

```console
$ make temporal ARGS='workflow list --limit 8'
   Status           WorkflowId             Type       StartTime
  Completed  pipeline-20261202T232941Z  Rollout     18 minutes ago
  Completed  127.1.0.1@site-lab         HostUpdate  18 minutes ago
  Completed  pipeline-20261202T232112Z  Rollout     26 minutes ago
  Completed  127.1.0.2@site-lab         HostUpdate  22 minutes ago
  Completed  127.1.0.1@site-lab         HostUpdate  26 minutes ago
  Completed  pipeline-20261202T230719Z  Rollout     40 minutes ago
  Completed  127.1.0.3@site-lab         HostUpdate  36 minutes ago
  Completed  127.1.0.2@site-lab         HostUpdate  36 minutes ago
$ make temporal ARGS='schedule list --namespace collect'
   ScheduleId           Action          Paused     NextRunTime      LastRunTime
  collect-prod  {"Workflow":"Collect"}  false   1 minute from now  3 minutes ago
  collect-lab   {"Workflow":"Collect"}  false   1 minute from now  3 minutes ago
```

Every pipeline is a workflow, `pipeline-<UTC time>`, and every host it updates a child workflow, `<host>@site-<site>`,
so a host's steps, attempts and results are one search away in its UI (screenshots in
[a good update](#a-good-update-every-gate-passes) and [the worker lost](#the-rollout-worker-lost-mid-update)):

| In Temporal's UI | What it tells |
|---|---|
| a pipeline's **Timeline** | where the time goes: each host's update, the soak timers, the waits for an approval; how many hosts ran at once |
| a pipeline's **Relationships** | each host's workflow and how it ended |
| a host's **Pending Activities** | the step under way, its attempt (of 3 for a read, 1 for a write), its last heartbeat, sent every 10 s: none for a minute means its worker is gone |
| a host's **Event History**, compact | each step's attempt and result, the Redfish outcome in one line |
| `WorkflowId = '127.1.0.1@site-lab'` | every update that BMC has had, across pipelines |

Approving and cancelling go through `make`, so no one terminates a workflow in the UI by a click and leaves its locks
held; that's no security boundary, as Temporal has no authorizer here. Detail:
[rollout.md](docs/rollout.md#the-rollout-in-temporal) (the code's Temporal roles, versions and replay, its limits).

### Prometheus

Control plane, http://127.0.0.1:9090, 30 days, and a Prometheus agent per site. The collect worker serves each BMC's
last read as `redfish_*` metrics (lab `:9101`, prod `:9102`); the rollout worker serves Temporal's SDK metrics and
`rollout_host_updating{host}`, 1 while a host's update runs (`:9301`). The site's agent scrapes both every 10 s, adds
the site label and remote-writes them out, so the control plane never connects into a site; Prometheus also scrapes
Temporal's server (`:9233`).

![Metrics: each site's agent scrapes the collect worker's BMC metrics and the rollout worker's Temporal SDK metrics and remote-writes them to the control plane's Prometheus, which also scrapes the Temporal server; Grafana queries it](docs/prometheus-architecture.svg)

```console
$ curl -sG http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=count by (version) (redfish_firmware_info{site="lab", component="Manager (BMC)"})' | jq -r '.data.result[] | "\(.value[1]) hosts on \(.metric.version)"'
10 hosts on 3.2.0-dev-130-gd5ad07e39b.1795488710.535761
$ curl -sG http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=redfish_firmware_info{host="127.1.0.1", component="Manager (BMC)"}' | jq '.data.result[0].metric | {version, updateable, push, pull, apply_time, ab_bank}'
{
  "version": "3.2.0-dev-130-gd5ad07e39b.1795488710.535761",
  "updateable": "yes",
  "push": "yes · /redfish/v1/UpdateService/update-multipart",
  "pull": "no: no SimpleUpdate action",
  "apply_time": "OnReset",
  "ab_bank": "not reported: one image"
}
```

Every metric: [telemetry.md](docs/telemetry.md#the-collect).

### Loki

Control plane, 127.0.0.1:3100, 30 days. Three streams, labelled by site: `{job="bmc-log"}`, each BMC's `LogService`
entries that the collect read; `{job="bmc-event"}`, the events the lab's BMCs pushed, through Vector; and
`{job="rollout"}`, every step of every pipeline from the rollout worker, its pipeline, host and step as JSON fields so
the streams stay few. The state database keeps the rollout's record; Loki puts it beside the BMC's own logs.

```console
$ curl -sG http://127.0.0.1:3100/loki/api/v1/query_range --data-urlencode 'query={job="rollout", site="lab"} | json | pipeline="pipeline-20261202T230719Z" | host="127.1.0.3" | step!="pre-flight check"' --data-urlencode since=6h --data-urlencode limit=100 | jq -r '[.data.result[].values[]] | sort_by(.[0]) | .[][1] | fromjson | "\(.at[11:19]) \(.step) \(.state)"'
23:07:21 plan go
23:12:00 pre-flight go
23:12:00 drain skipped
23:12:02 update start
23:12:35 update task
23:12:40 update task
23:12:40 update Completed
23:12:40 reset start
23:15:26 reset done
23:15:29 post-check failed
23:15:29 rollback start
23:15:31 rollback update start
23:16:19 rollback update task
23:16:24 rollback update task
23:16:24 rollback update Completed
23:16:24 rollback reset start
23:19:10 rollback reset done
23:19:16 rollback post-check passed
23:19:16 rollback done
23:19:16 undrain skipped
23:19:17 done rolled_back
```

### Grafana

Control plane, http://127.0.0.1:3000, admin only, no anonymous access. A Lab and a Prod folder with the same three
dashboards: **Fleet manager** (every BMC at a glance, firmware by model and version), **Host** (one BMC in full: its
firmware, health, logs and events beside the rollout's steps, readings, update history) and **Pipeline** (one rollout:
verdict, plan, gates, every host's steps, decision log, timelines, errors, locks, and the engine's health). Its data
sources are Prometheus, Loki and the state database. The screenshots on this page are its dashboards; all of them:
[grafana.md](docs/grafana.md).

### Collect worker

Site, `worker.py read`, task queue `site-<site>-read` in the namespace `collect`: the only reader of the site's BMCs,
on the lab and on production alike. Its schedule `collect-<site>` runs the `Collect` workflow every 5 minutes and once
as it starts: NetBox's hosts, then each BMC read whole by an activity of its own (500 scheduled at once at most, 100
running), then the views. A read crawls the BMC's whole Redfish tree over one session kept across reads, as an iLO logs
every login, and becomes its metrics, its snapshot in `<site>/snapshots/` and its new log entries in Loki; only a
summary per host goes through Temporal. A host that can't be read is left out and named, not the run. It also runs
`make plan` and `make dry-run`, a standalone activity, `plan_view`, which is why they work on production. Its views in
the terminal: [read the fleet](#read-the-fleet). Detail: [telemetry.md](docs/telemetry.md).

### Rollout worker

Site, `worker.py rollout`, task queue `site-lab` in the namespace `rollout`: the only writer to a BMC, and on the lab
only; production has none but in a change window. It runs each pipeline (`Rollout`), a `HostUpdate` workflow per host
of a wave, `max_parallel` side by side, and the hourly subscriptions: 15 activities, 100 at once, and a stop waits up to
an hour for the hosts under way. Each step of a host is an activity around `rollout.py`'s Redfish code: one that writes
(drain, update, reset) runs once, one that reads (pre-flight, the wait after the reset, the post-check) up to 3 times.

![The rollout on the ten lab BMCs: the plan's live read, pre-flight and waves; then each BMC of a wave in its own workflow, step by step with its activity and retries, the rollback, the soak and the gate](docs/lab-rollout.svg)

Detail: [rollout.md](docs/rollout.md) (the pipeline in Temporal, policy and gates, locks, reports).

### Image cache

Site, nginx over HTTPS on 127.0.0.1:8443, 2 GiB, entries kept 30 days: serves the approved images near the BMCs and
fetches one from the store on a miss. The rollout worker downloads the image into its spool and checks its sha256
against the catalog before a byte reaches a BMC; a BMC that pulls (`SimpleUpdate`) would get the cache's URL.

```console
$ curl -skI https://127.0.0.1:8443/images/gb200nvl-1805.static.mtd.all.tar | grep -E '^HTTP|Length|X-Cache'
HTTP/1.1 200 OK
Content-Length: 67123200
X-Cache-Status: HIT
```

### Event receiver

Site, the lab only: Vector on port 8088 ([site/vector.yaml](site/vector.yaml)). `make subscribe`, which `make lab-up`
runs and the schedule `subscribe-lab` repeats every hour, gives each BMC tagged `writable` an `EventService`
subscription to `/events/<the BMC>` with the receiver's credentials in its `HttpHeaders`; Vector checks them (anything
else gets 401), makes each Event of a payload one line and writes it to Loki. Production waits: a subscription is a
write. The Host dashboard shows a BMC's pushed events beside the rollout's steps:

![Lab · Host: the events the BMC pushed, and the rollout's steps beside them by time](docs/grafana/lab/host-events.png)

### The BMCs

Lab hardware, [lab/](lab/docker-compose.yaml). A lab BMC is a container running OpenBMC's `qemu-system-arm` with the
`gb200nvl-bmc` machine: a full emulation of the AST2600 BMC (ARM cores, RAM, 64 MiB SPI flash, NIC) booting OpenBMC's
GB200 NVL build. Only the BMC is emulated, with no Grace CPU or Blackwell GPU behind it, so the lab updates the BMC's
own firmware. bmcweb serves Redfish on `127.1.0.1` to `127.1.0.10` (`bmc1` to `bmc10`, in 3 racks), login `root` /
`0penBmc`, OpenBMC's public default. Each BMC keeps its own flash volume, so an update survives a restart; Compose boots
them four at a time. Ask one yourself:

```console
$ curl -sk -u root:0penBmc https://127.1.0.1/redfish/v1/UpdateService/FirmwareInventory | jq -c .Members
[{"@odata.id":"/redfish/v1/UpdateService/FirmwareInventory/f03b0902"}]
$ curl -sk -u root:0penBmc https://127.1.0.1/redfish/v1/UpdateService/FirmwareInventory/f03b0902 | jq '{Id, Version, Updateable, Status, RelatedItem}'
{
  "Id": "f03b0902",
  "Version": "3.2.0-dev-130-gd5ad07e39b.1795488710.535761",
  "Updateable": true,
  "Status": {
    "Health": "OK",
    "HealthRollup": "OK",
    "State": "Enabled"
  },
  "RelatedItem": [
    {
      "@odata.id": "/redfish/v1/Managers/bmc"
    }
  ]
}
```

How it behaves against the latest DMTF schemas, and how each production vendor differs:
[redfish.md](docs/redfish.md).

## Lab vs production

The lab proves the mechanism, not the hardware. Its BMCs are emulated: there is no host, CPU or GPU behind them, so
only the BMC's own firmware is updated, never a BIOS; there is no drain to do, thermal and power panels are empty, and
one model behaves one way (push only, `OnReset` only, Tasks but no Jobs, one bank, no SPDM). Its signing key is
OpenBMC's development key, whose private half is public, so the ingest's checks show the method and protect nothing.
All three parts share one host, with no authentication on Temporal (who approved is a claim), secrets in git-ignored
files, and no alerting. Production is only read: no rollout worker runs there and no host is tagged `writable`.

### Production today: read-only

The real fleet, 21 BMCs of 7 models, each vendor's own Redfish implementation, read by the prod site's collect worker
every 5 minutes into Grafana's Prod folder, and planned with `make plan SITE=prod` and `make dry-run SITE=prod`, reads
only plus a session's login and logout. Its `policy.yaml` is there for when writes are enabled: a canary per model,
waves to 5 %, 25 % and 100 %, one host per rack per wave, a halt over 2 %, a 30-minute soak.

![Production today: the real fleet read-only, its policy for when writes are enabled, five vendors' Redfish services read by the prod site's collect into Prometheus and Grafana](docs/prod-stack.svg)

![Prod · Fleet manager: every BMC answering, its health, model and rack](docs/grafana/prod/fleet.png)

<details>
<summary>A production host: a Supermicro SYS-221H-TNR with four L40S GPUs, its firmware, health, logs, thermal and power, the BMC and its Redfish service (5 screenshots)</summary>

![Prod · Host: a Supermicro SYS-221H-TNR, its firmware and the health of every component](docs/grafana/prod/supermicro.png)

![Prod · Host: the BMC's logs from Loki, and its ComponentIntegrity](docs/grafana/prod/supermicro-logs.png)

Its readings over 7 days, one panel per `PhysicalContext`, each against its thresholds (the dashed lines). Each GPU
carries the PCIe bus the host's own nvidia-smi reports, joined on its serial; serial numbers are masked here.

![Prod · Host: Chassis · Thermal, 7 days: the four L40S GPUs each with its PCIe bus, the CPUs, memory, the NIC, the NVMe and the board, each against its thresholds](docs/grafana/prod/supermicro-thermal.png)

![Prod · Host: Chassis · Power, 7 days: about 590 W drawn against a 5.2 kW MaxPowerWatts, and both supplies' input at 230 V](docs/grafana/prod/supermicro-power.png)

![Prod · Host: the BMC and its Redfish service: a crawl of about 12.6 s, 20 failed GETs per read, and Redfish answering](docs/grafana/prod/supermicro-bmc.png)

</details>

### The target architecture

A production firmware-update system at fleet scale, on the same layout as [the lab's](#architecture): each part of
the lab sits where the target has it.

![A production firmware-update system: a quarantine and a lab test in the supply chain, Vault and an authenticated approval API in the control plane, Alertmanager, and at each site provisioning, an in-band runner and the scheduler beside the BMC network](docs/prod-solution-architecture.svg)

| Part | This repository | Production |
|---|---|---|
| Fetch | `download-fw-package.sh` on the control host | a quarantine host whose only egress is the vendor |
| Verify | the sandbox, OpenBMC's public development key | the same sandbox, each vendor's key pinned per model |
| Qualify | the lab's ten emulated BMCs, one model | lab hosts of every production model: the update, the rollback and a burn-in |
| Approved store | SeaweedFS, build-number names | S3 or Artifactory, digest-addressed and immutable, which also makes pull safe |
| Catalog, baseline | YAML in this repository; NetBox shows it | YAML in its own repository, every change checked in CI; a `requires:` per image |
| Inventory | NetBox, a read-only account per service | NetBox or Nautobot, SSO, backed up |
| Approval | `make approve`, a Temporal Update; who approved is a claim | an authenticated person: an authorizer on Temporal (mTLS or JWT) |
| Workflow engine | Temporal 1.32, one server, no authorizer | Temporal, highly available, a namespace per environment |
| Rollout state | PostgreSQL: plans, locks, append-only events | the same, replicated and backed up, partitioned retention |
| Site agent | the rollout worker: the lab's long-lived, prod's started for a change window only | a long-lived agent per site, its own `/metrics` |
| Scheduler | a drain command in `policy.yaml`; none configured | Slurm or Kubernetes, a validated drain and undrain |
| Provisioning | none: the rollout is the only actor on a BMC | Ironic or Metal3 hands the host to the rollout and takes it back |
| In-band updates | none: Redfish only | an in-band runner per site (`ansible-runner`, SSH, the vendor's tool) on its own task queue |
| Secrets | git-ignored env files | Vault |
| Alerts | none | Alertmanager pages on a halt, a host left `needs_attention`, a BMC down outside an update |
| BMC events | the lab's BMCs post to Vector over HTTP | every BMC over HTTPS to a receiver per site |

Part by part, with what has to happen before the first write: [production.md](docs/production.md).

### The rollout in production

The same stages and gates, with what the lab's BMC can't exercise: a lease per target, image states (`Staged`,
`Armed`, `Activate`) reconciled after the update, a Task handing over to a Job, an A/B bank as the way back, and
recovery that is reported apart from success: a host restored isn't a host updated, and doesn't promote the rollout.

![Production firmware rollout through Redfish, the target design: discover and freeze the plan, pre-flight and reserve, drain; then per target the update, the Task and Job, the image's states, the reset, the verification, undrain and soak; recovery on any failed gate; durable state and the report](docs/prod-rollout.svg)

### What it needs to be production-ready

1. **A qualification lab of real servers**, one per production model, where writes are allowed: every model's apply
   time, reset, A/B bank and recovery validated before its first rollout.
2. **Components beyond the BMC** (BIOS, NICs, GPUs, PSUs) with a real **scheduler drain** and, for what Redfish can't
   reach, an in-band step in the same pipeline ([redfish.md](docs/redfish.md#out-of-band-and-in-band-updates-one-pipeline)).
   Prod's `policy.yaml` drain asks a person on `/dev/tty`, which the rollout worker's container doesn't have: there,
   the drain fails and a BIOS host is left untouched until a scheduler integration replaces it.
3. **The standard features the lab can't exercise**: A/B bank switching, SPDM attestation, Task → Job handover,
   maintenance windows ([redfish.md](docs/redfish.md#standard-features-still-to-build)).
4. **A trusted supply chain**: a quarantine host, each vendor's key pinned per model, a digest-addressed immutable store
   (which makes pull safe), cross-component prerequisites in the catalog.
5. **Security and operations**: an authorizer on Temporal (mTLS or JWT) so approvals are authenticated, Vault for the
   BMC accounts, a rollout account with update rights only, Alertmanager paging on a halt or `needs_attention`, and a
   control plane that is highly available and backed up.
6. **Fleet scale**, from limits measured here: a pipeline's history grows by about 7 events per host, so Temporal's
   51,200-event limit comes near 7,000 hosts in one pipeline (Continue-As-New per stage, not built); the worker runs up
   to 100 host steps at once, each holding a state-database connection while it runs, against PostgreSQL's default 100
   connections (a pooler such as PgBouncer before `max_parallel` goes past about 90). Then rings (lab → spares →
   production region by region), limits beyond racks (PDU, fabric pod), and coordination with provisioning (Ironic,
   Metal3) so there is never a second actor on a BMC.

## More docs

| Document | For |
|---|---|
| [lifecycle.md](docs/lifecycle.md) | the update lifecycle step by step: what each step does in standard Redfish, what this repository runs, what production adds |
| [telemetry.md](docs/telemetry.md) | the collect: what is read from each BMC, metrics, logs, pushed events, where each is stored |
| [grafana.md](docs/grafana.md) | the dashboards (Fleet manager, Host, Pipeline), with screenshots of real runs |
| [netbox.md](docs/netbox.md) | the inventory the tools read, adding a host, the firmware catalog shown in NetBox |
| [rollout.md](docs/rollout.md) | the pipeline in Temporal, policy and gates, locks and audit, reports, failure modes, the ingest's scripts, tests |
| [redfish.md](docs/redfish.md) | how the lab's OpenBMC and each production vendor actually behave; out-of-band vs in-band updates |
| [production.md](docs/production.md) | before enabling writes, and the target architecture at fleet scale |

## Repository layout

```
Makefile        every command: make help
workflows.py    Temporal's workflows, deterministic: Rollout, HostUpdate, Collect, Subscribe, Ingest
activities.py   what they do outside the sandbox: Redfish, the state database, NetBox, the ingest's scripts
worker.py       the workers: a site's rollout (writes) and collect (reads), the control plane's ingest
temporal_client_cli.py   the commands make runs: start, approve, cancel, report, plan, unlock, subscribe, ingest
rollout.py      plan, pre-flight, a host's steps, the gates, the report (no Temporal)
poller.py       how a BMC is read, its metrics, the views (no Temporal)
redfish.py      the Redfish connection both share: session, GET, POST, DELETE
constants.py, helpers.py   what every module shares: settings, task queues, the build's id; tables, snapshot files
tests/          unit tests on a lab BMC's recorded Redfish data, mutation tests, recorded workflow histories
control/        the control plane: ingest/, store/, netbox/, state/, temporal/, observability/, catalog/<site>/
site/           a site: the workers' image, Prometheus agent, image cache, event receiver
lab/            the ten BMCs, scenario.sh, policy.yaml
prod/           the real fleet's site: policy.yaml; .env stays local
docs/           the docs above, diagrams, screenshots
```

Secrets stay local and git-ignored: `make` generates the control plane's with random values; you write `.grafana.env`
and `prod/.env`.
