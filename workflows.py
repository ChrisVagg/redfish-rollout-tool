"""The workflows (5): Rollout, one per pipeline (plan → approval → canary → approval → waves → report), and
HostUpdate, its child, one per host (pre-flight → drain → update → reset → post-check → rollback → undrain); Collect,
scheduled, every BMC read over standard Redfish into metrics, logs and snapshots; Subscribe, scheduled EventService
subscriptions; Ingest, the firmware's way in (download → check → approval → promote)."""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():  # the sandbox takes these as they are
    import rollout
    from constants import NEXT_STEP, RETRY_AFTER, SCHEDULER_TIMEOUT, TASK_TIMEOUT

ONCE = RetryPolicy(maximum_attempts=1)  # a step that writes to a BMC or plans: never re-run blindly
READ = RetryPolicy(maximum_attempts=3)  # a step that only reads the BMC: tried again when its worker was lost
DATABASE = RetryPolicy(maximum_interval=timedelta(seconds=RETRY_AFTER))  # the state database: until it answers
HEARTBEAT = timedelta(minutes=1)  # a host's activity without a heartbeat this long: its worker was lost
# Hosts a collect reads at once: Temporal's server refuses a workflow more than 2,000 pending activities, and a collect
# over it would never end (limit.numPendingActivities.error). Its worker reads 100 at a time anyway
READS = 500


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

    # make cancel: no host starts after it, nor a soak's check; the hosts under way finish, so none is left mid-flash;
    # the stage gives its locks back. An Update, as approve is: a cancel that can't act is refused before it reaches
    # the history, and one taken answers where the pipeline was
    @workflow.update
    def stop(self, actor: str) -> str:
        self.cancel = f"by {actor} at {workflow.now().isoformat(timespec='seconds')}"
        return f"cancelled {self.cancel} during '{self.status}': no host starts now; the ones under way finish"

    @stop.validator
    def stoppable(self, actor: str) -> None:
        if not actor.strip():
            raise ValueError("who cancels it: an actor is needed")
        if self.cancel:
            raise ValueError(f"cancelled already, {self.cancel}")
        if self.status == "ended":
            raise ValueError("it has ended: nothing left to stop")

    # An event of the pipeline's own to the state database
    async def record(self, stage, step, state, **detail) -> None:
        event = {"at": workflow.now().isoformat(timespec="seconds"), "host": "-", "step": step, "state": state,
                 "pipeline": workflow.info().workflow_id, "stage": stage, **detail}
        await workflow.execute_activity("record", event, start_to_close_timeout=timedelta(minutes=1),
                                        retry_policy=DATABASE)

    # A wave: its hosts max_parallel at once, a HostUpdate workflow each, on this task queue, its ID
    # <host>@<task queue>: Temporal starts no second update of a host while one runs. Once its gate halts whatever the hosts still running or
    # waiting do (counted as passed), or a cancel came, no more are started; the started ones finish. The outcome of
    # each host started
    async def wave(self, stage, name, hosts, policy, start) -> list[dict]:
        pipeline, queue, running, done = workflow.info().workflow_id, list(hosts), {}, []
        faults = dict(start["faults"])
        # the task queue the pipeline runs on, as its start names it, not the worker: a replay runs on a queue of its
        # own (temporal_client_cli.py replay, make test). One started without it, before: its worker's
        site_queue = start.get("queue") or workflow.info().task_queue

        # lambda: the wave's gate halts already, every host not ended counted as passed
        halts = lambda: rollout.gate(name, [o["state"] for o in done] + ["updated"] * (len(hosts) - len(done)), 0,
                                     policy)["halted"]
        while queue or running:
            while queue and len(running) < (policy["max_parallel"] or len(hosts)) and not halts() and not self.cancel:
                host = queue.pop(0)
                job = {"pipeline": pipeline, "stage": stage, "wave": name, "host": host,
                       "fault": faults.get(host) or faults.get("*"), "reset_timeout": start["reset_timeout"]}
                # abandoned, not terminated, when the pipeline ends first (terminated): a host is never cut mid-flash
                running[asyncio.create_task(workflow.execute_child_workflow(
                    HostUpdate.run, job, id=f"{host}@{site_queue}",
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON))] = host
            if not running:
                break
            ended, _ = await workflow.wait(list(running), return_when=asyncio.FIRST_COMPLETED)
            for task in ended:
                host = running.pop(task)
                try:
                    done.append(task.result())
                except WorkflowAlreadyStartedError:  # another update of the host runs: this one never started
                    why = f"another update of it runs, {host}@{site_queue}: not touched"
                    await self.record(stage, "pre-flight", "block", host=host, wave=name, reasons=[why])
                    done.append({"host": host, "state": "blocked", "detail": why})
                except ChildWorkflowError as e:  # its workflow failed, not a step: what the BMC did is unknown
                    why = f"its update failed ({e.cause or e}): check the BMC before anything else"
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
            # its soak, unless its gate halts anyway: a wave whose failures stay under failure_rate soaks too
            stops = rollout.gate(name, [o["state"] for o in done], 0, policy)["halted"]
            if policy["soak"] and name != last and updated and not stops:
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
            if self.cancel and len(done) < len(hosts):  # it came during the wave: its other hosts never started
                halted = f"cancelled during {name}, {len(hosts) - len(done)} of its hosts not started, {self.cancel}"
                await self.record(stage, "run", "cancelled", wave=name, detail=halted)
                return outcomes, halted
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


# One host's update, a child of its pipeline's Rollout on the same task queue, its ID <host>@<task queue>: pre-flight,
# drain, update, reset, post-check, rollback, undrain, each step an activity (rollout.py's functions); here only their
# order and the decisions. A step that writes (drain, update, reset, undrain) runs once, as a push or a reset isn't
# re-sent blindly; one that only reads (pre-flight, the wait after the reset, post-check, the end) is tried again, so a
# worker lost while a BMC reboots doesn't fail a good update. A write step lost with its worker, or a read that failed
# every try, leaves the host needs_attention: what the BMC did is unknown
@workflow.defn
class HostUpdate:
    @workflow.run
    async def run(self, job: dict) -> dict:
        self.job = job
        try:
            pre = await self.step("host_preflight", retry=READ)
        except ActivityError as e:  # nothing written to the BMC
            why = f"pre-flight didn't run: {e.cause or e}"
            await self.note("pre-flight", "block", reasons=[why])
            return {"host": job["host"], "state": "blocked", "detail": why}
        if pre["verdict"] != "go":
            return {"host": job["host"], "state": "skipped" if pre["verdict"] == "skip" else "blocked",
                    "from": pre["from"], "now": pre["from"], "detail": "; ".join(pre["reasons"])}
        try:
            state, detail = await self.steps(pre)
        except ActivityError as e:
            state, detail = "needs_attention", f"{e.activity_type} didn't end ({e.cause or e}): check the BMC first"
        return await self.step("host_done", state, detail, pre, retry=READ)

    # Steps 2 to 6 once pre-flight said go: (how the host ended, why). A drain only when the reset restarts the host. A
    # failure before the reset leaves the old firmware running; after it, the version from before is reinstalled and
    # checked again. A failed rollback, no way back, or a failed undrain leaves the host drained for a person
    async def steps(self, pre) -> tuple[str, str]:
        if pre["drain"]:
            ok, output = await self.step("host_drain", "drain")
            if not ok:
                return "failed", f"drain: {output}"
        passed, activated, detail = await self.apply(pre["image"], pre["want"], pre, "")
        state = "updated" if passed else "failed"
        if not passed and activated:
            if not pre["back"]:
                state, detail = "needs_attention", f"{detail}; no rollback: the update went on by --accept-no-rollback"
            else:
                await self.note("rollback", "start", to=pre["before"]["version"], reason=detail)
                rolled, _, how = await self.apply(pre["back"], pre["before"]["version"], pre, "rollback ")
                await self.note("rollback", "done" if rolled else "failed", verified=rolled, detail=how)
                state, detail = ("rolled_back" if rolled else "needs_attention"), f"{detail}; {how}"
        if pre["drain"] and state != "needs_attention":
            ok, output = await self.step("host_drain", "undrain")
            if not ok:  # the firmware may be fine, but the host isn't back in service
                state, detail = "needs_attention", f"{detail}; undrain failed: {output}"
        else:
            await self.note("undrain", "skipped",
                            detail="kept drained for a person" if pre["drain"] else "nothing was drained")
        return state, detail

    # Steps 3 to 5 for one image, the update's or the rollback's (phase): (passed, activated: a reset was sent, so the
    # firmware running may have changed and a failure needs a rollback, what happened)
    async def apply(self, image, want, pre, phase) -> tuple[bool, bool, str]:
        update = await self.step("host_update", image, want, pre["identity"], phase)
        if update["state"] not in ("Completed", "gone"):
            return False, False, f"{phase}update {update['state']}: {update['message']}"
        act, restarted = update["activation"], update["state"] == "gone"
        ok, detail = await self.step("host_reset", act, restarted, phase)
        if ok:
            ok, detail = await self.step("host_wait", act, detail, restarted, phase, retry=READ)
        if not ok:
            return False, True, f"{phase}reset: {detail}"
        passed, detail = await self.step("host_post_check", want, pre["before"], phase, retry=READ)
        return passed, True, detail

    # One step, an activity given the host's job first; its time: the step's own limit, then half an hour more
    async def step(self, name, *args, retry=ONCE):
        limit = {"host_drain": SCHEDULER_TIMEOUT, "host_update": 2 * TASK_TIMEOUT,
                 "host_wait": self.job["reset_timeout"] + 60}.get(name, 0)
        return await workflow.execute_activity(name, args=[self.job, *args], retry_policy=retry,
                                               start_to_close_timeout=timedelta(seconds=limit + 1800),
                                               heartbeat_timeout=HEARTBEAT)

    # An event of the host's that a decision here makes, not a step: a rollback's start and end, an undrain skipped
    async def note(self, step, state, **detail) -> None:
        j = self.job
        event = {"at": workflow.now().isoformat(timespec="seconds"), "host": j["host"], "step": step, "state": state,
                 "pipeline": j["pipeline"], "stage": j["stage"], "wave": j["wave"], **detail}
        await workflow.execute_activity("record", event, start_to_close_timeout=timedelta(minutes=1),
                                        retry_policy=DATABASE)


# The site's collect, on a schedule the read worker keeps (worker.py): NetBox's hosts, each read into its snapshot by
# an activity of its own, READS at once, then the views written from the snapshots. Only a summary per host passes
# through Temporal: a snapshot stays a file of the site's, as a crawl is up to megabytes. A host that can't be read is
# left out, not the run; its snapshot stays the last one read
@workflow.defn
class Collect:
    @workflow.run
    async def run(self) -> dict:
        servers = await workflow.execute_activity("inventory", start_to_close_timeout=timedelta(minutes=2),
                                                  retry_policy=RetryPolicy(maximum_attempts=3))
        window = asyncio.Semaphore(READS)

        async def read(server) -> dict:
            async with window:
                return await workflow.execute_activity(
                    "collect_host", server, start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=HEARTBEAT,
                    retry_policy=RetryPolicy(maximum_attempts=2))
        reads = await asyncio.gather(*(read(s) for s in servers), return_exceptions=True)
        failed = [s["host"] for s, r in zip(servers, reads) if isinstance(r, BaseException)]
        views = await workflow.execute_activity("write_views", start_to_close_timeout=timedelta(minutes=10),
                                                retry_policy=RetryPolicy(maximum_attempts=2))
        return {"read": [r for r in reads if not isinstance(r, BaseException)], "failed": failed, "views": views}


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
