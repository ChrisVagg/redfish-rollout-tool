# Telemetry: reading every BMC

How the lab and the production fleet are read: the collect, what it takes from each BMC, where it is stored, and the BMCs' logs and pushed events. The dashboards on top of it: [grafana.md](grafana.md).

## Where the data lives

| Store | Written by | What | Kept |
|---|---|---|---|
| Prometheus | the collect worker and the rollout worker, through the site's agent; Temporal | every reading and threshold, health, firmware versions, links, BMCs answering; `rollout_host_updating{host}`, 1 while a host's update runs; Temporal's own metrics | 30 days |
| Loki | the rollout worker; the collect worker; Vector | every rollout event, with its detail; each BMC's `LogService` entries; the lab BMCs' pushed events | 30 days |
| PostgreSQL, the state database | the rollout worker | `plans`, each pipeline's; `events`, append-only, the record its report is made from; `host_locks`; the views `host_state` (each host's latest state), `pipeline_hosts` (every planned host's state) and `pipeline_results` (how each pipeline stands) | until deleted |
| Temporal | its server | where each pipeline's workflow is: its stage, timers, approvals, a cancel; each host's update workflow, its steps and their outcomes; each collect's run, a summary per host, never a crawl | 30 days after it closes; a collect, in its own namespace, 12 hours |
| `<site>/snapshots/`, `<site>/reports/` | the collect worker | each host's latest crawl and the one before it, for `make diff`; the views as JSON and HTML | the latest two |

![Metrics: each site's agent scrapes the collect worker's BMC metrics and the rollout worker's Temporal SDK metrics and remote-writes them to the control plane's Prometheus, which also scrapes the Temporal server](prometheus-architecture.svg)

## What each path takes from the BMC

Two processes talk to a BMC: the collect worker, read-only, every 5 minutes
and for `make plan` and `make dry-run`; and the rollout worker, which reads and writes during a pipeline. The BMC
itself pushes to Vector. Prometheus, its agent, Loki and Temporal never touch a BMC.

```
BMC ──GET whole tree · 5 min───────────────▶ collect worker ──/metrics──▶ agent ──remote write──▶ Prometheus
BMC ──GET LogService entries · 5 min────────▶ collect worker ────────push──────────────────▶ Loki {job="bmc-log"}
BMC ◀─GET + POST · during a pipeline──────── rollout worker ──────────INSERT───────────────▶ state database
                                              rollout worker ─────────push────────────────▶ Loki {job="rollout"}
                                              rollout worker ◀──────poll tasks────────────── Temporal
BMC ──POST each event · as it happens───────▶ Vector ────────────────push──────────────────▶ Loki {job="bmc-event"}
```

| Path | Over Redfish | Stored |
|---|---|---|
| collect worker → agent → Prometheus | GET the whole tree but logs, sessions, accounts, certificates, registries: `Status` (health), `Sensor`, `Thermal`, `Power` (readings, thresholds), `SoftwareInventory` and `UpdateService` (version, `Updateable`, push/pull, A/B bank, apply time), `EthernetInterface` and `Port`, `ComponentIntegrity`, `ManagerDiagnosticData` | numbers over time: `redfish_*` |
| collect worker → Loki | GET each `LogService` of the systems, managers and chassis, and `JobService.Log`: its new `Entries`, its `DateTime` (the BMC's clock) and `MaxNumberOfRecords` | a line per entry; each log's size and the clock's skew go to Prometheus |
| rollout worker → the state database, and → Loki | a live read of 10-30 GETs per host (systems, managers and their health and identity, `UpdateService`, the firmware inventory, Tasks, Jobs, `ComponentIntegrity`, the reset ActionInfo); then the writes: the image push, `Manager.Reset` or `ComputerSystem.Reset`, and the update's Task polled to its end | the rollout's decisions, not BMC data: the plan, each step with its checks, the Task's messages, a rollback's reason, each gate, the locks |
| BMC → Vector → Loki (the lab) | nothing read: the BMC posts its `Event` payloads (`MessageId`, `Message`, `Severity`, `EventTimestamp`, `OriginOfCondition`) to the subscription the rollout worker keeps (`make subscribe`) | a line per event, labelled with the BMC and its severity |

The BMCs know nothing of canaries, waves or gates, so the rollout's stream stays even where every BMC pushes; the log
reads stay too, for what a lost delivery misses. Detail: [BMC events, pushed](#bmc-events-pushed-the-lab).

## The collect

The collect is the only reader of a site's BMCs: a Temporal workflow on a schedule, `collect-<site>`, every 5
minutes (`COLLECT_INTERVAL`) and once as its worker starts. Each site's collect worker (`worker.py read`,
the poller's read-only NetBox account) keeps the schedule as its code says and runs it: NetBox's hosts, then each host
read whole, an activity each, up to 500 at once, then the views into `<site>/reports/` as JSON and HTML. A host's read is the
crawl of its whole Redfish tree (every link but logs, sessions, accounts, certificates and registries) over one session
kept across reads, as an iLO logs every login. It becomes the host's metrics, which the worker serves on `:9101` (lab)
and `:9102` (prod) `/metrics` for the site's Prometheus agent, its snapshot file for the views and `make diff`, and its
log entries since the last read, sent to Loki. Only each host's summary goes through Temporal: a lab collect is 77
history events, 14 KB, beside 488 KB of snapshots. A run took 3.5 s on the lab and 5 minutes on prod, its slowest BMC
262 s; a run still going skips the next.

A host that can't be read is left out and named, not the run. A host NetBox no longer lists is no longer served and
its session is logged out; NetBox down, the hosts it last listed are read on, and
`redfish_inventory_read_timestamp_seconds` says when it was last read. A host not read for 3 runs (the collect stopped:
Temporal or the worker down) is no longer served, so old readings never look current. A reading is at most 5 minutes
old; the Fleet dashboard tells a BMC resetting for its update from one down over 6 minutes.

| Metric | What |
|---|---|
| `redfish_up`, `redfish_failed_requests` | the BMC answered; GETs that failed in the read |
| `redfish_host_info` | NetBox's vendor, project and rack; the BMC's Manufacturer and Model |
| `redfish_health` | every object with a `Status`, fans and PSUs included |
| `redfish_reading`, `_threshold`, `_crossed` | every sensor with its unit, `PhysicalContext`, `serial_number` (of the part its `RelatedItem` names, a GPU's PCIeDevice), its thresholds, how far past them (0 to 3) |
| `redfish_firmware_info` | each component's version, `Updateable`, push and pull support, whether it reports an A/B bank (`ab_bank`), and when an update is applied (`apply_time`: `OnReset`, or `OnStartUpdateRequest` where the BMC offers `StartUpdate`) |
| `redfish_network_link`, `redfish_network_speed_mbps` | every interface and port |
| `redfish_pcie_link_gen`, `redfish_pcie_link_lanes` | each PCIeDevice's `PCIeInterface`: generation and lanes in use, the maximum as a label, `serial_number` as on its readings |
| `nvidia_smi_gpu_lost` (prod's `host-gpu-bus` job) | each GPU's `serial` and `pci_bus_id` from a host's own nvidia-smi, federated from its Prometheus where one is reachable (through an SSH tunnel). The BMC reports no bus, and the bus belongs to the slot, not the card, so the Host dashboard joins it on `serial_number` at query time: a card moved to another slot shows its new bus at once |
| `redfish_component_integrity` | each `ComponentIntegrity` (SPDM, TPM) and the BMC's verdict |
| `redfish_log_entries`, `redfish_log_max_entries`, `redfish_bmc_clock_skew_seconds` | how full each log is; the BMC clock's offset |

### The BMCs' logs in Loki

Every 5 minutes, after each read, over the same session, the collect pages the entries
of every `LogService` under the Systems, Managers and Chassis, and the JobService's `Log` (not OpenBMC's `Journal`), and
pushes the new ones to Loki as `{job="bmc-log", site, host, log, severity}`, with the standard properties only. No
BMC here reports a JobService log yet; the Gigabyte's JobService has none, the lab's has no JobService. TaskService
has no log in the standard: tasks are read by pre-flight and the post-check, and recorded per pipeline.

| When | The collect |
|---|---|
| Loki down, 5xx or 429 | counts nothing as sent; retries next pass (`redfish_log_pending`) |
| Loki answers 400 | doesn't resend; counts it (`redfish_log_refused`) |
| It restarts | goes on from a per-host state file, like Promtail's positions; without one, from what Loki has of the last 29 days. Loki alone can't be the state: a restart minutes after a first read stored 521 of 539 lines again on a Supermicro |
| The BMC clock is off by 5 min or more | moves entries onto our clock, by whole minutes |
| An entry has no usable time | stamps the read time and keeps `Created` in the line |
| A log wrapped or was cleared | writes a Warning `Gap:` line |
| A log is large (iDRAC Lifecycle: 4190 entries) | reads newest-first logs until a page with nothing new; stops a pass after 120 s |

### Rollout events

Rollout events go to the state database, the record, and to Loki labelled only `job` and `site`; the pipeline,
host and step are JSON fields, so the stream count stays flat. Loki's delivery is best effort: after a failed push it
is tried again 30 s later, and the state database keeps every event.

### BMC events, pushed (the lab)

`make subscribe`, which `make lab-up` runs, gives each BMC tagged `writable` one
`EventService` subscription: its `Destination` the lab site's receiver at `/events/<the BMC>`, the receiver's
credentials in its `HttpHeaders`. It runs now, then every hour on the Temporal schedule `subscribe-lab`, both on
the rollout worker, which holds the receiver's credentials (never a workflow's input, which Temporal keeps). Run
again, it keeps what is there, so an update or a reset that dropped a subscription gets it back: on the schedule's
first run, two of the ten BMCs had lost theirs. `ARGS=--remove` deletes ours and the schedule. The receiver is
Vector ([site/vector.yaml](../site/vector.yaml)): its `http_server` source checks the credentials (anything else gets
401), a `remap` makes each Event of a payload one line, and its `loki` sink writes it as
`{job="bmc-event", site, host, severity}`, shown on the Host dashboard under the BMC's logs. A BMC whose post fails
tries again (`DeliveryRetryAttempts`: 3), and the 5-minute log reads stay, for what a lost delivery misses. Tried on
the lab: ten subscriptions, a test event (`SubmitTestEvent`) from bmc3 in Loki within seconds, a delivery Vector
refused retried by the BMC, and in a real update every BMC's own `TaskEvent.1.0.TaskStarted` and `TaskCompletedOK`,
which the Host dashboard's timeline shows between the rollout's `update: start` and `update: Completed`. Production
waits: a subscription is a write. `vector test` checks the transform without a BMC.

[← README](../README.md)
