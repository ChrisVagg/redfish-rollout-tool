# Redfish firmware rollout

Firmware lifecycle for a server fleet over the standard DMTF [Redfish](https://www.dmtf.org/standards/redfish) API:
read every BMC, bring vendor firmware in safely, and roll it out with a canary, waves behind gates, a health check
after each host and an automatic rollback. Standard Redfish only, no vendor Oem code: one code path for every vendor.

| Site | What it is | What has run there |
|---|---|---|
| **Lab** | 10 emulated OpenBMC BMCs (GB200 NVL build, QEMU in Docker) on one host | every update, rollback and fault scenario |
| **Production** | ASUS, Dell, HPE, Gigabyte and Supermicro servers, 7 hardware models | read-only: inventory, telemetry, BMC logs, plans, dry runs |

A real run on the lab, `make fault SCENARIO=unhealthy`, recorded from the Pipeline dashboard (8 minutes in 25 s): the
canary is updated, fails its post-check and is rolled back; the gate halts, and the other nine BMCs are never touched.

![Lab · Pipeline, live: the canary 127.1.0.1 is updated (no drain: a BMC update leaves the host running), reset, fails its post-check and is rolled back; the gate halts the pipeline and the other nine BMCs are never touched](docs/grafana/lab/unhealthy-live.gif)

[What it does](#what-it-does) · [Safety](#safety-by-design) · [Architecture](#system-architecture) ·
[The update lifecycle](#the-update-lifecycle) · [When it fails](#when-a-rollout-fails) · [Testing](#testing) ·
[The lab](#the-lab-try-it-yourself) · [Lab vs production](#lab-vs-production) · [More docs](#more-docs)

## What it does

### 1. Telemetry: read every BMC, lab and production

Every 5 minutes, each site's **collect** reads every BMC's whole Redfish tree over one reused session and turns it into:

- **metrics** in Prometheus: health of every component, every sensor reading against its thresholds, each firmware
  component's version and how it can be updated (push or pull, apply time, A/B bank), network and PCIe links;
- **logs** in Loki: the new entries of every standard `LogService`, with the BMC's clock skew corrected;
- **events** in Loki (lab): what the BMCs push through their `EventService` subscriptions, in seconds;
- **views** for the terminal: `make health`, `make firmware`, `make inventory`, `make telemetry`, `make diff`.

It is the only process that reads a BMC, and on production it only reads. Grafana shows it per site: the Fleet
manager for the whole fleet, the Host dashboard for one BMC.

![Prod · Fleet manager: every BMC answering, its health, model, rack and firmware](docs/grafana/prod/fleet.png)

Detail: [telemetry.md](docs/telemetry.md) (what is read, metrics, logs, events) ·
[grafana.md](docs/grafana.md) (every dashboard, with screenshots).

### 2. Firmware rollout over Redfish

A **pipeline** updates one firmware component on a set of hosts: plan, approval, canary per hardware model, approval,
then growing waves with a gate and a soak after each. Every host goes pre-flight → drain → update → reset →
post-check → undrain, or is rolled back. It runs as a [Temporal](https://temporal.io) workflow, and each host as a
child workflow of its own whose steps are activities: a step that writes to a BMC runs once, one that only reads is
tried again, so a pipeline survives a restart of its worker or of Temporal. Every step is written to an append-only
events table before and after it runs. Writes have three gates: `make update` refuses `SITE=prod`, each stage waits for a person's `make approve`, and
a stage only touches hosts tagged `writable` in NetBox.

| Faults tried on the lab (`make fault SCENARIO=…`) | What the rollout does |
|---|---|
| `unhealthy`: the new firmware boots, then fails the post-check | reinstalls the version before, checks again: `rolled_back` |
| `silent-fail`: the Task reports `Completed`, the firmware didn't change | the running-version check fails it; rolled back |
| `rejected`: the BMC refuses the image | no reset, old firmware still runs: `failed`, nothing to roll back |
| `bad-checksum`: the image doesn't match the catalog's sha256 | pre-flight blocks every host; no BMC touched |
| `no-return`: the BMC isn't back after its reset | nothing verified: `needs_attention`, locked for a person |
| `hybrid`: one good, one unhealthy, one rejected host in wave 1 | wave 1 is strict: halt; wave 2 never starts |
| the rollout worker killed (`docker kill`) while a BMC reboots, by hand | a minute later Temporal runs the wait again on the restarted worker; the host ends as it would have |

![The report of the hybrid scenario: canary passed, wave 1 halted, wave 2 untouched](docs/runs/hybrid.svg)

Detail: [rollout.md](docs/rollout.md) (pipeline, policy, gates, locks, reports, failure modes, tests).

## Safety by design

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

## System architecture

![The lab, drawn on the production system's layout](docs/lab-solution-architecture.svg)

Three parts, one Compose file each, laid out as a distributed system; in the lab they share one host. A **control
plane** per fleet, a **site** per data centre (lab, prod), and the **hardware** (the lab's ten BMCs).

| Service | Part | Purpose | Talks to |
|---|---|---|---|
| **NetBox** | control | the only inventory: each BMC's address, model, rack, tags (`canary`, `writable`), which account reaches it; shows the firmware catalog read-only | read by the workers over REST, a read-only token each; pulls the catalog from git every minute |
| **Catalog** (YAML in git) | control | `images.yaml`: file and sha256 per model, component and version; `baseline.yaml`: the approved version per model; `policy.yaml` per site | written by the ingest's promote; read by the rollout |
| **Ingest worker + sandbox** | control | downloads vendor firmware, verifies it in a sandbox with no network, waits for an approval, promotes it | Temporal; the store |
| **Approved store** (SeaweedFS) | control | the approved images | filled by the ingest; read by each site's cache |
| **State database** (PostgreSQL) | control | plans, the append-only events, one lock per host; the views Grafana and `make report` read | written by the rollout worker |
| **Temporal** (server, UI) | control | runs the workflows in two namespaces: `rollout`, kept 30 days, the Rollout and a HostUpdate per host, Subscribe (hourly), Ingest; `collect`, kept 12 h, the Collect (every 5 min) and the plans; durable timers, approvals, cancels | every worker connects out to it |
| **Prometheus, Loki, Grafana** | control | metrics and logs, 30 days; dashboards per site | sites remote-write and push to them; Grafana also reads the state database |
| **Collect worker** | site | the only reader of the BMCs: the crawl, metrics, logs, snapshots, `make plan` and `make dry-run` | BMCs (GET), NetBox, Loki, Temporal |
| **Rollout worker** | site | the only writer to the BMCs: runs pipelines, a workflow per host | BMCs (GET, POST), NetBox, state database, Loki, Temporal, image cache |
| **Prometheus agent** | site | scrapes the workers' `/metrics` | remote-writes to Prometheus |
| **Image cache** (nginx, HTTPS) | site | serves approved images near the BMCs | fetches from the store on a miss |
| **Event receiver** (Vector) | site, lab | takes the events the BMCs post | pushes to Loki |
| **BMCs** (QEMU, OpenBMC) | lab | the hardware under test: bmcweb serves Redfish on `127.1.0.1-10:443` | - |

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

![Temporal: one server in the control plane, two namespaces (rollout, 30 days: Rollout, HostUpdate, Subscribe, Ingest, the Updates approve and stop; collect, 12 h: Collect), their schedules and task queues; the four workers and their 22 activities; the five workflows step by step, a collect's reads in parallel in one worker, a thread per host; versions and replay](docs/temporal-architecture.svg)

![Metrics: each site's agent scrapes the collect worker's BMC metrics and the rollout worker's Temporal SDK metrics and remote-writes them to the control plane's Prometheus, which also scrapes the Temporal server; Grafana queries it](docs/prometheus-architecture.svg)

![NetBox: the ten lab servers, each with its rack, model and out-of-band IP](docs/netbox/devices.png)

Detail: [netbox.md](docs/netbox.md) (inventory, the catalog in NetBox) · [telemetry.md](docs/telemetry.md#where-the-data-lives)
(where each store's data comes from) · [rollout.md](docs/rollout.md#the-rollout-in-temporal) (the code's Temporal roles,
more of Temporal's UI).

### A pipeline in Temporal

Every pipeline is a workflow, `pipeline-<UTC time>`, and every host it updates a child workflow, `<host>@site-<site>`,
so a host's steps, attempts and results are one search away in Temporal's UI (http://127.0.0.1:8233, read-only).

![Temporal UI · a pipeline's timeline on the ten lab BMCs: the plan, the canary's approval, the canary's host workflow, its soak timer, the second approval, wave 1's three host workflows side by side, a soak, wave 2's six host workflows side by side, the gates and the report](docs/temporal/pipeline-timeline.png)

A whole pipeline on the ten lab BMCs, 13 minutes: the canary's host workflow, a one-minute soak timer, then wave 1's
three and wave 2's six host workflows side by side, about 3½ minutes each, most of it the BMC's reboot.

![Temporal UI · one host's workflow, 127.1.0.1@site-lab, in the unhealthy scenario with its worker killed: host_update pushes the image, host_reset resets the BMC, the worker is killed during host_wait, whose first attempt fails red a minute later, when its heartbeat stops; attempt 2 runs on the restarted worker; the injected post-check failure, then the rollback's update, reset, wait and post-check, and host_done: rolled back](docs/temporal/host-worker-lost.png)

One host's workflow: the canary of `make fault SCENARIO=unhealthy`, its worker killed during the BMC's reboot. The
wait, a read, runs again (↻ 2) and the host goes on to its rollback, `rolled_back` as without the kill. A write step lost this way
would have ended the host `needs_attention` instead.

| In Temporal's UI | What it tells |
|---|---|
| a pipeline's **Timeline** | where the time goes: each host's update, the soak timers, the waits for an approval; how many hosts ran at once |
| a pipeline's **Relationships** | each host's workflow and how it ended |
| a host's **Pending Activities** | the step under way, its attempt (of 3 for a read, 1 for a write), its last heartbeat, sent every 10 s: none for a minute means its worker is gone |
| a host's **Event History**, compact | each step's attempt and result, the Redfish outcome in one line |
| `WorkflowId = '127.1.0.1@site-lab'` | every update that BMC has had, across pipelines |

## The update lifecycle

From a vendor's package to a verified host, in eight steps. Each step says what it does in standard Redfish, what this
repository runs, and what production adds. Steps 3 to 8 run on every host, twice behind an operator's approval:

```
ingest ─▶ plan ─▶ APPROVAL 1 ─▶ canary: steps 3-8 per host ─▶ gate, soak ─▶ APPROVAL 2 ─▶ waves: steps 3-8 per host,
                  (operator)                                                (operator)    a gate and a soak after each
```

![The rollout: plan, canary and waves on the ten lab BMCs, step by step](docs/lab-rollout.svg)

### 1. Ingest: download, verify, qualify, promote

An image reaches a BMC only after it has been checked and approved, and only from the control plane's store.

- **Download** into a staging area, never opened by the downloader. Production fetches on a quarantine host whose
  only egress is the vendor.
- **Verify integrity** in a sandbox: no network, read-only root, `nobody`, no capabilities. The package's signatures
  must verify against the vendor key **pinned in the repository**, never the key the package carries; its manifest
  must name the right machine; anything but the expected regular files rejects the whole batch.
- **Qualify** on a test environment: a few real servers of each model take the update, the rollback and a burn-in
  before anything is approved for the fleet. Here the lab's ten emulated BMCs play that part.
- **Approve and promote**: a person approves (`make approve PIPELINE=ingest`); the image goes into the store with its
  sha256 written to `images.yaml`, and `baseline.yaml` approves the version. Committing them is the approval.
- **Distribute**: each site's HTTPS cache fetches from the store on first use.

Redfish plays no part yet; what matters is that the sha256 recorded here is checked again before every push (step 5).

![NetBox: the lab's two firmware images, each with its file, sha256, approval and the hosts it maps to](docs/netbox/firmware-images.png)

### 2. Plan: who goes when, and how each host gets back

`make update` reads every BMC live and freezes a plan in the state database: the sha256 of the baseline, catalog and
policy, each host's NetBox entry and each BMC's identity (`Model`, `UUID`, `SerialNumber`). A stage refuses to start
if any of them changed.

| `policy.yaml` | Lab | Prod | What it decides |
|---|---|---|---|
| `canary_per_model` | 1 | 1 | hosts of each model that go first, tagged `canary` first: firmware faults are model-specific |
| `waves` | 33, 100 | 5, 25, 100 | cumulative % of the other hosts after each wave |
| `max_per_rack` | 2 | 1 | a rack never loses more hosts than this to one wave |
| `strict_waves` | 1 | 1 | the first waves that halt on any failure |
| `failure_rate` | 10 % | 2 % | a later wave halts above this share of its own hosts tried |
| `soak` | 60 s | 30 min | wait after a wave, post-check its hosts again, then the next |

**The rollback path** is decided per host at plan time, and a host without one is blocked unless the operator accepts
it (`--accept-no-rollback`):

| Way back | In Redfish | Here |
|---|---|---|
| Reinstall the version before | the same update with the older image: the catalog must hold it, and the BMC must accept the downgrade (`LowestSupportedVersion`) | built: the default |
| A/B bank | the second image in `SoftwareInventory`; switch with the Manager's `Links.ActiveSoftwareImage` or an `Activate` action, then reset | read and shown, switching not built: the lab's BMC has one bank |
| Golden image | not standard: a vendor's recovery image (Oem), restored by hand | out of scope, by design |

**Compatibility.** The catalog is the compatibility matrix: an image is listed per hardware model (the BMC's own
`Manufacturer` and `Model`) and component, and the ingest checks the package's manifest names that machine. Pre-flight
adds what the BMC itself says (`Updateable`, `LowestSupportedVersion`, `MaxImageSizeBytes`). One pipeline per
component, the BMC first, then BIOS: the BMC carries the others' updates. Cross-component prerequisites ("BIOS 3.1 needs
BMC ≥ X") aren't modelled; production would add a `requires:` per image, checked at pre-flight.

**Two approvals by an operator.** Nothing touches a BMC until a person says so, and the waves don't start on the
canary's result alone:

| | Asked for | The operator checks | `make approve` then |
|---|---|---|---|
| **Approval 1: the canary** | as soon as the plan is saved | the plan: which hosts go in the canary and each wave, every pre-flight verdict and why (`make report`, the Pipeline dashboard) | the canary stage takes its hosts' locks and runs steps 3 to 8 on one host per model |
| **Approval 2: the waves** | only once the canary has passed its gate and its soak; a canary that failed halts the pipeline instead | the canary's evidence: the version it runs now, its health, its Task and reset (`make report HOST=…`, the Host dashboard) | the waves stage takes its locks and runs the waves, a gate and a soak after each |

Each approval is a Temporal Update to the pipeline's workflow, recorded as an event with who gave it
(`ROLLOUT_ACTOR`). The pipeline waits for it with no time limit, holding no lock; `make cancel` ends it instead. An
approval with nothing waiting is refused, and a stage whose inputs changed since the plan refuses to start even when
approved.

### 3. Pre-flight checks

Each host is read again just before its turn and gets **go**, **skip** (nothing to do, or busy: try a later wave) or
**block** (a person has to look), with every reason:

| Check | Redfish |
|---|---|
| it is the BMC the plan approved | `UUID` (service root), `Model`, `SerialNumber` |
| healthy | `Status.Health` of every `ComputerSystem` and `Manager` is `OK` |
| firmware inventory | `UpdateService/FirmwareInventory`: running `Version`, `Updateable`, `WriteProtected`, nothing already `Staged` or `Armed`; the target is newer (or `--allow-downgrade`) and not below `LowestSupportedVersion` |
| it can be updated | `UpdateService.ServiceEnabled`; a method offered: `MultipartHttpPushUri` or `SimpleUpdate` (and its `TransferProtocol`); `MaxImageSizeBytes`; `HttpPushUriTargetsBusy` |
| nothing pending | `TaskService/Tasks` and `JobService/Jobs`: one running → skip; one failed → block |
| the image | in the catalog, sha256 matching, a rollback path (step 2), a drain configured if the host will restart |

![Lab · Update details: each pre-flight check against every host, ✓ or ✗ with why](docs/grafana/lab/details-plan.png)

### 4. Drain

Only when the reset in step 6 restarts the host: the firmware's `RelatedItem` points at a `ComputerSystem` or
`Chassis` (BIOS, system firmware). A BMC update resets only the BMC, so the host keeps running its jobs and is never
drained; that is the lab's case, every drain is `skipped`.

Here the drain is a command in `policy.yaml` with `{node}` filled in, run as a step of the host's workflow and expected to
return only once the node is empty. Production's command asks a person at the terminal, as the control plane can't
reach the hosts' scheduler.

**In Temporal the drain is a step of the host's own workflow (`HostUpdate`), and a signal is how the scheduler
answers.** A signal can't make an API call; it carries a message *into* a running workflow. So:

1. a `drain` activity calls the scheduler's API (Slurm: `scontrol update nodename=… state=drain reason=…` or
   slurmrestd; Kubernetes: cordon, then the Eviction API), then polls until the node is empty, heart-beating to
   Temporal, failing the host after a timeout;
2. or, when the scheduler can call back, the activity only requests the drain and the host's workflow waits for a
   `node_drained` signal (sent by a Slurm epilog or a Kubernetes controller), with a timeout:
   `workflow.wait_condition(lambda: drained, timeout=…)`;
3. a person's confirmation becomes a Temporal Update to the host's workflow, like `make approve`, instead of a prompt
   on a terminal.

Undrain is the same activity in reverse, after the post-check. A host that can't be recovered stays drained.

### 5. Update: push or pull

The image goes to the BMC with an apply time, and the BMC answers `202 Accepted` with a **Task** to follow:

| | Push | Pull |
|---|---|---|
| Redfish | `POST` multipart to `UpdateService.MultipartHttpPushUri`: an `UpdateParameters` part (`Targets`, `@Redfish.OperationApplyTime`) and the `UpdateFile` | `POST UpdateService/Actions/UpdateService.SimpleUpdate` with `ImageURI`, `TransferProtocol`, `Targets` |
| Who downloads | the rollout worker, from the site's cache | the BMC, from the cache URL it is given |
| sha256 against the catalog | checked by the worker before every push | only at promotion: needs a digest-addressed, immutable store |
| Here | the lab (its BMC offers push only) | built, for a catalog entry that is a URL |

The Task (`TaskService/Tasks/{id}`) is followed to its end: every `TaskState`, `PercentComplete` and `Messages`
recorded. A BMC that schedules the work as a **Job** links it from the Task (`Links.CreatedResources`), followed by its
`JobState`; the lab has no `JobService`.

![Lab · Update details: each host's evidence: the push, its Task, the reset, the rollback](docs/grafana/lab/details-evidence.png)

### 6. Reset: activate the staged image

Most firmware is written to flash and **staged**; it runs only after a reset. When is the apply time given in step 5:

| `@Redfish.OperationApplyTime` | The image is applied |
|---|---|
| `Immediate` | at once; the BMC may reboot inside its Task, so the end can't be observed |
| `OnReset` | at the next reset of what it belongs to: the rollout resets it (the lab) |
| `OnStartUpdateRequest` | when the client calls `UpdateService.StartUpdate` (production's Supermicros) |
| `AtMaintenanceWindowStart`, `InMaintenanceWindowOnReset` | inside the window set by `@Redfish.MaintenanceWindow` (`MaintenanceWindowStartTime`, `MaintenanceWindowDurationInSeconds`) |

A BMC lists the ones it accepts in `@Redfish.OperationApplyTimeSupport`; none of the BMCs here does, so the choice was
tried per model ([redfish.md](docs/redfish.md)). Then the reset, its `ResetType` from the action's `AllowableValues`,
graceful first:

- **BMC** (`Manager.Reset`, `GracefulRestart`): the host keeps running, no drain. The lab's BMCs are back in ~3.5 min.
- **BIOS, system firmware** (`ComputerSystem.Reset`): the host restarts, so it was drained in step 4; it counts as back
  when `BootProgress.LastState` reaches `OSRunning`, or the state it reported before.

A firmware entry with `ResetRequiredOnUpdate: false` needs no reset.

### 7. Post-flight checks

Read the BMC again (the firmware inventory is re-read for up to 3 minutes, as a BMC answers before it is ready):

- the target version runs: the component's `Version` in the firmware inventory;
- every `ComputerSystem` and `Manager` is `OK`, or no worse than before; one that disappeared fails;
- no new failed or hung Task or Job;
- (optional) SPDM: an enabled `ComponentIntegrity` for the part, `SPDMGetSignedMeasurements` checked against reference
  values. No BMC here offers one, so each version reads `self-reported`.

After each wave, the **soak** waits and runs the post-check again on its hosts; then the **gate** counts the wave's
failures against `strict_waves` and `failure_rate` and lets the next wave start, or halts the pipeline. After the
canary's gate, the next wave never starts by itself: the pipeline waits for the operator's **approval 2** (step 2).

![Lab · Pipeline: every host's numbered steps, the checks, and the decision log](docs/grafana/lab/pipeline-pass-hosts.png)

### 8. Rollback

Only when the new firmware was activated and the post-check failed. A failure before the reset (the BMC refused the
image) left the old firmware running: nothing to roll back.

1. Update again with the version that ran before, from the catalog: same push or pull, same Task, same reset (steps
   5 and 6).
2. Post-check against the old version (step 7). Passed: the host is `rolled_back`, undrained, its lock released.
3. Failed, or no way back: `needs_attention`. The host stays drained and **locked** in the state database until a
   person checks it and runs `make unlock HOST=…`.

A rolled-back canary or a wave over its failure rate halts the pipeline; hosts not yet started are reported
`untouched`. On a dual-bank BMC, switching to the other bank (step 2) is the faster way back: no image to transfer.

![Lab · Pipeline: the canary rolled back, the pipeline halted, nine hosts not started](docs/grafana/lab/pipeline-rollback.png)

## When a rollout fails

The pipeline halts by itself; nothing is left running. What a person does next:

1. **Read the verdict**: `make report`, or Grafana's Pipeline dashboard. It says where the pipeline stopped, why, and
   `action_needed`: the hosts that need a person. `make report HOST=127.1.0.3` shows one host's every step, with the
   Redfish evidence (Task messages, the failed check).
2. **Look at each host left `needs_attention`**: `make state` lists every lock. The Host dashboard shows the BMC's own
   logs and events beside the rollout's steps. A host that didn't come back (`no-return`) may return later,
   unverified: read it again (`make detail HOST=…`) before trusting it.
3. **Fix, then release**: once the host is checked and running a known version, `make unlock HOST=…` gives back its
   lock, with an event naming who did it.
4. **Go on or go back**: `make update` plans again, and pre-flight skips the hosts already on the target. To take the
   fleet back to the old version instead, approve it in `baseline.yaml` and run the same pipeline: a downgrade, so it
   needs `--allow-downgrade` (the lab's `make update` passes it).

`make cancel` stops a running pipeline cleanly: no host starts after it, the hosts under way finish so none is left
mid-flash, the locks go back.

## Testing

| Layer | Command | What it proves |
|---|---|---|
| Unit | `make test`: 51 tests, ~12 s, no BMC | the decisions that stop a bad image, on a real lab BMC's recorded Redfish data with one fact changed per case; the workflow in Temporal's time-skipping test server; the workflows replayed against lab histories. `make update` runs it first |
| Mutation | `make mutations`: 99 cases | each safety rule broken the way a careless edit would (a downgrade let through, versions compared as text, a held lock ignored, a stage started unapproved…); the test that guards it must fail. 99 of 99 do |
| Catalog sync | `make catalog-test` | the catalog's sync into NetBox, against NetBox itself, rolled back after |
| Fault injection | `make fault SCENARIO=…`: 7 scenarios | the real pipeline on the lab's BMCs, past the network boundary the unit tests stop at |

Detail, case by case: [rollout.md](docs/rollout.md#testing).

## The lab: try it yourself

Ten real OpenBMC firmware images, each running in its own emulated BMC, so the whole lifecycle can be run, broken and
watched on one machine, with nothing at risk.

![The lab stack: the firmware's way in, the scripts and the ten QEMU BMCs they update](docs/lab-stack.svg)

**A lab BMC** is a container running OpenBMC's `qemu-system-arm` with the `gb200nvl-bmc` machine: a full emulation of
the AST2600 BMC (ARM cores, RAM, 64 MiB SPI flash, NIC) booting OpenBMC's GB200 NVL build. Only the BMC is emulated,
with no Grace CPU or Blackwell GPU behind it, so the lab updates the BMC's own firmware. bmcweb serves Redfish on
`127.1.0.1` to `127.1.0.10` (`bmc1` to `bmc10`, in 3 racks), login `root` / `0penBmc`, OpenBMC's public default. Each
BMC keeps its own flash volume, so an update survives a restart; Compose boots them four at a time.

**Needs** Linux x86-64 with about 16 GB of free RAM (each BMC takes 1.6 GiB; built on 16 cores, 32 GB), Docker with Compose,
Python 3.10+, `curl` and `openssl`, and Grafana's admin account, which you choose, in
`control/observability/grafana/.grafana.env` (git-ignored):

```sh
GRAFANA_ADMIN_USERNAME=...
GRAFANA_ADMIN_PASSWORD=...
```

**A first session**, about 40 minutes:

```sh
make setup                   # the venv
make test                    # 51 unit tests on recorded Redfish data, no BMC needed, ~12 s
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
| test the safety rules | `make mutations` (99 careless edits, each must fail a test) · `make catalog-test` |

Or ask a BMC yourself:

```sh
curl -sk -u root:0penBmc https://127.1.0.1/redfish/v1/UpdateService/FirmwareInventory
```

`SITE=prod` points the read-only targets at the real fleet; `make update` and `make fault` refuse it.

## Lab vs production

The lab proves the mechanism, not the hardware. Its BMCs are emulated: there is no host, CPU or GPU behind them, so
only the BMC's own firmware is updated, never a BIOS; there is no drain to do, thermal and power panels are empty, and
one model behaves one way (push only, `OnReset` only, Tasks but no Jobs, one bank, no SPDM). Its signing key is
OpenBMC's development key, whose private half is public, so the ingest's checks show the method and protect nothing.
All three parts share one host, with no authentication on Temporal (who approved is a claim), secrets in git-ignored
files, and no alerting. Production is only read: no rollout worker runs there and no host is tagged `writable`.

Before it is production-ready, the repository needs:

1. **A qualification lab of real servers**, one per production model, where writes are allowed: every model's apply
   time, reset, A/B bank and recovery validated before its first rollout.
2. **Components beyond the BMC** (BIOS, NICs, GPUs, PSUs) with a real **scheduler drain** (step 4) and, for what
   Redfish can't reach, an in-band step in the same pipeline ([redfish.md](docs/redfish.md#out-of-band-and-in-band-updates-one-pipeline)).
3. **The standard features the lab can't exercise**: A/B bank switching, SPDM attestation, Task → Job handover,
   maintenance windows.
4. **A trusted supply chain**: a quarantine host, each vendor's key pinned per model, a digest-addressed immutable store
   (which makes pull safe), cross-component prerequisites in the catalog.
5. **Security and operations**: an authorizer on Temporal (mTLS or JWT) so approvals are authenticated, Vault for the
   BMC accounts, a rollout account with update rights only, Alertmanager paging on a halt or `needs_attention`, and a
   control plane that is highly available and backed up.
6. **Fleet scale**: rings (lab → spares → production region by region), limits beyond racks (PDU, fabric pod),
   coordination with provisioning (Ironic, Metal3) so there is never a second actor on a BMC.

The full target architecture, part by part against this repository: [production.md](docs/production.md).

## More docs

| Document | For |
|---|---|
| [telemetry.md](docs/telemetry.md) | the collect: what is read from each BMC, metrics, logs, pushed events, where each is stored |
| [grafana.md](docs/grafana.md) | the dashboards (Fleet manager, Host, Pipeline, Update details), with screenshots of real runs |
| [netbox.md](docs/netbox.md) | the inventory the tools read, adding a host, the firmware catalog shown in NetBox |
| [rollout.md](docs/rollout.md) | the pipeline in Temporal, policy and gates, locks and audit, reports, failure modes, the ingest's scripts, tests |
| [redfish.md](docs/redfish.md) | how the lab's OpenBMC and each production vendor actually behave; out-of-band vs in-band updates |
| [production.md](docs/production.md) | before enabling writes, and the target architecture at fleet scale |

## Repository layout

```
Makefile        every command: make help
workflows.py    Temporal's workflows, deterministic: Rollout, Collect, Subscribe, Ingest
activities.py   what they do outside the sandbox: Redfish, the state database, NetBox, the ingest's scripts
worker.py       the workers: a site's rollout (writes) and collect (reads), the control plane's ingest
temporal_client_cli.py   the commands make runs: start, approve, cancel, report, plan, unlock, subscribe, ingest
rollout.py      plan, pre-flight, a host's steps, the gates, the report (no Temporal)
poller.py       how a BMC is read, its metrics, the views (no Temporal)
redfish.py      the Redfish connection both share: session, GET, POST, DELETE
tests/          unit tests on a lab BMC's recorded Redfish data, mutation tests
control/        the control plane: ingest/, store/, netbox/, state/, temporal/, observability/, catalog/<site>/
site/           a site: the workers' image, Prometheus agent, image cache, event receiver
lab/            the ten BMCs, scenario.sh, policy.yaml
prod/           the real fleet's site: policy.yaml; .env stays local
docs/           the docs above, diagrams, screenshots
```

Secrets stay local and git-ignored: `make` generates the control plane's with random values; you write `.grafana.env`
and `prod/.env`.
