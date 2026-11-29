#!/usr/bin/env python3
"""The rollout pipeline, one Temporal workflow per pipeline (workflow.py): plan → approval → canary → approval → waves
→ report. Here: its activities, the site's worker that runs them and the workflow, and the commands.

  start COMPONENT [plan options] [--fault [HOST=]KIND]... [--reset-timeout S]
              The plan, in the site's worker: pre-flight on a live read of every host, the waves, saved in the state
              database. Then the pipeline waits for a person to approve the canary.
  approve [--pipeline NAME]
              Start the stage that waits for it: the canary, then, once the canary's gate passed, the waves.
  cancel [--pipeline NAME]
              No wave starts after the one under way, which finishes: no host is left mid-flash.
  worker      The site's worker, the rollout-worker service of site/docker-compose.yaml: it runs the workflows and the
              activities of the site's task queue, site-<site>, and is the only one of them that reaches its BMCs.

start and approve follow the pipeline until it waits for a person or ends, then print its report (rollout.py report).
NAME is the site's newest pipeline that runs unless given. Temporal (TEMPORAL, the control plane's) keeps where each
pipeline is, its stage, its soak timer, who approved, a cancel: a pipeline outlives a restart of its worker or of
Temporal. A host's steps are rollout.py's run_host, one activity each and never retried, as a push or a reset isn't
re-sent blindly: a host whose worker was lost mid-update ends needs_attention, for a person to check its BMC. Each
stage holds its hosts' locks; the plan, every event and the locks are in the state database, the events in Loki too."""
import argparse
import asyncio
import contextvars
import json
import logging
import os
import signal
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from types import SimpleNamespace

from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError, WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig
from temporalio.worker import Worker

import rollout
from constants import NEXT_STEP, REPO, RETRY_AFTER, SITE, TEMPORAL
from workflow import Rollout

log = logging.getLogger("redfish")
NAMESPACE = "rollout"  # make control-up makes it, keeping a closed workflow's history 30 days
QUEUE = f"site-{SITE.name}"  # the site's task queue: only its worker reaches its BMCs
ACTIVITIES = 100  # hosts one worker updates at once, every pipeline of the site together


# ---- Activities: run by the site's worker, with rollout.py's functions; the workflow calls each by its name ----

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


# A pipeline's plan and what its stages take from it, read once per worker: the plan is never changed
@lru_cache(maxsize=16)
def context(pipeline) -> dict:
    with rollout.connect() as db:
        plan = db.execute("SELECT plan FROM plans WHERE pipeline = %s", (pipeline,)).fetchone()[0]
    r = plan["rollout"]
    return {"plan": plan, "baselines": rollout.load_baseline(plan["baseline"]),
            "policy": {"allow_downgrade": plan["allow_downgrade"], "accept_no_rollback": plan["accept_no_rollback"],
                       "images": rollout.load_images(plan["images"]), "drain": r["drain"], "undrain": r["undrain"],
                       "identities": {h: v.get("identity") for h, v in plan["verdicts"].items()}}}


# The hosts of a plan's stage, the canary or the waves after it
def stage_hosts(plan, stage) -> list[str]:
    return [h for name, hosts in plan["waves"].items() if (name == "canary") == (stage == "canary") for h in hosts]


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
    try:
        step = rollout.prepare(args)
    except SystemExit as e:  # no host, no NetBox, a policy it can't read: the pipeline stops
        raise ApplicationError(str(e), non_retryable=True) from None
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
    try:
        servers = rollout.load_servers()
    except SystemExit as e:
        raise ApplicationError(str(e), non_retryable=True) from None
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
                             waves={n: h for n, h in plan["waves"].items() if (n == "canary") == (stage == "canary")},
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


# ---- The worker and the commands ----

# The site's worker: its workflows and activities until SIGTERM (docker stop), then the hosts under way finish first,
# for up to an hour (the service's stop_grace_period)
async def work() -> None:
    metrics = os.environ.get("WORKER_METRICS", "127.0.0.1:9301")
    runtime = Runtime(telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=metrics)))
    client = await Client.connect(TEMPORAL, namespace=NAMESPACE, runtime=runtime)
    stopping = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopping.set)
    with ThreadPoolExecutor(ACTIVITIES) as pool:
        async with Worker(client, task_queue=QUEUE, workflows=[Rollout],
                          activities=[plan_stage, begin_stage, update_host, soak_check, record, end_stage, report],
                          activity_executor=pool, max_concurrent_activities=ACTIVITIES,
                          graceful_shutdown_timeout=timedelta(hours=1)):
            log.info("worker of %s on %s, namespace %s, task queue %s; metrics on %s", SITE.name, TEMPORAL, NAMESPACE,
                     QUEUE, metrics)
            await stopping.wait()
            log.info("stopping: the hosts under way finish first")


# Whether a pipeline's workflow still runs, as Temporal says; None when it can't say (no such workflow, no Temporal)
def alive(pipeline) -> bool | None:
    async def status():
        client = await asyncio.wait_for(Client.connect(TEMPORAL, namespace=NAMESPACE), 5)
        return (await client.get_workflow_handle(pipeline).describe(rpc_timeout=timedelta(seconds=5))).status
    try:
        return asyncio.run(status()) == WorkflowExecutionStatus.RUNNING
    except Exception:
        return None


# The pipeline named, else the site's newest that runs
async def handle_of(client, name):
    if name:
        return client.get_workflow_handle(name)
    running = [(w.start_time, w.id) async for w in client.list_workflows(
        f"WorkflowType = 'Rollout' AND TaskQueue = '{QUEUE}' AND ExecutionStatus = 'Running'")]
    if not running:
        raise SystemExit(f"no pipeline of {SITE.name} runs")
    return client.get_workflow_handle(max(running)[1])


# Follow a pipeline until it waits for a person or ends, its status as it changes. Why it failed, if it did
async def follow(handle) -> str | None:
    shown = None
    while (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
        try:
            state = await handle.query(Rollout.state, rpc_timeout=timedelta(seconds=10))
        except Exception as e:  # no worker answers its query
            state = {"status": f"no worker answers ({type(e).__name__}): make site-up starts the site's",
                     "waiting": None}
        if state["status"] != shown:
            log.info("%s: %s", handle.id, state["status"])
            shown = state["status"]
        if state["waiting"]:
            return None
        await asyncio.sleep(3)
    try:
        await handle.result()
    except WorkflowFailureError as e:
        return str(e.cause or e)
    return None


async def command(args) -> tuple[str, str | None]:
    client = await Client.connect(TEMPORAL, namespace=NAMESPACE)
    if args.command == "start":
        plan = {k: getattr(args, k) for k in ("component", "hosts", "canary_per_model", "waves", "max_per_rack",
                                               "failure_rate", "allow_downgrade", "accept_no_rollback")}
        # the files as the worker finds them: relative to the repository, which it has at its own path
        plan.update({k: os.path.relpath(getattr(args, k), REPO) for k in ("baseline", "images")})
        name = args.pipeline or f"pipeline-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        handle = await client.start_workflow(Rollout.run, {
            "plan": plan, "faults": args.fault, "reset_timeout": args.reset_timeout, "actor": rollout.actor(),
            "scenario": args.scenario}, id=name, task_queue=QUEUE)
        log.info("%s started: the plan, then an approval before each stage (make approve)", name)
        return name, await follow(handle)
    handle = await handle_of(client, args.pipeline)
    if args.command == "cancel":
        await handle.signal(Rollout.stop, rollout.actor())
        log.info("cancel requested: %s stops before its next wave; the one under way finishes", handle.id)
        return handle.id, None
    try:
        log.info("%s: %s", handle.id, await handle.execute_update(Rollout.approve, rollout.actor()))
    except WorkflowUpdateFailedError as e:
        raise SystemExit(f"{handle.id}: not approved: {getattr(e.cause, 'message', None) or e}") from None
    return handle.id, await follow(handle)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = p.add_subparsers(dest="command", required=True, metavar="command")
    s = commands.add_parser("start", parents=[rollout.output_options(), rollout.plan_options()],
                            help="plan a pipeline in the site's worker, then wait for the canary's approval")
    s.add_argument("component", help='a row name of the firmware view and baseline.yaml, e.g. "Manager (BMC)"')
    s.add_argument("--fault", action="append", type=rollout.fault_spec, default=[], metavar="[HOST=]KIND",
                   help="lab testing: inject a fault into a host's update (every host's without HOST=); may repeat. "
                        + "; ".join(f"{kind}: {what}" for kind, what in rollout.FAULTS.items()))
    s.add_argument("--reset-timeout", type=int, default=900, help="seconds for a reset to come back [900]")
    s.add_argument("--pipeline", metavar="NAME", help="its name [pipeline-<UTC time>]")
    s.add_argument("--scenario", default="none", help="lab testing: the scenario it runs, for the dashboard")
    for name, what in (("approve", "start the stage that waits for an approval"),
                       ("cancel", "start no wave after the one under way")):
        c = commands.add_parser(name, parents=[rollout.output_options()], help=what)
        c.add_argument("--pipeline", metavar="NAME", help="the pipeline [the site's newest that runs]")
    commands.add_parser("worker", help="run the site's workflows and activities")
    args = p.parse_args()
    rollout.setup_logging()
    if args.command == "worker":
        return asyncio.run(work())
    name, failed = asyncio.run(command(args))
    if failed or args.command == "cancel":
        sys.exit(f"{name} failed: {failed}" if failed else 0)
    with rollout.state_db() as db:
        plan, events = rollout.pipeline_of(db, name)
    doc = rollout.pipeline_report(plan, events, name, alive(name))
    rollout.show(rollout.render(doc), args)
    sys.exit(0 if doc["result"] in ("passed", "awaiting approval", "running", "nothing to do") else 1)


if __name__ == "__main__":
    main()
