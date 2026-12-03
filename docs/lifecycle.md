# The update lifecycle, step by step

From a vendor's package to a verified host, in eight steps. Each step says what it does in standard Redfish, what this
repository runs, and what production adds. Steps 3 to 8 run on every host, twice behind an operator's approval:

```
ingest ─▶ plan ─▶ APPROVAL 1 ─▶ canary: steps 3-8 per host ─▶ gate, soak ─▶ APPROVAL 2 ─▶ waves: steps 3-8 per host,
                  (operator)                                                (operator)    a gate and a soak after each
```

![The rollout: plan, canary and waves on the ten lab BMCs, step by step](lab-rollout.svg)

## 1. Ingest: download, verify, qualify, promote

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

![NetBox: the lab's two firmware images, each with its file, sha256, approval and the hosts it maps to](netbox/firmware-images.png)

## 2. Plan: who goes when, and how each host gets back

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

## 3. Pre-flight checks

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

## 4. Drain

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

## 5. Update: push or pull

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

## 6. Reset: activate the staged image

Most firmware is written to flash and **staged**; it runs only after a reset. When is the apply time given in step 5:

| `@Redfish.OperationApplyTime` | The image is applied |
|---|---|
| `Immediate` | at once; the BMC may reboot inside its Task, so the end can't be observed |
| `OnReset` | at the next reset of what it belongs to: the rollout resets it (the lab) |
| `OnStartUpdateRequest` | when the client calls `UpdateService.StartUpdate` (production's Supermicros) |
| `AtMaintenanceWindowStart`, `InMaintenanceWindowOnReset` | inside the window set by `@Redfish.MaintenanceWindow` (`MaintenanceWindowStartTime`, `MaintenanceWindowDurationInSeconds`) |

A BMC lists the ones it accepts in `@Redfish.OperationApplyTimeSupport`; none of the BMCs here does, so the choice was
tried per model ([redfish.md](redfish.md)). Then the reset, its `ResetType` from the action's `AllowableValues`,
graceful first:

- **BMC** (`Manager.Reset`, `GracefulRestart`): the host keeps running, no drain. The lab's BMCs are back in ~3.5 min.
- **BIOS, system firmware** (`ComputerSystem.Reset`): the host restarts, so it was drained in step 4; it counts as back
  when `BootProgress.LastState` reaches `OSRunning`, or the state it reported before.

A firmware entry with `ResetRequiredOnUpdate: false` needs no reset.

## 7. Post-flight checks

Read the BMC again (the firmware inventory is re-read for up to 3 minutes, as a BMC answers before it is ready):

- the target version runs: the component's `Version` in the firmware inventory;
- every `ComputerSystem` and `Manager` is `OK`, or no worse than before; one that disappeared fails;
- no new failed or hung Task or Job;
- (optional) SPDM: an enabled `ComponentIntegrity` for the part, `SPDMGetSignedMeasurements` checked against reference
  values. No BMC here offers one, so each version reads `self-reported`.

After each wave, the **soak** waits and runs the post-check again on its hosts; then the **gate** counts the wave's
failures against `strict_waves` and `failure_rate` and lets the next wave start, or halts the pipeline. After the
canary's gate, the next wave never starts by itself: the pipeline waits for the operator's **approval 2** (step 2).

![Lab · Pipeline: every host's numbered steps, the checks, and the decision log](grafana/lab/pipeline-pass-hosts.png)

## 8. Rollback

Only when the new firmware was activated and the post-check failed. A failure before the reset (the BMC refused the
image) left the old firmware running: nothing to roll back.

1. Update again with the version that ran before, from the catalog: same push or pull, same Task, same reset (steps
   5 and 6).
2. Post-check against the old version (step 7). Passed: the host is `rolled_back`, undrained, its lock released.
3. Failed, or no way back: `needs_attention`. The host stays drained and **locked** in the state database until a
   person checks it and runs `make unlock HOST=…`.

A rolled-back canary or a wave over its failure rate halts the pipeline; hosts not yet started are reported
`untouched`. On a dual-bank BMC, switching to the other bank (step 2) is the faster way back: no image to transfer.

![Lab · Pipeline: the canary rolled back, the pipeline halted, nine hosts not started](grafana/lab/pipeline-rollback.png)

[← README](../README.md)
