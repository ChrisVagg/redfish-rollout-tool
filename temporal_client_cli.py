#!/usr/bin/env python3
"""The commands: a Temporal client (control/temporal/temporal.toml) that starts the workflows (workflows.py) and standalone activities
(activities.py), sends a person's approval or cancel, and follows a run until it waits for a person or ends. The
workers (worker.py) do the work; make runs these.

  start COMPONENT [plan options] [--fault [HOST=]KIND]... [--reset-timeout S]
              A pipeline, a Rollout workflow on site-<site>: the plan in the site's rollout worker, pre-flight on a
              live read of every host, the waves, saved in the state database. Then it waits for a person to approve
              the canary.
  plan [COMPONENT] [plan options]
              The plan and, for a component, the dry run, in the site's collect worker, read-only: a standalone
              activity, plan_view. Every host read live and pre-flighted, the waves, what each host would get; its
              view into <site>/reports/plan.txt (printed), plan.json and plan.html. Nothing is written to a BMC.
  approve [--pipeline NAME]
              A Workflow Update: the stage that waits starts, the canary, then, once the canary's gate passed, the
              waves. --pipeline ingest approves the ingest's promotion.
  cancel [--pipeline NAME]
              A signal: no wave starts after the one under way, which finishes; no host is left mid-flash.
  report [--pipeline NAME] [--details | --host HOST] [--save FILE]
              A pipeline's report from the state database: the verdict and, when it halted, why; what needs a person;
              every host by wave with its gate; --save writes it as JSON (rollout-report/2) for services.
  unlock HOST...
              A person checked hosts a pipeline left for them: their locks given back, with an event of who did.
  subscribe --receiver URL [--remove]
              Each writable host's EventService subscribed to the site's event receiver, now and every hour after
              (the schedule subscribe-<site>); --remove deletes ours and the schedule.
  ingest [--approve]
              An Ingest workflow: the vendor's newest packages downloaded, checked in the sandbox, then a person's
              approval (approve --pipeline ingest, or --approve now), then promoted into the store and the lab's
              catalog written.

start and approve follow the pipeline until it waits for a person or ends, then print its report. NAME is the site's
newest pipeline that runs unless given. Temporal keeps where each pipeline is, its stage, its soak timer, who approved,
a cancel: a pipeline outlives a restart of its worker or of Temporal. A host's steps are rollout.py's run_host, one
activity each and never retried, as a push or a reset isn't re-sent blindly: a host whose worker was lost mid-update
ends needs_attention, for a person to check its BMC. Each stage holds its hosts' locks; the plan, every event and the
locks are in the state database, the events in Loki too."""
import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone

from temporalio.client import (Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec,
                               ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, WorkflowExecutionStatus,
                               WorkflowFailureError, WorkflowUpdateFailedError)
from temporalio.common import RetryPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError

import rollout
from activities import PLAN, plan_view, subscribe_hosts, unlock_hosts
from constants import INGEST_QUEUE, QUEUE, READ_QUEUE, REPO, REPORT_SCHEMA, SITE
from helpers import block, output_options, setup_logging, show
from worker import connect, upsert_schedule
from workflows import Ingest, Rollout, Subscribe

log = logging.getLogger("redfish")


# Whether a pipeline's workflow still runs, as Temporal says; None when it can't say (no such workflow, no Temporal)
def alive(pipeline) -> bool | None:
    async def status():
        client = await asyncio.wait_for(connect(), 5)
        return (await client.get_workflow_handle(pipeline).describe(rpc_timeout=timedelta(seconds=5))).status
    try:
        return asyncio.run(status()) == WorkflowExecutionStatus.RUNNING
    except Exception:
        return None


# Now, as a name's suffix: 20261130T101500Z
def now() -> str:
    return f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"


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
        log.info("%s ended: %s", handle.id, json.dumps(await handle.result(), default=str))
    except WorkflowFailureError as e:
        return str(e.cause or e)
    return None


# Each writable host's EventService subscribed now, then again every hour on the schedule subscribe-<site>, which the
# rollout worker runs: a BMC whose update or reset lost its subscription gets it back. --remove: ours deleted, the
# schedule too
async def subscribe(client, args) -> list:
    name = f"subscribe-{SITE.name}"
    rows = await client.execute_activity(subscribe_hosts, args=[args.receiver, args.remove], id=f"{name}-now",
                                         task_queue=QUEUE, schedule_to_start_timeout=timedelta(minutes=1),
                                         start_to_close_timeout=timedelta(minutes=10))
    handle = client.get_schedule_handle(name)
    if args.remove:
        with contextlib.suppress(RPCError):  # none
            await handle.delete()
        return rows
    schedule = Schedule(action=ScheduleActionStartWorkflow(Subscribe.run, args.receiver, id=name, task_queue=QUEUE),
                        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(hours=1))]),
                        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP))
    await upsert_schedule(client, name, schedule)
    return rows


# A plan's options from the command line, PLAN's keys; its files as the worker finds them: relative to the repository,
# which it has at its own path
def plan_args(args) -> dict:
    return {k: os.path.relpath(getattr(args, k), REPO) if k in ("baseline", "images") else getattr(args, k) for k in PLAN}


async def command(args) -> tuple[str, str | None]:
    client = await connect()
    if args.command in ("unlock", "subscribe"):  # standalone activities on the rollout worker, which writes
        try:
            if args.command == "subscribe":
                rows, title, columns = (await subscribe(client, args), f"EventService subscriptions to "
                                        f"{args.receiver}", ("Host", "Done", "Subscription"))
            else:
                rows, title, columns = (await client.execute_activity(
                    unlock_hosts, args=[args.hosts, rollout.actor()], id=f"unlock-{SITE.name}-{now()}",
                    task_queue=QUEUE, schedule_to_start_timeout=timedelta(minutes=1),
                    start_to_close_timeout=timedelta(minutes=1)), "Locks given back", ("Host", "Its lock"))
        except Exception as e:  # its own failure, or no rollout worker took it within a minute
            return args.command, f"{getattr(e, 'cause', None) or e}; on the site's rollout worker (make site-up)"
        show([block(title, columns, rows)], args)
        return args.command, None
    if args.command == "ingest":  # one at a time: its staging folder is the ingest's
        start = {"approved_by": rollout.actor()} if args.approve else {}
        try:
            handle = await client.start_workflow(Ingest.run, start, id="ingest", task_queue=INGEST_QUEUE)
        except WorkflowAlreadyStartedError:
            raise SystemExit("an ingest runs already: make approve PIPELINE=ingest, once its packages were "
                             "checked") from None
        log.info("ingest started: download, the sandbox's check, then an approval before the promotion%s",
                 f", given by {start['approved_by']}" if args.approve else " (make approve PIPELINE=ingest)")
        return "ingest", await follow(handle)
    if args.command == "plan":  # a standalone activity: no workflow around it
        options = {**plan_args(args), "width": shutil.get_terminal_size((200, 50)).columns}
        name = f"plan-{SITE.name}-{now()}"
        handle = await client.start_activity(plan_view, options, id=name, task_queue=READ_QUEUE,
                                             start_to_close_timeout=timedelta(minutes=30),
                                             retry_policy=RetryPolicy(maximum_attempts=2))  # reads only
        log.info("%s started: in the site's collect worker (make site-up)", name)
        try:
            await handle.result()
        except Exception as e:
            return name, str(getattr(e, "cause", None) or e)
        return name, None
    if args.command == "start":
        plan = plan_args(args)
        name = args.pipeline or f"pipeline-{now()}"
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
    s = commands.add_parser("start", parents=[output_options(), rollout.plan_options()],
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
        c = commands.add_parser(name, parents=[output_options()], help=what)
        c.add_argument("--pipeline", metavar="NAME", help="the pipeline [the site's newest that runs]")
    pl = commands.add_parser("plan", parents=[rollout.plan_options()],
                             help="the plan and the dry run, in the site's collect worker, read-only")
    pl.add_argument("component", nargs="?", help='a row name of the firmware view and baseline.yaml, e.g. "Manager '
                                                 '(BMC)", or SoftwareId:<id>; without one, a report per host')
    u = commands.add_parser("unlock", parents=[output_options()],
                            help="give back the locks of hosts a person checked, whichever pipeline held them")
    u.add_argument("hosts", nargs="+", metavar="HOST")
    sub = commands.add_parser("subscribe", parents=[output_options()],
                              help="each writable host's EventService to the receiver, now and every hour")
    sub.add_argument("--receiver", required=True, help="the site's event receiver, e.g. http://172.19.0.1:8088")
    sub.add_argument("--remove", action="store_true", help="delete our subscriptions and the schedule instead")
    i = commands.add_parser("ingest", help="download the vendor's newest packages, check them in the sandbox, "
                                           "then wait for an approval to promote them")
    i.add_argument("--approve", action="store_true", help="approved already: promote what passed the check")
    rp = commands.add_parser("report", parents=[output_options()],
                             help="a pipeline's report, from the state database [the site's newest pipeline]")
    rp.add_argument("--pipeline", metavar="NAME", help="the pipeline, pipeline-<time> [the newest]")
    rp.add_argument("--save", metavar="FILE", help=f"also write the report as JSON ({REPORT_SCHEMA}), for services")
    rp.add_argument("--details", action="store_true", help="every host's steps, with their evidence")
    rp.add_argument("--host", help="one host's steps only")
    args = p.parse_args()
    setup_logging()
    if args.command == "report":  # the state database's record; Temporal asked whether the workflow still runs
        return show(rollout.report(args, alive), args)
    name, failed = asyncio.run(command(args))
    if failed or args.command in ("cancel", "unlock", "subscribe", "ingest") or name == "ingest":
        sys.exit(f"{name} failed: {failed}" if failed else 0)
    if args.command == "plan":
        return print((SITE / "reports" / "plan.txt").read_text(), end="")
    with rollout.state_db() as db:
        plan, events = rollout.pipeline_of(db, name)
    doc = rollout.pipeline_report(plan, events, name, alive(name))
    show(rollout.render(doc), args)
    sys.exit(0 if doc["result"] in ("passed", "awaiting approval", "running", "nothing to do") else 1)


if __name__ == "__main__":
    main()
