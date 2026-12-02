# Grafana dashboards

Grafana is admin only, no anonymous access. A Lab and a Prod folder hold the same four dashboards, each fixed to
its site, plus Update details in Lab: only the lab's are in git, and `make control-up` generates the prod ones
([prod_dashboards.py](../control/observability/grafana/prod_dashboards.py)). A local **Reports** folder holds incident
reports on real hosts, git-ignored. Prometheus's admin API (127.0.0.1 only) deletes a pipeline's history:
`delete_series?match[]={pipeline="<pipeline>"}`, then `clean_tombstones`.

| Dashboard | Shows |
|---|---|
| Fleet manager | BMCs answering, worst health, a row per host; Redfish up, down or updating over time (an update's reset isn't an outage); firmware by model and version, where two versions on one model is drift |
| Host | one BMC: firmware, how it can be updated and its A/B bank, every component's health, its logs and pushed events, a timeline of them beside the rollout's steps on it, network links, every reading per `PhysicalContext` against its thresholds, its update history from the state database |
| Pipeline | one rollout: verdict, counts, each host's pre-flight and wave, the gate after each wave, each host's numbered steps, the decision log, timelines, errors, the locks now |
| Update details (lab) | the [Redfish facts](redfish.md), and per pipeline each host's evidence: pre-flight checks, push, Task, reset, rollback |
| Architecture | the diagrams |

Each screenshot is a real run: the production fleet, read-only, and the lab's ten BMCs during an update where every
gate passed and during each [bad update](rollout.md#failure-modes-tested-on-the-lab). The lab emulates only the BMC, so its
thermal, power and threshold panels are empty; the production screenshots show them full.

## Fleet manager

Every BMC at a glance: how many answer, the worst health, a row per host with its equipment and rack, Redfish
answering over time, firmware per model and version. A BMC that stops answering while a pipeline updates it shows as
**updating** (blue), not down, so a firmware reset isn't counted as an outage.

The production fleet:

![Prod · Fleet manager](grafana/prod/fleet.png)

<details>
<summary>The production fleet in detail (2 screenshots)</summary>

![Prod · Fleet manager: firmware, ComponentIntegrity by host, and the readings nearest their thresholds](grafana/prod/fleets-details-2.png)

![Prod · Fleet manager: what is not OK, and crawl times](grafana/prod/fleet-details-1.png)

</details>

<details>
<summary>The lab: every BMC, the hosts per firmware version, the BMCs' memory and storage, then <code>no-return</code> and <code>hybrid</code> (5 screenshots)</summary>

![Lab · Fleet manager](grafana/lab/fleet.png)

![Lab · Fleet manager: hosts per firmware version](grafana/lab/fleet-firmware.png)

![Lab · Fleet manager: the BMCs' memory, storage and crawl times](grafana/lab/fleet-1.png)

During `no-return`: bmc1 isn't back after its reset, `down` at the top of Hosts and red in Redfish answering

![Lab · Fleet manager: bmc1 not answering during no-return](grafana/lab/fleet-down.png)

After `hybrid`: every BMC answers and is OK, but two BMC versions run on one model, the drift the report shows

![Lab · Fleet manager: after hybrid, two Manager (BMC) versions on one model](grafana/lab/fleet-drift.png)

</details>

## Host

One BMC in full: its firmware, how Redfish can update it and whether it reports an A/B bank (a second image, inactive,
staged or armed, beside the running one), every component's health worst first, its logs from Loki, the events it
pushed, and a timeline that puts both beside each step a rollout took on it (counts stay on the logs alone: a pushed
event usually shows again as a log entry), its network links, every reading per `PhysicalContext` against its caution and critical thresholds, and every firmware
update of the host from the state database.

A production Supermicro SYS-221H-TNR

![Prod · Host: a Supermicro SYS-221H-TNR, its firmware and the health of every component](grafana/prod/supermicro.png)

<details>
<summary>Its BMC logs, thermal and power, the BMC and its Redfish service (3 screenshots)</summary>

Its BMC logs over 7 days: Critical and Warning entries, the Maintenance Event Log 99.6 % full (it overwrites its
oldest entries next), entries over time by severity; then its ComponentIntegrity

![Prod · Host: the BMC's logs from Loki, and its ComponentIntegrity](grafana/prod/supermicro-logs.png)

![Prod · Host: thermal and power](grafana/prod/supermicro-details.png)

![Prod · Host: the BMC and its Redfish service](grafana/prod/supermicro-details-2.png)

</details>

<details>
<summary>A lab BMC: its firmware and health, its pushed events beside the rollout's steps, its CPU, the BMC and its Redfish service (4 screenshots)</summary>

![Lab · Host: one emulated BMC, its firmware and the health of every component](grafana/lab/host.png)

![Lab · Host: the events the BMC pushed, and the rollout's steps beside them by time](grafana/lab/host-events.png)

![Lab · Host: the BMC's CPU](grafana/lab/host-sensors-2.png)

![Lab · Host: the BMC's memory, storage, crawl time, failed GETs and Redfish answering](grafana/lab/host-details-1.png)

</details>

## Pipeline

One pipeline as an operations page: the run, the result, the counts, the plan with each host's pre-flight and wave,
the gate after each wave, every host's numbered steps (1 pre-flight to 6 undrain, then the soak), the decision log,
timelines, every error, and the host locks. **Gate markers** at the top draws each gate's decision on the timelines.
The result, the counts, the timelines and the step times come from the state database (`pipeline_results`,
`pipeline_hosts`, `events`), the steps' detail from Loki; a link opens the pipeline's workflow in Temporal's UI.
**The engine** row below says why pipelines would stall, from Temporal's and the worker's metrics: whether the site's
worker is connected, its slots in use, how long work waited for it, failures (a step that raised, workflow code that
no longer replays, a worker lost mid-host), each activity's runs and p50/p95 (the `host_*` activities are one host's steps), and
how close a pipeline's history comes to Temporal's limits.
The Fleet dashboard tells a BMC resetting for its update from one down by the worker's `rollout_host_updating`.

**Every gate passed**: the canary, then waves of 3 and 6

![Lab · Pipeline: every gate passed](grafana/lab/pipeline-pass.png)

<details>
<summary>Its hosts' steps, one host's events, the timing (3 screenshots)</summary>

![Lab · Pipeline: every host's numbered steps, the checks, and the decision log](grafana/lab/pipeline-pass-hosts.png)

![Lab · Pipeline: one host's every event](grafana/lab/pipeline-pass-host-events.png)

![Lab · Pipeline: every host's step over time, and the timing of each step](grafana/lab/pipeline-pass-timing.png)

</details>

**`unhealthy`**: the canary failed its post-check and was rolled back; the gate halted before wave 1, and the other
nine BMCs were never touched

<details>
<summary>Screenshots (3)</summary>

![Lab · Pipeline: the canary rolled back, the pipeline halted](grafana/lab/pipeline-rollback.png)

![Lab · Pipeline: the canary's steps, its rollback, and the decision log](grafana/lab/pipeline-rollback-hosts.png)

![Lab · Pipeline: the errors, and the failed check](grafana/lab/pipeline-rollback-errors.png)

</details>

**`silent-fail`**: the Task ended `Completed` and the BMC came back on the old version; the running-version check
caught it, and the rollback reinstalled it

<details>
<summary>Screenshots (2)</summary>

![Lab · Pipeline: silent-fail, the canary's steps, its rollback, and the decision log](grafana/lab/pipeline-silent-fail-hosts.png)

![Lab · Pipeline: silent-fail, the errors and the failed running-version check](grafana/lab/pipeline-silent-fail-errors.png)

</details>

**`rejected`**: the BMC refused the image, its Task ended in `Exception` before any reset: the old firmware still
runs, nothing to roll back

<details>
<summary>Screenshots (2)</summary>

![Lab · Pipeline: rejected, the canary's Task ended in Exception](grafana/lab/pipeline-rejected-hosts.png)

![Lab · Pipeline: rejected, the errors](grafana/lab/pipeline-rejected-errors.png)

</details>

**`no-return`**: the BMC wasn't back after its reset, nor after the rollback's: nothing verified, `needs_attention`,
locked for a person

<details>
<summary>Screenshots (4)</summary>

![Lab · Pipeline: no-return, the canary needs a person](grafana/lab/pipeline-no-return.png)

![Lab · Pipeline: no-return, the canary's steps and the decision log](grafana/lab/pipeline-no-return-hosts.png)

![Lab · Pipeline: no-return, the canary's steps over time and Redfish answering](grafana/lab/pipeline-no-return-timing.png)

![Lab · Pipeline: no-return, the errors](grafana/lab/pipeline-no-return-errors.png)

</details>

**`hybrid`**: in wave 1, bmc2 updated, bmc3 was rolled back, bmc4 refused the image; wave 1 is strict, so wave 2
never started

<details>
<summary>The pipeline, then bmc3 and bmc4 on the Host dashboard (5 screenshots)</summary>

![Lab · Pipeline: hybrid, halted after wave 1](grafana/lab/pipeline-hybrid.png)

![Lab · Pipeline: hybrid, every host's steps and the decision log](grafana/lab/pipeline-hybrid-hosts.png)

![Lab · Pipeline: hybrid, every host's step over time, and the timing of each step](grafana/lab/pipeline-hybrid-timing.png)

The same run on the Host dashboard, each BMC's pushed events beside the rollout's steps. bmc3, rolled back: two
update tasks, the target and then the reinstall of the version before, around the failed post-check

![Lab · Host: bmc3's events and the rollout's steps, its update, the failed post-check and the rollback](grafana/lab/host-events-rollback.png)

bmc4, whose BMC refused the image: it pushed `TaskCompletedWarning`, "completed with warnings", while its Task ended
in `Exception`. The rollout judges the Task, not the event: `update: Exception`, `done: failed`

![Lab · Host: bmc4's events and the rollout's steps, the refused image](grafana/lab/host-events-rejected.png)

</details>

**`bad-checksum`**: pre-flight blocked every host on the image's sha256, so the plan halted and no stage ran;
Update details shows the one check that failed

<details>
<summary>Screenshots (2)</summary>

![Lab · Pipeline: bad-checksum, halted at the plan, every host blocked](grafana/lab/pipeline-bad-checksum.png)

![Lab · Update details: bad-checksum, image sha256 failed on every host](grafana/lab/pipeline-bad-checksum-checks.png)

</details>

## Update details

The lab only: how a BMC firmware update runs here, with the [Redfish facts](redfish.md) checked against the
DMTF schemas and on a lab BMC (`OnReset`, the Manager's reset alone, a Task and no Job, nothing staged to cancel) and
the rollback per resource; then one pipeline's evidence, stage by stage.

The facts, and the rollback per resource the rollout updates

![Lab · Update details: four facts checked against Redfish, and the rollback per resource](grafana/lab/details.png)

<details>
<summary>The plan's pre-flight, and steps 2 to 4 with the rollback (2 screenshots)</summary>

The plan's pre-flight of every host, each check against every host ✓ or ✗ with why, then step 1's pre-flight again on a
fresh read, with the BMC's identity

![Lab · Update details: the plan's pre-flight of every host, and step 1's pre-flight again](grafana/lab/details-plan.png)

Steps 2 to 4 and the rollback: the drain, the push with its `OnReset`, the Task, the Manager's reset, each host's
rollback

![Lab · Update details: the evidence of every host](grafana/lab/details-evidence.png)

</details>

[← README](../README.md)
