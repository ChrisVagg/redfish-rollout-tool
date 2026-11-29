# Redfish firmware rollout

Automated BMC firmware updates for a server fleet over the standard DMTF [Redfish](https://www.dmtf.org/standards/redfish)
API: pre-flight checks, a canary per hardware model, growing waves behind gates, a post-update health check and an
automatic rollback. Standard Redfish only, no vendor Oem code: one code path for every vendor.

| Site | What it is | What has run there |
|---|---|---|
| **Lab** | 10 emulated OpenBMC BMCs (GB200 NVL build, QEMU in Docker), a signature-checking image ingest, an image store and an HTTPS image cache | every update, rollback and fault scenario |
| **Production** | ASUS, Dell, HPE, Gigabyte and Supermicro servers, 7 hardware models | read-only: inventory, telemetry, BMC logs, plans, dry runs |

Writes have three gates: `make update` refuses `SITE=prod`, each stage waits for a person's approval (`make approve`),
and a stage only touches hosts tagged `writable` in NetBox. A production host is tagged only for its change window,
and its pipeline runs in prod's rollout worker, started for the window (Before enabling writes).

![The rollout: plan, canary and waves on the ten lab BMCs, step by step](docs/lab-rollout.svg)

[At a glance](#at-a-glance) · [Quick start](#quick-start) · [Architecture](#architecture) ·
[The rollout](#the-rollout) · [Failure modes](#failure-modes-tested-on-the-lab) · [Testing](#testing) ·
[Redfish in practice](#redfish-in-practice) · [Supply chain](#firmware-supply-chain) ·
[Inventory](#inventory-netbox) · [Observability](#observability) · [Grafana](#grafana-dashboards) ·
[Production](#production) · [To do](#what-needs-to-be-done) · [Layout](#repository-layout)

## At a glance

| Concern | How it is handled |
|---|---|
| Blast radius | a canary per hardware model, then waves that grow (prod: 5 %, 25 %, 100 %), spread across racks (`max_per_rack`) |
| Gates | the canary and the first wave halt on any failure; a later wave halts when more than `failure_rate` of its own hosts fail (prod: 2 %), and starts no more hosts once it can't pass; a soak re-runs the post-check before the next wave |
| Orchestration | one Temporal workflow per pipeline, run by the site's worker: a person approves the canary, then the waves once the canary passed; the soak is a durable timer; a pipeline outlives a restart of its worker or of Temporal; a host whose worker was lost mid-update is never re-run blindly, it ends `needs_attention` |
| Post-update health | the target version runs, System and Manager health is no worse than before, no new failed Task or Job |
| Rollback | reinstall the version that ran before, reset, verify again; a host that can't be recovered stays drained and locked as `needs_attention` |
| Image integrity | signatures checked against a pinned key in a sandbox with no network, at ingest; sha256 checked against the catalog by the agent before every push |
| Change control | the plan, saved in the state database, freezes the inputs (file sha256s, NetBox entries, each BMC's identity); a stage refuses to start when anything changed. Baseline and catalog are YAML in git; NetBox shows a read-only copy |
| Concurrency | one PostgreSQL lock per host, taken all-or-nothing per stage; locks never expire, a person releases them |
| Audit | every step written before and after it runs, to an append-only events table; the workflow's history in Temporal; a report with who planned it, approved each stage and started it |
| Observability | an exporter per site → Prometheus; rollout events, BMC `LogService` entries and, on the lab, the BMCs' pushed events (`EventService` → Vector) → Loki; pipelines from the state database; Grafana per site; Temporal's UI, its write actions hidden |
| Tests | 42 unit tests on recorded Redfish data, the workflow in Temporal's test server; 74 mutation cases; 6 fault-injection scenarios and a good update on the lab |

## Quick start

Needs Linux x86-64, Docker with Compose, Python 3.10+, `curl` and `openssl`, and Grafana's admin account in
`control/observability/grafana/.grafana.env` (git-ignored):

```sh
GRAFANA_ADMIN_USERNAME=...
GRAFANA_ADMIN_PASSWORD=...
```

```sh
make setup        # venv
make test         # unit tests, no BMC needed
make lab-up       # control plane, lab site, OpenBMC's two newest builds, 10 BMCs and their event subscriptions (~10 min)
make collect      # read every BMC; then make health, make firmware, ...
make dry-run      # the plan and what each host would get - read only
make update       # start a pipeline: the plan in the lab's worker, then it waits for an approval
make approve      # the canary; again once it passed, for the waves
make report       # the newest pipeline's report
make fault SCENARIO=hybrid   # different scenarios for pipelines
make lab-reset    # stop the services and clear the volumes
```

Grafana: http://127.0.0.1:3000. NetBox: http://127.0.0.1:8000. Temporal's UI: http://127.0.0.1:8233. `make help`
lists every target. `SITE=prod` reads the real fleet; `make update` and `make fault` refuse it. To roll the lab back, swap the commented line in
`control/catalog/lab/baseline.yaml` and run `make update` again.

## Architecture

![The lab, drawn on the production system's layout](docs/lab-solution-architecture.svg)

Three parts, one Compose file each, laid out as distributed systems. In the lab they share one host, every port on
127.0.0.1 but the event receiver's (:8088), which the BMCs reach over their own network, behind its credentials.

| Part | Runs | Connects to |
|---|---|---|
| **Control plane**, one per fleet: [control/](control/docker-compose.yaml) | image ingest and approved store (SeaweedFS), NetBox, the firmware catalog (YAML file in git), the state database (PostgreSQL), Temporal (its server, its own PostgreSQL, its UI), Prometheus, Loki, Grafana | - |
| **Site**, one per site: [site/](site/docker-compose.yaml) | the exporter, a Prometheus agent (writes to Prometheus control instance), the HTTPS image cache (nginx), the event receiver (Vector, the lab), the rollout worker (`pipeline.py worker`, the lab: the only one that writes to a BMC) | control plane; the BMCs post their events to it |
| **Lab hardware**: [lab/](lab/docker-compose.yaml) | ten emulated BMCs | |

**A lab BMC** is a container running OpenBMC's `qemu-system-arm` with the `gb200nvl-bmc` machine: a full emulation of
the AST2600 BMC (ARM cores, RAM, 64 MiB SPI flash, NIC) booting OpenBMC's GB200 NVL build. Only the BMC is emulated:
there is no Grace CPU or Blackwell GPU, so the lab updates the BMC's own firmware. bmcweb
serves Redfish on `127.1.0.N:443` (`bmc1` to `bmc10`, in 3 racks), login `root` / `0penBmc`, OpenBMC's public
default. Each BMC has its own flash volume, so an update survives a restart. Compose boots them in batches of four
to avoid CPU starvation with healthchecks per BMC.

![The lab stack: the firmware's way in, the scripts and the ten QEMU BMCs they update](docs/lab-stack.svg)

**Where the data lives:**

| Store | Written by | What | Kept |
|---|---|---|---|
| Prometheus | the exporter and the rollout worker, through the site's agent; Temporal | every reading and threshold, health, firmware versions, links, BMCs answering; `rollout_host_updating{host}`, 1 while a host's update runs; Temporal's own metrics | 30 days |
| Loki | the rollout worker; the exporter; Vector | every rollout event, with its detail; each BMC's `LogService` entries; the lab BMCs' pushed events | 30 days |
| PostgreSQL, the state database | the rollout worker | `plans`, each pipeline's; `events`, append-only, the record its report is made from; `host_locks`; the views `host_state` (each host's latest state), `pipeline_hosts` (every planned host's state) and `pipeline_results` (how each pipeline stands) | until deleted |
| Temporal | its server | where each pipeline's workflow is: its stage, timers, approvals, a cancel; each host's activity with its outcome | 30 days after it closes |

**What each path takes from the BMC.** Only two processes talk to a BMC: the exporter, read-only and always, and
the rollout worker, which reads and writes during a pipeline (and `make plan`, which reads). The BMC itself pushes to
Vector. Prometheus, its agent, Loki and Temporal never touch a BMC.

```
BMC ──GET whole tree · 10 s lab, 30 s prod──▶ exporter ──/metrics──▶ agent ──remote write──▶ Prometheus
BMC ──GET LogService entries · 5 min────────▶ exporter ──────────────push──────────────────▶ Loki {job="bmc-log"}
BMC ◀─GET + POST · during a pipeline──────── rollout worker ──────────INSERT───────────────▶ state database
                                              rollout worker ─────────push────────────────▶ Loki {job="rollout"}
                                              rollout worker ◀──────poll tasks────────────── Temporal
BMC ──POST each event · as it happens───────▶ Vector ────────────────push──────────────────▶ Loki {job="bmc-event"}
```

| Path | Over Redfish | Stored |
|---|---|---|
| exporter → agent → Prometheus | GET the whole tree but logs, sessions, accounts, certificates, registries: `Status` (health), `Sensor`, `Thermal`, `Power` (readings, thresholds), `SoftwareInventory` and `UpdateService` (version, `Updateable`, push/pull, A/B bank, apply time), `EthernetInterface` and `Port`, `ComponentIntegrity`, `ManagerDiagnosticData` | numbers over time: `redfish_*` |
| exporter → Loki | GET each `LogService` of the systems, managers and chassis, and `JobService.Log`: its new `Entries`, its `DateTime` (the BMC's clock) and `MaxNumberOfRecords` | a line per entry; each log's size and the clock's skew go to Prometheus |
| rollout worker → the state database, and → Loki | a live read of 10-30 GETs per host (systems, managers and their health and identity, `UpdateService`, the firmware inventory, Tasks, Jobs, `ComponentIntegrity`, the reset ActionInfo); then the writes: the image push, `Manager.Reset` or `ComputerSystem.Reset`, and the update's Task polled to its end | the rollout's decisions, not BMC data: the plan, each step with its checks, the Task's messages, a rollback's reason, each gate, the locks |
| BMC → Vector → Loki (the lab) | nothing read: the BMC posts its `Event` payloads (`MessageId`, `Message`, `Severity`, `EventTimestamp`, `OriginOfCondition`) to the subscription `rollout.py subscribe` made | a line per event, labelled with the BMC and its severity |

The BMCs know nothing of canaries, waves or gates, so the rollout's stream stays even where every BMC pushes; the log
reads stay too, for what a lost delivery misses. Detail: [BMC events, pushed](#observability).

## The rollout

### Pipeline

A pipeline is one Temporal workflow ([workflow.py](workflow.py)), for one firmware component (the BMC by default).
`make update` starts it; the site's rollout worker runs it, the only process that reaches the site's BMCs:

1. **plan**: read every BMC live, pre-flight it, place the hosts that pass in waves by the site's policy file
   `policy.yaml`. The plan, saved in the state database, records the sha256 of the baseline, catalog and policy, each
   host's NetBox entry, each BMC's identity (model, service UUID, serial), who planned it (`ROLLOUT_ACTOR`) and the
   git commit each catalog file was approved in.
2. **approval**: the pipeline waits for a person: `make approve`, a Temporal Update. An approval with nothing
   waiting is refused.
3. **canary**: one host per hardware model, hosts tagged `canary`.
4. **approval**, once the canary's gate passed, and its soak.
5. **waves**: growing waves, a gate after each, a soak (a durable timer) between them.
6. **report**: the workflow's result; `make report` draws it from the plan and the events at any time.

`make update` and `make approve` follow the pipeline until it waits for a person or ends, then print its report.
Temporal keeps where each pipeline is, so a restart of the worker or of Temporal doesn't stop it: the workflow goes on
from its last step and a soak's timer keeps its length. Its UI shows every pipeline step by step, with its write
actions hidden: approving and cancelling go through `make`, so no one terminates a workflow there by a click and
leaves its locks held. That's no security boundary: Temporal has no authorizer here, so any client on 127.0.0.1 may
approve, cancel or terminate, and who approved is a claim (Target architecture).

### Per-host steps

The hosts of a wave run in parallel (`max_parallel`), an activity each. Each step is written to the state database's
events before and after it runs, so a pipeline stopped halfway shows where each host was.

| # | Step | What it does |
|----|----|----|
| 1 | Pre-flight | Fresh read & the BMC must be the one the plan approved (model, service UUID, serial) |
| 2 | Drain | only when the reset restarts the host (BIOS, system firmware); In the LAB there is no Drain -> BMC reset. |
| 3 | Update | multipart push to `MultipartHttpPushUri`, or `SimpleUpdate` from a URL, with `OperationApplyTime: OnReset`, or `OnStartUpdateRequest` on a BMC that offers `UpdateService.StartUpdate`, called while the Task waits `Pending` (not once the BMC started it); the Apply time column says which; the Task followed to its end, every `TaskState`, `PercentComplete` and message recorded. **In LAB no Task migrate to Job.** |
| 4 | Reset | `Manager.Reset` or `ComputerSystem.Reset`, graceful first, `On` for a system the update left off, then wait for the BMC to answer, or the system to boot again (`OSRunning`, or the boot state it reported before, reached again) |
| 5 | Post-check | the target version runs, health no worse than before (or a resource gone from the telemetry), no new failed or hung Task or Job. In LAB the BMCs don't expose ComponentIntegrity Redfish resource. On a failure: reinstall the version before, reset, check again |
| 6 | Undrain | back to the scheduler; a host that can't be recovered stays drained as `needs_attention` - remote hands - and keeps its lock in the state DB. |

The post-check records how it knows the running version: `self-reported`, the firmware's own `SoftwareInventory`, or
`SPDM offered (<uri>), not verified` when the BMC exposes a `ComponentIntegrity` for the component. Neither the lab
nor any production model offers one, so every update reads `self-reported`.

### Pre-flight checks

Each host gets **go**, **skip** (nothing to do, or busy: a later wave) or **block** (a person has to look), with
every reason. It blocks:

- a downgrade, or a version order it can't tell, unless `--allow-downgrade`; dotted integers compare as numbers, so
  2.9 → 2.10 is an upgrade
- a component Redfish can't update (`Updateable: false`, `WriteProtected`), a target below `LowestSupportedVersion`
- a missing image, a sha256 mismatch, an image over `MaxImageSizeBytes`, an update method the BMC doesn't allow
- no rollback path: no image of the running version, unless `--accept-no-rollback`. An A/B bank doesn't count, as
  switching banks isn't built
- a reset that restarts the host with no drain configured
- a disabled `UpdateService`, health not `OK` on a System or Manager, a failed Task or Job

### Policy

Each site has a `policy.yaml`, reviewed like code: it decides how many hosts a bad image reaches before something stops
it. An option overrides one value for one plan; the plan and the report record what was used.

| Setting | [lab](lab/policy.yaml) | [prod](prod/policy.yaml) | What it does |
|---|---|---|---|
| `canary_per_model` | 1 | 1 | hosts of each model that go first: firmware faults are model-specific |
| `waves` | 33, 100 | 5, 25, 100 | cumulative % of the other hosts done after each wave |
| `max_per_rack` | 2 | 1 | hosts of one rack in a wave. At 1, 1,000 hosts in 100 racks take 11 waves |
| `strict_waves` | 1 | 1 | the first waves after the canary that halt on any failure |
| `failure_rate` | 10 % | 2 % | a later wave halts above this share of its own hosts tried; exactly the limit passes |
| `max_parallel` | 10 | 50 | updates at once in a wave |
| `soak` | 60 s | 30 min | after each wave but the last: wait, post-check its hosts again; a failure is `needs_attention` and halts |
| `drain`, `undrain` | none | a person confirms | scheduler commands, run only for a reset that restarts the host |

The lab's ten BMCs give: canary bmc1, wave 1 of 3 (one per rack), wave 2 of 6. The failure rate counts each wave's
own hosts tried, so a bad wave late in a large rollout isn't hidden by the good waves before it (99 failed of 120 in
the last wave of 5,000 hosts passed a stage-wide 2 %); skipped and blocked hosts are left out. A wave starts no more
hosts once its failures halt the gate even if every host still running or waiting passes; those started finish, and
the rest are reported `untouched`, not started. So a passed gate doesn't prove every planned host updated; the
report's `left_out` lists the rest.

### Locks, cancel, audit

- A stage takes the lock of every host it will touch in one transaction, or none: a host another pipeline holds, a
  changed input file or inventory entry, or a host not tagged `writable` refuses the stage before any lock. The
  report says REFUSED and why, and no host is touched.
- At the stage's end the locks go back, except a `needs_attention` host's. Locks never expire; `make state` shows
  them, `make unlock HOST=...` releases one.
- A host's activity is never retried: a push or a reset isn't re-sent blindly. A worker lost mid-update (killed, its
  machine down) stops its heartbeat; a minute later, once a worker runs again, the workflow records the host
  `needs_attention`, keeps its lock and halts the gate. On the lab, the worker killed 20 s into bmc1's push and
  started 87 s later: within a second bmc1 was `needs_attention`, the canary halted, its lock kept, and the BMC still
  ran its old build with no task. `docker stop` on the worker lets the hosts under way finish first, for up to an hour.
- `make cancel` stops cleanly: a signal to the workflow; the wave running finishes, a soak under way ends without its
  check, no wave starts after it, the locks go back, and the report says CANCELLED and who asked.
- Every event goes into `events`: the record. The rollout's account may insert rows, never change or delete one.
  While the database is down a host's events wait, and 30 s later they go in, in order, on a new connection; a host
  doesn't end until its events are in. The workflow's own events (approvals, gates, a cancel) are retried by
  Temporal until the database takes them.
- A pipeline that halted is planned again: pre-flight skips the hosts already on the target.

### Reports

One report per pipeline, drawn from its plan and events in the state database, in two forms:

- **JSON** (`make report ARGS="--save report.json"`, schema `rollout-report/2`), for services: `result` (`passed`,
  `halted`, `refused`, `cancelled`, `running`, `awaiting approval`, `blocked`, `incomplete`, `nothing to do`), where
  it stopped and why, who planned it, approved each stage and started it, the fleet's versions before and after,
  `action_needed`, and per host its state, versions, identity and steps with their evidence: every pre-flight check,
  the update's method, URI, image sha256 and Task with every `MessageId`, the reset, the post-check, the rollback.
  UTC ISO 8601 times, fixed state words. `incomplete`: Temporal no longer runs the workflow, yet a stage never ended.
- In the terminal and as HTML (`ARGS="--html report.html"`): the verdict first, then what needs an operator, the
  versions, and every host by wave with its gate. `make report HOST=127.1.0.3` shows the host selected.

An update of all ten lab BMCs: the canary, then waves of 3 and 6, every gate passed.

![The report of an update of all ten BMCs](docs/runs/update.svg)

## Failure modes tested on the lab

`make fault SCENARIO=<name>` runs the real pipeline with a fault injected where a real one would show
([lab/scenario.sh](lab/scenario.sh)); the script approves each stage as a person would, then checks how each host
ended. The single-fault scenarios hit every host,
so the canary fails and the waves never run:

| Scenario | The bad update | What the rollout does | Canary ends |
|---|---|---|---|
| `silent-fail` | the Task says `Completed`, but the firmware doesn't change | post-check **failed** → reinstall the version before → **success** | `rolled_back` |
| `unhealthy` | the new firmware boots, then fails the post-check | reflash the version before, check again | `rolled_back` |
| `rejected` | the BMC refuses the image (cut to 8 MiB): Task `Exception` | no reset, old firmware still runs: nothing to roll back | `failed` |
| `bad-checksum` | the file doesn't match the catalog's sha256 | pre-flight blocks every host; the plan fails | `blocked` |
| `no-return` | the BMC isn't back within the reset timeout | the rollback's reset times out too: nothing verified, locked for a person | `needs_attention` |
| `hybrid` | canary fine; in wave 1, one good host, one `unhealthy`, one `rejected` | wave 1 is strict: halt; wave 2 never starts | `updated` |
| `success` | none: a good update to the build the lab doesn't run, the control | every gate passes, each stage approved | `updated`, every host |

A canary can't catch a fault that hits only some hosts; the gate after each wave stops it spreading. After `hybrid`
the fleet is on two builds, and the report says which host runs which.

![The report of the hybrid scenario](docs/runs/hybrid.svg)

<details>
<summary>The other scenarios' reports, and one host's evidence</summary>

![One host's steps: every pre-flight check, the push and its task, the reset, the failed post-check, the rollback](docs/runs/unhealthy-host.svg)
![The report of silent-fail](docs/runs/silent-fail.svg)
![The report of unhealthy](docs/runs/unhealthy.svg)
![The report of rejected](docs/runs/rejected.svg)
![The report of bad-checksum](docs/runs/bad-checksum.svg)
![The report of no-return](docs/runs/no-return.svg)

</details>

## Testing

| Layer | Command | What it proves |
|---|---|---|
| Unit | `make test`: 42 tests, about 4 s, no BMC | the decisions that stop a bad image, on a real lab BMC's Redfish data ([testdata](tests/testdata/openbmc-gb200.json)) with one fact changed per case; the workflow in Temporal's time-skipping test server (downloaded once), its activities replaced. `make update` runs it first |
| Catalog sync | `make catalog-test`: NetBox itself, needs `make control-up` | the [catalog's sync](#the-firmware-catalog-in-netbox) from a throwaway git repository through a real data source sync; each field against git, the mapping, a moved approval, a removed image, a bad commit. Rolled back, so NetBox keeps nothing |
| Mutation | `make mutations`: 74 cases | each safety rule broken the way a careless edit would; the test that guards it must fail. 74 of 74 do |
| Fault injection | `make fault SCENARIO=…` | the real pipeline on the lab's BMCs, past the network boundary the unit tests stop at |

| What [tests/test_rollout.py](tests/test_rollout.py) covers | Cases |
|---|---|
| Pre-flight | go, skip and block as listed above, each on its own |
| Post-check | target running; health no worse; a manager gone fails; a new failed task fails; `Completed` with the old firmware fails |
| One host | failure before the reset: nothing to roll back; after it: the version before is reinstalled, not the target; failed or impossible rollback, failed drain or undrain: `needs_attention`; a different BMC than planned is blocked |
| Gates | strict waves halt on any failure; a later wave over `failure_rate` of its own hosts, exactly the limit passes; a soak failure halts; a wave that can't pass starts no more hosts |
| The workflow | no stage before its approval, an approval with nothing waiting refused; a host whose worker was lost isn't run again and ends `needs_attention`, halting the gate; a cancel ends a soak unchecked and starts no wave; a refused stage touches no host |
| Change control | a changed or missing input file stops the stage; a stage refuses a host not tagged `writable` before any lock |
| Locks, events | all or none; a `needs_attention` host keeps its lock; the rollout's account can't change or delete an event; events wait for a database that dropped the connection, and a host's end waits for them; each pipeline's result and hosts for the dashboard, a blocked plan halted; a workflow Temporal no longer runs reported incomplete |
| Inventory | NetBox paging; `writable` only from a tag; a device without an HTTPS address or a properly named account is skipped; the exporter's hosts follow NetBox's re-read: added ones read, removed ones no longer served, a changed one read again, never twice at once |
| Ingest | packages unsigned, re-signed, tampered with, for another machine or holding a link are refused, and with them the batch |
| BMC events | a writable host subscribed once, to `/events/<host>` with the receiver's credentials; kept on the next run, deleted with `--remove`; an untagged host never touched |
| Image cache, attestation, logs | a bad cached copy is deleted; SPDM only when it covers the part; log reads survive Loki down, clock skew, a cleared log, a restart |

The mutations are 74 careless edits: a downgrade let through, versions compared as text, a sha256 mismatch ignored,
the rollback installing the target, the gate halting at exactly `failure_rate`, a held lock let through, a stage
started without its approval, a lost host's update run again, `writable` taken from a config context, a secret sent
as a BMC login, a log line lost while Loki is down… The first run found a
real gap: the strict-wave case had enough failures to halt anyway, so it passed with wave 1 not strict. The gate and
the post-check were written test-first. There are no CI runners: `make update` runs `make test` and stops on a failure.

## Redfish in practice

Checked on real Redfish services with the latest DMTF schemas.

**The lab's OpenBMC (bmcweb):**

- `UpdateService` (v1_11_1) advertises no `@Redfish.OperationApplyTimeSupport`. Tried each: `OnReset` gets 202 and a
  Task; `OnTargetReset`, `AtMaintenanceWindowStart`, `InMaintenanceWindowOnReset` and `OnStartUpdateRequest` get 400
  `PropertyValueNotInList`.
- A 64 MiB push takes about a minute; its Task goes Running → Completed in 5 s with the BMC still up. The image is
  applied at the Manager's reset (back in about 215 s); the host isn't restarted.
- `OnReset`, not `Immediate`: with `Immediate` the BMC flashes and reboots inside the Task, and bmcweb drops its tasks
  when it reboots, so the Task's end can't be observed.
- `SoftwareInventory` v1_1_0 has no `Staged` (v1_12_0) or `Armed` (v1_15_0) and there is no `Activate`: a pending
  image is invisible, and the reset is the only way to apply it.
- A Task, not a Job: `GET /redfish/v1/JobService` answers 404. No `SimpleUpdate`, so the lab runs push only.
- An aborted Task stays in `TaskService` until the BMC restarts, so pre-flight blocks that BMC until then.
- Events: `EventService` v1_5_0 takes a subscription with a plain-HTTP `Destination`, posts its JSON indented over many
  lines (a receiver must take the whole body as one payload), and leaves the subscription's `Context` out of a test
  event, so the destination URL names the BMC instead. Its server-sent event stream answers 404. For an image it
  refused, it pushed `TaskEvent.1.0.TaskCompletedWarning` while the Task itself ended in `Exception`: an event is a
  hint, and the rollout still polls the Task it started to decide.

**The production fleet:**

- One session per BMC, reused while valid: a login per read adds a log entry each time (an iLO logs every login). A
  401 on a fresh login isn't retried until the host's NetBox entry changes, as BMCs lock the account after a few
  failures.
- A reading's unit comes from its `MetricDefinition`, else its resource's DMTF schema (`ReadingCelsius` is `Cel`), else
  `ReadingUnits`, else the Sensor schema's unit for its `ReadingType` (Gigabyte's v1.0 Sensors report none). A
  threshold of 0 means none is set (iLO 4, AMI's lower thresholds).
- A full iDRAC 8 crawl takes about two minutes, longer than prod's 30 s interval: each BMC has its own loop, with a
  budget of three intervals.
- `$filter` can't ask for new log entries only: a Supermicro answers `Created gt …` with 400, bmcweb returns the
  whole log.
- `$expand` and `$select` gain nothing here, though the service root's `ProtocolFeaturesSupported` advertises both on
  every BMC but iLO 4, so the crawl stays one GET per resource. `$select` only trims a body, it never saves a GET.
  `$expand=.($levels=1)` against the plain crawl, one host per model: the iDRAC 8 stopped answering, the Gigabyte JBOD
  took 141 s instead of 78 s, the Gigabyte server returned 458 of its 734 resources, the ASUS took as long, and the older
  Supermicro answered the root with 500. Only the newer Supermicro gained, 11 s instead of 14.5 s. AMI also leaves
  `@odata.type` out of inline members. On the lab's bmcweb, 46 GETs became 17 in the same ~2 s, as it serves one
  request at a time.
- What a model keeps outside the standard around updates is in its Oem extensions, which `make oem [MODEL=...]`
  lists per model and BMC firmware, update-related first: iDRAC 8's update jobs (Oem `DellJob`, its job queue), AMI's
  second BMC image (`DualImageConfigurations`: a Gigabyte's image 2 runs 13.06.10, invisible to the standard A/B
  check), HPE's backup BIOS ROM, Supermicro's `SmcUpdateService.Install`, and the resources a license or role refuses
  (403). It is discovery, to qualify a model: pre-flight and the post-check judge standard Jobs and Tasks only, as an
  Oem path can change with the firmware the rollout installs.
- No production BMC advertises the apply times its updates accept (`@Redfish.OperationApplyTimeSupport`: AMI puts it
  on its reset actions only). The Supermicros offer `UpdateService.StartUpdate`, which applies only images uploaded
  with `OnStartUpdateRequest`, so the rollout stages there and starts the update itself; every other model gets
  `OnReset`. On the Supermicro (BMC 01.07.01) the upload's Task waits `Pending` until `StartUpdate` (or the web UI's
  Resume Firmware Update); the BIOS flash then runs about 4.5 min with the host up, updates the ME region too, and
  takes effect at the next system reset, whose first boot retrains memory (3 min to
  `SystemHardwareInitializationComplete`). Supermicro's choices to keep the BIOS settings or back up the running image aren't in Redfish, and its
  `Systems/1/Bios` needs the DCMS license (403 `OemLicenseNotPassed`). Its BMC stops `BootProgress` at
  `SystemHardwareInitializationComplete`, so a system counts as back once it reaches the state it reported before.

| BMC | Log entry order | Paging | Clock |
|---|---|---|---|
| Supermicro | oldest first | one page | on time |
| AMI (Gigabyte, ASUS) | oldest first | 50 entries, `$skip` | Gigabyte 71 s ahead; ASUS 5 h ahead: UTC labelled `-05:00` |
| iDRAC | newest first | 50 entries, `$skip` | 5 h 52 min ahead: UTC labelled `-05:00`, and 52 min off |
| iLO 4 | links only, 30 listed | no `Members@odata.nextLink`, so only 30 are read; ~4 s per entry | no `DateTime` to correct by |

## Firmware supply chain

1. **Download** ([download-fw-package.sh](control/ingest/download-fw-package.sh)): OpenBMC's two newest GB200 NVL
   builds over HTTPS into `control/ingest/staging/`. Jenkins keeps only its last three builds, so none can be pinned.
   It never opens a package.
2. **Verify** ([verify-fw-package.sh](control/ingest/verify-fw-package.sh)), the only code that opens an outside
   package, in the `sandbox` service: no network, read-only root, `nobody`, no capabilities, 256 MiB tmpfs, inputs
   read-only. A package passes only if:
   - it holds only an OpenBMC package's files, each a regular file, checked before anything is unpacked: no path,
     link or device is ever written;
   - `MANIFEST`, `publickey` and `image-bmc` each have an RSA-SHA256 signature that verifies against the key pinned in
     the repository ([openbmc-dev.pub](control/ingest/openbmc-dev.pub)), never the key the package carries, which an
     attacker would replace together with the image;
   - its verified `MANIFEST` says it is a BMC image for `gb200nvl-obmc`.

   One package that fails stops them all: nothing is listed.
3. **Promote** ([promote-store-fw-package.sh](control/ingest/promote-store-fw-package.sh)): checks each listed
   package's sha256 again (one changed since the sandbox is refused), uploads it into the store, writes the catalog
   (`images.yaml`: path and sha256) and approves the newer build in `baseline.yaml`. Committing them is the approval, and
   what [NetBox shows](#the-firmware-catalog-in-netbox).
4. **Distribute**: each site's nginx cache (HTTPS, 2 GiB, 30 days) fetches from the store on a miss. Pre-flight
   downloads the image into the agent's spool and checks its sha256 against the catalog before a byte reaches a BMC;
   a copy that doesn't match is deleted.

**In LAB**: the pinned key is OpenBMC's development key, whose private half is public. In the lab the checks
show the mechanism and protect nothing; production pins each vendor's key and downloads on a quarantine host whose
only egress is the vendor. The lab's SeaweedFS store doesn't enforce immutable, digest-addressed objects, and an
admin with Docker access can bypass the ingest.

| | Push: `MultipartHttpPushUri` | Pull: `SimpleUpdate` |
|---|---|---|
| Who downloads | the site agent, from the site's cache | the BMC, from the cache URL the agent hands it |
| sha256 against the catalog | by the agent, before every push | only at promotion: nothing checks what the BMC downloads |
| What keeps it the approved image | the agent's check | a digest-addressed URL and an immutable store |
| For | a BMC that can't pull, like the lab's | a BMC that allows the URL's protocol and target |

## Inventory: NetBox

NetBox, in the control plane, is the only inventory for both sites. The poller, the exporter and
the rollout read their site's devices over its REST API. Baseline, catalog and policy stay YAML in git, where a merged pull request is the approval;
NetBox [shows the catalog](#the-firmware-catalog-in-netbox) and decides nothing.

| The tools read | From NetBox |
|---|---|
| the BMC's address | the device's out-of-band IP, on its management-only interface `bmc` |
| vendor, model, project, rack | manufacturer, device type, tenant, rack |
| canary, writable | tags; only a tag makes a host writable |
| how its BMC is reached | the merged site and platform config contexts: TLS verify, retries, deadline, and the names of the env vars holding its account |
| a GPU's PCIe Bus-Id | the device's local config context `bus_ids`, `{SerialNumber: Bus-Id}` from the host's `nvidia-smi --query-gpu=serial,pci.bus_id --format=csv`: the label `bus_id` beside `serial_number`, where the BMC doesn't report the bus |

A device is skipped when it has no out-of-band IP, isn't reached over HTTPS, or its account isn't named
`X_USERNAME`/`X_PASSWORD` with both set: an edit in NetBox can't make a tool send another of its secrets (`STATE_DB`,
`NETBOX_TOKEN`…) as a BMC login, or send one in clear. Each service has its own NetBox account and read-only token that
may only view devices; a write gets 403. Who may edit devices in NetBox still decides where a BMC account is sent.

<details>
<summary>The lab in NetBox (7 screenshots)</summary>

![NetBox: the ten lab servers, each with its rack, model and out-of-band IP](docs/netbox/devices.png)
![NetBox: bmc1, its out-of-band IP 127.1.0.1 and its device type GB200 NVL](docs/netbox/device.png)
![NetBox: bmc1's management-only interface bmc with 127.1.0.1/32](docs/netbox/interfaces.png)
![NetBox: the ten BMC addresses, 127.1.0.1 to 127.1.0.10](docs/netbox/ip-addresses.png)
![NetBox: the config context site lab: verify false, retries 1, deadline 300, LAB_USERNAME and LAB_PASSWORD](docs/netbox/config-context.png)
![NetBox: the permissions, each service's account may only view DCIM devices](docs/netbox/permission.png)
![NetBox: the API tokens, one read-only token per service](docs/netbox/tokens.png)

</details>

### The firmware catalog in NetBox

Git stays the authority, and the rollout reads the files. NetBox holds a read-only copy so an operator sees, on a device's
**Custom Objects** tab, which images and approved versions apply to it. No tool gets a token that writes to NetBox: all of
it runs inside NetBox, with the [Custom Objects](https://github.com/netboxlabs/netbox-custom-objects) plugin.

```
commit → data source clones this repository's git, every minute → event rule on that job → firmware_catalog.py
         (only what is committed, only control/catalog/)                                    makes the objects equal git
```

One `firmware_image` object per image in `images.yaml` and per approved version in `baseline.yaml`:

| Field | From |
|---|---|
| `site` | the catalog's folder, `control/catalog/<site>/` |
| `catalog_model`, `component`, `version` | the keys in `images.yaml` and `baseline.yaml` |
| `file`, `sha256` | `images.yaml`; empty for an approved version with no image |
| `approved` | whether `baseline.yaml` approves this version |
| `vendor`, `hosts` | NetBox's manufacturer for that model's vendor, and the site's devices of that vendor |
| `image` | the row's name and identity: site, model, component, version |

An edit in NetBox is undone by the next sync. A broken commit, or a field in `images.yaml` the object type lacks, errors the
job and changes nothing. `make catalog-test` checks all of this against NetBox itself, inside a transaction it rolls back.

Two limits of the mapping, both from what NetBox records. Prod's device types are `unspecified`, so each Dell model's rows
list all three Dell hosts; a real device type narrows them with no code change. And NetBox records no firmware per device,
so every component of a model maps to the same hosts.

<details>
<summary>The firmware catalog in NetBox (6 screenshots)</summary>

![NetBox: the lab's two firmware images, each with its file, sha256, approval and the ten hosts it maps to](docs/netbox/firmware-images.png)
![NetBox: the approved image, every field from git and its hosts bmc1 to bmc10](docs/netbox/firmware-image.png)
![NetBox: bmc1's Custom Objects tab, the two images that apply to it](docs/netbox/device-firmware.png)
![NetBox: the data source, this repository's git every minute, only the catalog's three files in](docs/netbox/catalog-source.png)
![NetBox: the data source's sync jobs, one a minute](docs/netbox/catalog-sync-jobs.png)
![NetBox: the script's run after a commit moved the approval: 0 created, 2 updated, 0 deleted](docs/netbox/catalog-sync-result.png)

</details>

## Observability

**The exporter**, `poller.py exporter`, one per site (lab every 10 s on `:9101`, prod every 30 s on `:9102`), crawls
each BMC on its own loop and serves the latest read; a scrape never triggers a crawl. The site's Prometheus agent
scrapes it and remote-writes to the control plane, so nothing connects into a site. It reads NetBox again every 5 min
(`--inventory-interval`), with its read-only account: a host added is read from then on, one removed is no longer read
or served and its session is logged out, and one whose entry changed is read again as NetBox has it now, after its old
read ended, so one BMC is never read twice at once. NetBox down leaves the hosts read so far as they are;
`redfish_inventory_read_timestamp_seconds` says when it was last read.

| Metric | What |
|---|---|
| `redfish_up`, `redfish_failed_requests` | the BMC answered; GETs that failed in the read |
| `redfish_host_info` | NetBox's vendor, project and rack; the BMC's Manufacturer and Model |
| `redfish_health` | every object with a `Status`, fans and PSUs included |
| `redfish_reading`, `_threshold`, `_crossed` | every sensor with its unit, `PhysicalContext`, `serial_number` (of the part its `RelatedItem` names, a GPU's PCIeDevice) and `bus_id` (from NetBox), its thresholds, how far past them (0 to 3) |
| `redfish_firmware_info` | each component's version, `Updateable`, push and pull support, whether it reports an A/B bank (`ab_bank`), and when an update is applied (`apply_time`: `OnReset`, or `OnStartUpdateRequest` where the BMC offers `StartUpdate`) |
| `redfish_network_link`, `redfish_network_speed_mbps` | every interface and port |
| `redfish_pcie_link_gen`, `redfish_pcie_link_lanes` | each PCIeDevice's `PCIeInterface`: generation and lanes in use, the maximum as a label, `serial_number` and `bus_id` as on its readings |
| `redfish_component_integrity` | each `ComponentIntegrity` (SPDM, TPM) and the BMC's verdict |
| `redfish_log_entries`, `redfish_log_max_entries`, `redfish_bmc_clock_skew_seconds` | how full each log is; the BMC clock's offset |

**The BMCs' logs in Loki.** Every 5 minutes, over the same session, the exporter pages the entries of every
`LogService` under the Systems, Managers and Chassis, and the JobService's `Log` (not OpenBMC's `Journal`), and
pushes the new ones to Loki as `{job="bmc-log", site, host, log, severity}`, with the standard properties only. No
BMC here reports a JobService log yet; the Gigabyte's JobService has none, the lab's has no JobService. TaskService
has no log in the standard: tasks are read by pre-flight and the post-check, and recorded per pipeline.

| When | The exporter |
|---|---|
| Loki down, 5xx or 429 | counts nothing as sent; retries next pass (`redfish_log_pending`) |
| Loki answers 400 | doesn't resend; counts it (`redfish_log_refused`) |
| It restarts | goes on from a per-host state file, like Promtail's positions; without one, from what Loki has of the last 29 days. Loki alone can't be the state: a restart minutes after a first read stored 521 of 539 lines again on a Supermicro |
| The BMC clock is off by 5 min or more | moves entries onto our clock, by whole minutes |
| An entry has no usable time | stamps the read time and keeps `Created` in the line |
| A log wrapped or was cleared | writes a Warning `Gap:` line |
| A log is large (iDRAC Lifecycle: 4190 entries) | reads newest-first logs until a page with nothing new; stops a pass after 120 s |

**Rollout events** go to the state database, the record, and to Loki labelled only `job` and `site`; the pipeline,
host and step are JSON fields, so the stream count stays flat. Loki's delivery is best effort: after a failed push it
is tried again 30 s later, and the state database keeps every event.

**BMC events, pushed (the lab).** `make subscribe`, which `make lab-up` runs, gives each BMC tagged `writable` one
`EventService` subscription: its `Destination` the lab site's receiver at `/events/<the BMC>`, the receiver's
credentials in its `HttpHeaders`. Run again, it keeps what is there; `ARGS=--remove` deletes ours. The receiver is
Vector ([site/vector.yaml](site/vector.yaml)): its `http_server` source checks the credentials (anything else gets
401), a `remap` makes each Event of a payload one line, and its `loki` sink writes it as
`{job="bmc-event", site, host, severity}`, shown on the Host dashboard under the BMC's logs. A BMC whose post fails
tries again (`DeliveryRetryAttempts`: 3), and the 5-minute log reads stay, for what a lost delivery misses. Tried on
the lab: ten subscriptions, a test event (`SubmitTestEvent`) from bmc3 in Loki within seconds, a delivery Vector
refused retried by the BMC, and in a real update every BMC's own `TaskEvent.1.0.TaskStarted` and `TaskCompletedOK`,
which the Host dashboard's timeline shows between the rollout's `update: start` and `update: Completed`. Production
waits: a subscription is a write. `vector test` checks the transform without a BMC.

**Grafana** is admin only, no anonymous access. A Lab and a Prod folder hold the same four dashboards, each fixed to
its site, plus Update details in Lab: only the lab's are in git, and `make control-up` generates the prod ones
([prod_dashboards.py](control/observability/grafana/prod_dashboards.py)). A local **Reports** folder holds incident
reports on real hosts, git-ignored. Prometheus's admin API (127.0.0.1 only) deletes a pipeline's history:
`delete_series?match[]={pipeline="<pipeline>"}`, then `clean_tombstones`.

| Dashboard | Shows |
|---|---|
| Fleet manager | BMCs answering, worst health, a row per host; Redfish up, down or updating over time (an update's reset isn't an outage); firmware by model and version, where two versions on one model is drift |
| Host | one BMC: firmware, how it can be updated and its A/B bank, every component's health, its logs and pushed events, a timeline of them beside the rollout's steps on it, network links, every reading per `PhysicalContext` against its thresholds, its update history from the state database |
| Pipeline | one rollout: verdict, counts, each host's pre-flight and wave, the gate after each wave, each host's numbered steps, the decision log, timelines, errors, the locks now |
| Update details (lab) | the Redfish facts above, and per pipeline each host's evidence: pre-flight checks, push, Task, reset, rollback |
| Architecture | the diagrams |

## Grafana dashboards

Each screenshot is a real run: the production fleet, read-only, and the lab's ten BMCs during an update where every
gate passed and during each [bad update](#failure-modes-tested-on-the-lab). The lab emulates only the BMC, so its
thermal, power and threshold panels are empty; the production screenshots show them full.

### Fleet manager

Every BMC at a glance: how many answer, the worst health, a row per host with its equipment and rack, Redfish
answering over time, firmware per model and version. A BMC that stops answering while a pipeline updates it shows as
**updating** (blue), not down, so a firmware reset isn't counted as an outage.

The production fleet:

![Prod · Fleet manager](docs/grafana/prod/fleet.png)

![Prod · Fleet manager: firmware, ComponentIntegrity by host, and the readings nearest their thresholds](docs/grafana/prod/fleets-details-2.png)

![Prod · Fleet manager: what is not OK, and crawl times](docs/grafana/prod/fleet-details-1.png)

The lab: every BMC, then the hosts on each firmware version (a host's own firmware is on its Host
dashboard), and the BMCs' own memory and storage

![Lab · Fleet manager](docs/grafana/lab/fleet.png)

![Lab · Fleet manager: hosts per firmware version](docs/grafana/lab/fleet-firmware.png)

![Lab · Fleet manager: the BMCs' memory, storage and crawl times](docs/grafana/lab/fleet-1.png)

During `no-return`: bmc1 isn't back after its reset, `down` at the top of Hosts and red in Redfish answering

![Lab · Fleet manager: bmc1 not answering during no-return](docs/grafana/lab/fleet-down.png)

After `hybrid`: every BMC answers and is OK, but two BMC versions run on one model, the drift the report shows

![Lab · Fleet manager: after hybrid, two Manager (BMC) versions on one model](docs/grafana/lab/fleet-drift.png)

### Host

One BMC in full: its firmware, how Redfish can update it and whether it reports an A/B bank (a second image, inactive,
staged or armed, beside the running one), every component's health worst first, its logs from Loki, the events it
pushed, and a timeline that puts both beside each step a rollout took on it (counts stay on the logs alone: a pushed
event usually shows again as a log entry), its network links, every reading per `PhysicalContext` against its caution and critical thresholds, and every firmware
update of the host from the state database.

A production Supermicro SYS-221H-TNR

![Prod · Host: a Supermicro SYS-221H-TNR, its firmware and the health of every component](docs/grafana/prod/supermicro.png)

Its BMC logs over 7 days: Critical and Warning entries, the Maintenance Event Log 99.6 % full (it overwrites its
oldest entries next), entries over time by severity; then its ComponentIntegrity

![Prod · Host: the BMC's logs from Loki, and its ComponentIntegrity](docs/grafana/prod/supermicro-logs.png)

![Prod · Host: thermal and power](docs/grafana/prod/supermicro-details.png)

![Prod · Host: the BMC and its Redfish service](docs/grafana/prod/supermicro-details-2.png)

A lab BMC: its firmware and health; what it pushed through its EventService, and the timeline that puts it beside
each step the rollout took on it; the BMC's CPU; and the BMC and its Redfish service

![Lab · Host: one emulated BMC, its firmware and the health of every component](docs/grafana/lab/host.png)

![Lab · Host: the events the BMC pushed, and the rollout's steps beside them by time](docs/grafana/lab/host-events.png)

![Lab · Host: the BMC's CPU](docs/grafana/lab/host-sensors-2.png)

![Lab · Host: the BMC's memory, storage, crawl time, failed GETs and Redfish answering](docs/grafana/lab/host-details-1.png)

### Pipeline

One pipeline as an operations page: the run, the result, the counts, the plan with each host's pre-flight and wave,
the gate after each wave, every host's numbered steps (1 pre-flight to 6 undrain, then the soak), the decision log,
timelines, every error, and the host locks. **Gate markers** at the top draws each gate's decision on the timelines.
The result, the counts, the timelines and the step times come from the state database (`pipeline_results`,
`pipeline_hosts`, `events`), the steps' detail from Loki; a link opens the pipeline's workflow in Temporal's UI.
The Fleet dashboard tells a BMC resetting for its update from one down by the worker's `rollout_host_updating`.

**Every gate passed**: the canary, then waves of 3 and 6

![Lab · Pipeline: every gate passed](docs/grafana/lab/pipeline-pass.png)

![Lab · Pipeline: every host's numbered steps, the checks, and the decision log](docs/grafana/lab/pipeline-pass-hosts.png)

![Lab · Pipeline: one host's every event](docs/grafana/lab/pipeline-pass-host-events.png)

![Lab · Pipeline: every host's step over time, and the timing of each step](docs/grafana/lab/pipeline-pass-timing.png)

**`unhealthy`**: the canary failed its post-check and was rolled back; the gate halted before wave 1, and the other
nine BMCs were never touched

![Lab · Pipeline: the canary rolled back, the pipeline halted](docs/grafana/lab/pipeline-rollback.png)

![Lab · Pipeline: the canary's steps, its rollback, and the decision log](docs/grafana/lab/pipeline-rollback-hosts.png)

![Lab · Pipeline: the errors, and the failed check](docs/grafana/lab/pipeline-rollback-errors.png)

**`silent-fail`**: the Task ended `Completed` and the BMC came back on the old version; the running-version check
caught it, and the rollback reinstalled it

![Lab · Pipeline: silent-fail, the canary's steps, its rollback, and the decision log](docs/grafana/lab/pipeline-silent-fail-hosts.png)

![Lab · Pipeline: silent-fail, the errors and the failed running-version check](docs/grafana/lab/pipeline-silent-fail-errors.png)

**`rejected`**: the BMC refused the image, its Task ended in `Exception` before any reset: the old firmware still
runs, nothing to roll back

![Lab · Pipeline: rejected, the canary's Task ended in Exception](docs/grafana/lab/pipeline-rejected-hosts.png)

![Lab · Pipeline: rejected, the errors](docs/grafana/lab/pipeline-rejected-errors.png)

**`no-return`**: the BMC wasn't back after its reset, nor after the rollback's: nothing verified, `needs_attention`,
locked for a person

![Lab · Pipeline: no-return, the canary needs a person](docs/grafana/lab/pipeline-no-return.png)

![Lab · Pipeline: no-return, the canary's steps and the decision log](docs/grafana/lab/pipeline-no-return-hosts.png)

![Lab · Pipeline: no-return, the canary's steps over time and Redfish answering](docs/grafana/lab/pipeline-no-return-timing.png)

![Lab · Pipeline: no-return, the errors](docs/grafana/lab/pipeline-no-return-errors.png)

**`hybrid`**: in wave 1, bmc2 updated, bmc3 was rolled back, bmc4 refused the image; wave 1 is strict, so wave 2
never started

![Lab · Pipeline: hybrid, halted after wave 1](docs/grafana/lab/pipeline-hybrid.png)

![Lab · Pipeline: hybrid, every host's steps and the decision log](docs/grafana/lab/pipeline-hybrid-hosts.png)

![Lab · Pipeline: hybrid, every host's step over time, and the timing of each step](docs/grafana/lab/pipeline-hybrid-timing.png)

The same run on the Host dashboard, each BMC's pushed events beside the rollout's steps. bmc3, rolled back: two
update tasks, the target and then the reinstall of the version before, around the failed post-check

![Lab · Host: bmc3's events and the rollout's steps, its update, the failed post-check and the rollback](docs/grafana/lab/host-events-rollback.png)

bmc4, whose BMC refused the image: it pushed `TaskCompletedWarning`, "completed with warnings", while its Task ended
in `Exception`. The rollout judges the Task, not the event: `update: Exception`, `done: failed`

![Lab · Host: bmc4's events and the rollout's steps, the refused image](docs/grafana/lab/host-events-rejected.png)

**`bad-checksum`**: pre-flight blocked every host on the image's sha256, so the plan halted and no stage ran;
Update details shows the one check that failed

![Lab · Pipeline: bad-checksum, halted at the plan, every host blocked](docs/grafana/lab/pipeline-bad-checksum.png)

![Lab · Update details: bad-checksum, image sha256 failed on every host](docs/grafana/lab/pipeline-bad-checksum-checks.png)

### Update details

The lab only: how a BMC firmware update runs here, with the [Redfish facts](#redfish-in-practice) checked against the
DMTF schemas and on a lab BMC (`OnReset`, the Manager's reset alone, a Task and no Job, nothing staged to cancel) and
the rollback per resource; then one pipeline's evidence, stage by stage.

The facts, and the rollback per resource the rollout updates

![Lab · Update details: four facts checked against Redfish, and the rollback per resource](docs/grafana/lab/details.png)

The plan's pre-flight of every host, each check against every host ✓ or ✗ with why, then step 1's pre-flight again on a
fresh read, with the BMC's identity

![Lab · Update details: the plan's pre-flight of every host, and step 1's pre-flight again](docs/grafana/lab/details-plan.png)

Steps 2 to 4 and the rollback: the drain, the push with its `OnReset`, the Task, the Manager's reset, each host's
rollback

![Lab · Update details: the evidence of every host](docs/grafana/lab/details-evidence.png)

## Production

### Today: read-only

`make collect`, the views, `make plan` and `make dry-run` with `SITE=prod`, and the prod site's exporter have run on
the real fleet: reads only, plus a session login and logout. The Supermicro has no baseline row yet, so the plan skips
it. A host is added in NetBox: a device of site `prod` (manufacturer, tenant, rack), a management-only interface `bmc`
with the BMC's address as the out-of-band IP, and a platform (`DELL BMC`, `HPE BMC`…) whose config context names the
account's env vars, which `prod/.env` (git-ignored) sets:

```json
{"username_env": "DELL_REDFISH_USERNAME", "password_env": "DELL_REDFISH_PASSWORD"}
```

### Before enabling writes

- **Accounts**: the poller stays on a ReadOnly role; the rollout gets its own account with firmware-update and reset
  privileges, verified per BMC. The `writable` tag is an application gate, not proof of a Redfish role.
- **Scope**: tag hosts `writable` only for the change window, each with its rack, and a few spare hosts per model
  `canary`.
- **Activation**: validate the supported apply time, reset and recovery per model, and read `make oem MODEL=...` for
  what the model keeps in Oem (a job queue, a second image). Only OpenBMC's path has been exercised end to end.
- **Scheduler**: write and test `drain` and `undrain` (`{node}`); the drain returns once the node is empty.
- **Images**: the vendor packages in `control/catalog/prod/images.yaml` with their sha256, and the packages of the
  versions running now, so every host has a way back; served from the site's HTTPS cache (`IMAGE_CACHE`).
- **Run**: start prod's rollout worker for the window only, `make site-up SITE=prod COMPOSE_PROFILES=rollout` (it
  takes the BMC accounts from `prod/.env`), then `SITE=prod venv/bin/python pipeline.py start "Manager (BMC)"` and
  `approve`, never the Makefile's `update`, with `ROLLOUT_ACTOR` naming who authorized it. Stop the worker after.

The rollout order: rings (the lab, then internal and spare nodes, then production region by region), one component
per pipeline (the BMC first, as it carries the other updates, then BIOS, then the rest), and production's policy:
canary, 5 %, 25 %, 100 %, the first wave strict, later ones halting over 2 %, 30 minutes of soak.

### Target architecture at fleet scale

![A production firmware-update system](docs/prod-solution-architecture.svg)

The BMC stays the only truth about what runs: a host is read again over Redfish before anything acts on it.

| Part | Target | This repository today |
|---|---|---|
| Fetch | a quarantine host, egress to the vendor only | `download-fw-package.sh` on the control host |
| Verify | the sandbox, each vendor's key pinned per model | the same sandbox, OpenBMC's development key |
| Qualify | lab hosts of every model before approval | none |
| Approved store | S3 or Artifactory, digest-addressed, immutable | SeaweedFS, build-number names |
| Site cache | nginx over HTTPS per site | the same, in the lab site |
| Catalog, baseline | YAML in its own git repository, every change checked in CI; NetBox pulls it to show it | YAML in this repository; NetBox pulls it to show it; the plan freezes what it used |
| Inventory | NetBox or Nautobot, SSO, backed up | NetBox, a read-only account per service |
| API, approval | an approval before each stage, by an authenticated person | Temporal Updates through `make approve`; who approved is a claim: no authorizer, any client on 127.0.0.1 |
| Workflow engine | Temporal: resumes after a crash, an authorizer (mTLS or JWT), a namespace per environment | Temporal 1.32 in the control plane, one workflow per pipeline; no authorizer; its UI without write actions |
| Rollout state | PostgreSQL for every site, the gate as a query, partitioned retention | PostgreSQL: plans, locks, append-only events, no retention; Temporal: each workflow, 30 days after it closes |
| Site agent | long-lived, one per site, its own `/metrics` | the rollout worker, long-lived, its `/metrics` through the site's agent; the lab only |
| Scheduler | Slurm or Kubernetes, through a validated integration | hooks, none configured |
| Provisioning | Ironic or Metal3 owns each host's power, boot and reinstall. The rollout either takes the host from it (Ironic maintenance mode, Metal3's detached annotation) before taking its lock and gives it back after, or hands it the update (`HostFirmwareComponents`, an Ironic service step). Never two actors on one BMC: a power sync during the update's reset, or a reinstall mid-flash | none: the rollout is the only actor on a BMC |
| In-band updates | an in-band runner per site, its own task queue: `ansible-runner` (or Salt) on one host, SSH, the vendor's tool | none: Redfish only |
| Secrets | Vault | git-ignored env files |
| Alerts | Alertmanager pages on a halt or `needs_attention` | none |
| BMC events | `EventService` subscriptions to a receiver per site (Vector), forwarding to Loki | the logs, polled every 5 minutes; the lab's BMCs push theirs to Vector |

### The rollout in Temporal

A pipeline is a workflow in Temporal, a service of the control plane; each site's worker runs it and its activities,
and connects out to Temporal, so the site still accepts no connection. The per-host steps and their Redfish code are
`rollout.py`'s, one activity per host.

| Temporal keeps | The state database keeps |
|---|---|
| where each pipeline is: its stage and wave, its soak timer, a pending approval, a cancel | the plan: a plan of about 1,000 hosts already passes the 2 MiB Temporal takes as a workflow's input, so the workflow names its pipeline, and its activities read the plan by that name |
| each host's activity, its outcome, and whether its worker still heartbeats | every event, the record; the locks, as Temporal has no lock across workflows |
| who approved each stage, as the workflow's history | what Grafana and `make report` read, for as long as wanted: Temporal deletes a closed workflow's history after 30 days |

Never retried: a host's update and the plan. Retried until the database answers: the workflow's own events and a
stage's end. The workflow code runs in Temporal's sandbox, which replays it; `rollout.gate()` is passed through
unchanged. A change to the workflow's code while a pipeline runs may not replay: restart the worker between pipelines,
or use Temporal's versioning once pipelines overlap (ponytail: not built). One workflow's history takes about 3.5
events per host, so a pipeline of more than about 2,900 hosts nears Temporal's 10,240-event warning: Continue-As-New
per wave above that (not built). Why not a script that resumes: after a crash mid-flash the BMC may or may not have
taken the image. The workflow knows which steps finished, and a host whose activity was cut is left for a person, read
again before anything acts on it.

### Out-of-band and in-band updates, one pipeline

The stages and their rules are the same for every component: the plan and pre-flight, the canary, waves, gates,
locks, soak and evidence; each host goes pre-flight, drain, update, activate, post-check, undrain or roll back. Only
the update step on the host differs, chosen per component, and the plan records which path each host's component
takes, as it records push or pull today.

Each site is two networks, and each path has its own worker on its own: out-of-band, the BMC management network, holds
the site agent, the image cache, the BMCs and the event receiver; in-band, the hosts' network, holds the in-band
runner, the hosts and the scheduler. The drain and the undrain go through the scheduler's API (`scontrol` or
`slurmrestd`, or the Kubernetes API), so they are the in-band runner's steps for both paths. The image cache serves
both networks (or each has its own, filled from the same approved store), and both workers check an image's sha256
against the catalog before it reaches a device.

Only the workflow engine spans the two: both workers connect out to it, and it orders their steps. A BIOS update is
an in-band drain, an out-of-band push, reset and post-check, then an in-band check from the host (`nvidia-smi`,
`ibstat`) and undrain, each step on the worker that reaches it. One path joins the networks inside each server: the
Redfish Host Interface (DSP0270), the host OS's own link to its BMC over an internal USB NIC. Keep it disabled, or
limited to an account that may only read.

#### Out-of-band: Redfish, over the BMC

- **When**: the component is in the BMC's firmware inventory, `Updateable`, with an update method the BMC allows.
- **How**: Redfish `UpdateService`, a push or `SimpleUpdate`, `Targets` naming the component; the Task followed to
  its end.
- **Activate**: the BMC's or the host's reset.
- **Verify**: the running version in `SoftwareInventory`, health, no new failed Task.
- **Pre-flight blocks**: `Updateable` false, a method the BMC doesn't allow.

More components take this path on newer platforms: the BMC updates the devices behind it (GPUs, NICs, retimers) with
PLDM for Firmware Update (DSP0267) over MCTP (DSP0236), so they show in its firmware inventory and take a standard
`UpdateService` call. How the BMC reaches the device is its own business.

#### In-band: Ansible, over SSH to the host

- **When**: Redfish doesn't reach the component on this platform.
- **How**: the site's in-band runner, a worker of its own on its own task queue, runs `ansible-runner` (or Salt) on
  one host: SSH, the image from the site's cache with its sha256 checked, then the vendor's tool, `mstflint` or
  `mlxup` for ConnectX and InfiniBand, `nvme-cli` for drives.
  The workflow engine hands it the step, as it hands the site agent its Redfish steps: the agent reaches only the
  BMCs' management network, the runner only the hosts over SSH, so neither worker reaches both.
- **Activate**: `mlxfwreset`, or a reboot.
- **Verify**: the same tool's query (`mstflint query`), `ibstat`.
- **Pre-flight blocks**: an OS that doesn't answer, the tool or the driver missing.

The vendor's tool isn't rewritten, only wrapped: one host per step, the version read first, then flash, activate,
read again, and JSON evidence back, which the workflow judges like any other step. In-band stays for what a platform
doesn't expose: one more kind of step in the same pipeline, never a second rollout system with weaker rules.

### What needs to be done

**Four standard Redfish features.** This version runs the first on the lab only, and can't build or test the other
three: the lab's emulated OpenBMC either doesn't offer them or has no hardware behind them, and production is
read-only while each one writes to the BMC. They need a lab host of each real model, with writes allowed.

| Feature | How, in standard Redfish | Why not today |
|---|---|---|
| **BMC events, pushed** (`EventService` → Vector → Loki) | POST an `EventDestination` to each BMC's `EventService/Subscriptions`: `Destination` the site receiver's HTTPS URL, `EventFormatType: Event`, filtered by `RegistryPrefixes`. The receiver, Vector's `http_server` source (or DMTF's [Redfish Event Listener](https://github.com/DMTF/Redfish-Event-Listener)), keeps `MessageId`, `Severity`, `EventTimestamp`, `OriginOfCondition` and the BMC, and its `loki` sink writes them. Alerts in seconds instead of the 5-minute log poll, which stays: a BMC drops an event after `DeliveryRetryAttempts`, its log keeps it. Subscriptions are checked and re-created on each pass, as a BMC reset to defaults loses them | Built and tried on the lab ([BMC events, pushed](#observability), `make subscribe`). Production: a subscription is a write, and the receiver needs HTTPS on the management network with a certificate the BMCs trust |
| **A/B bank rollback** | On a dual-bank BMC the version before stays in the inactive bank: switch to it (PATCH the Manager's `Links.ActiveSoftwareImage`, or an `Activate` action), reset, post-check. Faster than a reinstall, and no image to fetch. Pre-flight would count a bank as a way back only when it holds the version before and the switch is offered | The lab's BMC reports one image (`SoftwareInventory` v1_1_0: no `Staged`, no `Activate`). Production's AMI BMCs keep their second image only in Oem (`DualImageConfigurations`, [`make oem`](#redfish-in-practice)), and a switch is a write |
| **SPDM attestation** (`ComponentIntegrity`, `SPDMGetSignedMeasurements`) | In the post-check, for an enabled SPDM `ComponentIntegrity` covering the updated part, POST `SPDMGetSignedMeasurements` with a fresh nonce; verify the certificate chain to the vendor's root and the signature with libspdm, and each measurement against reference values recorded at qualification. A mismatch fails the post-check like a wrong version, and the version reads `SPDM verified` | No `ComponentIntegrity` anywhere: QEMU emulates only the BMC, with no device behind it, and all seven production models report none (`make capabilities SITE=prod`). The POST is outside read-only production |
| **Jobs: a Task handing over to a Job** (`JobService`) | A BMC that schedules an update as a Job links it from the Task (`Links.CreatedResources`) and runs it at a maintenance window or on reset (`AtMaintenanceWindowStart`, `InMaintenanceWindowOnReset`, `OnStartUpdateRequest` with `UpdateService.StartUpdate`). Follow the Task to its Job, read `JobState`, `PercentComplete` and `Messages`, and choose the apply time from the BMC's `@Redfish.OperationApplyTimeSupport` | The lab answers `JobService` 404 and refuses every apply time but `OnReset` (400). In production only the Gigabyte has a `JobService` (v1_0_0), read-only here, and iDRAC 8 keeps its jobs in Oem (`DellJob`) |

**Then, for a fleet:**

- **Firmware beyond the BMC**: BIOS, NICs and InfiniBand HCAs, GPUs, PSUs, CPLDs. The plan already reads every
  firmware inventory row and its update targets, and the order is the BMC first, then BIOS; only the BMC has been
  updated end to end. A BIOS update restarts the host, so it needs the scheduler's drain. Firmware Redfish doesn't
  reach (ConnectX through `mstflint` or `mlxup` in the OS) needs the in-band step on the same pipeline
  ([out-of-band and in-band](#out-of-band-and-in-band-updates-one-pipeline)).
- **The scheduler**: a validated drain and undrain through Slurm or Kubernetes, for every update that restarts the
  host.
- **Resume**: a stopped run keeps its locks; a person checks and unlocks the hosts, and it is planned again. Durable
  orchestration belongs to [the workflow engine](#the-rollout-in-a-workflow-engine).
- **Alerts**: Alertmanager paging on a halt, a host left `needs_attention`, a BMC down outside an update, a log about
  to wrap.
- **An authorizer on Temporal** (mTLS or JWT), so an approval's approver is authenticated, not a claim, and the UI's
  readers are logged in.
- **Limits beyond racks** (per PDU, fabric pod or spare capacity), and **rings**: rolling out region by region.
- **Pull integrity**: what a BMC pulls is never seen by the agent, so its sha256 isn't checked against the catalog; it
  needs a digest-addressed, immutable store.

## Repository layout

```
Makefile        every command: make help
workflow.py     the pipeline as a Temporal workflow: plan → approval → canary → approval → waves → report
pipeline.py     its activities, the site's worker, and the commands: start, approve, cancel
rollout.py      plan, report, a host's steps
poller.py       collect, the views (health, firmware, inventory, telemetry, capabilities, diff, oem) and the exporter
redfish.py      the Redfish connection both tools share: session, token, GET, POST, DELETE
constants.py    what to crawl, table columns, rollout constants
helpers.py      shared helpers
tests/          test_rollout.py (make test), test_firmware_catalog.py (make catalog-test), mutations.py (make mutations),
                testdata/: a lab BMC's Redfish data
control/        the control plane: ingest/ (download, sandbox verify, promote, the pinned key), store/, netbox/ (seed.py, firmware_catalog.py),
                state/schema.sql, temporal/ (its dynamic config), observability/ (Prometheus, Loki, Grafana), catalog/<site>/ (baseline, images)
site/           a site: the Dockerfile of the exporter and the rollout worker, the Prometheus agent, cache/ (nginx), vector.yaml (the event receiver)
lab/            the lab: the BMCs' Dockerfile and Compose, scenario.sh, policy.yaml, prometheus-agent.yml
prod/           the real fleet's site: policy.yaml, prometheus-agent.yml; .env stays local
docs/           diagrams; runs/: reports of real lab runs; grafana/, netbox/: screenshots
```

Secrets stay local and git-ignored: `make` generates the control plane's `.netbox.env`, `.tokens.env`, `.state.env` and `.temporal.env`
with random values; you write `.grafana.env` and `prod/.env`.
