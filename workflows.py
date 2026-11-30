"""The workflows (4): Rollout, one per pipeline (plan → approval → canary → approval → waves → report); Collect,
scheduled polling metrics using redfish standard to retrieve metrics for the hosts, which starts a pipeline when
firmware drifted from the baseline; Subscribe, scheduled EventService subscriptions; Ingest, the firmware's way in
(download → check → approval → promote)."""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():  # the sandbox takes these as they are
    import rollout
    from constants import FAILED_STATES, NEXT_STEP, RETRY_AFTER, SCHEDULER_TIMEOUT, TASK_TIMEOUT

ONCE = RetryPolicy(maximum_attempts=1)  # a step that writes to a BMC or plans: never re-run blindly
DATABASE = RetryPolicy(maximum_interval=timedelta(seconds=RETRY_AFTER))  # the state database: until it answers
HEARTBEAT = timedelta(minutes=1)  # a host's activity without a heartbeat this long: its worker was lost


@workflow.defn
class Rollout:
    def __init__(self) -> None:
        self.status, self.waiting, self.approved, self.cancel = "planning", None, {}, None

    # Where the pipeline is, and the stage that waits for an approval, if one does
    @workflow.query
    def state(self) -> dict:
        return {"status": self.status, "waiting": self.waiting}

    # make approve: the stage that waits starts. Who approved is a claim: Temporal lets any client send it until
    # production adds an authorizer
    @workflow.update
    def approve(self, actor: str) -> str:
        self.approved[self.waiting] = actor
        return f"the {self.waiting} approved by {actor}"

    @approve.validator
    def approvable(self, actor: str) -> None:
        if not self.waiting:
            raise ValueError(f"nothing waits for an approval: {self.status}")

    # make cancel: no wave starts after the one under way, nor a soak's check; the stage gives its locks back
    @workflow.signal
    def stop(self, actor: str) -> None:
        self.cancel = self.cancel or f"by {actor} at {workflow.now().isoformat(timespec='seconds')}"

    # An event of the pipeline's own to the state database
    async def record(self, stage, step, state, **detail) -> None:
        event = {"at": workflow.now().isoformat(timespec="seconds"), "host": "-", "step": step, "state": state,
                 "pipeline": workflow.info().workflow_id, "stage": stage, **detail}
        await workflow.execute_activity("record", event, start_to_close_timeout=timedelta(minutes=1),
                                        retry_policy=DATABASE)

    # A wave: its hosts max_parallel at once, an activity each. Once its gate halts whatever the hosts still running or
    # waiting do (counted as passed), no more are started; the started ones finish. Each host's outcome
    async def wave(self, stage, name, hosts, policy, start) -> list[dict]:
        pipeline, queue, running, done = workflow.info().workflow_id, list(hosts), {}, []
        timeout = timedelta(seconds=2 * SCHEDULER_TIMEOUT + 4 * (TASK_TIMEOUT + start["reset_timeout"]))

        # lambda: the wave's gate halts already, every host not ended counted as passed
        halts = lambda: rollout.gate(name, [o["state"] for o in done] + ["updated"] * (len(hosts) - len(done)), 0,
                                     policy)["halted"]
        while queue or running:
            while queue and len(running) < (policy["max_parallel"] or len(hosts)) and not halts():
                host = queue.pop(0)
                running[workflow.start_activity("update_host", args=[pipeline, stage, name, host, start],
                                                start_to_close_timeout=timeout, heartbeat_timeout=HEARTBEAT,
                                                retry_policy=ONCE)] = host
            if not running:
                break
            ended, _ = await workflow.wait(list(running), return_when=asyncio.FIRST_COMPLETED)
            for task in ended:
                host = running.pop(task)
                try:
                    done.append(task.result())
                except ActivityError as e:  # its worker was lost (killed, restarted): what the BMC did is unknown
                    why = f"its worker was lost during the update ({e.cause or e}): check the BMC before anything else"
                    await self.record(stage, "done", "needs_attention", host=host, wave=name, detail=why,
                                      next=NEXT_STEP["needs_attention"])
                    done.append({"host": host, "state": "needs_attention", "detail": why})
        return done

    # A stage, wave by wave, each followed by its soak (a timer, then a check of its updated hosts) and its gate. Every
    # outcome, and why it stopped (a gate halted, a cancel) or None
    async def stage(self, stage, waves, last, policy, start) -> tuple[list[dict], str | None]:
        outcomes = []
        for name, hosts in waves.items():
            if self.cancel:
                halted = f"cancelled before {name}, {self.cancel}"
                await self.record(stage, "run", "cancelled", wave=name, detail=halted)
                return outcomes, halted
            self.status = f"{stage}: {name}, {len(hosts)} hosts"
            done, soured = await self.wave(stage, name, hosts, policy, start), []
            updated = [o for o in done if o["state"] == "updated"]
            if policy["soak"] and name != last and updated and not any(o["state"] in FAILED_STATES for o in done):
                self.status = f"{stage}: {name}'s soak, {policy['soak']}s"
                try:
                    await workflow.wait_condition(lambda: self.cancel is not None,
                                                  timeout=timedelta(seconds=policy["soak"]))
                except asyncio.TimeoutError:  # the soak ran its length, no cancel: check its hosts again
                    soured = await workflow.execute_activity(
                        "soak_check", args=[workflow.info().workflow_id, stage, name, updated, policy["soak"]],
                        start_to_close_timeout=timedelta(hours=1), heartbeat_timeout=HEARTBEAT,
                        retry_policy=RetryPolicy(maximum_attempts=3))  # reads only
            for o in done:
                o["state"] = "needs_attention" if o["host"] in soured else o["state"]
            outcomes += done
            g = rollout.gate(name, [o["state"] for o in done], len(soured), policy)
            await self.record(stage, "gate", "halted" if g["halted"] else "passed", wave=name, failed=g["failed"],
                              tried=g["tried"], limit=policy["failure_rate"], strict=g["strict"],
                              soak_failed=len(soured))
            if g["halted"]:
                return outcomes, f"halted after {'the ' * (name == 'canary')}{name}: {g['failed']} of {g['tried']} " \
                                 "hosts failed"
        return outcomes, None

    @workflow.run
    async def run(self, start: dict) -> dict:
        pipeline = workflow.info().workflow_id
        plan = await workflow.execute_activity("plan_stage", args=[pipeline, start],
                                               start_to_close_timeout=timedelta(hours=1), retry_policy=ONCE)
        policy, waves = plan["rollout"], plan["waves"]
        for stage in ("canary", "waves"):
            mine = rollout.stage_waves(waves, stage)
            if not mine:
                continue
            self.status, self.waiting = f"awaiting approval of the {stage}", stage
            await self.record(stage, "approval", "waiting", wave=next(iter(mine)))
            await workflow.wait_condition(lambda: stage in self.approved or self.cancel is not None)
            self.status, self.waiting = f"the {stage} {'cancelled' if self.cancel else 'approved'}", None
            if self.cancel:
                await self.record(stage, "run", "cancelled", wave=next(iter(mine)),
                                  detail=f"cancelled before the {stage}, {self.cancel}")
                break
            await self.record(stage, "approval", "approved", actor=self.approved[stage])
            try:
                await workflow.execute_activity("begin_stage", args=[pipeline, stage, start],
                                                start_to_close_timeout=timedelta(minutes=10), retry_policy=ONCE)
            except ActivityError as e:
                await self.record(stage, "run", "refused", detail=getattr(e.cause, "message", None) or str(e))
                break
            outcomes, halted = await self.stage(stage, mine, list(waves)[-1], policy, start)
            ended = [{"host": o["host"], "state": o["state"]} for o in outcomes]
            await workflow.execute_activity("end_stage", args=[pipeline, stage, ended, halted],
                                            start_to_close_timeout=timedelta(minutes=1), retry_policy=DATABASE)
            if halted:
                break
        self.status = "ended"
        return await workflow.execute_activity("report", pipeline, start_to_close_timeout=timedelta(minutes=5),
                                               retry_policy=DATABASE)


# The site's collect, on a schedule the read worker keeps (worker.py): NetBox's hosts, each read into its snapshot by
# an activity of its own, all at once, then the views written from the snapshots. Only a summary per host passes
# through Temporal: a snapshot stays a file of the site's, as a crawl is up to megabytes. A host that can't be read is
# left out, not the run; its snapshot stays the last one read
@workflow.defn
class Collect:
    @workflow.run
    async def run(self) -> dict:
        servers = await workflow.execute_activity("inventory", start_to_close_timeout=timedelta(minutes=2),
                                                  retry_policy=RetryPolicy(maximum_attempts=3))
        reads = await asyncio.gather(*(workflow.execute_activity(
            "collect_host", server, start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=HEARTBEAT,
            retry_policy=RetryPolicy(maximum_attempts=2)) for server in servers), return_exceptions=True)
        failed = [s["host"] for s, r in zip(servers, reads) if isinstance(r, BaseException)]
        views = await workflow.execute_activity("write_views", start_to_close_timeout=timedelta(minutes=10),
                                                retry_policy=RetryPolicy(maximum_attempts=2))
        # firmware drifted from the baseline: a pipeline for it, which plans and waits for a person's approval as any
        # does, and outlives this collect; the activity says when (a site with pipelines, none in the last day)
        drift = await workflow.execute_activity("drift_pipeline", start_to_close_timeout=timedelta(minutes=5),
                                                retry_policy=RetryPolicy(maximum_attempts=2))
        pipeline = None
        if drift:
            pipeline = f"pipeline-{workflow.now():%Y%m%dT%H%M%SZ}"
            await workflow.start_child_workflow("Rollout", drift["start"], id=pipeline, task_queue=drift["queue"],
                                                parent_close_policy=workflow.ParentClosePolicy.ABANDON)
        return {"read": [r for r in reads if not isinstance(r, BaseException)], "failed": failed, "views": views,
                "pipeline": pipeline}


# Each writable host's EventService subscribed to the site's event receiver, on a schedule the rollout worker keeps:
# what a BMC reset or a lost subscription undoes is made again; one that is there is kept
@workflow.defn
class Subscribe:
    @workflow.run
    async def run(self, receiver: str) -> list:
        return await workflow.execute_activity("subscribe_hosts", args=[receiver, False],
                                               start_to_close_timeout=timedelta(minutes=10),
                                               retry_policy=RetryPolicy(maximum_attempts=2))


# The firmware's way in, on the ingest worker: the vendor's newest packages downloaded, each checked in the sandbox
# (no network, its signatures against the pinned key), then a person's approval, then promoted into the store and the
# catalog written. A download is tried again; the check and the promotion once each. start: {"approved_by": who} when
# what started it approved already, as make control-up does for a lab's first catalog
@workflow.defn
class Ingest:
    def __init__(self) -> None:
        self.status, self.waiting, self.approved = "downloading", None, None

    @workflow.query
    def state(self) -> dict:
        return {"status": self.status, "waiting": self.waiting}

    @workflow.update
    def approve(self, actor: str) -> str:
        self.approved = actor
        return f"the promotion approved by {actor}"

    @approve.validator
    def approvable(self, actor: str) -> None:
        if not self.waiting:
            raise ValueError(f"nothing to promote waits for an approval: {self.status}")

    @workflow.run
    async def run(self, start: dict) -> dict:
        await workflow.execute_activity("download_packages", start_to_close_timeout=timedelta(hours=1),
                                        retry_policy=RetryPolicy(maximum_attempts=3))
        self.status = "checking in the sandbox"
        verified = await workflow.execute_activity("verify_packages", start_to_close_timeout=timedelta(minutes=30),
                                                   retry_policy=ONCE)
        if not verified:
            self.status = "nothing passed the check"
            return {"verified": [], "promoted": None}
        self.status = f"awaiting approval to promote {', '.join(line.split()[2] for line in verified)}"
        self.waiting, self.approved = "promote", start.get("approved_by")
        await workflow.wait_condition(lambda: self.approved is not None)
        self.status, self.waiting = f"promoting, approved by {self.approved}", None
        promoted = await workflow.execute_activity("promote_packages", start_to_close_timeout=timedelta(minutes=30),
                                                   retry_policy=ONCE)
        self.status = "promoted"
        return {"verified": verified, "approved_by": self.approved, "promoted": promoted}
