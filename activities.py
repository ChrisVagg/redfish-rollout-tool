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
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from types import SimpleNamespace

from rich.console import Console
from rich.text import Text
from temporalio import activity
from temporalio.exceptions import ApplicationError

import poller
import rollout
from constants import BASELINE, IMAGES, NEXT_STEP, QUEUE, REPO, RETRY_AFTER, SITE
from helpers import load, show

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
    if changed := rollout.changed_inputs(plan):
        why = f"changed since the plan was approved: {', '.join(changed)}"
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


# Steps 2 to 6 on one host, read and pre-flighted again first: rollout.run_host. While it runs, the worker's
# rollout_host_updating{host} is 1, so the fleet dashboard tells a BMC resetting for its update from one down. Never
# cut: a cancel of its workflow doesn't stop it
@activity.defn(no_thread_cancel_exception=True)
def update_host(pipeline: str, stage: str, wave: str, host: str, start: dict) -> dict:
    ctx, (rec, saving) = context(pipeline), recorder(pipeline, stage, wave)
    policy = {**ctx["policy"], "faults": dict(start["faults"]), "reset_timeout": start["reset_timeout"]}
    updating = activity.metric_meter().create_gauge(
        "rollout_host_updating", "1 while a host's update steps run").with_additional_attributes({"host": host})
    updating.set(1)
    try:
        with heartbeat():
            o = rollout.run_host(ctx["plan"]["servers"][host], ctx["plan"]["component"], ctx["baselines"], policy, rec)
            flush(saving)
    finally:
        updating.set(0)
    return {k: o.get(k) for k in ("host", "state", "from", "now", "detail", "target", "before")}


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


# ---- Around the pipelines: the drift (the collect worker's), the locks a person gives back and the EventService
# subscriptions (the rollout worker's, standalone or scheduled) ----

# A plan's options, as make plan has them: any a start leaves out
PLAN = {"component": None, "hosts": None, "baseline": os.path.relpath(BASELINE, REPO),
        "images": os.path.relpath(IMAGES, REPO), "allow_downgrade": False, "accept_no_rollback": False,
        "canary_per_model": None, "waves": None, "max_per_rack": None, "failure_rate": None}
# The plan options of the pipeline a collect starts when firmware drifted from its baseline, JSON: the lab's
# {"allow_downgrade": true}. Unset, as on prod, which is only read: the collect starts none
DRIFT_PIPELINES = os.environ.get("DRIFT_PIPELINES")


# After a collect, from its snapshots: the pipeline for the first component some hosts don't run the baseline of, the
# BMC before the BIOS, on those hosts. It plans and waits for a person's approval as any pipeline does. None when the
# site starts none, nothing drifted, or a pipeline of the site runs or started in the last day: a drift a person left
# unapproved, or one a pipeline couldn't fix, isn't started again every collect. {"queue", "start"} for the workflow
@activity.defn
async def drift_pipeline() -> dict | None:
    if not DRIFT_PIPELINES:
        return None
    behind = await asyncio.to_thread(lambda: rollout.drift(load(), rollout.load_catalog(BASELINE)))
    if not behind:
        return None
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    async for w in activity.client().list_workflows(
            f"WorkflowType = 'Rollout' AND TaskQueue = '{QUEUE}' AND "
            f"(ExecutionStatus = 'Running' OR StartTime > '{since}')"):
        log.info("drift: %s behind, but %s started %s: none started", ", ".join(behind), w.id, w.start_time)
        return None
    component, hosts = next(iter(behind.items()))
    log.info("drift: %s behind on %s: a pipeline for it", component, ", ".join(hosts))
    return {"queue": QUEUE, "start": {"plan": {**PLAN, **json.loads(DRIFT_PIPELINES), "component": component,
                                               "hosts": hosts},
                                      "faults": [], "reset_timeout": 900, "actor": f"collect-{SITE.name}",
                                      "scenario": "drift"}}


# A person checked the hosts a pipeline left for them: each one's lock given back, whichever pipeline held it, and an
# event of who did, in one transaction, so the record says who released what. A standalone activity on the rollout
# worker, the state database's writer. (host, the pipeline whose lock it was, or "no lock") per host
@activity.defn
def unlock_hosts(hosts: list, actor: str) -> list:
    rows, released = [], []
    with rollout.connect() as db, db.transaction():
        for host in hosts:
            held = db.execute("DELETE FROM host_locks WHERE host = %s RETURNING pipeline, stage", (host,)).fetchone()
            if held:
                released.append({**rollout.event(host, "unlock", "released", actor=actor), "pipeline": held[0],
                                 "stage": held[1]})
            rows.append((host, held[0] if held else "no lock"))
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
    "rollout": [plan_stage, begin_stage, update_host, soak_check, record, end_stage, report, unlock_hosts,
                subscribe_hosts],
    "read": [read_inventory, collect_host, write_views, plan_view, drift_pipeline],
    "ingest": [download_packages, verify_packages, promote_packages]}
