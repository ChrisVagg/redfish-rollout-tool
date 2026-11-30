#!/usr/bin/env python3
"""The workers: each connects out to Temporal (control/temporal/temporal.toml), polls one task queue and runs its workflows (workflows.py)
and activities (activities.py). One process per mode:

  rollout     The site's rollout worker, the rollout-worker service of site/docker-compose.yaml: the pipelines of
              site-<site>, the EventService subscriptions, the unlocks. The only one that writes to the site's BMCs;
              its own metrics on WORKER_METRICS.
  read        The site's collect worker, the collect-worker service, the only reader of its BMCs: the collect on
              site-<site>-read, with read-only accounts, and the plans. It keeps the collect's schedule,
              collect-<site>, every COLLECT_INTERVAL seconds, starts one as it starts, and serves the BMCs' metrics on
              METRICS_LISTEN; a host is gone after 3 collects without a read.
  ingest      The control plane's ingest worker, the ingest-worker service of control/docker-compose.yaml.

A change to workflows.py or activities.py reaches a worker when it restarts: restart every worker after one."""
import argparse
import asyncio
import logging
import os
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from temporalio.client import (Client, Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError,
                               ScheduleIntervalSpec, ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec,
                               ScheduleUpdate)
from temporalio.envconfig import ClientConfig
from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig
from temporalio.worker import Worker

import activities
import poller
from constants import INGEST_QUEUE, QUEUE, READ_QUEUE, SITE, TEMPORAL_CONFIG
from helpers import setup_logging
from workflows import Collect, Ingest, Rollout, Subscribe

log = logging.getLogger("redfish")
# Seconds between two collects: every BMC read whole, its metrics served, its new log entries sent to Loki
COLLECT_INTERVAL = int(os.environ.get("COLLECT_INTERVAL", 300))
ACTIVITIES = 100  # hosts one worker updates at once, every pipeline of the site together
# The rollout worker's histogram buckets, in ms: a host's update takes minutes, past the SDK's default 60 s top bucket;
# a task waits for the worker milliseconds, or minutes when the worker is full or gone
LATENCY_MS = [1e3, 5e3, 15e3, 30e3, 60e3, 120e3, 180e3, 240e3, 300e3, 450e3, 600e3, 900e3, 1800e3, 3600e3, 7200e3]
WAIT_MS = [10, 50, 100, 500, 1e3, 5e3, 10e3, 60e3, 300e3, 900e3, 3600e3]


# A Temporal client as control/temporal/temporal.toml's profile says (TEMPORAL_PROFILE, else default), the
# TEMPORAL_* variables overriding it: its address, namespace and TLS. The file Temporal's CLI reads too
async def connect(**options) -> Client:
    config = ClientConfig.load_client_connect_config(
        config_file=os.environ.get("TEMPORAL_CONFIG_FILE", str(TEMPORAL_CONFIG)), config_file_strict=True)
    return await Client.connect(**config, **options)


# A schedule as the code says: made, or the one Temporal has updated to it. Its handle
async def upsert_schedule(client, name, schedule):
    try:
        return await client.create_schedule(name, schedule)
    except ScheduleAlreadyRunningError:
        handle = client.get_schedule_handle(name)
        await handle.update(lambda _: ScheduleUpdate(schedule=schedule))
        return handle


# The collect's schedule, as the code says: collect-<site> every COLLECT_INTERVAL; a run still going skips the next, and
# runs missed while Temporal or the worker was down aren't caught up. One run now, as the worker starts: its metrics
# are empty until then
async def schedule_collect(client) -> None:
    every = timedelta(seconds=COLLECT_INTERVAL)
    schedule = Schedule(action=ScheduleActionStartWorkflow(Collect.run, id=f"collect-{SITE.name}",
                                                           task_queue=READ_QUEUE),
                        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every)]),
                        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=every))
    await (await upsert_schedule(client, f"collect-{SITE.name}", schedule)).trigger()


# A worker until SIGTERM (docker stop), then what's under way finishes first, for as long as its service's
# stop_grace_period in docker compose allows: 1h for the rollout worker, 15m for the collect worker
async def work(mode) -> None:
    read = mode == "read"
    metrics = os.environ.get("WORKER_METRICS", "127.0.0.1:9301") if mode == "rollout" else None
    runtime = Runtime(telemetry=TelemetryConfig(metrics=PrometheusConfig(
        bind_address=metrics, histogram_bucket_overrides={m: LATENCY_MS for m in (
            "activity_execution_latency", "activity_succeed_endtoend_latency")} | {m: WAIT_MS for m in (
            "activity_schedule_to_start_latency", "workflow_task_schedule_to_start_latency")}))) if metrics else None
    client = await connect(**({"runtime": runtime} if runtime else {}))
    if read:
        activities.READER = poller.Reader(COLLECT_INTERVAL, os.environ.get("LOG_STATE"))
        activities.SERVED = poller.Served(3 * COLLECT_INTERVAL)
        activities.SERVED.serve(os.environ.get("METRICS_LISTEN", "127.0.0.1:9101"))
    queue, workflows = {"rollout": (QUEUE, [Rollout, Subscribe]), "read": (READ_QUEUE, [Collect]),
                        "ingest": (INGEST_QUEUE, [Ingest])}[mode]
    stopping = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopping.set)
    with ThreadPoolExecutor(ACTIVITIES) as pool:
        async with Worker(client, task_queue=queue, workflows=workflows, activities=activities.BY_WORKER[mode],
                          activity_executor=pool,
                          max_concurrent_activities=ACTIVITIES, graceful_shutdown_timeout=timedelta(hours=1)):
            log.info("%s worker%s on %s, namespace %s, task queue %s%s", mode,
                     "" if mode == "ingest" else f" of {SITE.name}", client.service_client.config.target_host,
                     client.namespace, queue,
                     f", collect every {COLLECT_INTERVAL}s" if read else f"; metrics on {metrics}" if metrics else "")
            if read:
                await schedule_collect(client)
            await stopping.wait()
            log.info("stopping: the hosts under way finish first")
    if read:
        for host in list(activities.READER.sessions):  # the BMCs' sessions, logged out
            activities.READER.forget(host, logs=False)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["rollout", "read", "ingest"], help="which worker")
    args = p.parse_args()
    setup_logging()
    asyncio.run(work(args.mode))


if __name__ == "__main__":
    main()
