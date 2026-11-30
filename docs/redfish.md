# Redfish in practice

What the lab's OpenBMC and the production BMCs actually do, checked against the latest DMTF schemas; then how firmware Redfish can't reach joins the same pipeline, and the standard features still to build.

Checked on real Redfish services with the latest DMTF schemas.

## The lab's OpenBMC (bmcweb)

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

## The production fleet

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

## Out-of-band and in-band updates, one pipeline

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

### Out-of-band: Redfish, over the BMC

- **When**: the component is in the BMC's firmware inventory, `Updateable`, with an update method the BMC allows.
- **How**: Redfish `UpdateService`, a push or `SimpleUpdate`, `Targets` naming the component; the Task followed to
  its end.
- **Activate**: the BMC's or the host's reset.
- **Verify**: the running version in `SoftwareInventory`, health, no new failed Task.
- **Pre-flight blocks**: `Updateable` false, a method the BMC doesn't allow.

More components take this path on newer platforms: the BMC updates the devices behind it (GPUs, NICs, retimers) with
PLDM for Firmware Update (DSP0267) over MCTP (DSP0236), so they show in its firmware inventory and take a standard
`UpdateService` call. How the BMC reaches the device is its own business.

### In-band: Ansible, over SSH to the host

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

## Standard features still to build

**Four standard Redfish features.** This version runs the first on the lab only, and can't build or test the other
three: the lab's emulated OpenBMC either doesn't offer them or has no hardware behind them, and production is
read-only while each one writes to the BMC. They need a lab host of each real model, with writes allowed.

| Feature | How, in standard Redfish | Why not today |
|---|---|---|
| **BMC events, pushed** (`EventService` → Vector → Loki) | POST an `EventDestination` to each BMC's `EventService/Subscriptions`: `Destination` the site receiver's HTTPS URL, `EventFormatType: Event`, filtered by `RegistryPrefixes`. The receiver, Vector's `http_server` source (or DMTF's [Redfish Event Listener](https://github.com/DMTF/Redfish-Event-Listener)), keeps `MessageId`, `Severity`, `EventTimestamp`, `OriginOfCondition` and the BMC, and its `loki` sink writes them. Alerts in seconds instead of the 5-minute log poll, which stays: a BMC drops an event after `DeliveryRetryAttempts`, its log keeps it. Subscriptions are checked and re-created on each pass, as a BMC reset to defaults loses them | Built and tried on the lab ([BMC events, pushed](telemetry.md#bmc-events-pushed-the-lab), `make subscribe`). Production: a subscription is a write, and the receiver needs HTTPS on the management network with a certificate the BMCs trust |
| **A/B bank rollback** | On a dual-bank BMC the version before stays in the inactive bank: switch to it (PATCH the Manager's `Links.ActiveSoftwareImage`, or an `Activate` action), reset, post-check. Faster than a reinstall, and no image to fetch. Pre-flight would count a bank as a way back only when it holds the version before and the switch is offered | The lab's BMC reports one image (`SoftwareInventory` v1_1_0: no `Staged`, no `Activate`). Production's AMI BMCs keep their second image only in Oem (`DualImageConfigurations`, [`make oem`](#the-production-fleet)), and a switch is a write |
| **SPDM attestation** (`ComponentIntegrity`, `SPDMGetSignedMeasurements`) | In the post-check, for an enabled SPDM `ComponentIntegrity` covering the updated part, POST `SPDMGetSignedMeasurements` with a fresh nonce; verify the certificate chain to the vendor's root and the signature with libspdm, and each measurement against reference values recorded at qualification. A mismatch fails the post-check like a wrong version, and the version reads `SPDM verified` | No `ComponentIntegrity` anywhere: QEMU emulates only the BMC, with no device behind it, and all seven production models report none (`make capabilities SITE=prod`). The POST is outside read-only production |
| **Jobs: a Task handing over to a Job** (`JobService`) | A BMC that schedules an update as a Job links it from the Task (`Links.CreatedResources`) and runs it at a maintenance window or on reset (`AtMaintenanceWindowStart`, `InMaintenanceWindowOnReset`, `OnStartUpdateRequest` with `UpdateService.StartUpdate`). Follow the Task to its Job, read `JobState`, `PercentComplete` and `Messages`, and choose the apply time from the BMC's `@Redfish.OperationApplyTimeSupport` | The lab answers `JobService` 404 and refuses every apply time but `OnReset` (400). In production only the Gigabyte has a `JobService` (v1_0_0), read-only here, and iDRAC 8 keeps its jobs in Oem (`DellJob`) |

**Then, for a fleet:**

- **Firmware beyond the BMC**: BIOS, NICs and InfiniBand HCAs, GPUs, PSUs, CPLDs. The plan already reads every
  firmware inventory row and its update targets, and the order is the BMC first, then BIOS; only the BMC has been
  updated end to end. A BIOS update restarts the host, so it needs the scheduler's drain. Firmware Redfish doesn't

[← README](../README.md)
