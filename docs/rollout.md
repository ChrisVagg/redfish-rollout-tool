# The rollout in depth

The internals behind the [update lifecycle](../README.md#the-update-lifecycle): the pipeline as a Temporal workflow, policy and gates, locks and audit, reports, the faults tried on the lab, the ingest's scripts and the tests.

## Pipeline

A pipeline is one Temporal workflow ([workflows.py](../workflows.py)), for one firmware component (the BMC by default).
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

`make plan` and `make dry-run` make the plan alone, read-only, with no plan saved and no pipeline: a standalone Temporal
activity, `plan_view`, with no workflow around it, in the site's collect worker, so they work on prod too. Its view
goes into `<site>/reports/plan.txt` (printed), `plan.json` and `plan.html`. From Temporal's CLI instead, `make temporal`
runs it on the rollout namespace, its input only the options wanted, its result the plan's summary line and its files;
the UI lists each run under Activities, with its input and result (http://127.0.0.1:8233/namespaces/rollout/activities):

```sh
make temporal ARGS='activity execute --type plan_view --task-queue site-lab-read --activity-id plan-lab-1 --start-to-close-timeout 30m --input "{\"component\": \"Manager (BMC)\", \"allow_downgrade\": true}"'
make temporal ARGS="activity list"
```

**Drift starts a pipeline (the lab).** Each collect ends with `drift_pipeline`: from the snapshots it just wrote, the
first component some hosts don't run the baseline of (the BMC before the BIOS), and those hosts. The collect starts a
pipeline for them as a child workflow on the rollout worker's task queue, which outlives the collect. It plans, then
waits for `make approve` like any pipeline: nothing touches a BMC without a person. None starts while a pipeline of the
site runs or started in the last day, so a drift left unapproved, or one a pipeline couldn't fix, isn't started again
every 5 minutes. Prod's collect worker has no `DRIFT_PIPELINES`, so it never starts one.

`make update` and `make approve` follow the pipeline until it waits for a person or ends, then print its report.
Temporal keeps where each pipeline is, so a restart of the worker or of Temporal doesn't stop it: the workflow goes on
from its last step and a soak's timer keeps its length. Its UI shows every pipeline step by step, with its write
actions hidden: approving and cancelling go through `make`, so no one terminates a workflow there by a click and
leaves its locks held. That's no security boundary: Temporal has no authorizer here, so any client on 127.0.0.1 may
approve, cancel or terminate, and who approved is a claim (Target architecture).

## Policy

Each site has a `policy.yaml`, reviewed like code: it decides how many hosts a bad image reaches before something stops
it. An option overrides one value for one plan; the plan and the report record what was used.

| Setting | [lab](../lab/policy.yaml) | [prod](../prod/policy.yaml) | What it does |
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

## Locks, cancel, audit

- A stage takes the lock of every host it will touch in one transaction, or none: a host another pipeline holds, a
  changed input file or inventory entry, or a host not tagged `writable` refuses the stage before any lock. The
  report says REFUSED and why, and no host is touched.
- At the stage's end the locks go back, except a `needs_attention` host's. Locks never expire; `make state` shows
  them. `make unlock HOST=...` releases one: a standalone activity on the rollout worker deletes the lock and adds an
  `unlock released` event with who did it, in one transaction, so the host's report ends with its release.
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

## Reports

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

![The report of an update of all ten BMCs](runs/update.svg)

## Failure modes tested on the lab

`make fault SCENARIO=<name>` runs the real pipeline with a fault injected where a real one would show
([lab/scenario.sh](../lab/scenario.sh)); the script approves each stage as a person would, then checks how each host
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

![The report of the hybrid scenario](runs/hybrid.svg)

<details>
<summary>The other scenarios' reports, and one host's evidence</summary>

![One host's steps: every pre-flight check, the push and its task, the reset, the failed post-check, the rollback](runs/unhealthy-host.svg)
![The report of silent-fail](runs/silent-fail.svg)
![The report of unhealthy](runs/unhealthy.svg)
![The report of rejected](runs/rejected.svg)
![The report of bad-checksum](runs/bad-checksum.svg)
![The report of no-return](runs/no-return.svg)

</details>

## The rollout in Temporal

A pipeline is a workflow in Temporal, a service of the control plane; each site's worker runs it and its activities,
and connects out to Temporal, so the site still accepts no connection. The per-host steps and their Redfish code are
`rollout.py`'s, one activity per host.

![Temporal: the server, its schedules and task queues in the control plane; the ingest worker; each site's rollout and collect workers, with their workflows and activities](temporal-architecture.svg)

The code follows Temporal's roles: `workflows.py` holds only deterministic code, which the sandbox replays;
`activities.py` does the I/O; `worker.py` runs one worker per task queue; `temporal_client_cli.py` is a client. `rollout.py` and
`poller.py`, the Redfish work, never import Temporal, so the tests run them on recorded data in seconds, and Temporal
finds each workflow and activity by its name, never its file.

Every client connects as [control/temporal/temporal.toml](../control/temporal/temporal.toml) says: Temporal's own
environment configuration, which the Python SDK and Temporal's CLI both read. Profile `default` (127.0.0.1:7233) is the
sites' workers' and make's; `control` (temporal:7233) is the ingest worker's and `make temporal`'s. The `TEMPORAL_*`
variables override a profile. TLS, an API key or another address goes into that file, not into the code.

| Temporal keeps | The state database keeps |
|---|---|
| where each pipeline is: its stage and wave, its soak timer, a pending approval, a cancel | the plan: a plan of about 1,000 hosts already passes the 2 MiB Temporal takes as a workflow's input, so the workflow names its pipeline, and its activities read the plan by that name |
| each host's activity, its outcome, and whether its worker still heartbeats | every event, the record; the locks, as Temporal has no lock across workflows |
| who approved each stage, as the workflow's history | what Grafana and `make report` read, for as long as wanted: Temporal deletes a closed workflow's history after 30 days |

Never retried: a host's update and the plan. Retried until the database answers: the workflow's own events and a
stage's end. The workflow code runs in Temporal's sandbox, which replays it; `rollout.gate()` is passed through
unchanged. A change to the workflow's code while a pipeline runs may not replay: restart the worker between pipelines,
or use Temporal's versioning once pipelines overlap (ponytail: not built). The workers mount the repository, and the
sandbox imports `workflows.py` again for each new run, so an edit reaches a running worker's next workflows but not its
activities. Restart the workers after every change: prod's collect called the new `drift_pipeline` before its
worker had it, and that run failed. One workflow's history takes about 3.5
events per host, so a pipeline of more than about 2,900 hosts nears Temporal's 10,240-event warning: Continue-As-New
per wave above that (not built). Why not a script that resumes: after a crash mid-flash the BMC may or may not have
taken the image. The workflow knows which steps finished, and a host whose activity was cut is left for a person, read
again before anything acts on it.

## Firmware supply chain: the ingest's scripts

The ingest is a Temporal workflow, `Ingest`, on the control plane's ingest worker: download (tried 3 times), verify,
a person's approval (`make approve PIPELINE=ingest`), promote. `make ingest` starts one; `make control-up` starts the
first one with its approval already given, when the lab has no catalog. Its workflow ID is always `ingest`, so only one
runs at a time and none overwrites another's staging folder. The worker starts the sandbox and reaches the store
through the host's Docker socket, which is root on the host. So it belongs to the control plane, never a site, runs
only the repository's scripts, and never opens a package itself. Tried on the lab: Jenkins' two newest builds
downloaded, both passed the sandbox, and the workflow waited for the approval; it was terminated there, unpromoted.

1. **Download** ([download-fw-package.sh](../control/ingest/download-fw-package.sh)): OpenBMC's two newest GB200 NVL
   builds over HTTPS into `control/ingest/staging/`. Jenkins keeps only its last three builds, so none can be pinned.
   It never opens a package.
2. **Verify** ([verify-fw-package.sh](../control/ingest/verify-fw-package.sh)), the only code that opens an outside
   package, in the `sandbox` service: no network, read-only root, `nobody`, no capabilities, 256 MiB tmpfs, inputs
   read-only. A package passes only if:
   - it holds only an OpenBMC package's files, each a regular file, checked before anything is unpacked: no path,
     link or device is ever written;
   - `MANIFEST`, `publickey` and `image-bmc` each have an RSA-SHA256 signature that verifies against the key pinned in
     the repository ([openbmc-dev.pub](../control/ingest/openbmc-dev.pub)), never the key the package carries, which an
     attacker would replace together with the image;
   - its verified `MANIFEST` says it is a BMC image for `gb200nvl-obmc`.

   One package that fails stops them all: nothing is listed.
3. **Promote** ([promote-store-fw-package.sh](../control/ingest/promote-store-fw-package.sh)): checks each listed
   package's sha256 again (one changed since the sandbox is refused), uploads it into the store, writes the catalog
   (`images.yaml`: path and sha256) and approves the newer build in `baseline.yaml`. Committing them is the approval, and
   what [NetBox shows](netbox.md#the-firmware-catalog-in-netbox).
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

## Testing

| Layer | Command | What it proves |
|---|---|---|
| Unit | `make test`: 49 tests, about 4 s, no BMC | the decisions that stop a bad image, on a real lab BMC's Redfish data ([testdata](../tests/testdata/openbmc-gb200.json)) with one fact changed per case; the workflow in Temporal's time-skipping test server (downloaded once), its activities replaced. `make update` runs it first |
| Catalog sync | `make catalog-test`: NetBox itself, needs `make control-up` | the [catalog's sync](netbox.md#the-firmware-catalog-in-netbox) from a throwaway git repository through a real data source sync; each field against git, the mapping, a moved approval, a removed image, a bad commit. Rolled back, so NetBox keeps nothing |
| Mutation | `make mutations`: 83 cases | each safety rule broken the way a careless edit would; the test that guards it must fail. 83 of 83 do |
| Fault injection | `make fault SCENARIO=…` | the real pipeline on the lab's BMCs, past the network boundary the unit tests stop at |

| What [tests/test_rollout.py](../tests/test_rollout.py) covers | Cases |
|---|---|
| Pre-flight | go, skip and block as listed above, each on its own |
| Post-check | target running; health no worse; a manager gone fails; a new failed task fails; `Completed` with the old firmware fails |
| One host | failure before the reset: nothing to roll back; after it: the version before is reinstalled, not the target; failed or impossible rollback, failed drain or undrain: `needs_attention`; a different BMC than planned is blocked |
| Gates | strict waves halt on any failure; a later wave over `failure_rate` of its own hosts, exactly the limit passes; a soak failure halts; a wave that can't pass starts no more hosts |
| The workflow | no stage before its approval, an approval with nothing waiting refused; a host whose worker was lost isn't run again and ends `needs_attention`, halting the gate; a cancel ends a soak unchecked and starts no wave; a refused stage touches no host; a drift starts a pipeline on the site's queue, none when nothing drifted |
| Change control | a changed or missing input file stops the stage; a stage refuses a host not tagged `writable` before any lock |
| Locks, events | all or none; a `needs_attention` host keeps its lock; an unlock gives it back with an event of who; the rollout's account can't change or delete an event; events wait for a database that dropped the connection, and a host's end waits for them; each pipeline's result and hosts for the dashboard, a blocked plan halted; a workflow Temporal no longer runs reported incomplete |
| Drift | a host off its baseline, per component; one on it, one not read, a component Redfish can't update left out; none on prod, none while a pipeline ran in the last day |
| Collect | each host read by an activity of its own; a host that can't be read left out and named, not the run; the views written after every host's read; a host NetBox dropped, or not read for 3 runs, not served |
| Inventory | NetBox paging; `writable` only from a tag; a device without an HTTPS address or a properly named account is skipped; the collect reads NetBox's hosts each run: a removed one no longer served and its session logged out; NetBox down, the last list read on |
| Ingest | packages unsigned, re-signed, tampered with, for another machine or holding a link are refused, and with them the batch; the workflow promotes nothing before an approval, refuses one with nothing waiting, and ends when nothing passed |
| BMC events | a writable host subscribed once, to `/events/<host>` with the receiver's credentials; kept on the next run, deleted with `--remove`; an untagged host never touched |
| Image cache, attestation, logs | a bad cached copy is deleted; SPDM only when it covers the part; log reads survive Loki down, clock skew, a cleared log, a restart |

The mutations are 83 careless edits: a downgrade let through, versions compared as text, a sha256 mismatch ignored,
the rollback installing the target, the gate halting at exactly `failure_rate`, a held lock let through, a stage
started without its approval, a lost host's update run again, `writable` taken from a config context, a secret sent
as a BMC login, a log line lost while Loki is down… The first run found a
real gap: the strict-wave case had enough failures to halt anyway, so it passed with wave 1 not strict. The gate and
the post-check were written test-first. There are no CI runners: `make update` runs `make test` and stops on a failure.

[← README](../README.md)
