#!/usr/bin/env python3
"""Firmware rollout, in six steps: 1 plan and pre-flight (canary and waves), 2 drain when the reset touches the host,
3 update, 4 reset what activates the new firmware, 5 post-check, 6 undrain, or roll back and then undrain.

  plan              One report per host, the hosts grouped by vendor (--hosts for some of them): the host's update
                    readiness, then every firmware component in rollout order (BMC, BIOS, the rest) with its
                    SoftwareId, Updateable, A/B bank, Rollback and, for a component the baseline lists, its
                    pre-flight verdict.
  plan COMPONENT    COMPONENT is a row name of the firmware view and of the baseline, e.g. "Manager (BMC)", or
                    SoftwareId:<id> for the row whose entries carry that id on each host.
                    Per host a verdict with every reason: go, skip (nothing to do now, or busy: try a later wave) or
                    block (a person has to look). The hosts that pass go into waves: a canary, then waves spread
                    across racks (the host's rack in NetBox, else its project). One table per vendor.

Pre-flight never updates without a way back and never goes down, or in an unknown direction, by accident: it needs
the target version's image in the image catalog (file and sha256), and blocks a downgrade or an order it can't tell
unless --allow-downgrade, and a component without a rollback path unless --accept-no-rollback.

  report            The latest pipeline's report, or --plan FILE [RECORD…]: the verdict and, when it halted, why;
                    what needs a person (host, why, next step); the versions, a letter each; every host by wave with
                    the wave's gate; the hosts the plan left out. --details adds every host's steps with their
                    evidence, --host one host's; --save FILE writes it all as JSON (rollout-report/1) for services.

  run --plan FILE --stage canary|waves
                    Steps 2 to 6 on the hosts of a plan saved by plan --save, wave by wave; each host is read and
                    pre-flighted again right before it is touched. The saved plan decides the component, files,
                    options, policy and waves; a stage refuses to start when a file changed since the plan, and blocks
                    a host whose BMC isn't the one the plan read. Without --yes a dry run: what each host would get.
                    With --yes only hosts tagged writable in NetBox are updated (the lab), and only once
                    the stage holds every one's lock in the state database (STATE_DB): another pipeline's host stops
                    it. Every step is recorded, its intent before it and its result after, in
                    <site>/runs/<pipeline>-<stage>.jsonl and the state database's events. A gate that
                    fails (a failing canary or strict wave, or a wave's failures over failure_rate) exits 1, so the
                    next stage doesn't run, and the waves stage refuses to start until the canary's gate passed.
                    pipeline.sh runs plan, the canary stage, then the waves stage.

  subscribe [--remove]
                    Each host tagged writable gets one EventService subscription, its events posted to the site's
                    receiver (EVENT_RECEIVER/events/<host>, Vector, which writes them to Loki), its credentials in the
                    subscription's HttpHeaders. Run again it keeps what is there; --remove deletes ours.

The site is the fleet: SITE=prod (the default) or SITE=lab. Its hosts are NetBox's site of that name (NETBOX_URL, read
with NETBOX_TOKEN), its baseline and image catalog control/catalog/<site>/, and its folder holds its policy and run
records."""
import argparse
import base64
import getpass
import hashlib
import json
import logging
import math
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path

import psycopg
import requests
import urllib3
import yaml
from rich.rule import Rule
from rich.table import Column, Table
from rich.text import Text

from constants import (ACTION_ROW, ACTIONS_ROW, BASELINE, CACHE_CA, DOTTED, FAILED_STATES, FAULTS, HOST_ROW,
                       HOST_STATES, HOST_STEP, IMAGE_CACHE, IMAGES, LEFT_OUT_ROW, NETBOX_URL, NEXT_STEP, PLAN_ROW, PREFLIGHT_ROW,
                       PROPS, REPORT_SCHEMA, RESET_PREFERENCE, RETRY_AFTER, ROLLOUT, ROLLOUT_DEFAULTS, ROOT,
                       RUNNING_STATES, RUNS, SCENARIO, SCHEDULER_TIMEOUT, SITE, SPOOL, STEP_ROW, STYLE, TASK_TIMEOUT,
                       VERSIONS_ROW, WAVE_ROW)
from helpers import (block, first_of, first_real, identity, label, link, norm, obj, of, output_options, reason, sample,
                     show, text, uri_of)
from poller import (ab_bank, allowable, apply_time, entries, firmware, host_baseline, image_state, load_baseline,
                    load_servers, open_jobs, software_ids, update_targets, update_targets_of, updatable, ways_in)
from redfish import call, login, logout, send, tunnel

log = logging.getLogger("redfish")


# ---- Live read: what pre-flight needs from one BMC, about 10-30 GETs instead of the poller's full crawl ----

# GET a resource into found; for a collection also every member, following Members@odata.nextLink pages
def grab(tunnel, uri, found) -> dict:
    doc = page = found[uri] = call(tunnel, uri)
    while True:
        for member in page.get("Members") or []:
            member_uri = uri_of(member)
            if member_uri:
                found[member_uri] = call(tunnel, member_uri)
        next_page = page.get("Members@odata.nextLink")
        if not next_page or next_page in found:
            return doc
        page = found[next_page] = call(tunnel, next_page)


# The resources pre-flight reads, as {uri: document}, like a snapshot's resources but fresh
def live_read(tunnel) -> dict[str, dict]:
    """The service root; systems, chassis and managers; the update service with its firmware inventory and the
    SimpleUpdate ActionInfo; every task and job; the components whose integrity the BMC reports (ComponentIntegrity);
    the reset ActionInfo of each manager and system, which lists the reset types. ServiceRoot links the TaskService as
    "Tasks"."""
    found = {}
    root = grab(tunnel, ROOT, found)
    for key in ("Systems", "Chassis", "Managers", "UpdateService", "Tasks", "JobService", "ComponentIntegrity"):
        if link(root, key):
            grab(tunnel, link(root, key), found)
    services = ((link(root, "UpdateService"), "FirmwareInventory"), (link(root, "Tasks"), "Tasks"),
                (link(root, "JobService"), "Jobs"))
    for service, key in services:
        uri = link(found.get(service) or {}, key)
        if uri:
            grab(tunnel, uri, found)
    update = found.get(link(root, "UpdateService")) or {}
    info = obj(obj(update.get("Actions")).get("#UpdateService.SimpleUpdate")).get("@Redfish.ActionInfo")
    if info:
        grab(tunnel, norm(info), found)
    for kind, action in (("Manager", "#Manager.Reset"), ("ComputerSystem", "#ComputerSystem.Reset")):
        for _, d in of(found, kind):
            info = obj(obj(d.get("Actions")).get(action)).get("@Redfish.ActionInfo")
            if info:
                grab(tunnel, norm(info), found)
    return found


# Log in, read, log out: (the read, when it was taken); a BMC that stopped answering reads as {ROOT: {"error": why}}
def read_host(server, tunnel) -> tuple[dict, float]:
    tunnel[2]["until"] = time.monotonic() + tunnel[2]["deadline"]
    try:
        location = login(tunnel)
        try:
            found = live_read(tunnel)
        finally:
            if location:
                logout(tunnel, location)
    except ConnectionAbortedError as e:  # raised by call(): 401, the deadline, or no answer max_failures times
        found = {ROOT: {"error": str(e)}}
    return found, time.time()


# ---- Pre-flight: one host, one component ----

# A version as something sortable: dot-separated integers, 2.86.86.86, under DotIntegerNotation or no VersionScheme.
# None otherwise: an order nobody can tell, as for SemVer or OEM versions, which no BMC of the fleet reports
def version_key(version, scheme) -> tuple | None:
    if scheme in (None, "DotIntegerNotation") and DOTTED.fullmatch(version):
        return tuple(map(int, version.split(".")))
    return None


# Which way going from the running version to want is, by the VersionScheme the component's entries report:
# (1 up, -1 down, 0 the same, None unknown; how it was told)
def direction(found, component, running, want) -> tuple[int | None, str]:
    scheme = next(filter(None, (d.get("VersionScheme") for d in entries(found, component))), None)
    a, b = version_key(running, scheme), version_key(want, scheme)
    if a is None or b is None:
        return None, "unknown"
    return (b > a) - (b < a), scheme or "dotted integers"


def update_methods(found, update) -> list[str]:
    action = obj(obj(update.get("Actions")).get("#UpdateService.SimpleUpdate"))
    protocols = allowable(found, action, "TransferProtocol")
    return [*(["multipart"] if update.get("MultipartHttpPushUri") else []),
            *([f"SimpleUpdate ({', '.join(protocols or ['protocols not listed'])})"] if action else []),
            *(["HttpPushUri"] if update.get("HttpPushUri") else [])]


# The row name a component key means on this host: SoftwareId:<id> becomes the row whose entries carry that id
def resolve(found, key) -> str:
    ids = {f"SoftwareId:{sid}": name for name, sid in software_ids(found).items()}
    return ids.get(key, key)


# ---- Images: the files an update installs and a rollback reinstalls, kept in images.yaml ----

# {model: {component: {version: {"file", "sha256"}}}} from images.yaml, all text; {} without it
def load_images(path=IMAGES) -> dict:
    """A component is a row name or SoftwareId:<id>, as in the baseline. file is a path relative to the site folder
    for a multipart push, or a URL a BMC pulls with SimpleUpdate."""
    try:
        return yaml.load(Path(path).read_text(), Loader=yaml.BaseLoader) or {}
    except FileNotFoundError:
        return {}


# The images.yaml entry for a version of a component on a model: under its row name, else its SoftwareId; None
def image_for(images, found, model, component, version) -> dict | None:
    catalog = images.get(model) or {}
    sid = software_ids(found).get(component)
    return (catalog.get(component) or catalog.get(f"SoftwareId:{sid}") or {}).get(version)


# Where the agent keeps an image to check and push: its copy from the site's cache, else the file next to images.yaml;
# None for a URL, which the BMC pulls
def image_path(file) -> Path | None:
    return None if "://" in file else (SPOOL if IMAGE_CACHE else IMAGES.parent) / file


# Download an image from the site's cache to where image_path keeps it; None, or why it couldn't
def fetch(file, path) -> str | None:
    url = f"{IMAGE_CACHE.rstrip('/')}/{file}"
    part = path.with_name(path.name + ".part")  # renamed only once complete, so a broken download is never used
    path.parent.mkdir(parents=True, exist_ok=True)
    verify = str(CACHE_CA) if CACHE_CA.is_file() else True
    try:
        with requests.get(url, stream=True, timeout=(5, 300), verify=verify) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
    except (requests.RequestException, OSError) as e:
        part.unlink(missing_ok=True)
        return f"not fetched from the image cache: {reason(str(e))}"
    part.replace(path)
    return None


# What is wrong with an image: no such file, no sha256, a sha256 that doesn't match; () when nothing
@lru_cache(maxsize=None)
def image_problems(file, sha256) -> tuple[str, ...]:
    """A URL isn't checked here: the BMC fetches it itself, so nothing compares what it gets with the catalog's sha256;
    only the URL pointing at the store's approved copy, which never changes, and the BMC's own checks guard it. With a
    site cache, the image is fetched first, once; a copy whose sha256 doesn't match is deleted, so the next run fetches
    it again."""
    path = image_path(file)
    if path is None:
        return ()
    if IMAGE_CACHE and not path.is_file() and (error := fetch(file, path)):
        return (f"{file}: {error}",)
    if not path.is_file():
        return (f"{file}: no such file",)
    if not sha256:
        return (f"{file}: no sha256 in {IMAGES.name}",)
    if sha256_of(path) == sha256.lower():
        return ()
    if IMAGE_CACHE:
        path.unlink()
    return (f"{file}: sha256 doesn't match {IMAGES.name}",)


# A file's sha256, None when there is no such file
def sha256_of(path) -> str | None:
    if not Path(path).is_file():
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        # lambda: the next MiB of the file, b"" at its end
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# The plan's input files that changed since it was approved, or are gone: its run refuses to start on any
def changed_inputs(saved) -> list[str]:
    return [f for f, sha in saved.get("inputs", {}).items() if sha256_of(f) != sha]


# The plan's hosts whose inventory entry changed since it was approved, or is gone: NetBox has no file to pin
def changed_hosts(saved, servers, hosts) -> list[str]:
    current = {s["host"]: s for s in servers}
    return [h for h in hosts if current.get(h) != saved["servers"].get(h)]


# How a component goes back to the version it runs now, after an update: the Rollback column. Only a way the rollout
# carries out counts: an A/B bank the BMC reports isn't one, as switching banks isn't built
def rollback_path(found, component, images, model, running) -> str:
    """reinstall: images.yaml has a usable image of the running version. none: it hasn't."""
    image = image_for(images, found, model, component, text(running))
    if image and not image_problems(image.get("file", ""), image.get("sha256", "")):
        return f"reinstall {text(running)} from {image.get('file')}"
    return "none"


# The reset types an action accepts, from its AllowableValues or its ActionInfo; None when neither lists them
def allowed_resets(found, doc, action) -> list[str] | None:
    return allowable(found, obj(obj(doc.get("Actions")).get(action)), "ResetType")


# The reset types an action accepts and its apply times, as text for the readiness table
def reset_types(found, doc, action) -> str:
    act = obj(obj(doc.get("Actions")).get(action))
    if not act:
        return "-"
    times = obj(act.get("@Redfish.OperationApplyTimeSupport")).get("SupportedValues")
    types = allowed_resets(found, doc, action)
    return ", ".join(types or ["types not listed"]) + (f" · apply: {', '.join(times)}" if times else "")


# Who a host is beyond its address: the model, the Redfish service's UUID, and a serial number where one is reported
def identity_of(found) -> dict:
    serial = first_real(found, "SerialNumber")
    return {"model": " ".join(identity(found)), "service_uuid": found.get(ROOT, {}).get("UUID"),
            "serial": None if serial == "-" else serial}


# Pre-flight for one host: whether the update can be done, and every check made to decide it
def check(found, baselines, key, policy=None) -> dict:
    """key is a row name or SoftwareId:<id>. policy: allow_downgrade, accept_no_rollback, images (images.yaml), drain.
    Returns verdict (go, skip or block), checks (every check made, in order, as {check, ok, detail}), reasons (the
    failed ones), notes, and the table's values. Nothing to do (not in the baseline, already on it) is a skip and stops
    there. Otherwise every check runs: work still running, or an image already staged, is a skip (try a later wave);
    anything that could harm the host or can't be verified is a block. A block wins over a skip."""
    policy = {"allow_downgrade": False, "accept_no_rollback": False, "images": {}, "drain": None, **(policy or {})}
    result = {"model": "-", "component": key, "updateable": "-", "ab": "-", "rollback": "-", "running": None,
              "want": None, "direction": "-", "methods": "-", "notes": [], "checks": []}
    blocks, skips = [], []

    # One check, recorded either way; a failed one blocks the host, or with defer=True skips it for a later wave
    def test(name, ok, detail, defer=False) -> bool:
        result["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            (skips if defer else blocks).append(detail)
        return bool(ok)

    def verdict() -> dict:
        return {**result, "verdict": "block" if blocks else "skip" if skips else "go", "reasons": blocks + skips}

    error = found.get(ROOT, {}).get("error")
    if not test("live read", not error, f"no live read: {error}" if error else "the BMC answered"):
        return verdict()
    model, component = " ".join(identity(found)), resolve(found, key)
    result.update(model=model, component=component, updateable=updatable(found, component),
                  ab=ab_bank(found, component), identity=identity_of(found))
    want = result["want"] = host_baseline(baselines.get(model) or {}, software_ids(found)).get(component)
    if not test("baseline", want is not None, f"{want} approved for {model}" if want else
                f"not in the baseline for {model}", defer=True):
        return verdict()
    if not test("update target", component in update_targets(found), "in the firmware inventory" if component in
                update_targets(found) else "not in the firmware inventory, so no update target: use its inventory row"):
        return verdict()
    running, note = firmware(found)[component]
    result.update(running=running, rollback=rollback_path(found, component, policy["images"], model, running))
    if not test("running version", running is not None, f"{running}" if running else "running version not reported"):
        result["notes"].append(note)
        return verdict()
    target = image_for(policy["images"], found, model, component, want)
    order, basis = direction(found, component, text(running), want)
    if not test("needs the update", text(running) != want and order != 0,
                f"{running} → {want}" if text(running) != want else "already on the baseline version", defer=True):
        return verdict()

    allowed = policy["allow_downgrade"]
    result["direction"] = "unknown" if order is None else f"{'up' if order > 0 else 'down'} ({basis})"
    if order is None:
        test("direction", allowed, "unknown: not dotted integers, so their order can't be told; " +
             ("allowed by --allow-downgrade" if allowed else "--allow-downgrade if intended"))
    else:
        test("direction", order > 0 or allowed, f"{'up' if order > 0 else 'down'} by {basis}" + (
            "" if order > 0 else "; allowed by --allow-downgrade" if allowed else ": --allow-downgrade if intended"))
    can = result["updateable"]
    test("Updateable", not can.startswith("no:"),
         "Redfish can't update it: " + can.removeprefix("no: ") if can.startswith("no:") else can)
    if can.startswith("not verified"):
        result["notes"].append(f"Updateable {can}, the BMC decides")
    for d in entries(found, component):
        name, state, lowest = text(d.get("Id")), image_state(d), d.get("LowestSupportedVersion")
        floor, goal = version_key(text(lowest), d.get("VersionScheme")), version_key(want, d.get("VersionScheme"))
        if lowest and floor is not None and goal is not None:
            test("LowestSupportedVersion", goal >= floor, f"{name}: {want} against LowestSupportedVersion {lowest}")
        test("nothing staged", state not in ("Staged", "Armed"), f"{name}: image {state or 'state not reported'}",
             defer=True)

    update = first_of(found, "UpdateService")
    if test("image in the catalog", target is not None,
            target["file"] if target else f"no image of {want} in {IMAGES.name}"):
        file, limit = target.get("file", ""), update.get("MaxImageSizeBytes")
        problems = image_problems(file, target.get("sha256", ""))
        test("image sha256", not problems, "; ".join(problems) or f"{file}: sha256 matches the catalog")
        path = image_path(file)
        if path is None:
            result["notes"].append(f"image {file} is a URL: the BMC fetches it itself, so its sha256 isn't checked")
        elif path.is_file() and isinstance(limit, int):
            test("image size", path.stat().st_size <= limit,
                 f"{path.stat().st_size} bytes, MaxImageSizeBytes {limit}")
    bank = "an A/B bank is reported, but switching banks isn't built, and " if result["ab"].startswith("yes") else ""
    test("rollback path", result["rollback"] != "none" or policy["accept_no_rollback"],
         result["rollback"] if result["rollback"] != "none" else f"no rollback: {bank}no image of {text(running)} in "
         f"{IMAGES.name}" + ("; accepted by --accept-no-rollback" if policy["accept_no_rollback"]
                             else "; --accept-no-rollback to update anyway"))

    kind = activation(found, component)[0]
    if kind in ("ComputerSystem", "Chassis"):
        test("drain", policy["drain"], f"the {kind} reset restarts the host: drained first by {policy['drain']}"
             if policy["drain"] else f"the {kind} reset restarts the host, and {ROLLOUT.name} sets no drain")

    methods = update_methods(found, update)
    result["methods"] = ", ".join(methods) or "-"
    test("update service", update and update.get("ServiceEnabled") is not False and methods,
         "no UpdateService" if not update else "UpdateService disabled" if update.get("ServiceEnabled") is False
         else f"UpdateService: {result['methods']}" if methods else "no update method")
    file = (target or {}).get("file", "")
    push, pull = ways_in(found, component, file if "://" in file else None)
    if target:
        way = pull if "://" in file else push
        test("pull allowed" if "://" in file else "push allowed", not way.startswith("no:"), way)
    if "HttpPushUriTargetsBusy" in update:
        test("push targets free", update["HttpPushUriTargetsBusy"] is not True,
             f"HttpPushUriTargetsBusy {text(update['HttpPushUriTargetsBusy'])}", defer=True)

    for kind in ("ComputerSystem", "Manager"):
        for u, d in of(found, kind):
            h = health(d)
            test("health", h == "OK", f"{u}: {'not reported' if h == '-' else h}")
    jobs = open_jobs(found)
    for u, name, state, status, message, _ in jobs:
        # still running: try again in a later wave; ended badly or needs a person: block
        why = f"{u.rsplit('/', 1)[-1]} {name}: {state}" + (f", {message}" if message != "-" else "")
        test("jobs and tasks", False, why, defer=state in RUNNING_STATES)
    if not jobs:
        test("jobs and tasks", True, "none open, none failed")
    return verdict()


# ---- Plan: First step when we want to update firmware images of resources exposed from BMC ----

# The site's rollout policy (<site>/policy.yaml over the defaults), each value overridden by its option when given
def load_rollout(args) -> dict:
    path = ROLLOUT
    written = (yaml.safe_load(path.read_text()) or {}) if path.is_file() else {}
    unknown = set(written) - set(ROLLOUT_DEFAULTS)
    if unknown:
        raise SystemExit(f"{path}: unknown {', '.join(sorted(unknown))}; known: {', '.join(ROLLOUT_DEFAULTS)}")
    policy = {**ROLLOUT_DEFAULTS, **written, "file": os.path.relpath(path) if path.is_file() else None}
    for key in ("canary_per_model", "waves", "max_per_rack", "failure_rate"):
        if getattr(args, key, None) is not None:
            policy[key] = getattr(args, key)
    policy["waves"] = sorted({float(w) for w in policy["waves"]} | {100.0})  # the last wave takes every host left
    if not all(0 < w <= 100 for w in policy["waves"]):
        raise SystemExit(f"waves are cumulative percentages, each over 0 and at most 100: {policy['waves']}")
    return policy


# The policy in one line, for the plan, the run and the report
def rollout_text(policy) -> str:
    cap = f"≤{policy['max_per_rack']} per rack" if policy["max_per_rack"] else "no rack limit"
    return (f"canary {policy['canary_per_model']} per model, waves to {', '.join(f'{w:g}' for w in policy['waves'])}%"
            f" of the rest, {cap}, the first {policy['strict_waves']} strict then halt over"
            f" {policy['failure_rate']:.0%} failed, {policy['max_parallel'] or 'all'} at once,"
            f" soak {took(policy['soak'])}")


# The plan's waves: a canary of each hardware model first, then waves that grow as the policy's cumulative percentages
# say, the hosts spread over the racks in turn and never more than max_per_rack of one rack in a wave
def waves(servers, models, policy) -> list[tuple[str, list[dict]]]:
    """servers: the hosts that pass pre-flight; models: {host: its hardware model}. Hosts tagged canary in NetBox
    are the canary of their model first. The canary keeps to the rack limit too, unless every host of a model
    is in a full rack. A wave the rack limit keeps short leaves its hosts to the next."""
    # lambda s: a host -> its rack, else its project: waves spread across them
    rack = lambda s: s.get("rack") or s.get("project") or "-"
    racks = {}
    for s in servers:
        racks.setdefault(rack(s), []).append(s)
    order = [s for turn in zip_longest(*racks.values()) for s in turn if s]  # one of each rack in turn
    canary, cap = [], policy["max_per_rack"]
    # lambda s: a host -> True when its rack already has max_per_rack canaries
    full = lambda s: bool(cap) and sum(rack(c) == rack(s) for c in canary) >= cap
    for model in dict.fromkeys(models[s["host"]] for s in order):
        mine = [s for s in order if models[s["host"]] == model]
        for _ in range(min(policy["canary_per_model"], len(mine))):
            # a rack with room first, then a host tagged canary; a full rack only when the model has no other
            canary.append(min((s for s in mine if s not in canary),
                              key=lambda s: (full(s), s.get("canary") is not True)))
    queue = [s for s in order if s not in canary]
    marks = [math.ceil(len(queue) * w / 100) for w in policy["waves"]]
    sizes = [b - a for a, b in zip([0, *marks], marks) if b > a] or [len(queue)]
    named = [("canary", canary)]
    while queue:
        size, wave, per_rack, left = sizes[min(len(named) - 1, len(sizes) - 1)], [], Counter(), []
        for s in queue:
            if len(wave) < size and (not cap or per_rack[rack(s)] < cap):
                wave.append(s)
                per_rack[rack(s)] += 1
            else:
                left.append(s)
        named.append((f"wave {len(named)}", wave))
        queue = left
    return [(name, hosts) for name, hosts in named if hosts]


# The health of a system or manager as reported: HealthRollup, else Health
def health(d) -> str:
    status = obj(d.get("Status"))
    return text(status.get("HealthRollup") or status.get("Health"))


# Whether an update's task can be followed: the TaskService, its standard policies and the tasks it holds now
def task_service(found) -> str:
    service = first_of(found, "TaskService")
    if not service:
        return "none: only an update's task monitor can say it ended"
    if service.get("ServiceEnabled") is False:
        return "disabled"
    events = {True: "yes", False: "no"}.get(service.get("LifeCycleEventOnTaskStateChange"), "not reported")
    return (f"enabled · completed tasks overwrite {text(service.get('CompletedTaskOverWritePolicy'))} · events on "
            f"state change {events} · {len(of(found, 'Task'))} tasks now")


# One host's report: its update readiness, then every firmware component with its pre-flight verdict
# Components- Resources who are exposed from the BMC cannot updated OOB with redfish service - in bound only (their tools)
def host_report(server, found, read_at, baselines, policy) -> list:
    host = server["host"]
    heading = Rule(Text("Host " + " · ".join(label(server)), style="bold"), align="left")
    if "error" in found.get(ROOT, {}):
        return [heading, Text(f"{host}: no live read: {found[ROOT]['error']}")]
    model, ids = " ".join(identity(found)), software_ids(found)
    wanted, running = host_baseline(baselines.get(model) or {}, ids), firmware(found)
    can = {c: updatable(found, c) for c in {*update_targets(found), *wanted}}
    # lambda c: a component -> its rollout rank: the BMC first (it performs the other updates), the BIOS next, then
    # the other update targets; one Redfish can't update last
    order = {"Manager (BMC)": 0, "System BIOS": 1}
    components = sorted(can, key=lambda c: (order.get(c, 3 if can[c].startswith("no:") else 2), c))
    outside = [c for c in components if c in wanted and c not in update_targets(found)]  # baselined, not updatable
    results = {c: check(found, baselines, c, policy) for c in components if c in wanted and c not in outside}
    rows = []

    # lambda c: a component -> (push, pull), the pull checked against its catalog image's URL when it has one
    ways = lambda c: ways_in(found, c, (image_for(policy["images"], found, model, c, wanted.get(c)) or {}).get("file")
                             if c in wanted else None) if c not in outside else ("-", "in-band only")
    for c in components:
        version, r = running.get(c, (None, ""))[0], results.get(c)
        if r:
            why = "\n".join([*r["reasons"], *filter(None, r["notes"])]) or "-"
            rows.append((c, text(ids.get(c)), text(version), text(r["want"]), r["direction"], r["updateable"], *ways(c),
                         r["ab"], r["rollback"], r["verdict"], why))
        else:
            why = "update it in-band, from the host OS" if c in outside else "-"
            back = "-" if c in outside else rollback_path(found, c, policy["images"], model, version)
            rows.append((c, text(ids.get(c)), text(version), text(wanted.get(c)), "-", can[c], *ways(c),
                         ab_bank(found, c),
                         back, "-", why))
    system, manager, update = (first_of(found, t) for t in ("ComputerSystem", "Manager", "UpdateService"))
    size = update.get("MaxImageSizeBytes")
    service = ("none" if not update else "disabled" if update.get("ServiceEnabled") is False
               else ", ".join(update_methods(found, update)) or "no update method")
    verdicts = Counter(r["verdict"] for r in results.values())
    readiness = [("Model", model), ("Redfish version", text(found[ROOT].get("RedfishVersion"))),
                 ("Health", f"system {health(system)} · BMC {health(manager)}"), ("Update service", service),
                 ("Max image size", f"{size} bytes ({size / 2**20:.0f} MiB)" if isinstance(size, int) else "-"),
                 ("BMC reset", reset_types(found, manager, "#Manager.Reset")),
                 ("System reset", reset_types(found, system, "#ComputerSystem.Reset")),
                 ("Task service", task_service(found)), ("Jobs to check", str(len(open_jobs(found)))),
                 ("Baselined update targets", f"{len(results)}: {verdicts['go']} go · {verdicts['skip']} skip · "
                                              f"{verdicts['block']} block"),
                 ("Baselined, update in-band", str(len(outside))),
                 ("Read at", time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(read_at)))]
    return [heading, block(f"{host} · Update readiness", PROPS, readiness),
            block(f"{host} · Firmware components", HOST_ROW, rows)]


# The overview: one report per host, the hosts grouped by vendor
def overview(servers, reads, baselines, policy, caption) -> list:
    by_vendor = {}
    for s, (found, read_at) in zip(servers, reads):
        by_vendor.setdefault(str(s.get("vendor", "-")), []).append(host_report(s, found, read_at, baselines, policy))
    out = [Text(caption)]
    for vendor, reports in sorted(by_vendor.items()):
        out.append(Rule(Text(f"{vendor} · {len(reports)} host{'s' * (len(reports) > 1)}", style="bold cyan"),
                        align="left"))
        out += [x for report in reports for x in report]
    return out


# Step 1 for every selected host: read it live, pre-flight it, put the hosts that pass in waves
def prepare(args) -> dict:
    """What plan shows and run starts from: servers, reads, results (None without a component), planned waves,
    baselines, policy and when the reads started."""
    servers = [s for s in load_servers() if not args.hosts or s["host"] in args.hosts]
    if not servers:
        raise SystemExit(f"no host of NetBox site {SITE.name}"
                         + (f" matches --hosts {' '.join(args.hosts)}" if args.hosts else ""))
    baselines, rollout = load_baseline(args.baseline), load_rollout(args)
    policy = {"allow_downgrade": args.allow_downgrade, "accept_no_rollback": args.accept_no_rollback,
              "images": load_images(args.images), "drain": rollout["drain"]}
    tunnels = [tunnel(s) for s in servers]  # fails on missing credentials before any request
    with ThreadPoolExecutor(len(servers)) as pool:
        reads = list(pool.map(read_host, servers, tunnels))
    results = [check(found, baselines, args.component, policy) for found, _ in reads] if args.component else None
    passing = [s for s, r in zip(servers, results or []) if r["verdict"] == "go"]
    planned = waves(passing, {s["host"]: r["model"] for s, r in zip(servers, results or [])}, rollout)
    return {"servers": servers, "reads": reads, "results": results, "planned": planned, "baselines": baselines,
            "policy": policy, "rollout": rollout,
            "read_at": time.strftime("%H:%M:%S UTC", time.gmtime(min(t for _, t in reads)))}


# Save the plan for a pipeline's later stages: what to update, from which files, with which options, in which waves
# Who planned, ran or cancelled: ROLLOUT_ACTOR when what started it says (a CI's actor, an API's authenticated user),
# else the account and host it runs as, the account sudo came from when it did. A claim, not an authentication
def actor() -> str:
    user = os.environ.get("SUDO_USER") or getpass.getuser()
    return os.environ.get("ROLLOUT_ACTOR") or f"{user}@{socket.gethostname()}"


# The git commit a catalog file was approved in: its last commit, by whom and when, and whether the file changed since.
# None when git doesn't track it, as the lab's catalog, which the ingest writes
def approval(path, repo=Path(__file__).parent) -> dict | None:
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a, "--", os.path.abspath(path)], capture_output=True,
                                    text=True, timeout=10).stdout.strip()
    try:
        commit, author, date = git("log", "-1", "--format=%H%x09%an%x09%aI").split("\t")
        return {"commit": commit, "author": author, "date": date, "modified": bool(git("status", "--porcelain"))}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def save_plan(args, servers, results, planned, rollout) -> None:
    """run --plan takes all of it from here, so the stages run what was planned: the files' sha256 and each host's
    inventory entry, so a run refuses either changed since, and each host's verdict with its identity, so a run blocks
    a host that isn't the one approved."""
    Path(args.save).write_text(json.dumps({
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "planned_by": actor(),
        "component": args.component,
        "inventory": f"NetBox {NETBOX_URL}, site {SITE.name}", "baseline": os.path.relpath(args.baseline),
        "images": os.path.relpath(args.images),
        "inputs": {os.path.relpath(f): sha256_of(f) for f in (args.baseline, args.images, rollout["file"]) if f},
        "approvals": {os.path.relpath(f): approval(f) for f in (args.baseline, args.images) if f},  # who approved
        "allow_downgrade": args.allow_downgrade, "accept_no_rollback": args.accept_no_rollback, "rollout": rollout,
        "waves": {name: [s["host"] for s in hosts] for name, hosts in planned},
        "servers": {s["host"]: s for s in servers},  # as the inventory had them: NetBox has no file to pin
        "verdicts": {s["host"]: {"verdict": r["verdict"], "running": r["running"], "target": r["want"],
                                 "reasons": r["reasons"], "checks": r["checks"], "identity": r.get("identity")}
                     for s, r in zip(servers, results)}}, indent=2))


# A pre-flight's checks to Loki, one event each, so a dashboard can lay every check against every host: Loki can't
# split the list a pre-flight event carries. base: the pre-flight event, its host, pipeline, stage and wave
def push_checks(base, checks, sending) -> None:
    for c in checks or []:
        push_event({**{k: base.get(k) for k in ("at", "host", "pipeline", "stage", "wave")}, "step": "pre-flight check",
                    "state": "passed" if c["ok"] else "failed", "check": c["check"], "detail": c["detail"]}, sending)


# The saved plan to Loki too, if LOKI is set: the policy and the waves, then every host's pre-flight verdict, its wave,
# versions and reasons, and for its component how the update activates and how it would be rolled back, so the
# pipeline's dashboard shows the plan before any stage runs
def push_plan(args, servers, reads, results, planned, rollout) -> None:
    sending, at = {}, datetime.now(timezone.utc).isoformat(timespec="seconds")
    plan = {"at": at, "step": "plan", "pipeline": Path(args.save).parent.name, "stage": "plan"}
    wave_of = {s["host"]: name for name, hosts in planned for s in hosts}
    push_event({**plan, "host": "-", "state": "saved", "detail": rollout_text(rollout),
                "waves": {name: [s["host"] for s in hosts] for name, hosts in planned}}, sending)
    for s, (found, _), r in zip(servers, reads, results):
        kind, uri = activation(found, r["component"]) if "error" not in found.get(ROOT, {}) else ("-", None)
        rtype = reset_type(found, kind, uri) if uri else None
        push_event({**plan, "host": s["host"], "state": r["verdict"], "wave": wave_of.get(s["host"]),
                    "running": text(r["running"]), "target": r["want"], "detail": "; ".join(r["reasons"]) or None,
                    "component": r["component"], "rollback": r["rollback"], "ab": r["ab"],
                    "activation": f"{kind}.Reset {text(rtype)}" if kind not in ("none", "-") else kind,
                    "host_restarts": kind in ("ComputerSystem", "Chassis")}, sending)
        push_checks({**plan, "host": s["host"], "wave": wave_of.get(s["host"])}, r["checks"], sending)


# A plan that stops the pipeline, as a stage's end would be: its end to Loki, its halt and end to the state database
# (pipeline_results, the dashboard's Result), its blocked hosts and the halt to the Pushgateway, so the pipeline's
# dashboard lists it and says how it ended though no stage ran. Best effort, like all three
def push_blocked(args, blocked, detail) -> None:
    pipeline = Path(args.save).parent.name
    end = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "host": "-", "step": "run", "state": "end",
           "pipeline": pipeline, "stage": "plan", "detail": detail}
    push_event(end, {})
    if os.environ.get("STATE_DB"):
        try:
            with connect(pipeline) as db:
                for event in ({**end, "step": "gate", "state": "halted", "wave": "plan", "blocked": blocked}, end):
                    save_event({"db": db}, event)
        except psycopg.Error as e:
            log.warning("state: %s", e)
    url = os.environ.get("PUSHGATEWAY")
    if not url:
        return
    try:
        body = (sample("rollout_hosts", blocked, wave="plan", state="blocked") + "\n" +
                sample("rollout_gate_halted", 1, wave="plan") + "\n" +
                sample("rollout_scenario", 1, scenario=SCENARIO) + "\n")
        requests.put(f"{url.rstrip('/')}/metrics/job/rollout/site/{SITE.name}/pipeline/{pipeline}/stage/plan",
                     data=body, timeout=2).raise_for_status()
    except Exception as e:
        log.warning("metrics: %s", reason(str(e)))


# Plan: step 1 shown, pre-flight per host and the waves; without a component, a report per host
def plan(args) -> list:
    step = prepare(args)
    servers, reads, results, planned, baselines, policy, read_at, rollout = (
        step[k] for k in ("servers", "reads", "results", "planned", "baselines", "policy", "read_at", "rollout"))
    if args.component is None:
        if args.save:
            raise SystemExit("plan --save needs a component: it saves the waves of one component's update")
        unread = sum("error" in found.get(ROOT, {}) for found, _ in reads)
        caption = (f"{len(servers)} hosts read live from {read_at} · {unread} without a live read · "
                   f"baseline from {os.path.relpath(args.baseline)}")
        return overview(servers, reads, baselines, policy, caption)
    by_vendor = {}
    for s, r in zip(servers, results):
        by_vendor.setdefault(str(s.get("vendor", "-")), []).append(
            (s["host"], str(s.get("project", "-")), r["model"], r["updateable"], r["ab"], r["rollback"],
             text(r["running"]), text(r["want"]), r["direction"], r["verdict"],
             "\n".join([*r["reasons"], *filter(None, r["notes"])]) or "-", r["methods"]))
    counts = Counter(r["verdict"] for r in results)
    caption = (f"{len(servers)} hosts read live from {read_at} · {counts['go']} go · {counts['skip']} skip · "
               f"{counts['block']} block · baseline from {os.path.relpath(args.baseline)}\n"
               f"Rollout policy ({rollout['file'] or 'defaults'}): {rollout_text(rollout)}")
    if args.save:
        save_plan(args, servers, results, planned, rollout)
        push_plan(args, servers, reads, results, planned, rollout)
        caption += f" · saved to {args.save}"
        if counts["block"] and not counts["go"]:  # nothing can go because of blocks: the pipeline stops here
            args.exit_code = 1
            caption += " · every host to update is blocked: a person has to look"
            push_blocked(args, counts["block"], "every host to update is blocked: a person has to look")
    return [Text(caption),
            *(block(f"Pre-flight · {args.component} · {vendor}", PREFLIGHT_ROW, rows)
              for vendor, rows in sorted(by_vendor.items())),
            block("Plan", PLAN_ROW, [(name, str(len(hosts)), ", ".join(s["host"] for s in hosts))
                                     for name, hosts in planned]) or Text("Plan: no host to update")]


# ---- State: each host's lock and every event, in the rollout state database (PostgreSQL, STATE_DB) ----

# A connection to the state database, named after the pipeline: how dead_runs tells a run that died from one still
# going. Raises psycopg.Error
def connect(pipeline) -> psycopg.Connection:
    return psycopg.connect(os.environ["STATE_DB"], autocommit=True, connect_timeout=5,
                           application_name=f"rollout {pipeline}")


# The state database: run --yes stops without it, as it can't lock a host
def state_db(pipeline="-") -> psycopg.Connection:
    if not os.environ.get("STATE_DB"):
        raise SystemExit("run --yes needs the state database for its host locks: STATE_DB, which make sets")
    try:
        return connect(pipeline)
    except psycopg.Error as e:
        raise SystemExit(f"the state database: {e}. make control-up starts it")


# Whether a pipeline's run is still going, by its connection to the state database; None without the database, so
# the report goes by the record alone
def alive(pipeline) -> bool | None:
    if not os.environ.get("STATE_DB"):
        return None
    try:
        with connect("report") as db:
            return db.execute("SELECT EXISTS (SELECT FROM pg_stat_activity WHERE application_name = %s)",
                              (f"rollout {pipeline}",)).fetchone()[0]
    except psycopg.Error:
        return None


# Take the locks of a stage's hosts for its pipeline, every one or none: [(host, the pipeline holding it)] when one is
# held, else []. In one order, so two pipelines after the same hosts wait on each other rather than deadlock
def lock(db, pipeline, stage, hosts) -> list[tuple[str, str]]:
    with db.transaction():
        taken = {h for h, in db.execute("INSERT INTO host_locks (host, site, pipeline, stage) SELECT "
                                        "unnest(%s::text[]), %s, %s, %s ON CONFLICT (host) DO NOTHING RETURNING host",
                                        (sorted(hosts), SITE.name, pipeline, stage))}
        if taken == set(hosts):
            return []
        held = db.execute("SELECT host, pipeline FROM host_locks WHERE host = ANY(%s) ORDER BY host",
                          (sorted(set(hosts) - taken),)).fetchall()
        raise psycopg.Rollback  # none taken
    return held


# Give back a stage's locks at its end; a host left for a person keeps its lock until make unlock. The hosts kept
def release(db, pipeline, hosts, outcomes) -> list[str]:
    kept = sorted(o["host"] for o in outcomes if o["state"] == "needs_attention")
    db.execute("DELETE FROM host_locks WHERE pipeline = %s AND host = ANY(%s)",
               (pipeline, [h for h in hosts if h not in kept]))
    return kept


_save_lock = threading.Lock()


# Add one event of a run to the state database's events, which a host's state is the latest of. Best effort, like the
# metrics: the locks are taken by then, the record keeps every event, and a run never stops halfway through a flash for
# its state database. One that fails waits with the events after it; RETRY_AFTER later they all go in, in order, on a
# new connection if the old one broke (the database restarted). state: {"db": the run's connection}
def save_event(state, event) -> None:
    with _save_lock:
        pending = state.setdefault("pending", [])
        pending.append(event)
        if time.monotonic() < state.get("retry", 0):
            return
        try:
            if state["db"].broken:
                state["db"] = connect(event["pipeline"])
            fields = ("pipeline", "stage", "wave", "host", "step", "state")
            with state["db"].transaction(), state["db"].cursor() as cur:
                cur.executemany("INSERT INTO events (at, site, pipeline, stage, wave, host, step, state, event) VALUES "
                                "(%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
                                [(e["at"], SITE.name, *map(e.get, fields), json.dumps(e, default=str)) for e in pending])
            pending.clear()
        except psycopg.Error as e:
            state["retry"] = time.monotonic() + RETRY_AFTER
            log.warning("state: %s; %d events wait for the state database, tried again in %ss", e, len(pending),
                        RETRY_AFTER)


# ---- Run: steps 2 to 6 on each host that passes, wave by wave ----

_record_lock = threading.Lock()


# Append one event to the run's record, runs/<pipeline>-<stage>.jsonl: before an action its intent, after it its result
def record(path, host, step, state, **detail) -> dict:
    event = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "host": host, "step": step,
             "state": state, **detail}
    with _record_lock, open(path, "a") as f:
        f.write(json.dumps(event, default=str) + "\n")
    log.info("%s: %s %s%s", host, step, state, f" · {detail['detail']}" if detail.get("detail") else "")
    return event


# A failed answer as text: the Redfish error's first extended message, else its message, with the status
def error_text(status, body) -> str:
    error = obj(body.get("error"))
    extended = [m.get("Message") for m in error.get("@Message.ExtendedInfo") or [] if isinstance(m, dict)]
    return f"HTTP {status or 'no answer'}: {next(filter(None, extended), None) or error.get('message') or '-'}"


# What a component's new firmware takes effect on, so what to reset: (Manager, ComputerSystem or Chassis, its URI)
def activation(found, component) -> tuple[str, str | None]:
    touched = entries(found, component)
    if touched and all(d.get("ResetRequiredOnUpdate") is False for d in touched):
        return "none", None
    owners = [(kind, u) for kind in ("Manager", "ComputerSystem", "Chassis") for u, _ in of(found, kind)]
    for item in (uri_of(r) for d in touched for r in d.get("RelatedItem") or []):
        for kind, u in owners:
            if item and (item == u or item.startswith(u + "/")):
                return kind, u
    kind = "Manager" if component == "Manager (BMC)" else "ComputerSystem"
    return kind, next((u for k, u in owners if k == kind), None)


# The reset type that activates firmware on a manager, system or chassis: the first preferred one it accepts
def reset_type(found, kind, uri) -> str | None:
    allowed = allowed_resets(found, found.get(uri) or {}, f"#{kind}.Reset")
    return next((t for t in RESET_PREFERENCE.get(kind, ()) if allowed is None or t in allowed), None)


# How an image reaches the BMC: pushed to MultipartHttpPushUri when it's a file, or pulled by the BMC with SimpleUpdate
# when it's a URL; {method, action, uri, protocol}, {} when neither can
def handover(found, image) -> dict:
    update, file = first_of(found, "UpdateService"), image.get("file", "")
    simple = obj(obj(update.get("Actions")).get("#UpdateService.SimpleUpdate")).get("target")
    if update.get("MultipartHttpPushUri") and image_path(file):
        return {"method": "push", "action": "MultipartHttpPushUri", "uri": update["MultipartHttpPushUri"]}
    if simple and "://" in file:
        return {"method": "pull", "action": "#UpdateService.SimpleUpdate", "uri": simple,
                "protocol": file.split("://")[0].upper()}
    return {}


# Step 3: hand the image to the BMC, to install at its apply time (the reset, or StartUpdate); ((task monitor, task),
# error), None if none
def start_update(tunnel, found, component, image, cut=None) -> tuple[tuple, str | None]:
    file, targets, how = image.get("file", ""), update_targets_of(found, component), handover(found, image)
    params = {**({"Targets": targets} if targets else {}), "@Redfish.OperationApplyTime": apply_time(found)}
    if how.get("method") == "push":
        with open(image_path(file), "rb") as f:
            # urllib3 applies the first timeout while it sends the body, so it has to cover the whole upload
            status, headers, body = send(tunnel, "POST", how["uri"], timeout=(900, 900), files={
                "UpdateParameters": (None, json.dumps(params), "application/json"),
                "UpdateFile": (image_path(file).name, f.read(cut) if cut else f, "application/octet-stream")})
    elif how.get("method") == "pull":
        body = {"ImageURI": file, "TransferProtocol": how["protocol"], **params}
        status, headers, body = send(tunnel, "POST", how["uri"], json=body)
    else:
        return (None, None), "no way to hand this image over: multipart push needs a file, SimpleUpdate a URL"
    if status == 202:
        return handed(headers, body), None
    return (None, None), (None if status in (200, 201, 204) else error_text(status, body))


# What a 202 hands back to follow: (task monitor, task); a BMC may answer with the Task itself
def handed(headers, body) -> tuple:
    task = uri_of(body) if body.get("TaskState") else None
    return headers.get("Location") or body.get("TaskMonitor") or task, task


# Step 3 on a BMC whose apply time is OnStartUpdateRequest: the upload's task waits Pending until StartUpdate. The task
# to follow from then on (StartUpdate's own, if it hands one, else the upload's), and what StartUpdate did
def start_staged(tunnel, found, monitor, task_uri) -> tuple[tuple, str]:
    target = obj(obj(first_of(found, "UpdateService").get("Actions")).get("#UpdateService.StartUpdate")).get("target")
    status, headers, body = send(tunnel, "POST", target, json={})
    if status not in (200, 202, 204):
        return (monitor, task_uri), f"refused: {error_text(status, body)}"
    own = handed(headers, body) if status == 202 else (None, None)
    return (own if own[0] else (monitor, task_uri)), "started"


# A Task resource's standard properties, as the record keeps them
def task_of(uri, body) -> dict:
    messages = [{"severity": m.get("MessageSeverity") or m.get("Severity"), "message_id": m.get("MessageId"),
                 "message": m.get("Message")} for m in body.get("Messages") or [] if isinstance(m, dict)]
    return {"uri": uri, "state": body.get("TaskState"), "status": body.get("TaskStatus"),
            "percent": body.get("PercentComplete"), "start": body.get("StartTime"), "end": body.get("EndTime"),
            "messages": messages}


# Follow an update task until it ends: (end state, its last message, the task as last read)
def follow_task(tunnel, monitor, task_uri, timeout, changed, stop=()) -> tuple[str, str, dict]:
    """The Task resource carries the state, PercentComplete and messages; the monitor only says whether it's done, so
    it's polled only when the BMC names no task. changed(task) is called on every change of state, percent or
    messages, so the record follows the task. stop: states to return at too, as Pending for a staged update."""
    if not (monitor or task_uri):
        return "Completed", "accepted without a task", {}
    until, task, seen = time.monotonic() + timeout, {}, None
    while time.monotonic() < until:
        status, headers, body = send(tunnel, "GET", task_uri or monitor)
        if status in (0, 401, 404, 410):
            return "gone", f"task answered {status or 'nothing'}", task
        if body.get("TaskState"):
            task_uri = task_uri or uri_of(body)
            task = task_of(task_uri or monitor, body)
        state = body.get("TaskState") or ("Exception" if "error" in body else "Completed" if status != 202 else None)
        if state == "Completed" and body.get("TaskStatus") == "Critical":
            state = "Exception"
        if task and (task["state"], task["percent"], len(task["messages"])) != seen:
            seen = task["state"], task["percent"], len(task["messages"])
            changed(task)
        if state in ("Completed", "Exception", "Killed", "Cancelled", *stop):
            last = task["messages"][-1] if task.get("messages") else None
            return state, f"{last['message_id']}: {last['message']}" if last else "-", task
        time.sleep(min(int(headers.get("Retry-After") or 5), 30))
    return "timeout", f"no end after {timeout}s", task


# Wait for the BMC after reset
def wait_back(server, timeout, grace=180) -> tuple[bool, float]:
    root, start, down = f"{server['scheme']}://{server['host']}{ROOT}", time.monotonic(), False
    while time.monotonic() - start < timeout:
        try:
            code = requests.get(root, verify=server.get("verify", True), timeout=5).status_code
        except requests.RequestException:
            code = 0
        down = down or code != 200
        if code == 200 and (down or time.monotonic() - start > grace):
            return True, time.monotonic() - start
        time.sleep(5)
    return False, time.monotonic() - start


# Wait for a system after its reset: PowerState On and, where reported, BootProgress OSRunning, or the state the system
# reported before the reset reached again by a new boot (a newer LastStateTime): a BMC that can't see the OS stops
# earlier, at SystemHardwareInitializationComplete say; (back, last seen)
def wait_host(server, uri, timeout, before) -> tuple[bool, str]:
    was = obj(before.get("BootProgress"))
    time.sleep(60)
    until, seen = time.monotonic() + timeout, "-"
    while time.monotonic() < until:
        _, _, doc = send(tunnel(server), "GET", uri)
        progress = obj(doc.get("BootProgress"))
        power, boot, at = doc.get("PowerState"), progress.get("LastState"), progress.get("LastStateTime")
        seen = f"PowerState {text(power)}, BootProgress {text(boot)}"
        again = boot == was.get("LastState") and at not in (None, was.get("LastStateTime"))
        if power == "On" and (boot in (None, "OSRunning") or again):
            return True, seen
        time.sleep(10)
    return False, seen


# Step 4: reset what activates the new firmware, then wait until it's back; (ok, detail)
def reset(server, found, kind, uri, restarted, timeout) -> tuple[bool, str]:
    """restarted: the BMC already restarted by itself during the update (apply time Immediate); only wait for it."""
    if kind == "none":
        return True, "no reset needed: ResetRequiredOnUpdate false"
    if not restarted:
        rtype = reset_type(found, kind, uri) if uri else None
        target = obj(obj(obj(found.get(uri)).get("Actions")).get(f"#{kind}.Reset")).get("target")
        if not (rtype and target):
            return False, f"no {kind}.Reset to activate the firmware with"
        link_ = tunnel(server)
        location = login(link_)
        # a system the update left off (a BMC that flashes the BIOS with the host powered off) is powered on, not
        # restarted: a restart of a system that is off is refused
        if kind != "Manager" and obj(send(link_, "GET", uri)[2]).get("PowerState") == "Off":
            rtype = "On"
        status, _, body = send(link_, "POST", target, json={"ResetType": rtype})
        if kind != "Manager" and location:
            logout(link_, location)
        if status not in (200, 202, 204):
            return False, f"{kind}.Reset {rtype}: {error_text(status, body)}"
    if kind == "Manager":
        back, seconds = wait_back(server, timeout)
        return back, (f"BMC back after {seconds:.0f}s" if back else f"BMC not back after {timeout}s")
    back, seen = wait_host(server, uri, timeout, obj(found.get(uri)))
    return back, (f"{kind}.Reset {rtype}: {seen}" if not restarted else seen)


# The state post-checks compare against: running version, the health of every system and manager, open jobs
def before_state(found, running) -> dict:
    return {"version": text(running), "jobs": [j[0] for j in open_jobs(found)],
            "health": {u: health(d) for kind in ("ComputerSystem", "Manager") for u, d in of(found, kind)}}


# Step 5: the checks after the reset, on a fresh live read; (passed, [(check, passed, detail)], the version running)
def post_check(server, key, want, before) -> tuple[bool, list[dict], str]:
    """A BMC that can't be read fails them all. A BMC answers before it is ready: until its software manager fills the
    firmware inventory, the running version isn't reported, so that is read again, every 10 s for up to 3 min, before
    it counts. A version that is reported and wrong fails at once."""
    until = time.monotonic() + 180
    while True:
        found, _ = read_host(server, tunnel(server))
        if "error" in found.get(ROOT, {}):
            return False, [{"check": "live read", "ok": False, "detail": found[ROOT]["error"]}], "-"
        running = text(firmware(found).get(resolve(found, key), (None, ""))[0])
        if running != "-" or time.monotonic() > until:
            break
        time.sleep(10)
    return after_checks(found, key, want, before)


# The post-check on one read: the version asked for now runs; every system and manager is OK, or no worse than
# before (one that reported no health before and still doesn't passes; one that is gone fails); no new job or task
# failed or hangs
def after_checks(found, key, want, before) -> tuple[bool, list[dict], str]:
    running = text(firmware(found).get(resolve(found, key), (None, ""))[0])
    now = {u: health(d) for kind in ("ComputerSystem", "Manager") for u, d in of(found, kind)}
    was = before["health"]
    jobs = [j for j in open_jobs(found) if j[0] not in before["jobs"]]
    checks = [{"check": "running version", "ok": running == want,
               "detail": f"{running}, target {want} · {evidence(found, resolve(found, key))}"},
              *({"check": "health", "ok": h == "OK" or h == was.get(u), "detail": f"{u}: {h}, before {was.get(u, '-')}",
                 "resource": u} for u, h in now.items()),
              *({"check": "health", "ok": False, "detail": f"{u}: gone, before {h}", "resource": u}
                for u, h in was.items() if u not in now),
              {"check": "new jobs and tasks", "ok": not jobs,
               "detail": ", ".join(f"{j[1]}: {j[2]}" for j in jobs) or "none"}]
    return all(c["ok"] for c in checks), checks, running


# How the post-check knows the running version: the firmware reports it itself, "self-reported", unless the BMC
# reports SPDM integrity for the component, a ComponentIntegrity that targets or protects one of its firmware inventory
# entries or what they belong to (RelatedItem). That is only offered here: checking its signed measurements against the
# release's reference values is production's (README.md, What needs to be done)
def evidence(found, component) -> str:
    docs = entries(found, component)
    mine = {uri_of(d) for d in docs} | {uri_of(i) for d in docs for i in d.get("RelatedItem") or []}
    for uri, d in of(found, "ComponentIntegrity"):
        targets = {norm(d.get("TargetComponentURI") or ""),
                   *map(uri_of, obj(d.get("Links")).get("ComponentsProtected") or [])} - {"", None}
        spdm = d.get("ComponentIntegrityType") == "SPDM" and d.get("ComponentIntegrityEnabled") is not False
        if spdm and mine & targets:
            return f"SPDM offered ({uri}), not verified"
    return "self-reported"


# Steps 3 to 5 for one image: update, reset, post-check; (passed, activated, what happened), each step recorded
def apply(server, found, key, image, want, before, policy, rec, phase) -> tuple[bool, bool, str]:
    """activated: the reset ran, so the firmware running may have changed and a failure then needs a rollback."""
    host, component = server["host"], resolve(found, key)
    kind, target = activation(found, component)
    link_ = tunnel(server)
    location = login(link_)
    fault = policy.get("fault")
    noted = lambda *kinds: {"fault": f"{fault}: {FAULTS[fault]}"} if fault in kinds else {}  # where a fault acts
    staged = apply_time(found) == "OnStartUpdateRequest"
    rec(host, f"{phase}update", "start", **handover(found, image), image={k: image.get(k) for k in ("file", "sha256")},
        target=want, apply_time=apply_time(found), targets=update_targets_of(found, component),
        **noted("silent-fail", "rejected") if not phase else {})
    cut = 8 * 2**20 if fault == "rejected" and not phase else None
    (monitor, task_uri), error = start_update(link_, found, component, image, cut)
    # lambda task: the task as just read -> one record event, so the record follows it through every change
    changed = lambda task: rec(host, f"{phase}update", "task", task=task, detail=task_line(task))
    state, message, task = (("failed", error, {}) if error
                            else follow_task(link_, monitor, task_uri, TASK_TIMEOUT, changed,
                                             ("Pending",) if staged else ()))
    started = None  # what StartUpdate did, for the record
    if staged and state == "Pending":  # staged: StartUpdate applies it, its task followed under the same step
        (monitor, task_uri), started = start_staged(link_, found, monitor, task_uri)
        # refused: followed still, as the BMC or a person may start it; Pending at the timeout fails, unreset
        state, message, task = follow_task(link_, monitor, task_uri, TASK_TIMEOUT, changed)
        message += f"; StartUpdate {started}" if started != "started" else ""
    elif staged and state == "Completed":  # the BMC, or a person, ran it already: a StartUpdate would be refused
        started = "not needed: the BMC started it"
    rec(host, f"{phase}update", state, detail=message, task=task, **{"start_update": started} if started else {})
    if location and state != "gone":
        logout(link_, location)
    if state not in ("Completed", "gone"):
        return False, False, f"{phase}update {state}: {message}"
    rec(host, f"{phase}reset", "start", action=f"#{kind}.Reset" if kind != "none" else None, resource=target,
        reset_type=reset_type(found, kind, target) if target else None, restarted=state == "gone",
        **noted("no-return"))
    ok, detail = reset(server, found, kind, target, state == "gone",
                       45 if fault == "no-return" else policy["reset_timeout"])
    rec(host, f"{phase}reset", "done" if ok else "failed", detail=detail)
    if not ok:
        return False, True, f"{phase}reset: {detail}"
    passed, checks, running = post_check(server, key, want, before)
    if fault == "unhealthy" and not phase:
        checks, passed = [*checks, {"check": "injected fault", "ok": False, "detail": FAULTS[fault]}], False
    rec(host, f"{phase}post-check", "passed" if passed else "failed", checks=checks, running=running, target=want)
    failed = "; ".join(f"{c['check']}: {c['detail']}" for c in checks if not c["ok"])
    return passed, True, f"{phase}post-check " + ("passed" if passed else f"failed ({failed})")


# Step 2 and the undrain of step 6: take a host out of the scheduler or give it back; (ok, output)
def scheduler(command, server) -> tuple[bool, str]:
    """policy.yaml's drain or undrain command with {host} and {node} (the host's name in NetBox, else its address)
    filled in. A drain must return only once the node is empty, its jobs ended, not once the scheduler stops sending it
    new ones; one still running after SCHEDULER_TIMEOUT fails. None configured: nothing to do, as in the lab."""
    if not command:
        return True, "no scheduler configured"
    try:
        argv = shlex.split(command.format(host=server["host"], node=server.get("node", server["host"])))
        p = subprocess.run(argv, capture_output=True, text=True, timeout=SCHEDULER_TIMEOUT)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return p.returncode == 0, (p.stdout + p.stderr).strip()[-300:] or f"exit {p.returncode}"


# One host through steps 2 to 6, read and pre-flighted again first; its outcome for the run table
def run_host(server, key, baselines, policy, rec) -> dict:
    """A drain only when the reset touches the host (a system or chassis reset). A failure before the reset leaves
    the old firmware running: undrain. After it: roll back by reinstalling the version that ran before, check again,
    undrain. A failed rollback, or no way to roll back, leaves the host drained for a person: needs_attention, as does
    an undrain that failed."""
    host, started = server["host"], time.monotonic()
    found, _ = read_host(server, tunnel(server))
    r = check(found, baselines, key, policy)
    planned = policy.get("identities", {}).get(host)
    if planned and r["verdict"] == "go" and r.get("identity") != planned:  # another BMC answers at its address
        detail = f"not the BMC the plan approved: {r.get('identity')}, approved {planned}"
        r.update(verdict="block", reasons=[detail], checks=[*r["checks"], {"check": "identity", "ok": False,
                                                                           "detail": detail}])
    rec(host, "pre-flight", r["verdict"], checks=r["checks"], reasons=r["reasons"], running=r["running"],
        target=r["want"], identity=r.get("identity"))
    out = {"host": host, "from": text(r["running"]), "now": text(r["running"])}
    if r["verdict"] != "go":
        return {**out, "state": "skipped" if r["verdict"] == "skip" else "blocked", "detail": "; ".join(r["reasons"]),
                "seconds": time.monotonic() - started}
    component, want = r["component"], r["want"]
    before = before_state(found, r["running"])
    drain = activation(found, component)[0] in ("ComputerSystem", "Chassis")
    if drain:
        rec(host, "drain", "start", command=policy["drain"])
        ok, output = scheduler(policy["drain"], server)
        rec(host, "drain", "done" if ok else "failed", detail=output)
        if not ok:
            return {**out, "state": "failed", "detail": f"drain: {output}", "seconds": time.monotonic() - started}
    else:
        rec(host, "drain", "skipped", detail="not needed: the reset leaves the host running")
    policy = {**policy, "fault": policy["faults"].get(host) or policy["faults"].get("*")}
    image = image_for(policy["images"], found, r["model"], component,
                      before["version"] if policy["fault"] == "silent-fail" else want)
    passed, activated, detail = apply(server, found, key, image, want, before, policy, rec, "")
    state = "updated" if passed else "failed"
    if not passed and activated:
        back = image_for(policy["images"], found, r["model"], component, before["version"])
        if not r["rollback"].startswith("reinstall") or not back:
            state, detail = "needs_attention", f"{detail}; no rollback: the update went on by --accept-no-rollback"
        else:
            rec(host, "rollback", "start", to=before["version"], reason=detail)
            fresh, _ = read_host(server, tunnel(server))
            rolled, _, how = apply(server, found if "error" in fresh.get(ROOT, {}) else fresh, key, back,
                                   before["version"], before, policy, rec, "rollback ")
            rec(host, "rollback", "done" if rolled else "failed", verified=rolled, detail=how)
            state, detail = ("rolled_back" if rolled else "needs_attention"), f"{detail}; {how}"
    if drain and state != "needs_attention":
        rec(host, "undrain", "start", command=policy["undrain"])
        ok, output = scheduler(policy["undrain"], server)
        rec(host, "undrain", "done" if ok else "failed", detail=output)
        if not ok:  # the firmware may be fine, but the host isn't back in service
            state, detail = "needs_attention", f"{detail}; undrain failed: {output}"
    else:
        rec(host, "undrain", "skipped", detail="kept drained for a person" if drain else "nothing was drained")
    now, _ = read_host(server, tunnel(server))
    running = firmware(now).get(resolve(now, key), (None, ""))[0] if "error" not in now.get(ROOT, {}) else None
    rec(host, "done", state, detail=detail, running=running, target=want, before=before["version"])
    return {**out, "state": state, "now": text(running), "detail": detail, "seconds": time.monotonic() - started,
            "server": server, "before": before, "target": want}


# What run would do on a host that passes, for the dry run: one row of the actions table
def actions(server, found, r, policy, letter) -> tuple[str, ...]:
    """letter: {version: its letter in the Versions table above, which names each version's package}"""
    component = r["component"]
    kind, uri = activation(found, component)
    how = handover(found, image_for(policy["images"], found, r["model"], component, r["want"]) or {})
    drain = (f"yes: {policy['drain'] or 'no scheduler configured'}" if kind in ("ComputerSystem", "Chassis")
             else "no: the host keeps running")
    rtype = reset_type(found, kind, uri) if uri else None
    targets = ", ".join(update_targets_of(found, component)) or "BMC decides"
    back = r["rollback"]
    return (server["host"], component, f"{letter[text(r['running'])]} → {letter[r['want']]}", drain,
            f"{how['method']} · {apply_time(found)}" + (" · then StartUpdate" if apply_time(found) ==
                                                        "OnStartUpdateRequest" else "") + f" · to {targets}"
            if how else "no way to hand it over",
            (f"{kind}.Reset {text(rtype)}" + (", On if the update left it off" if kind != "Manager" else ""))
            if kind != "none" else "none needed",
            f"reinstall {letter[text(r['running'])]}" if back.startswith("reinstall") else back)


# The versions a run moves between, a letter each, with the package the catalog has for each: the target's is the one
# pushed, the running one's is the rollback's
def versions_table(go, images) -> tuple[dict, Table | list]:
    """go: (server, found, pre-flight result) of every host the run will update"""
    targets = list(dict.fromkeys(r["want"] for _, _, r in go))
    running = Counter(text(r["running"]) for _, _, r in go)
    letter = {v: chr(ord("A") + i) for i, v in enumerate(dict.fromkeys([*targets, *running]))}
    package = {}
    for _, found, r in go:
        for v in (r["want"], text(r["running"])):
            image = image_for(images, found, r["model"], r["component"], v) or {}
            package.setdefault(v, f"{image['file']} (sha256 {str(image.get('sha256'))[:12]}…)" if image else "none")
    rows = [(letter[v], v, "target" if v in targets else "running now", str(running[v]), package[v]) for v in letter]
    return letter, block("Versions", VERSIONS_ROW, rows, expand=False)


# The soak after a wave: wait, then check its updated hosts again as the post-check did; a host that went bad since is
# recorded and ends needs_attention. The hosts that failed it
def soak(done, key, wait, rec, cancelled=lambda: False) -> list[dict]:
    end = time.monotonic() + wait
    while time.monotonic() < end and not cancelled():
        time.sleep(min(5, max(0, end - time.monotonic())))
    if cancelled():
        return []
    soured = []
    for o in (o for o in done if o["state"] == "updated"):
        passed, checks, running = post_check(o["server"], key, o["target"], o["before"])
        rec(o["host"], "soak", "passed" if passed else "failed", checks=checks, running=running, target=o["target"],
            waited=wait)
        if not passed:
            o["state"] = "needs_attention"
            rec(o["host"], "done", "needs_attention", detail=f"soak: failed {wait}s after the update", running=running,
                target=o["target"], before=o["before"]["version"])
            soured.append(o)
    return soured


# Why the waves stage may not start, from the record of the pipeline's canary stage: it never ran for real, never
# reached its gate, or its gate halted; None when the gate passed
def canary_unpassed(pipeline) -> str | None:
    path = RUNS / f"{pipeline}-canary.jsonl"
    if not path.is_file():
        return f"no record of its run, {path}"
    gate = next((e for e in reversed(events_of([path])) if e["step"] == "gate" and e.get("wave") == "canary"), None)
    return None if gate and gate["state"] == "passed" else "its gate halted" if gate else "it never reached its gate"


# The gate after a wave: any failure halts the canary, a strict wave, or a wave with a host that failed its soak; a
# later wave halts when more than failure_rate of its hosts tried failed. states: the wave's hosts. Judged on its own,
# a bad wave isn't diluted by the good ones before it; and as each wave before it passed, the stage's share stays
# under failure_rate too
def gate(wave, states, soured, rollout) -> dict:
    strict = wave == "canary" or wave in {f"wave {n}" for n in range(1, rollout["strict_waves"] + 1)}
    tried = [s for s in states if s not in ("skipped", "blocked")]
    failed = [s for s in tried if s in FAILED_STATES]
    halted = bool(failed) and (strict or soured > 0 or len(failed) / len(tried) > rollout["failure_rate"])
    return {"halted": halted, "failed": len(failed), "tried": len(tried), "strict": strict}


# Run: one stage of a saved plan, the canary or the waves after it: step 1 again, then steps 2 to 6 wave by wave;
# without --yes, the dry run
def run(args) -> list:
    """The saved plan decides the component, files, options, rollout policy and waves. args.exit_code is 1 when a gate
    fails: a failure in the canary or a strict wave, a soak check that failed, or more than failure_rate of the hosts
    tried failed."""
    args.exit_code, saved = 0, json.loads(Path(args.plan).read_text())
    if changed := changed_inputs(saved):
        raise SystemExit(f"changed since the plan was approved: {', '.join(changed)}. A run does only what its "
                         "plan approved: plan again")
    for key in ("component", "baseline", "images", "allow_downgrade", "accept_no_rollback"):
        setattr(args, key, saved[key])
    stage = {name: hosts for name, hosts in saved["waves"].items() if (name == "canary") == (args.stage == "canary")}
    args.hosts = [h for hosts in stage.values() for h in hosts]
    if not args.hosts:
        return [Text(f"Nothing to do: the plan has no host for the {args.stage} stage")]
    if changed := changed_hosts(saved, load_servers(), args.hosts):
        raise SystemExit(f"changed in the inventory since the plan was approved: {', '.join(changed)}. A run does "
                         "only what its plan approved: plan again")
    step = prepare(args)
    servers, reads, results, baselines, policy = (
        step[k] for k in ("servers", "reads", "results", "baselines", "policy"))
    rollout = saved["rollout"]
    by_host = {s["host"]: s for s in servers}
    planned = [(name, [by_host[h] for h in hosts if h in by_host]) for name, hosts in stage.items()]
    policy.update(faults=dict(args.fault or []), drain=rollout["drain"], undrain=rollout["undrain"],
                  reset_timeout=args.reset_timeout,
                  identities={h: v.get("identity") for h, v in saved["verdicts"].items()})
    counts = Counter(r["verdict"] for r in results)
    faults = f"\nFaults injected: {', '.join(f'{h}={k}' for h, k in args.fault)}" if args.fault else ""
    caption = (f"{len(servers)} hosts read live from {step['read_at']} · {counts['go']} go · {counts['skip']} "
               f"skip · {counts['block']} block\nRollout policy: {rollout_text(rollout)}{faults}")
    found_of = {s["host"]: (found, r) for s, (found, _), r in zip(servers, reads, results)}
    go = [(s, *found_of[s["host"]]) for _, hosts in planned for s in hosts]
    letter, legend = versions_table(go, policy["images"])
    rows = [(name, *actions(s, *found_of[s["host"]], policy, letter)) for name, hosts in planned for s in hosts]
    skipped = [f"{s['host']}: {r['verdict']}, {'; '.join(r['reasons'])}" for s, r in zip(servers, results)
               if r["verdict"] != "go"]
    plan_view = [Text(caption), *([legend, block("Actions per host", ACTIONS_ROW, rows)] if rows
                                  else [Text("Nothing to do: no host passes")])]
    if not args.yes:
        return [*plan_view, Text("\n".join([*skipped, "Dry run: no firmware changes. Add --yes to run it."]))]
    refused = [s["host"] for name, hosts in planned for s in hosts if s.get("writable") is not True]
    if refused:
        raise SystemExit(f"not tagged writable in NetBox: {', '.join(refused)}. Only hosts tagged writable are "
                         "updated; production stays read-only.")
    pipeline = Path(args.plan).parent.name
    if args.stage == "waves" and saved["waves"].get("canary") and (why := canary_unpassed(pipeline)):
        raise SystemExit(f"the canary hasn't passed: {why}. The waves start only once the plan's canary passed its "
                         "gate: run --stage canary first")
    db = state_db(pipeline)
    if held := lock(db, pipeline, args.stage, args.hosts):
        raise SystemExit(f"locked: {', '.join(f'{h} by {p}' for h, p in held)}. One pipeline at a time touches a host: "
                         "wait for it to end, or make unlock HOST=... once a person checked the host")
    RUNS.mkdir(exist_ok=True)
    path = RUNS / f"{pipeline}-{args.stage}.jsonl"
    group, pushing = f"site/{SITE.name}/pipeline/{pipeline}/stage/{args.stage}", {}
    # the stage's part of the saved plan: a host the run hasn't reached yet takes its versions from the plan
    # and how many hosts the whole plan has, which a canary that halts never reaches
    planned_stage = {**saved, "waves": stage, "planned": sum(map(len, saved["waves"].values()))}

    wave_of, sending, saving = {h: name for name, hosts in planned for h in (s["host"] for s in hosts)}, {}, {"db": db}

    # lambda *event, **detail: record one event, send it to Loki and the state database, then push the run's metrics as
    # they stand
    def rec(*event, **detail) -> None:
        e = record(path, *event, **detail)
        sent = {**e, "pipeline": pipeline, "stage": args.stage, "wave": e.get("wave") or wave_of.get(e["host"]),
                **({"next": NEXT_STEP.get(e["state"])} if e["step"] == "done" else {})}
        push_event(sent, sending)
        save_event(saving, sent)
        if e["step"] == "pre-flight":
            push_checks(sent, e.get("checks"), sending)
        push_metrics(path, group, pushing, planned_stage)
    rec("-", "run", "start", component=args.component, waves={name: [s["host"] for s in h] for name, h in planned},
        target=", ".join(sorted({r["want"] for r in results if r["verdict"] == "go" and r["want"]})),
        plan=args.plan, stage=args.stage, failure_rate=rollout["failure_rate"], rollout=rollout,
        apply_time=", ".join(sorted({apply_time(found) for _, found, _ in go})) or None,
        faults=policy["faults"], actor=actor())
    last = list(saved["waves"])[-1]
    outcomes, halted, ending = [], None, threading.Lock()
    cancel = Path(args.plan).parent / "cancel"  # make cancel: a person asked this pipeline to stop
    for name, hosts in planned:
        if cancel.is_file():
            halted = f"cancelled before {name}, by {cancel.read_text().strip()}"
            rec("-", "run", "cancelled", wave=name, detail=halted)
            args.exit_code = 1
            break
        stop, ended = threading.Event(), []

        # A server of the wave -> its outcome, or None when it isn't started: the wave's gate halts already, even with
        # every host still running or waiting counted as passed. A host already started finishes, never cut mid-flash
        def one(s) -> dict | None:
            if stop.is_set():
                return None
            o = run_host(s, args.component, baselines, policy, rec)
            with ending:
                ended.append(o["state"])
                if gate(name, ended + ["updated"] * (len(hosts) - len(ended)), 0, rollout)["halted"]:
                    stop.set()
            return o
        with ThreadPoolExecutor(min(len(hosts), rollout["max_parallel"] or len(hosts))) as pool:
            # the wave's hosts side by side, max_parallel at once
            done = [o for o in pool.map(one, hosts) if o]
        soured = []
        if rollout["soak"] and name != last and not any(o["state"] in FAILED_STATES for o in done):
            soured = soak(done, args.component, rollout["soak"], rec, cancel.is_file)
        outcomes += [(name, o) for o in done]
        g = gate(name, [o["state"] for o in done], len(soured), rollout)
        rec("-", "gate", "halted" if g["halted"] else "passed", wave=name, failed=g["failed"], tried=g["tried"],
            limit=rollout["failure_rate"], strict=g["strict"], soak_failed=len(soured))
        if g["halted"]:
            halted = f"halted after {'the ' * (name == 'canary')}{name}: {g['failed']} of {g['tried']} hosts failed"
            args.exit_code = 1
            break
    try:
        if saving["db"].broken:  # the database restarted during the run
            saving["db"] = connect(pipeline)
        kept = release(saving["db"], pipeline, args.hosts, [o for _, o in outcomes])
    except psycopg.Error as e:
        kept = sorted(args.hosts)
        log.warning("state: %s; the stage's locks stay until make unlock", e)
    saving["retry"] = 0  # the run's last event: the events still waiting go with it, or not at all
    rec("-", "run", "end", detail=halted or "every wave done", locked=kept)
    return [*plan_view, *render(pipeline_report(None, events_of([path]), path.stem, [path])), Text(f"Record: {path}")]


# ---- Metrics: a run's report as Prometheus metrics, pushed while it runs when PUSHGATEWAY is set ----

# The report as Prometheus text: hosts by wave and state, each host's versions and time, each step's duration, every
# check after the flash (post-check, soak, a rollback's post-check), each gate's decision, and whether the run goes on.
# A series never vanishes between two pushes of a run, so a dashboard reading the last value in a time range reads the
# run as it stands: every state is pushed, 0 or not, and a host's info, whose labels change as it moves on, carries the
# time of its latest event, so the newest of its rows is the one with the highest value
def metrics(doc) -> str:
    lines = []

    # lambda name, value, **labels: add one sample
    add = lambda name, value, **labels: lines.append(sample(name, value, **labels))

    drained = 0
    for w in doc["waves"]:
        for state in dict.fromkeys([*HOST_STATES, *w["totals"]]):
            add("rollout_hosts", w["totals"].get(state, 0), wave=w["name"], state=state)
        g = w["gate"]
        if g.get("tried") is not None:
            add("rollout_gate_failed", g["failed"], wave=w["name"])
            add("rollout_gate_tried", g["tried"], wave=w["name"])
            add("rollout_gate_halted", int(g["result"] == "halted"), wave=w["name"])
        for d in w["hosts"]:
            # drained and not given back: the host is out of service
            drained += any(s["step"] == "drain" and s.get("result") == "done" for s in d["steps"]) and not any(
                s["step"] == "undrain" and s.get("result") == "done" for s in d["steps"])
            at = datetime.fromisoformat(d["ended"]).timestamp() if d["ended"] else 0
            add("rollout_host_info", at, wave=w["name"], host=d["host"], state=d["state"], before=text(d["before"]),
                   target=text(d["target"]), after=text(d["after"]))
            # running: the step it is in (a rollback's steps count as rollback); ended: how
            step = d["steps"][-1]["step"] if d["steps"] and d["state"] == "running" else d["state"]
            add("rollout_host_step", HOST_STEP.get("rollback" if step.startswith("rollback") else step, 0),
                wave=w["name"], host=d["host"])
            if d["seconds"] is not None:
                add("rollout_host_seconds", d["seconds"], wave=w["name"], host=d["host"])
            for s in d["steps"]:
                if s.get("seconds") is not None:
                    add("rollout_step_seconds", s["seconds"], host=d["host"], step=s["step"])
                if s["step"] in ("post-check", "soak", "rollback post-check"):
                    for c in s.get("checks") or []:
                        add("rollout_check_ok", int(c["ok"]), host=d["host"], step=s["step"], check=c["check"],
                            resource=c.get("resource", ""))
    add("rollout_hosts_drained", drained)
    if doc["seconds"] is not None:
        add("rollout_seconds", doc["seconds"])
    add("rollout_running", int(doc["result"] == "running"))
    add("rollout_cancelled", int(doc["result"] == "cancelled"))
    return "\n".join(lines) + "\n"


_push_lock = threading.Lock()


# Send one event of a run to Loki, if LOKI is set: the record's line with its pipeline, stage and wave, best effort like
# the metrics. Its labels are only job and site: every other field is in the line, which LogQL's json reads, so Loki
# keeps one stream per site however many pipelines and hosts there are. After a failure, Loki is tried again
# RETRY_AFTER later. ponytail: the events in between aren't sent again, the record and the state database keep them
def push_event(event, state) -> None:
    url = os.environ.get("LOKI")
    if not url or time.monotonic() < state.get("retry", 0):
        return
    try:
        # its level, which Grafana colours a line by: what failed, what was rolled back or skipped, the rest
        bad = ("failed", "Exception", "halted", "needs_attention", "block", "incomplete")
        level = "error" if event["state"] in bad else "warning" if event["state"] in ("rolled_back", "skip") else "info"
        stream = {"stream": {"job": "rollout", "site": SITE.name},
                  "values": [[str(time.time_ns()), json.dumps({**event, "level": level}, default=str)]]}
        requests.post(f"{url.rstrip('/')}/loki/api/v1/push", json={"streams": [stream]}, timeout=2).raise_for_status()
    except Exception as e:
        state["retry"] = time.monotonic() + RETRY_AFTER
        log.warning("events: %s; none sent to Loki for %ss", reason(str(e)), RETRY_AFTER)


# Push a run's metrics to the Pushgateway, if PUSHGATEWAY is set: best effort, a rollout never waits on its monitoring.
# Each push replaces the run's group (pipeline, stage) with the report as the record stands now, so after a failure
# the next push, RETRY_AFTER later, loses nothing
def push_metrics(path, group, state, plan=None) -> None:
    url = os.environ.get("PUSHGATEWAY")
    if not url or time.monotonic() < state.get("retry", 0):
        return
    with _push_lock:
        try:
            body = metrics(pipeline_report(plan, events_of([path]), path.stem, [path]))
            body += sample("rollout_scenario", 1, scenario=SCENARIO) + "\n"
            if plan and plan.get("planned"):
                body += sample("rollout_planned_hosts", plan["planned"]) + "\n"
            requests.put(f"{url.rstrip('/')}/metrics/job/rollout/{group}", data=body, timeout=2).raise_for_status()
        except Exception as e:
            state["retry"] = time.monotonic() + RETRY_AFTER
            log.warning("metrics: %s; none pushed for %ss", reason(str(e)), RETRY_AFTER)


# ---- Report: one document per pipeline, from its plan and its run records; the views for people are drawn from it --

# Seconds between two times of a record; None without both
def seconds(start, end) -> int | None:
    if not (start and end):
        return None
    return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())


# A duration for people: 38s, 4m38s, 1h02m
def took(secs) -> str:
    if secs is None:
        return "-"
    return f"{secs}s" if secs < 60 else f"{secs // 60}m{secs % 60:02d}s" if secs < 3600 else \
        f"{secs // 3600}h{secs % 3600 // 60:02d}m"


# The events of run records, merged in the order they happened
def events_of(paths) -> list[dict]:
    # lambda e: a recorded event -> its time
    return sorted((json.loads(line) for path in paths for line in open(path)), key=lambda e: e["at"])


# A host's steps in the order they began: each start merged with its result, and a task's progress under its step
def steps_of(events) -> list[dict]:
    steps, open_ = [], {}
    for e in events:
        fields = {k: v for k, v in e.items() if k not in ("at", "host", "step", "state")}
        if e["state"] == "task":
            if e["step"] in open_:
                open_[e["step"]].setdefault("progress", []).append(
                    {"at": e["at"], "state": e["task"].get("state"), "percent": e["task"].get("percent")})
            continue
        if e["state"] == "start":
            open_[e["step"]] = {"step": e["step"], "result": "running", "started": e["at"], "ended": None,
                                "seconds": None, **fields}
            steps.append(open_[e["step"]])
            continue
        step = open_.pop(e["step"], None)
        if step is None:  # recorded once, when it ended: pre-flight, post-check
            step = {"step": e["step"], "started": e["at"]}
            steps.append(step)
        step.update(fields, result=e["state"], ended=e["at"], seconds=seconds(step["started"], e["at"]))
    return steps


# How one host went: its end state, the versions before and after, how long it took, why, what next, and its steps
def outcome(host, wave, events, seen, live=False) -> dict:
    """seen: the plan's pre-flight of the host, for a host the run never read again. live: its run is still going, so a
    host without an end is running, not stopped halfway. after: the version read at the end, None when the run didn't
    touch the host or couldn't read it."""
    pre = next((e for e in events if e["step"] == "pre-flight"), {})
    done = next((e for e in reversed(events) if e["step"] == "done"), None)
    verdict = pre.get("state") or seen.get("verdict")
    state = (done["state"] if done else {"block": "blocked", "skip": "skipped"}.get(verdict)
             or (("running" if live else "incomplete") if events else "untouched"))
    steps = steps_of([e for e in events if e["step"] != "done"])
    why = (done or {}).get("detail") if state != "updated" else None
    if state in ("blocked", "skipped"):
        why = "; ".join(pre.get("reasons") or seen.get("reasons") or [])
    after_next = NEXT_STEP.get(state)
    if after_next and any(s["step"].endswith("update") and s.get("result") == "Exception" for s in steps):
        after_next += "; the BMC keeps the failed task until it restarts, and pre-flight blocks it till then"
    return {"host": host, "wave": wave, "state": state, "identity": pre.get("identity") or seen.get("identity"),
            "before": pre.get("running") or seen.get("running"), "target": pre.get("target") or seen.get("target"),
            "after": (done or {}).get("running"), "started": events[0]["at"] if events else None,
            "ended": events[-1]["at"] if events else None,
            "seconds": seconds(events[0]["at"], events[-1]["at"]) if events else None,
            "why": why or None, "next": after_next, "steps": steps}


# Why a gate halted, from its event: a strict wave (the canary, the first waves) may not fail at all, a soak check
# that failed stops the next wave, and later waves may fail up to the policy's share
def gate_rule(gate) -> str:
    if gate.get("soak_failed"):
        return f"{gate['soak_failed']} hosts failed the soak check"
    if gate["strict"]:
        return f"{gate['wave']} may not have a failure"
    return f"no more than {gate['limit']:.0%} of the hosts tried may fail"


# The report of a pipeline, or of one run without a plan: how it ended and why, every host by wave with its gate, the
# hosts the plan left out, totals, the fleet's versions before and after, and what needs a person
def pipeline_report(plan, events, name, records, alive=None) -> dict:
    """alive: False when the state database says the run's process is gone (alive()), so a run without an end died:
    incomplete, not running."""
    runs = [e for e in events if e["host"] == "-"]
    starts = [e for e in runs if e["step"] == "run" and e["state"] == "start"]
    gates = {e["wave"]: e for e in runs if e["step"] == "gate"}
    cancel = next((e for e in runs if e["step"] == "run" and e["state"] == "cancelled"), None)
    first = starts[0] if starts else {}
    # a run started, not ended, and its process still there
    live = alive is not False and len(starts) > sum(e["step"] == "run" and e["state"] == "end" for e in runs)
    waves = plan["waves"] if plan else {w: hosts for s in starts for w, hosts in s["waves"].items()}
    seen = (plan or {}).get("verdicts", {})
    by_host = {}
    for e in events:
        by_host.setdefault(e["host"], []).append(e)
    wave_docs, halted, cancelled = [], None, False
    for wave, hosts in waves.items():
        cancelled = cancelled or bool(cancel and wave == cancel.get("wave"))
        docs, gate = [outcome(h, wave, by_host.get(h, []), seen.get(h, {}), live) for h in hosts], gates.get(wave)
        for d in docs:
            if d["state"] == "untouched":
                d["why"] = (f"halted after {halted}: its wave never started" if halted else
                            "cancelled: its wave never started" if cancelled else
                            "not started: its wave's failures had halted the gate already"
                            if gate and gate["state"] == "halted" else "its wave hasn't run yet")
        wave_docs.append({"name": wave, "totals": dict(Counter(d["state"] for d in docs)), "hosts": docs,
                          "gate": {k: gate.get(k) for k in ("failed", "tried", "limit", "strict", "soak_failed")}
                          | {"result": gate["state"]}
                          if gate else {"result": "not run" if halted or cancelled else "pending"}})
        halted = halted or (wave if gate and gate["state"] == "halted" else None)
    left_out = [outcome(h, None, by_host.get(h, []), v) for h, v in seen.items() if v["verdict"] != "go"]
    everyone = [d for w in wave_docs for d in w["hosts"]] + left_out
    if halted:
        result = "halted"
    elif cancel:
        result = "cancelled"
    elif live:
        result = "running"
    elif wave_docs and all(w["gate"]["result"] == "passed" for w in wave_docs):
        result = "passed"
    elif not wave_docs:
        result = "blocked" if any(v["verdict"] == "block" for v in seen.values()) else "nothing to do"
    else:
        result = "incomplete"
    stop = gates.get(halted, {})
    started = events[0]["at"] if events else (plan or {}).get("created")
    ended = events[-1]["at"] if events else started
    return {
        "schema": REPORT_SCHEMA, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pipeline": name, "site": SITE.name, "component": (plan or {}).get("component") or first.get("component"),
        "targets": sorted({d["target"] for d in everyone if d["target"]}),
        "plan": {k: plan.get(k) for k in ("created", "planned_by", "inventory", "baseline", "images", "approvals",
                                          "allow_downgrade", "accept_no_rollback", "rollout")} if plan else None,
        "run": {"actor": first.get("actor"), "failure_rate": first.get("failure_rate"),
                "apply_time": first.get("apply_time"),
                "faults": first.get("faults") or {}},
        "records": [Path(r).name for r in records], "started": started, "ended": ended,
        "seconds": seconds(started, ended), "result": result, "cancelled": cancel.get("detail") if cancel else None,
        "stopped": {"after": halted, "failed": stop["failed"], "tried": stop["tried"], "limit": stop["limit"],
                    "rule": gate_rule(stop), "not_run": [w["name"] for w in wave_docs if
                                                          w["gate"]["result"] == "not run"]} if halted else None,
        "totals": dict(Counter(d["state"] for d in everyone)),
        "fleet": {"before": dict(Counter(d["before"] or "unknown" for d in everyone)),
                  "after": dict(Counter(d["after"] or (d["before"] if d["state"] in ("untouched", "blocked", "skipped",
                                                                                     "running") else None)
                                        or "unknown" for d in everyone))},
        "action_needed": [{k: d[k] for k in ("host", "wave", "state", "why", "next")} for d in everyone
                          if d["state"] in NEXT_STEP],
        "waves": wave_docs, "left_out": left_out}


# A task's progress
def trail(progress) -> str:
    parts, last = [], None
    for p in progress:
        percent = f" {p['percent']}%" if p.get("percent") is not None else ""
        parts.append(p["at"][11:19] + (f" {p['state']}" if p["state"] != last else "") + percent)
        last = p["state"]
    return "progress " + " → ".join(parts) if parts else ""


# A task in one line: state, status and percent, and its last message: "Running, OK, 45% · Update.1.0.Applying"
def task_line(task) -> str:
    head = ", ".join(filter(None, (task.get("state"), task.get("status"),
                                   f"{task['percent']}%" if task.get("percent") is not None else None)))
    return " · ".join(filter(None, (head, task["messages"][-1]["message_id"] if task.get("messages") else None)))


# The task an update ran as: its URI, how it ended and when, then every message it gave, repeats counted
def task_detail(task) -> list[str]:
    times = " → ".join(t[11:19] for t in (task.get("start"), task.get("end")) if t)
    head = task_line({**task, "messages": []})  # state, status and percent, without the last message
    lines = [f"task {task['uri']}: " + ", ".join(filter(None, (head, times and f"{times} UTC")))]
    runs = []  # [severity, id, message, count]: a message the BMC repeats (progress) counts once
    for severity, mid, message in (m.values() for m in task.get("messages") or []):
        if runs and runs[-1][1] == mid:
            runs[-1][2:] = message, runs[-1][3] + 1
        else:
            runs.append([severity, mid, message, 1])
    return lines + [f"  {sev} {mid}{f' ×{n}' if n > 1 else ''}: {message}" for sev, mid, message, n in runs]


# One step with detail per step.
def step_detail(step) -> str:
    lines, kind = [f"fault injected · {step['fault']}"] if step.get("fault") else [], step["step"]
    if kind == "rollback":
        lines += [f"why: {step.get('reason') or '-'}", f"reinstall {step.get('to')}",
                  "✓ verified back on it" if step.get("verified") else "✗ not verified back on it"]
    elif kind.endswith("update") and step.get("method"):
        image = step.get("image") or {}
        lines += [f"{step['method']} · {step['action']} {step['uri']}" + (f" · {step['protocol']}"
                                                                         if step.get("protocol") else ""),
                  f"{image.get('file')} (sha256 {str(image.get('sha256'))[:12]}…) → {step.get('target')}",
                  f"apply {step.get('apply_time')}" + (f", StartUpdate {step['start_update']}" if isinstance(
                      step.get("start_update"), str) else ", then StartUpdate" if step.get("start_update") else "") +
                  f" · targets {', '.join(step.get('targets') or []) or 'BMC decides'}"]
        lines += [trail(step.get("progress") or []), *task_detail(step["task"])] if step.get("task") else []
    elif kind.endswith("reset") and "action" in step:
        lines.append(f"{step['action']} {step.get('reset_type')} on {step.get('resource')}" if step["action"]
                     else "no reset needed: ResetRequiredOnUpdate false")
        lines += ["the BMC restarted by itself during the update"] if step.get("restarted") else []
    elif "command" in step:
        lines.append(step["command"] or "no scheduler configured")
    lines += [f"{'✓' if c['ok'] else '✗'} {c['check']}: {c['detail']}" for c in step.get("checks") or []]
    if step.get("detail") and step["detail"] != "-" and not obj(step.get("task")).get("messages"):
        lines.append(str(step["detail"]))
    return "\n".join(filter(None, lines)) or "-"


# The report for people: the verdict and what needs a person first, the versions, every host by wave with each wave's
# gate, then the hosts left out; with details, every host's steps and their evidence (host: that host's only)
def render(doc, details=False, host=None) -> list:
    plan, run, stop = doc["plan"] or {}, doc["run"], doc["stopped"]
    when = f"{(doc['started'] or '-')[11:19]} → {(doc['ended'] or '-')[11:19]} UTC ({took(doc['seconds'])})"
    rules = [f"policy: {rollout_text(plan['rollout'])}" if plan.get("rollout") else None,
             f"apply {run['apply_time']}" if run["apply_time"] else None]
    lines = [Text(f"Rollout {doc['pipeline']} · {doc['site']} · {doc['component']}", style="bold"),
             Text(" · ".join(filter(None, (when, *rules))))]
    # who: planned it, started it, and approved what it installs
    who = [f"planned by {plan['planned_by']}" if plan.get("planned_by") else None,
           f"started by {run['actor']}" if run.get("actor") else None,
           *(f"{os.path.basename(f)} from {a['commit'][:10]} by {a['author']}"
             + (", changed since" if a["modified"] else "") for f, a in (plan.get("approvals") or {}).items() if a)]
    if any(who):
        lines.append(Text(" · ".join(filter(None, who))))
    if run["faults"]:
        faults = ", ".join(f"{h} {k}" for h, k in run["faults"].items())
        lines.append(Text(f"Faults injected (lab testing): {faults}", style="yellow"))
    if stop:
        not_run = f"; not run: {', '.join(stop['not_run'])}" if stop["not_run"] else ""
        halted = f"HALTED after {stop['after']}: {stop['failed']} of {stop['tried']} failed, {stop['rule']}{not_run}"
    verdict = {"passed": ("PASSED: every wave's gate passed", "bold green"),
               "halted": (halted if stop else "HALTED", "bold red"),
               "blocked": ("BLOCKED at the plan: every host to update is blocked", "bold red"),
               "running": ("RUNNING: the pipeline isn't done yet", "yellow"),
               "cancelled": (f"CANCELLED: {(doc.get('cancelled') or '').capitalize() or 'a person stopped it'}",
                             "yellow"),
               "incomplete": ("INCOMPLETE: a stage stopped in the middle, or hasn't run yet", "yellow"),
               "nothing to do": ("NOTHING TO DO: every host is on the baseline", "green")}[doc["result"]]
    lines += [Text(verdict[0], style=verdict[1]),
              Text(" · ".join(f"{n} {state.replace('_', ' ')}" for state, n in doc["totals"].items()))]
    if not doc["action_needed"]:
        lines.append(Text("Action needed: none", style="green"))
    head = Text("\n").join(lines)
    hosts = [d for w in doc["waves"] for d in w["hosts"]] + doc["left_out"]
    if host:
        hosts = [d for d in hosts if d["host"] == host] or sys.exit(f"{host} isn't in this report")
        return [head, *(x for d in hosts for x in host_tables(d))]
    # A letter per version, the targets first: the versions are long, the tables name them by letter
    before, after = doc["fleet"]["before"], doc["fleet"]["after"]
    versions = list(dict.fromkeys([*doc["targets"], *sorted(before, key=lambda v: -before[v]), *after]))
    letter = {v: chr(ord("A") + i) for i, v in enumerate(versions)}
    legend = block("Versions", ("", "Version", "Role", "Hosts before", "Hosts after"),
                   [(letter[v], v, "target" if v in doc["targets"] else "-", str(before.get(v, 0)),
                     str(after.get(v, 0))) for v in versions], expand=False)
    out = [head, block("Action needed", ACTION_ROW, [(a["host"], text(a["wave"]), a["state"], text(a["why"]),
                                                      text(a["next"])) for a in doc["action_needed"]]), legend]
    table = Table(*(Column(h, no_wrap=h != "Why", overflow="fold", ratio=1 if h == "Why" else None)
                    for h in WAVE_ROW), title="Hosts by wave", title_justify="left", title_style="bold", expand=True)
    for w in doc["waves"]:
        g = w["gate"]
        gate = f"{g['result']}: {g['failed']} of {g['tried']} failed" if "tried" in g else g["result"]
        for i, d in enumerate(w["hosts"]):
            change = letter.get(d["before"], "?") + ("" if d["state"] in ("untouched", "blocked", "skipped")
                                                     else f" → {letter.get(d['after'], '?')}")
            wave = Text.assemble((w["name"], "bold"), "\n", (gate, STYLE.get(g["result"], ""))) if i == 0 else ""
            table.add_row(wave, d["host"], Text(d["state"], style=STYLE.get(d["state"], "")), change,
                          took(d["seconds"]), text(d["why"]), end_section=i == len(w["hosts"]) - 1)
    out += [table if doc["waves"] else [],
            block("Left out of the plan", LEFT_OUT_ROW, [(d["host"], d["state"], letter.get(d["before"], "?"),
                                                         letter.get(d["target"], "?"), text(d["why"]))
                                                        for d in doc["left_out"]])]
    out += [x for d in hosts for x in host_tables(d)] if details else []
    return [x for x in out if x != []]


# One host's steps as a table, titled with who it is and how it ended
def host_tables(d) -> list:
    who = obj(d["identity"])
    title = " · ".join(filter(None, (d["wave"] or "left out", d["host"], d["state"], took(d["seconds"]),
                                     who.get("service_uuid") and f"service UUID {who['service_uuid']}",
                                     who.get("serial") and f"serial {who['serial']}")))
    caption = f"before {text(d['before'])} · target {text(d['target'])} · after {text(d['after'])}"
    return [block(title, STEP_ROW, [(s["step"], (s["started"] or "-")[11:19], took(s.get("seconds")),
                                     text(s.get("result")), step_detail(s)) for s in d["steps"]],
                  caption=caption, caption_justify="left") or Text(f"{title}: no steps recorded · {caption}")]


# The latest pipeline that did something (a dry run leaves no record): its plan and records; (None, []) without any
def latest_pipeline() -> tuple[Path | None, list[Path]]:
    for d in sorted(RUNS.glob("pipeline-*"), reverse=True):
        plan, listed = d / "plan.json", d / "records.txt"
        if not plan.is_file():
            continue
        records = ([RUNS / Path(line).name for line in listed.read_text().split()] if listed.is_file()
                   else sorted(RUNS.glob(f"{d.name}-*.jsonl")))
        if records or (d / "report.json").is_file():
            return plan, records
    return None, []


# Report: a pipeline's report from its plan and records, the latest pipeline's by default
def report(args) -> list:
    plan, records = (Path(args.plan), [Path(r) for r in args.record]) if args.plan else latest_pipeline()
    missing = [str(p) for p in [*records, *([plan] if plan else [])] if not p.is_file()]
    if missing or not plan:
        raise SystemExit(f"nothing to report: {', '.join(missing) or 'no pipeline in ' + str(RUNS)}")
    doc = pipeline_report(json.loads(plan.read_text()), events_of(records), plan.parent.name, records,
                          alive(plan.parent.name))
    if args.save:
        Path(args.save).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return render(doc, details=args.details, host=args.host)


# --fault [HOST=]KIND as (host, kind); a kind alone, (*, kind), goes to every host
def fault_spec(value) -> tuple[str, str]:
    host, _, kind = value.rpartition("=")
    if kind not in FAULTS:
        raise argparse.ArgumentTypeError(f"{kind}: not one of {', '.join(FAULTS)}")
    return host or "*", kind


# Parse the command, run it, print what it returns and write the files asked for
# ---- BMC events: each writable host's EventService posts its events to the site's receiver (Vector, then Loki) ----

# One BMC's subscription to destination: kept when it is there, else made, with the receiver's credentials in its
# HttpHeaders; with remove, every one to destination deleted. (what was done, the subscription's URI)
def subscription(t, destination, headers, remove=False) -> tuple[str, str]:
    service = link(call(t, ROOT), "EventService")
    collection = service and link(call(t, service), "Subscriptions")
    if not collection:
        return "no EventService subscriptions", "-"
    members = filter(None, map(uri_of, call(t, collection).get("Members") or []))
    ours = [u for u in members if call(t, u).get("Destination") == destination]
    if remove:
        gone = [u for u in ours if send(t, "DELETE", u)[0] in (200, 202, 204)]
        return (f"removed {len(gone)} of {len(ours)}" if ours else "none to remove"), ", ".join(ours) or "-"
    if ours:
        return "kept", ours[0]
    status, answer, body = send(t, "POST", collection, json={
        "Destination": destination, "Protocol": "Redfish", "EventFormatType": "Event",
        "Context": destination.rsplit("/", 1)[-1], "HttpHeaders": [headers]})
    if status in (200, 201, 204):
        return "created", answer.get("Location", "-")
    return f"refused: {status} {reason(text(obj(body.get('error')).get('message')))}", "-"


# Subscribe each host of the site tagged writable to the site's event receiver, EVENT_RECEIVER/events/<host>: run
# again, it keeps what is there; --remove deletes ours. A subscription is a write to the BMC, so a host NetBox doesn't
# tag writable is never touched, as with run --yes
def subscribe(args) -> list:
    receiver, password = os.environ.get("EVENT_RECEIVER", "").rstrip("/"), os.environ.get("EVENT_PASSWORD", "")
    if not receiver or not password:
        raise SystemExit("EVENT_RECEIVER and EVENT_PASSWORD aren't set: make subscribe sets them, on the lab only")
    token = base64.b64encode(f"{os.environ.get('EVENT_USERNAME', 'bmc-events')}:{password}".encode()).decode()
    rows = []
    for server in load_servers():
        if server.get("writable") is not True:
            rows.append((server["host"], "skipped: not tagged writable", "-"))
            continue
        t = tunnel(server)
        location = login(t)
        try:
            rows.append((server["host"], *subscription(t, f"{receiver}/events/{server['host']}",
                                                       {"Authorization": f"Basic {token}"}, args.remove)))
        finally:
            if location:
                logout(t, location)
    args.exit_code = int(any(row[1].startswith(("refused", "no ")) for row in rows))
    return [block(f"EventService subscriptions to {receiver}", ("Host", "Done", "Subscription"), rows)]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = p.add_subparsers(dest="command", required=True, metavar="command")
    c = argparse.ArgumentParser(add_help=False)  # step 1, shared by plan and run
    c.add_argument("--baseline", default=BASELINE, help="the approved versions [<site>/baseline.yaml]")
    c.add_argument("--images", default=IMAGES, help="the image catalog [<site>/images.yaml]")
    c.add_argument("--hosts", nargs="+", metavar="HOST", help="only these hosts of the site")
    c.add_argument("--canary", dest="canary_per_model", type=int, help="canary hosts per hardware model [policy]")
    c.add_argument("--waves", type=lambda v: [float(w) for w in v.split(",")], metavar="PCT,…",
                   help="cumulative %% of the other hosts done after each wave, e.g. 5,25,100 [policy]")
    c.add_argument("--max-per-rack", type=int, help="hosts of one rack in a wave, at most; 0 no limit [policy]")
    c.add_argument("--failure-rate", type=float, help="after the strict waves, stop when more than this share failed "
                                                      "[policy]")
    c.add_argument("--allow-downgrade", action="store_true",
                   help="also plan a downgrade, and an update whose direction can't be told")
    c.add_argument("--accept-no-rollback", action="store_true",
                   help="also plan a component with no backup image and no image of its running version")
    pl = commands.add_parser("plan", parents=[output_options(), c], help="step 1: pre-flight and waves, read-only")
    pl.add_argument("component", nargs="?", help='a row name of the firmware view and baseline.yaml, e.g. "Manager '
                                                 '(BMC)", or SoftwareId:<id>; without one, a report per host')
    pl.add_argument("--save", metavar="FILE", help="save the plan for run --plan, e.g. in a pipeline")
    pl.set_defaults(run=plan)
    r = commands.add_parser("run", parents=[output_options()], help="steps 1 to 6 of a saved plan's stage; a dry run "
                                                                     "without --yes")
    r.add_argument("--plan", metavar="FILE", required=True,
                   help="a plan saved by plan --save: its component, files, policy and waves")
    r.add_argument("--stage", required=True, choices=("canary", "waves"), help="the canary, or the waves after it")
    r.add_argument("--yes", action="store_true", help="really update the hosts that pass (only writable ones)")
    r.add_argument("--reset-timeout", type=int, default=900, help="seconds for a reset to come back [900]")
    r.add_argument("--fault", action="append", type=fault_spec, metavar="[HOST=]KIND",
                   help="lab testing: inject a fault into a host's update (every host's without HOST=); may repeat. "
                        + "; ".join(f"{kind}: {what}" for kind, what in FAULTS.items()))
    r.set_defaults(run=run)
    rp = commands.add_parser("report", parents=[output_options()],
                             help="a pipeline's report, from its plan and run records [the latest pipeline]")
    rp.add_argument("record", nargs="*",
                    help="with --plan: the pipeline's <site>/runs/<pipeline>-<stage>.jsonl, merged")
    rp.add_argument("--plan", metavar="FILE", help="the pipeline's plan.json [the latest pipeline's]")
    rp.add_argument("--save", metavar="FILE", help=f"also write the report as JSON ({REPORT_SCHEMA}), for services")
    rp.add_argument("--details", action="store_true", help="every host's steps, with their evidence")
    rp.add_argument("--host", help="one host's steps only")
    rp.set_defaults(run=report)
    s = commands.add_parser("subscribe", parents=[output_options()],
                            help="each writable host's EventService to the site's event receiver (EVENT_RECEIVER)")
    s.add_argument("--remove", action="store_true", help="delete our subscriptions instead")
    s.set_defaults(run=subscribe)
    args = p.parse_args()
    logging.Formatter.converter = time.gmtime  # log times in UTC, like the records and the reports
    logging.basicConfig(level=logging.INFO, format="%(asctime)s UTC %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    show(args.run(args), args)
    sys.exit(getattr(args, "exit_code", 0))


if __name__ == "__main__":
    main()
