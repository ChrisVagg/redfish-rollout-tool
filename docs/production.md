# From this repository to production

What production runs today (read-only), what has to be done before it may write, and the target architecture at fleet scale against this repository.

## Today: read-only

The prod site's collect, the views, `make plan` and `make dry-run` with `SITE=prod` have run on the real fleet: reads only, plus a session login and logout. Adding a host: [netbox.md](netbox.md#adding-a-production-host).

## Before enabling writes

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
  takes the BMC accounts from `prod/.env`), then `SITE=prod venv/bin/python temporal_client_cli.py start "Manager (BMC)"` and
  `approve`, never the Makefile's `update`, with `ROLLOUT_ACTOR` naming who authorized it and `STATE_DB` as the
  Makefile sets it (`DB`), as both print the pipeline's report from the state database. Stop the worker after.
- **Catalog**: plan from a committed `baseline.yaml` and `images.yaml`: outside the lab a stage refuses a plan made
  from a file git didn't have as it was, as its commit is its approval.

The rollout order: rings (the lab, then internal and spare nodes, then production region by region), one component
per pipeline (the BMC first, as it carries the other updates, then BIOS, then the rest), and production's policy:
canary, 5 %, 25 %, 100 %, the first wave strict, later ones halting over 2 %, 30 minutes of soak.

## Target architecture at fleet scale

![A production firmware-update system](prod-solution-architecture.svg)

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
| Rollout state | PostgreSQL for every site, the gate as a query, partitioned retention | PostgreSQL: plans, locks, append-only events, no retention; Temporal: a pipeline, 30 days after it closes; a collect, in its own namespace, 12 hours |
| Site agent | long-lived, one per site, its own `/metrics` | the rollout worker, long-lived, its `/metrics` through the site's agent; the lab only |
| Scheduler | Slurm or Kubernetes, through a validated integration | hooks, none configured |
| Provisioning | Ironic or Metal3 owns each host's power, boot and reinstall. The rollout either takes the host from it (Ironic maintenance mode, Metal3's detached annotation) before taking its lock and gives it back after, or hands it the update (`HostFirmwareComponents`, an Ironic service step). Never two actors on one BMC: a power sync during the update's reset, or a reinstall mid-flash | none: the rollout is the only actor on a BMC |
| In-band updates | an in-band runner per site, its own task queue: `ansible-runner` (or Salt) on one host, SSH, the vendor's tool | none: Redfish only |
| Secrets | Vault | git-ignored env files |
| Alerts | Alertmanager pages on a halt or `needs_attention` | none |
| BMC events | `EventService` subscriptions to a receiver per site (Vector), forwarding to Loki | the logs, polled every 5 minutes; the lab's BMCs push theirs to Vector |

## Then, for a fleet

- **Firmware beyond the BMC**: BIOS, NICs and InfiniBand HCAs, GPUs, PSUs, CPLDs. The plan already reads every
  firmware inventory row and its update targets, and the order is the BMC first, then BIOS; only the BMC has been
  updated end to end. A BIOS update restarts the host, so it needs the scheduler's drain. Firmware Redfish doesn't
  reach (ConnectX through `mstflint` or `mlxup` in the OS) needs the in-band step on the same pipeline
  ([out-of-band and in-band](redfish.md#out-of-band-and-in-band-updates-one-pipeline)).
- **The scheduler**: a validated drain and undrain through Slurm or Kubernetes, for every update that restarts the
  host.
- **Alerts**: Alertmanager paging on a halt, a host left `needs_attention`, a BMC down outside an update, a log about
  to wrap.
- **An authorizer on Temporal** (mTLS or JWT), so an approval's approver is authenticated, not a claim, and the UI's
  readers are logged in. The clients' half is a `tls` section per profile in `temporal.toml`.
- **Limits beyond racks** (per PDU, fabric pod or spare capacity), and **rings**: rolling out region by region.
- **Pull integrity**: what a BMC pulls is never seen by the agent, so its sha256 isn't checked against the catalog; it
  needs a digest-addressed, immutable store.

[← README](../README.md)
