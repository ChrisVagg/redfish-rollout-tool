"""The activities: what the workflows (workflows.py) do outside Temporal's sandbox, each called by its name: Redfish,
the state database, NetBox, the ingest's scripts. Each worker (worker.py) runs one set of them, BY_WORKER: the site's
rollout worker, the only one that writes to its BMCs; the site's collect worker, read-only; the control plane's ingest
worker. A standalone activity (plan_view, unlock_hosts, subscribe_hosts) is started by temporal_client_cli.py with no
workflow around it. The Redfish work itself is rollout.py's and poller.py's, which know nothing of Temporal."""
import asyncio
import contextvars
import io
import json
import logging
import os
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
from types import SimpleNamespace

from rich.console import Console
from rich.text import Text
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

import poller
import rollout
from constants import BASELINE, IMAGES, NEXT_STEP, QUEUE, REPO, RETRY_AFTER, SITE
from helpers import show

log = logging.getLogger("redfish")
READER = SERVED = None  # the collect worker's, set by worker.py: its BMC sessions and log reads, the metrics it serves


# ---- The rollout worker's: a pipeline's stages and a host's steps, with rollout.py's functions ----

# A heartbeat every 10 s from a thread while a host's steps wait on its BMC, so Temporal tells a lost worker from a
# busy one within HEARTBEAT
@contextmanager
def heartbeat():
    done = threading.Event()

    def beat():
        while not done.wait(10):
            activity.heartbeat()
    threading.Thread(target=contextvars.copy_context().run, args=(beat,), daemon=True).start()
    try:
        yield
    finally:
        done.set()


# What stops a command (SystemExit: no host, no NetBox, a file it can't read) stops the activity, never retried
@contextmanager
def fatal():
    try:
        yield
    except SystemExit as e:
        raise ApplicationError(str(e), non_retryable=True) from None


# A pipeline's plan and what its stages take from it, read once per worker: the plan is never changed
@lru_cache(maxsize=16)
def context(pipeline) -> dict:
    with rollout.connect() as db:
        plan = db.execute("SELECT plan FROM plans WHERE pipeline = %s", (pipeline,)).fetchone()[0]
    r = plan["rollout"]
    return {"plan": plan, "baselines": rollout.load_catalog(plan["baseline"]),
            "policy": {"allow_downgrade": plan["allow_downgrade"], "accept_no_rollback": plan["accept_no_rollback"],
                       "images": rollout.load_catalog(plan["images"]), "drain": r["drain"], "undrain": r["undrain"],
                       "identities": {h: v.get("identity") for h, v in plan["verdicts"].items()}}}


# The hosts of a plan's stage, the canary or the waves after it
def stage_hosts(plan, stage) -> list[str]:
    return [h for hosts in rollout.stage_waves(plan["waves"], stage).values() for h in hosts]


# What a host's steps record: each event to the state database, where it waits while the database is down, and Loki.
# (rec, the database's state for flush)
def recorder(pipeline, stage, wave):
    saving, sending = {}, {}

    def rec(host, step, state, **detail) -> None:
        e = rollout.event(host, step, state, **detail)
        sent = {**e, "pipeline": pipeline, "stage": stage, "wave": wave,
                **({"next": NEXT_STEP.get(state)} if step == "done" else {})}
        rollout.push_event(sent, sending)
        rollout.save_event(saving, sent)
        if step == "pre-flight":
            rollout.push_checks(sent, e.get("checks"), sending)
    return rec, saving


# A host's events still waiting for the state database at its end: tried every RETRY_AFTER until the database takes
# them, as they are the record
def flush(saving) -> None:
    while saving.get("pending"):
        saving["retry"] = 0
        rollout.save_event(saving)
        if saving["pending"]:
            time.sleep(RETRY_AFTER)
    if saving.get("db"):
        saving["db"].close()


# The plan stage: every host read live and pre-flighted, the waves; the plan saved with its event, and the halt when
# every host to update is blocked. {"waves", "rollout"} for the workflow
@activity.defn
def plan_stage(pipeline: str, start: dict) -> dict:
    args = SimpleNamespace(**start["plan"])
    with fatal():  # no host, no NetBox, a policy it can't read: the pipeline stops
        step = rollout.prepare(args)
    plan, counts = rollout.plan_doc(args, step, start["actor"]), Counter(r["verdict"] for r in step["results"])
    saved = {"at": plan["created"], "host": "-", "step": "plan", "state": "saved", "pipeline": pipeline,
             "stage": "plan", "detail": rollout.rollout_text(step["rollout"]), "waves": plan["waves"],
             "scenario": start["scenario"]}
    # nothing can go because of blocks: the pipeline stops here
    blocked = rollout.blocked_events(pipeline, counts["block"], "every host to update is blocked: a person has to "
                                                                "look") if counts["block"] and not counts["go"] else []
    with rollout.connect() as db, db.transaction():
        db.execute("INSERT INTO plans (pipeline, site, plan) VALUES (%s, %s, %s::jsonb)",
                   (pipeline, SITE.name, json.dumps(plan, default=str)))
        rollout.insert(db, [saved, *blocked])
    rollout.push_plan(saved, step)
    for e in blocked:
        rollout.push_event(e, {})
    return {"waves": plan["waves"], "rollout": step["rollout"]}


# A stage's start, once approved: it does only what its plan approved, on hosts tagged writable, holding every one's
# lock, or it doesn't start (ApplicationError, why). Then its start event
@activity.defn
def begin_stage(pipeline: str, stage: str, start: dict) -> None:
    plan = context(pipeline)["plan"]
    hosts = stage_hosts(plan, stage)
    with fatal():
        servers = rollout.load_servers()
    # Outside the lab a catalog file is approved by its commit: one git didn't have as planned isn't approved. The lab's
    # scenarios plan with catalogs they write themselves
    uncommitted = [f for f, a in (plan.get("approvals") or {}).items() if not a or a["modified"]] \
        if SITE.name != "lab" else []
    if changed := rollout.changed_inputs(plan):
        why = f"changed since the plan was approved: {', '.join(changed)}"
    elif uncommitted:
        why = f"not committed in git when planned, so not approved: {', '.join(uncommitted)}"
    elif changed := rollout.changed_hosts(plan, servers, hosts):
        why = f"changed in the inventory since the plan was approved: {', '.join(changed)}"
    elif refused := [h for h in hosts if plan["servers"][h].get("writable") is not True]:
        why = f"not tagged writable in NetBox: {', '.join(refused)}; production stays read-only"
    else:
        why = None
    if why:
        raise ApplicationError(f"{why}. A pipeline does only what its plan approved: plan again", non_retryable=True)
    verdicts = plan["verdicts"]
    began = {**rollout.event("-", "run", "start", component=plan["component"], plan=pipeline, stage=stage,
                             waves=rollout.stage_waves(plan["waves"], stage),
                             target=", ".join(sorted({verdicts[h]["target"] for h in hosts if verdicts[h]["target"]})),
                             failure_rate=plan["rollout"]["failure_rate"], rollout=plan["rollout"],
                             apply_time=", ".join(sorted({verdicts[h]["apply_time"] for h in hosts
                                                          if verdicts[h].get("apply_time")})) or None,
                             faults=dict(start["faults"]), actor=start["actor"]), "pipeline": pipeline}
    with rollout.connect() as db, db.transaction():
        if held := rollout.lock(db, pipeline, stage, hosts):
            raise ApplicationError(f"locked: {', '.join(f'{h} by {p}' for h, p in held)}. One pipeline at a time "
                                   "touches a host: wait for it to end, or make unlock HOST=... once a person checked "
                                   "the host", non_retryable=True)
        rollout.insert(db, [began])
    rollout.push_event(began, {})


# ---- A host's steps: the activities of its HostUpdate workflow (workflows.py), on the rollout worker. job: the
# pipeline, stage, wave, host, its fault (lab testing) and reset timeout. Never cut: no cancel stops one ----

# One step of a host's update: its server and policy from the pipeline's plan, its events to the state database (in
# before it ends) and Loki, its heartbeat. While it runs the worker's rollout_host_updating{host} is 1, so the fleet
# dashboard tells a BMC resetting for its update from one down
@contextmanager
def host_step(job):
    ctx, (rec, saving) = context(job["pipeline"]), recorder(job["pipeline"], job["stage"], job["wave"])
    updating = activity.metric_meter().create_gauge(
        "rollout_host_updating", "1 while a host's update steps run").with_additional_attributes({"host": job["host"]})
    updating.set(1)
    try:
        with heartbeat():
            yield SimpleNamespace(server=ctx["plan"]["servers"][job["host"]], key=ctx["plan"]["component"],
                                  baselines=ctx["baselines"], rec=rec, policy={
                                      **ctx["policy"], "fault": job["fault"], "reset_timeout": job["reset_timeout"]})
    finally:
        flush(saving)
        updating.set(0)


@activity.defn(no_thread_cancel_exception=True)
def host_preflight(job: dict) -> dict:
    with host_step(job) as s:
        return rollout.preflight_host(s.server, s.key, s.baselines, s.policy, s.rec)


@activity.defn(no_thread_cancel_exception=True)
def host_drain(job: dict, which: str) -> tuple:
    with host_step(job) as s:
        return rollout.drain_host(s.server, which, s.policy, s.rec)


@activity.defn(no_thread_cancel_exception=True)
def host_update(job: dict, image: dict, want: str, identity: dict, phase: str) -> dict:
    with host_step(job) as s:
        return rollout.push_update(s.server, s.key, image, want, identity, s.policy, s.rec, phase)


@activity.defn(no_thread_cancel_exception=True)
def host_reset(job: dict, act: dict, restarted: bool, phase: str) -> tuple:
    with host_step(job) as s:
        return rollout.send_reset(s.server, act, restarted, s.policy, s.rec, phase)


@activity.defn(no_thread_cancel_exception=True)
def host_wait(job: dict, act: dict, sent: str, restarted: bool, phase: str) -> tuple:
    with host_step(job) as s:
        return rollout.wait_reset(s.server, act, sent, restarted, s.policy, s.rec, phase)


@activity.defn(no_thread_cancel_exception=True)
def host_post_check(job: dict, want: str, before: dict, phase: str) -> tuple:
    with host_step(job) as s:
        return rollout.post_flight(s.server, s.key, want, before, s.policy, s.rec, phase)


@activity.defn(no_thread_cancel_exception=True)
def host_done(job: dict, state: str, detail: str, pre: dict) -> dict:
    with host_step(job) as s:
        return rollout.end_host(s.server, s.key, state, detail, pre, s.rec)


# The soak's check, once its timer ran out: the wave's updated hosts read again, as the post-check did, max_parallel at
# once; a host that went bad since ends needs_attention. The hosts that failed it
@activity.defn
def soak_check(pipeline: str, stage: str, wave: str, done: list, waited: int) -> list:
    ctx, (rec, saving) = context(pipeline), recorder(pipeline, stage, wave)
    plan = ctx["plan"]

    def check(o) -> str | None:
        passed, checks, running = rollout.post_check(plan["servers"][o["host"]], plan["component"], o["target"],
                                                     o["before"])
        rec(o["host"], "soak", "passed" if passed else "failed", checks=checks, running=running, target=o["target"],
            waited=waited)
        if not passed:
            rec(o["host"], "done", "needs_attention", detail=f"soak: failed {waited}s after the update",
                running=running, target=o["target"], before=o["before"]["version"])
        return None if passed else o["host"]
    with heartbeat(), ThreadPoolExecutor(min(len(done), plan["rollout"]["max_parallel"] or len(done))) as pool:
        soured = [h for h in pool.map(check, done) if h]
    flush(saving)
    return soured


# One event of the workflow's own (an approval, a gate, a cancel, a host its worker lost) to the state database, then
# Loki; retried until the database takes it
@activity.defn
def record(event: dict) -> None:
    with rollout.connect() as db:
        rollout.insert(db, [event])
    rollout.push_event(event, {})


# A stage's end: its locks given back, but a host left for a person keeps its own until make unlock; then its end event.
# The hosts kept locked
@activity.defn
def end_stage(pipeline: str, stage: str, outcomes: list, halted: str | None) -> list:
    with rollout.connect() as db, db.transaction():
        kept = rollout.release(db, pipeline, stage_hosts(context(pipeline)["plan"], stage), outcomes)
        ended = {**rollout.event("-", "run", "end", detail=halted or "every wave done", locked=kept),
                 "pipeline": pipeline, "stage": stage}
        rollout.insert(db, [ended])
    rollout.push_event(ended, {})
    return kept


# How the pipeline ended, from its report: the workflow's result
@activity.defn
def report(pipeline: str) -> dict:
    with rollout.connect() as db:
        plan, events = rollout.pipeline_of(db, pipeline)
    doc = rollout.pipeline_report(plan, events, pipeline)
    return {**{k: doc[k] for k in ("result", "stopped", "totals", "cancelled", "refused")},
            "action_needed": len(doc["action_needed"])}


# ---- The collect's activities: read-only, run by the site's collect worker ----

# The site's hosts, from NetBox with the poller's read-only account. A host NetBox no longer has: its metrics no
# longer served, its session logged out. NetBox down: the hosts it last listed are read on, its read is tried again
@activity.defn(name="inventory")
def read_inventory() -> list:
    try:
        servers = poller.load_servers()
    except SystemExit as e:
        if not inventory_read:
            raise ApplicationError(str(e)) from None
        log.warning("NetBox not read (%s): the %d hosts it last listed are read on", e, len(inventory_read))
        return inventory_read
    for host in SERVED.keep({s["host"] for s in servers}):
        READER.forget(host)
    inventory_read[:], SERVED.inventory_at = servers, time.time()
    return servers


inventory_read = []  # NetBox's last list of the site's hosts


# One host read whole, over its kept session: its metrics served, its crawl as its snapshot file (the one before it kept
# for make diff), its new log entries to Loki. Its summary only goes back: a crawl is up to megabytes, which Temporal
# would keep in its history
@activity.defn
def collect_host(server: dict) -> dict:
    with heartbeat():
        samples, found, seconds, stopped = READER.read(server)
    SERVED.put(server["host"], samples)
    if found is not None:
        poller.save_snapshot(server, found, seconds, stopped)
    return {"host": server["host"], "resources": len(found or {}), "seconds": seconds, "stopped": stopped}


# The views from the snapshots, each as JSON and HTML in <site>/reports/. The views written
@activity.defn
def write_views() -> list:
    reports = SITE / "reports"
    reports.mkdir(exist_ok=True)
    for name, (view, _) in poller.VIEWS.items():
        args = SimpleNamespace(command=name, json=str(reports / f"{name}.json"), html=str(reports / f"{name}.html"),
                               svg=None, model=None)
        with fatal():  # no snapshot at all: no host could be read
            show(view(args), args, Console(record=True, file=io.StringIO(), width=200))
    return list(poller.VIEWS)


# ---- The plan and the dry run: a standalone activity in the collect worker, read-only ----

# rollout.py's plan, in the site's collect worker: every host read live and pre-flighted, the waves and, for a
# component, the dry run, what each host would get; nothing written to a BMC. Its view into <site>/reports/: plan.txt,
# the terminal's at the asker's width (200 unless given), colours included, plan.json and plan.html. options: the plan's
# options, any left out as make plan has them, so the CLI can start it with {} or {"component": "Manager (BMC)"}.
# Its summary line and the files' repository paths
@activity.defn
def plan_view(options: dict) -> dict:
    args = SimpleNamespace(**{k: options.get(k, v) for k, v in PLAN.items()})
    with fatal():  # no host, no NetBox, a policy it can't read
        renderables = rollout.plan(args)
    reports = SITE / "reports"
    reports.mkdir(exist_ok=True)
    console = Console(record=True, file=io.StringIO(), width=options.get("width", 200), force_terminal=True)
    show(renderables, SimpleNamespace(command="plan", json=str(reports / "plan.json"), html=str(reports / "plan.html"),
                                      svg=None), console)
    (reports / "plan.txt").write_text(console.export_text(styles=True, clear=False))
    summary = next((r.plain.split("\n")[0] for r in renderables if isinstance(r, Text)), "")
    return {"summary": summary, "files": [os.path.relpath(reports / f"plan.{kind}", REPO)
                                          for kind in ("txt", "json", "html")]}


# ---- Around the pipelines: the locks a person gives back and the EventService subscriptions (the rollout worker's,
# standalone or scheduled) ----

# A plan's options, as make plan has them: any a start leaves out
PLAN = {"component": None, "hosts": None, "baseline": os.path.relpath(BASELINE, REPO),
        "images": os.path.relpath(IMAGES, REPO), "allow_downgrade": False, "accept_no_rollback": False,
        "canary_per_model": None, "waves": None, "max_per_rack": None, "failure_rate": None}


# A person checked the hosts a pipeline left for them: each one's lock given back, whichever pipeline held it, and an
# event of who did, in one transaction, so the record says who released what. Not a host whose pipeline still runs and
# hasn't left it for a person (needs_attention): that pipeline may be updating it, or about to, and a second one would
# take it. A standalone activity on the rollout worker, the state database's writer. (host, what was done) per host
@activity.defn
async def unlock_hosts(hosts: list, actor: str) -> list:
    held = await asyncio.to_thread(lock_holders, hosts)
    live = [p for p in held if await runs(p)]
    # a host's own update (HostUpdate, its ID <host>@<queue>), which outlives a pipeline that ended halfway
    updating = [h for h in hosts if await runs(f"{h}@{QUEUE}")]
    return await asyncio.to_thread(release_locks, hosts, actor, live, updating)


# The pipelines holding the hosts' locks
def lock_holders(hosts) -> set:
    with rollout.connect() as db:
        return {p for p, in db.execute("SELECT pipeline FROM host_locks WHERE host = ANY(%s)", (hosts,))}


# Whether a pipeline's workflow still runs, as Temporal says: one it no longer has doesn't
async def runs(pipeline) -> bool:
    try:
        return (await activity.client().get_workflow_handle(pipeline).describe()).status == \
            WorkflowExecutionStatus.RUNNING
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:
            raise
        return False


# Each host's lock given back, but not one whose update still runs (updating), nor one held by a pipeline in live that
# hasn't left the host for a person; the release events in the same transaction
def release_locks(hosts, actor, live, updating) -> list:
    rows, released = [], []
    with rollout.connect() as db, db.transaction():
        for host in hosts:
            held = db.execute("SELECT pipeline, stage FROM host_locks WHERE host = %s", (host,)).fetchone()
            if not held:
                rows.append((host, "no lock"))
                continue
            pipeline, stage = held
            left = db.execute("SELECT state FROM events WHERE pipeline = %s AND host = %s AND step = 'done' "
                              "ORDER BY id DESC LIMIT 1", (pipeline, host)).fetchone()
            if host in updating:
                rows.append((host, f"kept: its update {host}@{QUEUE} still runs; wait for it to end"))
                continue
            if pipeline in live and left != ("needs_attention",):
                rows.append((host, f"kept: {pipeline} still runs on it; make cancel, or wait for it to end"))
                continue
            db.execute("DELETE FROM host_locks WHERE host = %s AND pipeline = %s", (host, pipeline))
            released.append({**rollout.event(host, "unlock", "released", actor=actor), "pipeline": pipeline,
                             "stage": stage})
            rows.append((host, f"released from {pipeline}"))
        rollout.insert(db, released)
    for e in released:
        rollout.push_event(e, {})
    return rows


# Each writable host's EventService subscribed to receiver, or ours removed: rollout.py's subscribe, on the rollout
# worker, which has the receiver's credentials (site/.events.env). (host, what was done, the subscription) per host
@activity.defn
def subscribe_hosts(receiver: str, remove: bool) -> list:
    with fatal():  # no receiver's credentials, no NetBox
        return rollout.subscribe(receiver, remove)


# ---- The firmware's way in: the ingest worker's, on the control plane ----

INGEST = REPO / "control" / "ingest"


# A step of the ingest, its script run in the repository: its output to the worker's log, and its lines; it failed:
# ApplicationError, with how it ended. The workflow says whether it's tried again
def ingest_step(*command, out=None) -> list[str]:
    done = subprocess.run(command, cwd=REPO, stdout=out or subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines = ((done.stdout or "") + done.stderr).splitlines()
    for line in lines:
        log.info("ingest: %s", line)
    if done.returncode:
        raise ApplicationError(f"{os.path.basename(command[0])} failed: {done.stderr.strip()[-500:]}")
    return lines


# The vendor's two newest builds, downloaded into control/ingest/staging/: download-fw-package.sh
@activity.defn
def download_packages() -> None:
    ingest_step(str(INGEST / "download-fw-package.sh"))


# Each download checked in the sandbox, no network, its signatures against the pinned key: verify-fw-package.sh. The
# lines of what passed, "<package> <sha256> <version>", into staging/verified, which the promotion reads. The
# sandbox's image is make control-up's, built on the host: the worker has no builder
@activity.defn
def verify_packages() -> list:
    verified = INGEST / "staging" / "verified"
    with verified.open("w") as out:
        ingest_step("docker", "compose", "-f", "control/docker-compose.yaml", "run", "--rm", "-T", "sandbox", out=out)
    return verified.read_text().splitlines()


# What passed, promoted into the store and the lab's catalog written, once a person approved:
# promote-store-fw-package.sh. Its last line: the builds the lab boots and its baseline approves
@activity.defn
def promote_packages() -> str:
    return ingest_step(str(INGEST / "promote-store-fw-package.sh"), "control/ingest/staging/verified")[-1]


# Each worker's activities, by its mode (worker.py)
BY_WORKER = {
    "rollout": [plan_stage, begin_stage, host_preflight, host_drain, host_update, host_reset, host_wait,
                host_post_check, host_done, soak_check, record, end_stage, report, unlock_hosts, subscribe_hosts],
    "read": [read_inventory, collect_host, write_views, plan_view],
    "ingest": [download_packages, verify_packages, promote_packages]}
