"""Checks of the rollout's decisions, the parts that decide how far a bad image can reach: python
tests/test_rollout.py (make test). No BMC is needed: pre-flight and the post-check read the lab BMC as a collect saved
it, and the update itself is replaced, so what is tested is what the rollout decides, from real Redfish data. The
pipeline's workflow runs in Temporal's test server, which skips its timers, its activities replaced."""
import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from prometheus_client import CollectorRegistry, generate_latest

ROOT = Path(__file__).resolve().parent.parent  # the repository, where the tools under test are
sys.path.insert(0, str(ROOT))

import activities
import poller
import rollout
import workflows
from rollout import waves


# ---- The plan: waves ----

# The lab: 10 BMCs in 3 racks, 2441 marked canary: a canary, then waves of 3 (one per rack) and 6 (two per rack)
def test_lab():
    racks = ["r1", "r2", "r3", "r1", "r2", "r3", "r1", "r2", "r3", "r1"]
    servers = [{"host": f"h{n}", "rack": rack, **({"canary": True} if n == 1 else {})}
               for n, rack in enumerate(racks, 1)]
    plan = waves(servers, dict.fromkeys((s["host"] for s in servers), "- -"),
                 {"canary_per_model": 1, "waves": [33.0, 100.0], "max_per_rack": 2})
    assert [(name, [s["host"] for s in hosts]) for name, hosts in plan] == [
        ("canary", ["h1"]), ("wave 1", ["h2", "h3", "h4"]), ("wave 2", ["h5", "h6", "h7", "h8", "h9", "h10"])]


# A mixed fleet: the canary is the marked host of every model, no wave has two hosts of one rack, every host once
def test_fleet():
    servers = [{"host": f"n{i}", "rack": f"r{i % 100}", **({"canary": True} if i in (500, 501, 502) else {})}
               for i in range(1000)]
    models = {s["host"]: ("ASUS", "Dell", "HPE")[i % 3] for i, s in enumerate(servers)}
    plan = waves(servers, models, {"canary_per_model": 1, "waves": [5.0, 25.0, 100.0], "max_per_rack": 1})
    assert sorted(s["host"] for s in plan[0][1]) == ["n500", "n501", "n502"]
    assert sorted(models[s["host"]] for s in plan[0][1]) == ["ASUS", "Dell", "HPE"]
    assert all(max(Counter(s["rack"] for s in hosts).values()) == 1 for _, hosts in plan[1:])
    assert [len(hosts) for _, hosts in plan][:3] == [3, 50, 100]  # 5% of 997, then capped at 100 racks × 1
    assert sorted(s["host"] for _, hosts in plan for s in hosts) == sorted(s["host"] for s in servers)


# Canaries keep to the rack limit too: two models marked canary in one rack, at most one per rack, so the second
# model's canary is its host in another rack
def test_canary_racks():
    servers = [{"host": "a1", "rack": "r1", "canary": True}, {"host": "b1", "rack": "r1", "canary": True},
               {"host": "a2", "rack": "r2"}, {"host": "b2", "rack": "r2"}]
    models = {"a1": "A", "a2": "A", "b1": "B", "b2": "B"}
    plan = waves(servers, models, {"canary_per_model": 1, "waves": [100.0], "max_per_rack": 1})
    assert sorted(s["host"] for s in plan[0][1]) == ["a1", "b2"]


# ---- Pre-flight, the post-check, the rollback and the gate, on the lab BMC ----

# The lab BMC as a collect read it: OpenBMC's GB200 NVL build 1754, healthy, no task open
FIXTURE = json.loads((Path(__file__).parent / "testdata" / "openbmc-gb200.json").read_text())["resources"]
BMC, MODEL = "Manager (BMC)", "- -"  # the emulated GB200 reports no manufacturer or model
MGR, FW = "/redfish/v1/Managers/bmc", "/redfish/v1/UpdateService/FirmwareInventory/560e4d15"
TASK = "/redfish/v1/TaskService/Tasks/1"
RUNNING = "3.1.0-dev-1341-g16d23c4743.1790736796.7887356"  # build 1754
TARGET = "3.1.0-dev-1355-gf87a399e31.1790823238.3061957"  # build 1755
FILES = Path(tempfile.mkdtemp())


def lab() -> dict:
    return copy.deepcopy(FIXTURE)


# An image file and its catalog entry
def image(name, data=b"firmware") -> dict:
    (FILES / name).write_bytes(data)
    return {"file": str(FILES / name), "sha256": hashlib.sha256(data).hexdigest()}


# images.yaml for the lab: the target's image, and the running version's, which the rollback reinstalls
def catalog(**versions) -> dict:
    return {MODEL: {BMC: versions or {RUNNING: image("1754.tar"), TARGET: image("1755.tar")}}}


# The BMC reporting another running version
def running(found, version) -> dict:
    found[MGR]["FirmwareVersion"] = found[FW]["Version"] = version
    return found


def task(state, status) -> dict:
    return {"@odata.type": "#Task.v1_7_0.Task", "Name": "update", "TaskState": state, "TaskStatus": status}


# Pre-flight of the lab's update, the lab's policy unless told otherwise: (verdict, its reasons)
def preflight(found=None, want=TARGET, images=None, model=MODEL, **policy) -> tuple[str, str]:
    r = rollout.check(found or lab(), {model: {BMC: want}}, BMC,
                      {"allow_downgrade": True, "images": catalog() if images is None else images, **policy})
    return r["verdict"], "; ".join(r["reasons"])


# The lab's update: build 1755 approved, both images in the catalog, the BMC healthy with nothing open
def test_preflight_go():
    assert preflight() == ("go", "")


# Already on the approved version, or none approved for the model: nothing to do, a skip, not a block
def test_preflight_nothing_to_do():
    assert preflight(want=RUNNING) == ("skip", "already on the baseline version")
    assert preflight(model="Dell Inc. PowerEdge R630") == ("skip", "not in the baseline for - -")


# A downgrade, or an order nobody can tell (OpenBMC's versions follow no scheme), needs --allow-downgrade.
# Dotted integers compare as numbers: 2.9 to 2.10 is up
def test_preflight_direction():
    verdict, reason = preflight(allow_downgrade=False)
    assert verdict == "block" and "unknown" in reason and "--allow-downgrade if intended" in reason, reason
    dotted = catalog(**{"2.9.0": image("2.9.0.tar"), "2.10.0": image("2.10.0.tar")})
    assert preflight(running(lab(), "2.9.0"), "2.10.0", dotted, allow_downgrade=False) == ("go", "")
    verdict, reason = preflight(running(lab(), "2.10.0"), "2.9.0", dotted, allow_downgrade=False)
    assert verdict == "block" and "down by dotted integers" in reason, reason


# The image must be the catalog's: no file, a sha256 that doesn't match, or bigger than the BMC takes blocks
def test_preflight_image():
    back = image("1754.tar")
    verdict, reason = preflight(images=catalog(**{RUNNING: back, TARGET: {**image("1755.tar"), "sha256": "0" * 64}}))
    assert verdict == "block" and "sha256 doesn't match" in reason, reason
    verdict, reason = preflight(images=catalog(**{RUNNING: back, TARGET: {"file": str(FILES / "gone"), "sha256": "0"}}))
    assert verdict == "block" and "gone: no such file" in reason, reason
    found = lab()
    found["/redfish/v1/UpdateService"]["MaxImageSizeBytes"] = 4
    verdict, reason = preflight(found)
    assert verdict == "block" and "8 bytes, MaxImageSizeBytes 4" in reason, reason


# With a site cache, pre-flight fetches the image into the agent's copy, which it pushes, and checks it against the
# catalog: an image the cache doesn't have, or bytes that don't match, block. The cache is a real HTTP server
def test_image_cache():
    import functools
    import http.server
    import threading

    class Cache(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass
    store, spool, sha = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()), hashlib.sha256(b"firmware").hexdigest()
    (store / "bmc").mkdir()
    (store / "bmc" / "1755.tar").write_bytes(b"firmware")
    (store / "bmc" / "tampered.tar").write_bytes(b"tampered")
    cache = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Cache, directory=str(store)))
    threading.Thread(target=cache.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{cache.server_port}"
    with patch.object(rollout, "IMAGE_CACHE", url), patch.object(rollout, "SPOOL", spool):
        assert rollout.image_problems("bmc/1755.tar", sha) == ()
        assert (spool / "bmc" / "1755.tar").read_bytes() == b"firmware"
        assert rollout.image_problems("bmc/gone.tar", sha)[0].startswith("bmc/gone.tar: not fetched from the image")
        assert rollout.image_problems("bmc/tampered.tar", sha) == (
            "bmc/tampered.tar: sha256 doesn't match images.yaml",)
        assert not (spool / "bmc" / "tampered.tar").exists()  # deleted: the next run fetches it again
        # a copy replaced after its check is hashed again, and fetched again
        (spool / "bmc" / "1755.tar").write_bytes(b"replaced firmware")
        assert rollout.image_problems("bmc/1755.tar", sha) == ("bmc/1755.tar: sha256 doesn't match images.yaml",)
        assert rollout.image_problems("bmc/1755.tar", sha) == ()
    # the cache down a moment: the next check fetches again, it doesn't remember the failure
    with patch.object(rollout, "IMAGE_CACHE", "http://127.0.0.1:1"), patch.object(rollout, "SPOOL", spool):
        assert rollout.image_problems("bmc/1756.tar", sha)[0].startswith("bmc/1756.tar: not fetched")
    (store / "bmc" / "1756.tar").write_bytes(b"firmware")
    with patch.object(rollout, "IMAGE_CACHE", url), patch.object(rollout, "SPOOL", spool):
        assert rollout.image_problems("bmc/1756.tar", sha) == ()
    cache.shutdown()
    # the push sends what it hashed just before: an image changed since pre-flight is refused, nothing sent
    sent, pushed = [], image("pushed.tar")
    with patch.object(rollout, "send", lambda *a, **k: sent.append(a[2]) or (202, {"Location": TASK}, {})):
        assert rollout.start_update(None, lab(), BMC, pushed) == ((TASK, None), None) and len(sent) == 1
        Path(pushed["file"]).write_bytes(b"firmwarX")
        assert rollout.start_update(None, lab(), BMC, pushed)[1].endswith("at the push: nothing sent"), sent
    assert len(sent) == 1, sent


# The ingest's checks, run in a copy of the repo's layout that pins a key made here: verify-fw-package.sh, the sandbox's
# script, run here without the sandbox, then promote-store-fw-package.sh, its store a fake docker that records each
# upload. A package signed with that key and built for the lab's machine is listed, uploaded and written into the
# catalog. One without its image's signature, with a changed image, without a required file, signed with another key,
# not signed at all, built for another machine, holding a link or a file that isn't a package's is refused, and with it
# every package: nothing is listed. The promotion refuses a package changed since the sandbox listed it, and a line the
# sandbox doesn't write, before the first upload
def test_signature_gate():
    import shutil
    import subprocess
    run = lambda *cmd, **kw: subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)
    d = Path(tempfile.mkdtemp())
    ingest = d / "control" / "ingest"
    ingest.mkdir(parents=True)
    (d / "lab").mkdir()
    for script in ("verify-fw-package.sh", "promote-store-fw-package.sh"):
        shutil.copy2(ROOT / "control" / "ingest" / script, ingest)
    for k in ("pinned", "other"):
        run("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:1024", "-out", d / f"{k}.key")
    run("openssl", "pkey", "-in", d / "pinned.key", "-pubout", "-out", ingest / "openbmc-dev.pub")
    (d / "docker").write_text('#!/bin/sh\ncat > /dev/null\necho "$@" >> "$0.uploads"\n')
    (d / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}"}
    uploads = d / "docker.uploads"

    # An OpenBMC package of the build in d/: its files, the signed ones signed with key, built for machine, the image
    # changed after its signing, the files in drop left out, and the extra ones added: bytes, or a link's target
    def package(build, key="pinned", signed=("MANIFEST", "publickey", "image-bmc"), machine="gb200nvl-obmc",
                changed=b"", drop=(), extra=None) -> Path:
        manifest = (f"purpose=xyz.openbmc_project.Software.Version.VersionPurpose.BMC\nversion=2.{build}\n"
                    f"MachineName={machine}\n")
        files = {"MANIFEST": manifest.encode(), "publickey": b"key", "image-bmc": b"firmware"}
        work = Path(tempfile.mkdtemp())
        for name, data in files.items():
            (work / name).write_bytes(data)
            if name in signed:
                run("openssl", "dgst", "-sha256", "-sign", d / f"{key}.key", "-out", work / f"{name}.sig", work / name)
        (work / "image-bmc").write_bytes(b"firmware" + changed)
        for name, what in (extra or {}).items():
            (work / name).write_bytes(what) if isinstance(what, bytes) else (work / name).symlink_to(what)
        names = [n for n in (*files, *(f"{f}.sig" for f in signed), *(extra or {})) if n not in drop]
        tar = d / f"gb200nvl-{build}.static.mtd.all.tar"
        run("tar", "-cf", tar, "-C", work, *names)
        return tar
    verify = lambda *tars: run(ingest / "verify-fw-package.sh", *tars)
    listed = d / "verified"
    promote = lambda: run(ingest / "promote-store-fw-package.sh", listed, env=env)
    refusals = [  # (package, what the sandbox says)
        (package(1, signed=("MANIFEST", "publickey")), "image-bmc or its signature image-bmc.sig is missing"),
        (package(2, changed=b"!"), "image-bmc: its signature doesn't verify with openbmc-dev.pub"),
        (package(3, drop=("image-bmc",)), "image-bmc or its signature image-bmc.sig is missing"),
        (package(4, key="other"), "its signature doesn't verify with openbmc-dev.pub"),
        (package(5, signed=()), "MANIFEST or its signature MANIFEST.sig is missing"),
        (package(6, machine="romulus"), "built for romulus, not gb200nvl-obmc"),
        (package(7, extra={"image-full.sig": "/etc/passwd"}), "image-full.sig isn't a regular file"),
        (package(8, extra={"run.sh": b"#!/bin/sh"}), "holds run.sh, which isn't an OpenBMC package's"),
    ]
    for tar, says in refusals:
        refused = verify(tar)
        assert refused.returncode == 1 and says in refused.stderr and not refused.stdout, (tar.name, refused.stderr)
    refused = verify(package(9), refusals[0][0])  # one bad package: none is listed
    assert refused.returncode == 1 and not refused.stdout, refused.stdout

    passed = verify(package(9))
    assert passed.returncode == 0, passed.stderr
    sha = hashlib.sha256((d / "gb200nvl-9.static.mtd.all.tar").read_bytes()).hexdigest()
    assert passed.stdout == f"gb200nvl-9.static.mtd.all.tar {sha} 2.9\n", passed.stdout
    for line, says in [(f"gb200nvl-9.static.mtd.all.tar {'0' * 64} 2.9", "changed since the sandbox verified it"),
                       (f"gb200nvl-9.static.mtd.all.tar;reboot {sha} 2.9", "not a line the sandbox writes")]:
        listed.write_text(line + "\n")
        refused = promote()
        assert refused.returncode == 1 and says in refused.stderr, refused.stderr
    assert not uploads.exists(), "a refused package reached the store"
    listed.write_text(passed.stdout)
    promoted = promote()
    assert promoted.returncode == 0, promoted.stderr
    assert "gb200nvl-9.static.mtd.all.tar" in uploads.read_text()
    catalog = (d / "control" / "catalog" / "lab" / "images.yaml").read_text()
    assert f'"2.9": {{file: "images/gb200nvl-9.static.mtd.all.tar", sha256: "{sha}"}}' in catalog
    assert (d / "lab" / "bmc.mtd").read_bytes() == b"firmware"
    assert not (d / "gb200nvl-9.static.mtd.all.tar").exists() and not listed.exists()  # the store keeps the only copy


# No way back, no image of the running version to reinstall, blocks unless --accept-no-rollback
def test_preflight_rollback():
    no_way_back = catalog(**{TARGET: image("1755.tar")})
    verdict, reason = preflight(images=no_way_back)
    assert verdict == "block" and "--accept-no-rollback to update anyway" in reason, reason
    assert preflight(images=no_way_back, accept_no_rollback=True) == ("go", "")
    # An A/B bank the BMC reports, with a way to switch to it, isn't a way back: the rollout can't switch banks
    found = lab()
    found[MGR].setdefault("Links", {})["SoftwareImages"] = [{"@odata.id": FW}]
    with patch.object(rollout, "ab_bank", lambda found, component: "yes: Inactive 1.0"):
        verdict, reason = preflight(found, images=no_way_back)
        assert verdict == "block" and "an A/B bank is reported, but switching banks isn't built" in reason, reason
        assert preflight(found) == ("go", "")  # with the image to reinstall, the bank doesn't matter


# The BMC itself: unreachable, a component Redfish can't update, not healthy (a degraded boot), or a task
# that failed blocks; a task still running is a skip, for a later wave
def test_preflight_host():
    assert preflight({"/redfish/v1": {"error": "timed out"}}) == ("block", "no live read: timed out")
    found = lab()
    found[FW]["Updateable"] = False
    assert preflight(found) == ("block", "Redfish can't update it: Updateable false (reporting only)")
    found = lab()
    found[MGR]["Status"]["Health"] = "Critical"
    assert preflight(found) == ("block", f"{MGR}: Critical")
    found = lab()
    found[TASK] = task("Running", "OK")
    assert preflight(found) == ("skip", "1 update: Running")
    found[TASK] = task("Exception", "Critical")
    assert preflight(found) == ("block", "1 update: Exception")


# The post-check after the reset, which decides between updated and a rollback
def test_post_check():
    before = rollout.before_state(lab(), RUNNING)
    assert rollout.after_checks(running(lab(), TARGET), BMC, TARGET, before)[0] is True
    # The task said Completed, but the old firmware still runs (silent-fail)
    passed, checks, now = rollout.after_checks(lab(), BMC, TARGET, before)
    assert (passed, now, [c["check"] for c in checks if not c["ok"]]) == (False, RUNNING, ["running version"])
    # Health worse than before fails; health that was already Warning and still is doesn't
    found = running(lab(), TARGET)
    found[MGR]["Status"]["Health"] = "Warning"
    assert rollout.after_checks(found, BMC, TARGET, before)[0] is False
    assert rollout.after_checks(found, BMC, TARGET, rollout.before_state(found, RUNNING))[0] is True
    # A manager that is gone since the update fails it
    found = running(lab(), TARGET)
    del found[MGR]
    passed, checks, _ = rollout.after_checks(found, BMC, TARGET, before)
    assert not passed and f"{MGR}: gone, before OK" in [c["detail"] for c in checks if not c["ok"]], checks
    # A task that failed since the update fails it; one already open before the update doesn't
    found = running(lab(), TARGET)
    found[TASK] = task("Exception", "Critical")
    assert rollout.after_checks(found, BMC, TARGET, before)[0] is False
    assert rollout.after_checks(found, BMC, TARGET, rollout.before_state(found, RUNNING))[0] is True


# How the running version is known, marked on the post-check: self-reported, as on the lab BMC, which offers no
# ComponentIntegrity, unless an enabled SPDM one targets or protects the component: its firmware inventory entry, or the
# manager it belongs to. One for another component, a TPM one, or a disabled one leaves it self-reported. The poller's
# capabilities count each type a model offers
def test_attestation():
    def version_detail(found):
        checks = rollout.after_checks(found, BMC, TARGET, rollout.before_state(lab(), RUNNING))[1]
        return next(c["detail"] for c in checks if c["check"] == "running version")
    def integrity(n, kind="SPDM", target=None, protects=(), enabled=True):
        return {"@odata.type": "#ComponentIntegrity.v1_3_0.ComponentIntegrity", "Id": n, "ComponentIntegrityType": kind,
                "ComponentIntegrityEnabled": enabled, "TargetComponentURI": target,
                "Links": {"ComponentsProtected": [{"@odata.id": u} for u in protects]}}
    ci = "/redfish/v1/ComponentIntegrity"
    assert version_detail(running(lab(), TARGET)) == f"{TARGET}, target {TARGET} · self-reported"
    for offered in ({f"{ci}/GPU_0": integrity("GPU_0", target="/redfish/v1/Chassis/HGX_GPU_0")},
                    {f"{ci}/TPM": integrity("TPM", kind="TPM", target=FW)},
                    {f"{ci}/off": integrity("off", target=FW, enabled=False)}):
        assert version_detail({**running(lab(), TARGET), **offered}).endswith("· self-reported"), offered
    for offered in ({f"{ci}/BMC_0": integrity("BMC_0", target=FW)},
                    {f"{ci}/BMC_0": integrity("BMC_0", target="/redfish/v1/Chassis/x", protects=[MGR])}):
        assert version_detail({**running(lab(), TARGET), **offered}).endswith(
            f"· SPDM offered ({ci}/BMC_0), not verified"), offered
    # The exporter: one sample per ComponentIntegrity, with the BMC's own verdict on the part's identity; none without
    assert not [s for s in poller.exposition({"host": "h"}, lab(), 1.0) if s.name == "redfish_component_integrity"]
    offered = integrity("GPU_0", target="/redfish/v1/Chassis/HGX_GPU_0", protects=[MGR])
    offered.update(ComponentIntegrityTypeVersion="1.1.0", SPDM={"IdentityAuthentication": {"VerificationStatus": "Success"}})
    out = [s for s in poller.exposition({"host": "h"}, {**lab(), f"{ci}/GPU_0": offered}, 1.0)
           if s.name == "redfish_component_integrity"]
    assert out == [poller.sample("redfish_component_integrity", 1, host="h", resource=f"{ci}/GPU_0", id="GPU_0",
                                 type="SPDM", type_version="1.1.0", target="/redfish/v1/Chassis/HGX_GPU_0",
                                 protects=MGR, enabled="true", identity="Success")], out
    snap = {"host": "h", "resources": lab()}
    assert poller.capabilities(("-", "-"), [snap])[-1] == "-"
    snap["resources"].update({f"{ci}/GPU_{i}": integrity(f"GPU_{i}") for i in range(2)},
                             **{f"{ci}/TPM": integrity("TPM", kind="TPM")}, **{f"{ci}/off": integrity("off", enabled=False)})
    assert poller.capabilities(("-", "-"), [snap])[-1] == "SPDM 2 · TPM 1"


# One host's update (workflows.HostUpdate) in Temporal's time-skipping test server, each step replaced: pre over a
# pre-flight that says go; each step ends as its list says, call after call, its last again (an exception: the step's
# worker was lost). (its outcome, the images installed: (phase, file, version), the steps run, the events it decided)
def host_update(pre=None, **ends) -> tuple[dict, list, list, list] | str:
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    installed, ran, notes = [], [], []
    ends = {"drain": [(True, "drained")], "undrain": [(True, "given back")], "update": ["Completed"],
            "wait": [(True, "BMC back")], "post": [(True, "post-check passed")], **ends}
    pre = {"verdict": "go", "reasons": [], "from": RUNNING, "want": TARGET, "identity": {"model": MODEL},
           "before": {"version": RUNNING, "jobs": [], "health": {}}, "drain": False,
           "image": {"file": "1755.tar"}, "back": {"file": "1754.tar"}, **(pre or {})}

    def end(step):  # what the step ends with, this time
        ran.append(step)
        value = ends[step].pop(0) if len(ends[step]) > 1 else ends[step][0]
        if isinstance(value, Exception):
            raise value
        return value

    @activity.defn(name="host_preflight")
    def preflight_(job):
        ran.append("preflight")
        return pre

    @activity.defn(name="host_drain")
    def drain(job, which):
        return end(which)

    @activity.defn(name="host_update")
    def update(job, image, want, identity, phase):
        installed.append((phase, image["file"], want))
        return {"state": end("update"), "message": "-", "activation": {"kind": "Manager", "uri": MGR}}

    @activity.defn(name="host_reset")
    def reset(job, act, restarted, phase):
        ran.append("reset")
        return True, "Manager.Reset GracefulRestart"

    @activity.defn(name="host_wait")
    def wait(job, act, sent, restarted, phase):
        return end("wait")

    @activity.defn(name="host_post_check")
    def post(job, want, before, phase):
        return end("post")

    @activity.defn(name="host_done")
    def done(job, state, detail, pre):
        return {"host": job["host"], "state": state, "detail": detail}

    @activity.defn(name="record")
    def record(event):
        notes.append((event["step"], event["state"]))

    async def main():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as e:  # its download failed: offline
            return f"no Temporal test server: {e}"
        async with env:
            with ThreadPoolExecutor(4) as pool:
                async with Worker(env.client, task_queue="site", workflows=[workflows.HostUpdate],
                                  activities=[preflight_, drain, update, reset, wait, post, done, record],
                                  activity_executor=pool):
                    job = {"pipeline": "p", "stage": "canary", "wave": "canary", "host": "h", "fault": None,
                           "reset_timeout": 900}
                    return await asyncio.wait_for(env.client.execute_workflow(
                        workflows.HostUpdate.run, job, id=f"host-test-{os.getpid()}-{time.monotonic_ns()}",
                        task_queue="site"), 60)
    out = asyncio.run(main())
    return out if isinstance(out, str) else (out, installed, ran, notes)


# One host's steps and what decides between them: updated; failed before the reset, so nothing to roll back; failed
# after it, so the version from before is reinstalled, not the target, and checked again; a rollback that fails, or no
# way back, left for a person. A step that writes is never run again: one whose worker was lost leaves the host
# needs_attention; a step that only reads is tried again, so a worker lost while the BMC reboots fails nothing
def test_host_update():
    out = host_update()
    if isinstance(out, str):
        return out
    result, installed, ran, notes = out
    assert (result["state"], installed) == ("updated", [("", "1755.tar", TARGET)]), (result, installed)
    assert ("undrain", "skipped") in notes and "drain" not in ran, (notes, ran)
    result, installed, ran, notes = host_update(update=["Exception"])
    assert (result["state"], "reset" in ran, ("rollback", "start") in notes) == ("failed", False, False), (result, ran)
    result, installed, _, notes = host_update(post=[(False, "post-check failed"), (True, "post-check passed")])
    assert (result["state"], installed) == ("rolled_back", [("", "1755.tar", TARGET),
                                                           ("rollback ", "1754.tar", RUNNING)]), installed
    assert ("rollback", "start") in notes and ("rollback", "done") in notes, notes
    assert host_update(post=[(False, "post-check failed")])[0]["state"] == "needs_attention"
    result, installed, _, _ = host_update({"back": None}, post=[(False, "post-check failed")])
    assert (result["state"], installed) == ("needs_attention", [("", "1755.tar", TARGET)]), (result, installed)
    # the reset couldn't be sent or the BMC isn't back: activated all the same, so rolled back
    result, installed, _, _ = host_update(wait=[(False, "BMC not back after 900s"), (True, "BMC back")])
    assert result["state"] == "rolled_back" and len(installed) == 2, (result, installed)
    # a worker lost: during the update, never run again, left for a person; during the wait, tried again
    result, installed, ran, _ = host_update(update=[RuntimeError("worker lost"), "Completed"])
    assert (result["state"], ran.count("update")) == ("needs_attention", 1), (result, ran)
    assert result["detail"].startswith("host_update didn't end"), result
    result, _, ran, _ = host_update(wait=[RuntimeError("worker lost"), (True, "BMC back")])
    assert (result["state"], ran.count("wait")) == ("updated", 2), (result, ran)
    # pre-flight said no: nothing else runs
    result, installed, ran, _ = host_update({"verdict": "block", "reasons": ["unhealthy"]})
    assert (result["state"], installed, ran) == ("blocked", [], ["preflight"]), (result, ran)


# A reset that restarts the host needs the scheduler: pre-flight blocks without a drain in policy.yaml. A drain that
# fails, or runs past its timeout, fails the host before any update; an undrain that fails leaves it for a person, as
# the host isn't back in service
def test_drain():
    host_reset = lambda found, component: ("ComputerSystem", "/redfish/v1/Systems/system")
    with patch.object(rollout, "activation", host_reset):
        verdict, reason = preflight()
        assert verdict == "block" and "restarts the host, and policy.yaml sets no drain" in reason, reason
        assert preflight(drain="true") == ("go", "")
    with patch.object(rollout, "SCHEDULER_TIMEOUT", 0.2):
        ok, output = rollout.scheduler("sleep 5", {"host": "h"})
        assert not ok and "timed out" in output, output
    out = host_update({"drain": True}, drain=[(False, "busy")])
    if isinstance(out, str):
        return out
    result, installed, ran, _ = out
    assert (result["state"], installed, "undrain" in ran) == ("failed", [], False), (result, ran)
    result, _, ran, _ = host_update({"drain": True}, undrain=[(False, "refused")])
    assert (result["state"], ran.count("undrain")) == ("needs_attention", 1), (result, ran)
    result, _, ran, _ = host_update({"drain": True})
    assert (result["state"], [s for s in ran if s in ("drain", "undrain")]) == ("updated", ["drain", "undrain"])


# A system is back after its reset once it is On and its BootProgress reached OSRunning, or, on a BMC that can't see the
# OS and stops earlier, the state it reported before the reset, reached again by a new boot: a newer LastStateTime. The
# same state at the same time is still the boot from before the reset
def test_wait_host():
    system = "/redfish/v1/Systems/1"
    boot = lambda state, at: {"PowerState": "On", "BootProgress": {"LastState": state, "LastStateTime": at}}
    before = boot("SystemHardwareInitializationComplete", "2026-10-15T22:07:45Z")

    # lambda *reads: the system as the BMC answers it, read after read, the last one again -> back in time
    def back(*reads, before=before) -> bool:
        reads = list(reads)
        read = lambda *a, **k: (200, {}, reads.pop(0) if len(reads) > 1 else reads[0])
        with (patch.object(rollout, "send", read), patch.object(rollout, "tunnel", lambda s: None),
              patch.object(rollout.time, "sleep", lambda s: None)):
            return rollout.wait_reset({"host": "h"}, {"kind": "ComputerSystem", "uri": system, "boot": before}, "-",
                                      True, {"reset_timeout": 0.2}, lambda *a, **k: None, "")[0]
    assert back(before, {"PowerState": "Off"}, boot("SystemHardwareInitializationComplete", "2026-11-05T10:00:00Z"))
    assert not back(before)  # never restarted
    assert not back(boot("MemoryInitializationStarted", "2026-11-05T10:00:00Z"))  # still booting
    assert back(boot("OSRunning", "2026-11-05T10:00:00Z"))
    assert back({"PowerState": "On"}, before={"PowerState": "On"})  # no BootProgress: On is all it says

    # A system the update left off (a BMC that flashes the BIOS with the host powered off) is powered on, not restarted
    reset = {"target": f"{system}/Actions/ComputerSystem.Reset",
             "ResetType@Redfish.AllowableValues": ["On", "ForceRestart", "GracefulRestart"]}
    power, posted = ["Off"], []

    def send(link, method, uri, **kw) -> tuple:
        if method == "POST":
            posted.append(kw["json"]["ResetType"])
            return 204, {}, {}
        return 200, {}, {"PowerState": power[0]}
    found = {system: {**before, "Actions": {"#ComputerSystem.Reset": reset}}}
    act = {"kind": "ComputerSystem", "uri": system, "type": rollout.reset_type(found, "ComputerSystem", system),
           "action": reset["target"]}
    with (patch.object(rollout, "send", send), patch.object(rollout, "tunnel", lambda s: None),
          patch.object(rollout, "login", lambda link: None)):
        for power[0] in ("Off", "On"):
            assert rollout.send_reset({"host": "h"}, act, False, {}, lambda *a, **k: None, "")[0]
    assert posted == ["On", "GracefulRestart"], posted


# When an update's image is applied, as the dashboards show it (redfish_firmware_info's apply_time): OnReset, by step
# 4's reset, unless the UpdateService offers StartUpdate, which applies only images uploaded with OnStartUpdateRequest:
# their task waits Pending until StartUpdate, which the rollout then calls, before the reset. A task the BMC (or a
# person) already started needs no StartUpdate; one refused stays Pending, and fails at the task timeout, unreset
def test_apply_time():
    start = "/redfish/v1/UpdateService/Actions/UpdateService.StartUpdate"

    # lambda found, bmc: one update on the lab BMC, its network a simulated BMC -> (what it was sent: (method, uri,
    # parameters) and the reset, the update step's last record, passed). bmc: "waits" holds the task Pending until
    # StartUpdate (a Supermicro), "starts" runs it by itself, "refuses" holds it Pending and refuses StartUpdate
    def update(found, bmc="starts") -> tuple[list, dict, bool]:
        sent, recs, task = [], [], {"TaskState": "Pending", "TaskStatus": "OK"}

        def send(link, method, uri, **kw) -> tuple:
            files = kw.get("files") or {}
            sent.append((method, uri, json.loads(files["UpdateParameters"][1]) if files else kw.get("json")))
            if method == "GET":  # the update's task
                task["TaskState"] = "Completed" if bmc == "starts" else task["TaskState"]
                return 200, {}, {"@odata.id": TASK, **task}
            if uri == start:
                if bmc == "refuses":
                    return 400, {}, {"error": {"message": "The action StartUpdate cannot execute for current "
                                                          "surroundings"}}
                task["TaskState"] = "Completed"
                return 204, {}, {}
            return 202, {"Location": TASK}, {}
        with (patch.object(rollout, "tunnel", lambda s: None), patch.object(rollout, "login", lambda link: None),
              patch.object(rollout, "read_host", lambda server, link: (found, 0.0)),
              patch.object(rollout, "send", send), patch.object(rollout.time, "sleep", lambda s: None),
              patch.object(rollout, "TASK_TIMEOUT", 0.2)):
            state = rollout.push_update({"host": "h"}, BMC, catalog()[MODEL][BMC][TARGET], TARGET,
                                        rollout.identity_of(found), {}, lambda *a, **k: recs.append((a, k)), "")["state"]
        last = [k for a, k in recs if a[1] == "update" and a[2] not in ("start", "task")][-1]
        return [s for s in sent if s[0] != "GET"], last, state == "Completed"

    # lambda found: the apply time the exporter publishes for the BMC's firmware
    def published(found) -> str:
        with patch.object(poller, "schema_file", lambda name: {}):
            return next(s.labels["apply_time"] for s in poller.exposition({"host": "h"}, found, 1.0)
                        if s.name == "redfish_firmware_info" and s.labels["component"] == BMC)

    found = lab()
    sent, last, passed = update(found)
    assert passed and [s[0] for s in sent] == ["POST"] and "start_update" not in last, (sent, last)
    assert sent[0][2]["@Redfish.OperationApplyTime"] == poller.apply_time(found) == published(found) == "OnReset"
    found["/redfish/v1/UpdateService"].setdefault("Actions", {})["#UpdateService.StartUpdate"] = {"target": start}
    assert poller.apply_time(found) == published(found) == "OnStartUpdateRequest"
    # the task waits Pending: StartUpdate once, the same task followed to its end; the reset is the next step's
    sent, last, passed = update(found, "waits")
    assert sent[0][2]["@Redfish.OperationApplyTime"] == "OnStartUpdateRequest", sent
    assert passed and [s[:2] for s in sent[1:]] == [("POST", start)] and last["start_update"] == "started"
    # already started by the BMC or a person: no StartUpdate, which would be refused, so the update goes on to the reset
    sent, last, passed = update(found, "starts")
    assert passed and [s[0] for s in sent] == ["POST"], sent
    assert last["start_update"] == "not needed: the BMC started it", last
    # refused while Pending: kept following in case it starts another way; still Pending at the timeout: not Completed,
    # so no reset follows
    sent, last, passed = update(found, "refuses")
    assert not passed and [s[:2] for s in sent[1:]] == [("POST", start)], sent
    assert last["start_update"].startswith("refused: HTTP 400") and "StartUpdate refused" in last["detail"], last
    # an UpdateService that is disabled, or none at all (iLO 4): no update, so no apply time either, as push and pull
    found["/redfish/v1/UpdateService"]["ServiceEnabled"] = False
    assert published(found) == "-"
    del found["/redfish/v1/UpdateService"]
    assert published(found) == "-"


# A run does what its plan approved: an input file changed or gone since the plan stops it, as does a host whose
# inventory entry changed or is gone (NetBox has no file to pin), and a host whose BMC isn't the one the plan read
# (another identity at its address) is blocked, not updated
def test_frozen_plan():
    entry = {"host": "127.0.0.1:2441", "rack": "r1"}
    assert rollout.changed_hosts({"servers": {entry["host"]: entry}}, [entry], [entry["host"]]) == []
    assert rollout.changed_hosts({"servers": {entry["host"]: entry}}, [{**entry, "rack": "r2"}], [entry["host"]]) == [
        entry["host"]]
    assert rollout.changed_hosts({"servers": {entry["host"]: entry}}, [], [entry["host"]]) == [entry["host"]]
    d = Path(tempfile.mkdtemp())
    for name in ("baseline.yaml", "images.yaml"):
        (d / name).write_text("approved\n")
    saved = {"inputs": {str(d / n): rollout.sha256_of(d / n) for n in ("baseline.yaml", "images.yaml")}}
    assert rollout.changed_inputs(saved) == []
    (d / "baseline.yaml").write_text("changed\n")
    (d / "images.yaml").unlink()
    assert rollout.changed_inputs(saved) == [str(d / "baseline.yaml"), str(d / "images.yaml")]
    # the host's own pre-flight: the BMC the plan read goes, with the target's image and the way back's; another one
    # answering at the address is blocked; and the update reads it again before it sends anything
    approved, host, steps = rollout.identity_of(lab()), "127.0.0.1:2441", []
    policy = {"allow_downgrade": True, "accept_no_rollback": False, "images": catalog(), "drain": None}
    rec = lambda host, step, state, **detail: steps.append((step, state))
    with (patch.object(rollout, "read_host", lambda server, link: (lab(), 0.0)),
          patch.object(rollout, "tunnel", lambda server: None)):
        pre = rollout.preflight_host({"host": host}, BMC, {MODEL: {BMC: TARGET}},
                                     {**policy, "identities": {host: approved}}, rec)
        assert pre["verdict"] == "go" and pre["identity"] == approved, pre
        assert (Path(pre["image"]["file"]).name, Path(pre["back"]["file"]).name) == ("1755.tar", "1754.tar"), pre
        assert steps == [("pre-flight", "go"), ("drain", "skipped")], steps
        pre = rollout.preflight_host({"host": host}, BMC, {MODEL: {BMC: TARGET}},
                                     {**policy, "identities": {host: {**approved, "service_uuid": "another BMC"}}}, rec)
        assert pre["verdict"] == "block" and "not the BMC the plan approved" in pre["reasons"][0], pre
        sent = []
        with patch.object(rollout, "send", lambda *a, **k: sent.append(a) or (202, {}, {})):
            out = rollout.push_update({"host": host}, BMC, catalog()[MODEL][BMC][TARGET], TARGET,
                                      {**approved, "serial": "another"}, {}, rec, "")
        assert out["state"] == "failed" and out["message"].startswith("not the BMC pre-flight read") and not sent


# The run side of "only a tag makes a host writable": a stage refuses to start with a planned host that NetBox doesn't
# tag writable, before the state database, any lock or any update
def test_run_writable():
    server = {"host": "127.0.0.1:2441", "rack": "r1"}  # NetBox's entry, without the tag
    plan = {"component": BMC, "inputs": {}, "waves": {"canary": [server["host"]]}, "servers": {server["host"]: server},
            "rollout": {**rollout.ROLLOUT_DEFAULTS, "file": None}, "verdicts": {server["host"]: {"target": TARGET}}}

    def reached():
        raise AssertionError("the stage reached the state database: the untagged host would be locked and updated")
    with (patch.object(activities, "context", lambda p: {"plan": plan}), patch.object(rollout, "load_servers",
                                                                                     lambda: [server]),
          patch.object(rollout, "connect", reached)):
        try:
            activities.begin_stage("pipeline-t", "canary", {"faults": [], "actor": "t"})
        except activities.ApplicationError as e:
            assert "not tagged writable in NetBox: 127.0.0.1:2441" in str(e) and e.non_retryable, e
        else:
            raise AssertionError("the stage started with a host NetBox doesn't tag writable")


# Outside the lab a catalog file is approved by its commit: a stage refuses a plan made from a file changed since its
# commit, or one git doesn't track, before any lock. The lab's scenarios plan with catalogs they write themselves
def test_run_committed():
    server = {"host": "127.0.0.1:2441", "rack": "r1", "writable": True}
    plan = {"component": BMC, "inputs": {}, "waves": {"canary": [server["host"]]}, "servers": {server["host"]: server},
            "rollout": {**rollout.ROLLOUT_DEFAULTS, "file": None}, "verdicts": {server["host"]: {"target": TARGET}},
            "approvals": {"control/catalog/prod/baseline.yaml": {"commit": "c0ffee", "modified": True},
                          "control/catalog/prod/images.yaml": None,
                          "control/catalog/prod/other.yaml": {"commit": "c0ffee", "modified": False}}}

    def reached():
        raise ConnectionError("reached the state database")
    with (patch.object(activities, "context", lambda p: {"plan": plan}),
          patch.object(rollout, "load_servers", lambda: [server]), patch.object(rollout, "connect", reached)):
        for site, refused in (("prod", True), ("lab", False)):
            with patch.object(activities, "SITE", Path(site)):
                try:
                    activities.begin_stage("pipeline-t", "canary", {"faults": [], "actor": "t"})
                except activities.ApplicationError as e:
                    assert refused and str(e).startswith("not committed in git when planned, so not approved: "
                                                         "control/catalog/prod/baseline.yaml, "
                                                         "control/catalog/prod/images.yaml."), e
                except ConnectionError:
                    assert not refused, f"{site}: an uncommitted catalog reached the locks"


# The gate after each wave, the lab's policy: the canary and wave 1 strict, later waves halt over 10% failed.
# states: every host tried so far, every wave up to this one
def test_gate():
    policy = {"strict_waves": 1, "failure_rate": 0.1}
    ok = ["updated"]
    cases = [  # (wave, states, soak failures) → halted
        (("canary", ["failed"], 0), True),
        (("canary", ok, 0), False),
        (("wave 1", ok * 10 + ["rolled_back"], 0), True),  # strict: one rollback halts, 1 of 11 or not
        (("wave 2", ok * 10 + ["rolled_back"], 0), False),  # the same after the strict waves: under 10%
        (("wave 2", ok * 9 + ["failed"], 0), False),  # 1 of 10 is 10%, not over it
        (("wave 2", ok * 8 + ["failed", "needs_attention"], 0), True),  # 2 of 10
        (("wave 2", ok * 9 + ["needs_attention"], 1), True),  # a host that failed its soak halts any wave
        (("wave 2", ["blocked"] * 10, 0), False),  # nothing tried, nothing failed
    ]
    for (wave, states, soured), halted in cases:
        assert rollout.gate(wave, states, soured, policy)["halted"] is halted, (wave, states, soured)
    # Blocked and skipped hosts were never tried: 1 failed of 2 tried is 50%
    assert rollout.gate("wave 2", ["updated", "failed", "blocked", "skipped"], 0, policy) == {
        "halted": True, "failed": 1, "tried": 2, "strict": False}


# A lock per host in the state database: a stage takes the locks of all its hosts or of none, so two pipelines never
# touch one host; at its end it gives them back, but a host left for a person keeps its lock. Events are append-only to
# the rollout's account, and a host's state is its latest. Needs the state database (make control-up), whose STATE_DB
# make test sets: skipped without it
def test_host_locks():
    try:
        db = rollout.state_db()
    except SystemExit as e:
        return str(e)
    a, b, h1, h2, h3 = (f"test-{os.getpid()}-{n}" for n in ("a", "b", "h1", "h2", "h3"))
    try:
        assert rollout.lock(db, a, "canary", [h1, h2]) == []
        assert rollout.lock(db, b, "canary", [h3, h2]) == [(h2, a)]  # h2 is a's: b takes none, not even h3
        assert rollout.lock(db, b, "canary", [h3]) == []
        # a ends: h1 updated gives its lock back, h2 left for a person keeps it; h3 is b's, not a's to give back
        outcomes = [{"host": h1, "state": "updated"}, {"host": h2, "state": "needs_attention"}]
        assert rollout.release(db, a, [h1, h2, h3], outcomes) == [h2]
        assert rollout.lock(db, b, "waves", [h1]) == []
        assert rollout.lock(db, b, "waves", [h2, h3]) == [(h2, a), (h3, b)]  # a lock is held, even by its own pipeline
        event = {"pipeline": a, "host": h1, "stage": "canary", "wave": "canary", "step": "update", "state": "start",
                 "at": "2026-10-14T10:00:00+00:00", "task": {"messages": []}}
        with db.transaction():  # rolled back: a test's events never reach the history
            rollout.save_event({"db": db}, event)
            rollout.save_event({"db": db}, {**event, "step": "done", "state": "updated", "detail": "post-check passed"})
            assert db.execute("SELECT step, state, detail FROM host_state WHERE pipeline = %s AND host = %s",
                              (a, h1)).fetchall() == [("done", "updated", "post-check passed")]
            assert db.execute("SELECT count(*) FROM events WHERE pipeline = %s", (a,)).fetchone() == (2,)
            raise rollout.psycopg.Rollback
        for change in ("UPDATE events SET state = 'updated'", "DELETE FROM events"):
            try:
                db.execute(f"{change} WHERE pipeline = %s", (a,))
                raise AssertionError(f"the rollout's account may {change.split()[0]} events")
            except rollout.psycopg.errors.InsufficientPrivilege:
                pass
    finally:
        db.execute("DELETE FROM host_locks WHERE pipeline = ANY(%s)", ([a, b],))


# The pipeline's workflow (workflows.Rollout) in Temporal's time-skipping test server, each host its real HostUpdate
# workflow, every activity replaced: the plan gives waves and the policy over the defaults, a host's update ends as
# ends(host, attempt) says (an exception: its worker was lost during the update), a soak's check fails the hosts in
# soured. busy: a host whose workflow ID is taken by one that runs (here a pipeline waiting for its approval), as when
# its own update runs from elsewhere. act(handle, wait) drives it; wait()
# returns once a stage waits for an approval or the pipeline ended. (what it recorded, the hosts it updated in order,
# the waves soak-checked) or why it couldn't run
def run_workflow(waves, policy, act, ends=lambda host, attempt: "updated", soured=(), refuse=None, busy=None):
    from temporalio import activity
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    recorded, updated, soaked, outcome = [], [], [], {}
    logging.getLogger("temporalio").setLevel(logging.ERROR)  # not the failures the tests inject

    @activity.defn(name="plan_stage")
    def plan_stage(p, start):
        return {"waves": waves, "rollout": {**rollout.ROLLOUT_DEFAULTS, "soak": 0, **policy}}

    @activity.defn(name="begin_stage")
    def begin_stage(p, stage, start):
        if refuse:
            raise activities.ApplicationError(refuse, non_retryable=True)
        recorded.append(("-", "run", "start", stage))

    @activity.defn(name="host_preflight")
    def host_preflight(job):
        return {"verdict": "go", "reasons": [], "from": "1.0", "want": "2.0", "identity": None, "drain": False,
                "before": {"version": "1.0"}, "image": {"file": "2.0.tar"}, "back": {"file": "1.0.tar"}}

    @activity.defn(name="host_update")
    def host_update(job, image, want, identity, phase):
        updated.append(job["host"])
        outcome[job["host"]] = ends(job["host"], activity.info().attempt)
        return {"state": "Completed", "message": "-", "activation": {"kind": "Manager", "uri": None}}

    @activity.defn(name="host_reset")
    def host_reset(job, act, restarted, phase):
        return True, "Manager.Reset GracefulRestart"

    @activity.defn(name="host_wait")
    def host_wait(job, act, sent, restarted, phase):
        return True, "BMC back"

    @activity.defn(name="host_post_check")
    def host_post_check(job, want, before, phase):
        return True, "post-check passed"

    @activity.defn(name="host_done")  # how ends() said the host ended, unless the workflow decided otherwise
    def host_done(job, state, detail, pre):
        state = outcome.get(job["host"], state) if state == "updated" else state
        if isinstance(state, Exception):  # its end can't be recorded: the host's workflow fails
            raise state
        recorded.append((job["host"], "done", state, job["wave"]))
        return {"host": job["host"], "state": state, "target": "2.0", "before": {"version": "1.0"}}

    @activity.defn(name="soak_check")
    def soak_check(p, stage, wave, done, waited):
        soaked.append(wave)
        return [o["host"] for o in done if o["host"] in soured]

    @activity.defn(name="record")
    def record(e):
        recorded.append((e["host"], e["step"], e["state"], e.get("wave") or e["stage"]))

    @activity.defn(name="end_stage")
    def end_stage(p, stage, outcomes, halted):
        recorded.append(("-", "run", "end", stage))
        return []

    @activity.defn(name="report")
    def report(p):
        return {"result": "-"}

    async def main():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as e:  # its download failed: offline
            return f"no Temporal test server: {e}"
        async with env:
            with ThreadPoolExecutor(8) as pool:
                async with Worker(env.client, task_queue=activities.QUEUE,
                                  workflows=[workflows.Rollout, workflows.HostUpdate], activity_executor=pool,
                                  activities=[plan_stage, begin_stage, host_preflight, host_update, host_reset,
                                              host_wait, host_post_check, host_done, soak_check, record, end_stage,
                                              report]):
                    start = {"plan": {}, "faults": [], "reset_timeout": 900, "actor": "t", "scenario": "none"}
                    if busy:
                        await env.client.start_workflow(workflows.Rollout.run, start, id=f"{busy}@{activities.QUEUE}",
                                                        task_queue=activities.QUEUE)
                    handle = await env.client.start_workflow(
                        workflows.Rollout.run, start, id=f"pipeline-test-{os.getpid()}-{time.monotonic_ns()}",
                        task_queue=activities.QUEUE)

                    async def wait():
                        while ((await handle.describe()).status == WorkflowExecutionStatus.RUNNING
                               and not (await handle.query(workflows.Rollout.state))["waiting"]):
                            await env.sleep(30)
                    # a minute at most: a workflow that never ends fails the test
                    await asyncio.wait_for(act(handle, wait), 60)
                    await asyncio.wait_for(handle.result(), 60)  # the holder times out as the server skips on
        return recorded, updated, soaked
    return asyncio.run(main())


# The pipeline, on 26 hosts whose update is replaced (no BMC touched): no stage starts before a person approves it, an
# approval with nothing waiting is refused; each wave is judged on its own hosts, not diluted by the waves before it
# (1 of wave 2's 4 is 25 %, though 1 of the 21 tried so far is under 10 %); and once a wave's failures halt its gate
# whatever its other hosts do, those aren't started. A stage that can't start (a lock held) is refused
def test_run_gates():
    from temporalio.client import WorkflowUpdateFailedError
    waves = {"canary": ["c1"], "wave 1": [f"w1-{n}" for n in range(20)], "wave 2": [f"w2-{n}" for n in range(4)],
             "wave 3": ["w3-0"]}
    seen = {}

    async def act(handle, wait):
        try:
            await handle.execute_update(workflows.Rollout.approve, "early")
            raise AssertionError("an approval was taken while nothing waited for one")
        except WorkflowUpdateFailedError:
            pass
        await wait()
        seen["canary"] = list(ran)
        await handle.execute_update(workflows.Rollout.approve, "cvag")
        await wait()
        seen["waves"] = list(ran)
        await handle.execute_update(workflows.Rollout.approve, "cvag")
    ran = []
    out = run_workflow(waves, {"strict_waves": 1, "failure_rate": 0.1, "max_parallel": 1}, act,
                       ends=lambda host, attempt: ran.append(host) or ("failed" if host == "w2-0" else "updated"))
    if isinstance(out, str):
        return out
    recorded, updated, _ = out
    assert seen == {"canary": [], "waves": ["c1"]}, seen  # each stage waited for its approval
    assert updated == ["c1", *waves["wave 1"], "w2-0"], updated  # wave 2 halted after its first host
    gates = [(wave, state) for host, step, state, wave in recorded if step == "gate"]
    assert gates == [("canary", "passed"), ("wave 1", "passed"), ("wave 2", "halted")], gates
    assert ("-", "approval", "approved", "waves") in recorded and ("-", "run", "end", "waves") in recorded
    # a stage that can't start: refused, recorded, no host touched
    out = run_workflow({"canary": ["c1"]}, {}, lambda handle, wait: approve_all(handle, wait), refuse="locked: c1")
    assert out[1] == [] and ("-", "run", "refused", "canary") in out[0], out
    # a later wave whose failures stay under failure_rate passes its gate after its soak, not before: 1 of 10 failed
    out = run_workflow({"canary": ["c1"], "wave 1": ["a1"], "wave 2": [f"b{n}" for n in range(10)], "wave 3": ["z1"]},
                       {"strict_waves": 1, "failure_rate": 0.2, "soak": 600}, approve_all,
                       ends=lambda host, attempt: "failed" if host == "b0" else "updated")
    assert out[2] == ["canary", "wave 1", "wave 2"], out[2]  # the soaks; the last wave has none


# Every stage approved as soon as it waits, until the pipeline ends
async def approve_all(handle, wait):
    from temporalio.client import WorkflowExecutionStatus
    await wait()
    while (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
        await handle.execute_update(workflows.Rollout.approve, "cvag")
        await wait()


# The site's collect (workflows.Collect), its activities replaced: each host read by an activity of its own, a host that
# can't be read left out and named, not the run; the views written once every host's read ended, from the snapshots.
# Only each host's summary comes back through Temporal, never its crawl
def test_collect():
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    done = []

    @activity.defn(name="inventory")
    def inventory():
        return [{"host": h} for h in ("h1", "h2", "h3")]

    @activity.defn(name="collect_host")
    def collect_host(server):
        if server["host"] == "h2":
            raise RuntimeError("no answer")
        done.append(server["host"])
        return {"host": server["host"], "resources": 100, "seconds": 1.0, "stopped": None}

    @activity.defn(name="write_views")
    def write_views():
        done.append("views")
        return ["health"]

    async def main():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as e:  # its download failed: offline
            return f"no Temporal test server: {e}"
        async with env:
            with ThreadPoolExecutor(4) as pool:
                async with Worker(env.client, task_queue="read", workflows=[workflows.Collect],
                                  activities=[inventory, collect_host, write_views], activity_executor=pool):
                    return await asyncio.wait_for(env.client.execute_workflow(
                        workflows.Collect.run, id=f"collect-test-{os.getpid()}", task_queue="read"), 120)
    result = asyncio.run(main())
    if isinstance(result, str):
        return result
    assert result["failed"] == ["h2"] and [r["host"] for r in result["read"]] == ["h1", "h3"], result
    assert done.index("views") == 2 and sorted(done[:2]) == ["h1", "h3"], done  # the views once every host ended


# The collect's reads, READS at once at most, whatever the site's size: Temporal's server refuses a workflow more than
# 2,000 pending activities, and a collect over that never ends. Here 2 at once of 6, with a worker that could take all
def test_collect_window():
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    reading, most = set(), []

    @activity.defn(name="inventory")
    def inventory():
        return [{"host": f"h{n}"} for n in range(6)]

    @activity.defn(name="collect_host")
    def collect_host(server):
        reading.add(server["host"])
        most.append(len(reading))
        time.sleep(0.3)
        reading.discard(server["host"])
        return {"host": server["host"], "resources": 1, "seconds": 0.3, "stopped": None}

    @activity.defn(name="write_views")
    def write_views():
        return []

    async def main():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as e:  # its download failed: offline
            return f"no Temporal test server: {e}"
        async with env:
            with ThreadPoolExecutor(8) as pool, patch.object(workflows, "READS", 2):  # the patch reaches it unsandboxed
                async with Worker(env.client, task_queue="read", workflows=[workflows.Collect],
                                  activities=[inventory, collect_host, write_views],
                                  activity_executor=pool, workflow_runner=UnsandboxedWorkflowRunner()):
                    return await asyncio.wait_for(env.client.execute_workflow(
                        workflows.Collect.run, id=f"collect-window-{os.getpid()}", task_queue="read"), 60)
    out = asyncio.run(main())
    if isinstance(out, str):
        return out
    assert len(out["read"]) == 6 and max(most) == 2, (out, most)


# The firmware's ingest (workflows.Ingest), its scripts replaced: nothing is promoted before a person approves, and an
# approval with nothing waiting is refused; one given at its start promotes at once; a check that passed nothing ends it
def test_ingest():
    from temporalio import activity
    from temporalio.client import WorkflowExecutionStatus, WorkflowUpdateFailedError
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    ran, passed = [], {"lines": ["gb200nvl-1458.static.mtd.all.tar a1 3.1.0-1458",
                                 "gb200nvl-1465.static.mtd.all.tar b2 3.1.0-1465"]}

    @activity.defn(name="download_packages")
    def download():
        ran.append("download")

    @activity.defn(name="verify_packages")
    def verify():
        ran.append("verify")
        return passed["lines"]

    @activity.defn(name="promote_packages")
    def promote():
        ran.append("promote")
        return "Lab firmware: boots build 1458, baseline approves build 1465"

    async def main():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as e:  # its download failed: offline
            return f"no Temporal test server: {e}"
        async with env:
            with ThreadPoolExecutor(4) as pool:
                async with Worker(env.client, task_queue="ingest", workflows=[workflows.Ingest],
                                  activities=[download, verify, promote], activity_executor=pool):
                    start = lambda s, n: env.client.start_workflow(workflows.Ingest.run, s, task_queue="ingest",
                                                                   id=f"ingest-test-{os.getpid()}-{n}")
                    handle, seen = await start({}, 1), {}
                    try:
                        await handle.execute_update(workflows.Ingest.approve, "early")
                        raise AssertionError("an approval was taken while nothing waited for one")
                    except WorkflowUpdateFailedError:
                        pass
                    while ((await handle.describe()).status == WorkflowExecutionStatus.RUNNING
                           and not (await handle.query(workflows.Ingest.state))["waiting"]):
                        await env.sleep(30)
                    seen["waiting"] = list(ran)
                    await handle.execute_update(workflows.Ingest.approve, "cvag")
                    seen["approved"] = await asyncio.wait_for(handle.result(), 60)
                    seen["at start"] = await asyncio.wait_for((await start({"approved_by": "make"}, 2)).result(), 60)
                    passed["lines"] = []
                    seen["none passed"] = await asyncio.wait_for((await start({}, 3)).result(), 60)
                    return seen
    seen = asyncio.run(main())
    if isinstance(seen, str):
        return seen
    assert seen["waiting"] == ["download", "verify"], seen  # no promotion before the approval
    assert seen["approved"]["approved_by"] == "cvag" and seen["approved"]["verified"] == [
        "gb200nvl-1458.static.mtd.all.tar a1 3.1.0-1458", "gb200nvl-1465.static.mtd.all.tar b2 3.1.0-1465"], seen
    assert seen["at start"]["approved_by"] == "make" and seen["at start"]["promoted"].startswith("Lab firmware"), seen
    assert seen["none passed"] == {"verified": [], "promoted": None} and ran.count("promote") == 2, (seen, ran)


# The workflows as they are, against the histories lab runs made (tests/histories, make histories): a running pipeline
# or collect continues on the newest build at its next step (worker.py, AUTO_UPGRADE), so a change it can't replay
# would stop it there (Temporal's NondeterminismError). Such a change fails here first: guard it with
# workflow.patched(), or record the histories again once no run of the old shape is open
def test_replay():
    from temporalio.client import WorkflowHistory
    from temporalio.worker import Replayer
    files = sorted((ROOT / "tests" / "histories").glob("*.json"))
    if not files:
        return "no recorded histories: make histories"

    async def main():
        replayer = Replayer(workflows=[workflows.Rollout, workflows.HostUpdate, workflows.Collect,
                                       workflows.Subscribe, workflows.Ingest])
        for f in files:
            await replayer.replay_workflow(WorkflowHistory.from_json(f.stem, f.read_text()))
    asyncio.run(main())


# make unlock: each host's lock given back, whichever pipeline held it, and an event of who did, under the lock's
# pipeline and stage, in the same transaction; a host with no lock says so. A host whose pipeline still runs keeps its
# lock, as that pipeline may be updating it or about to, unless it left the host needs_attention; so does a host whose
# own update (HostUpdate) still runs, which outlives a pipeline that ended halfway. Needs the state database
def test_unlock():
    from temporalio.client import WorkflowExecutionStatus
    try:
        db = rollout.state_db()
    except SystemExit as e:
        return str(e)
    p, live, h1, h2, h3, h4, h5 = (f"test-{os.getpid()}-{n}" for n in ("unlock", "live", "h1", "h2", "h3", "h4", "h5"))
    sent = []

    class Client:  # Temporal: live runs, p has ended, h5's own update runs
        def get_workflow_handle(self, pipeline):
            async def describe():
                running = pipeline in (live, f"{h5}@{activities.QUEUE}")
                return SimpleNamespace(status=WorkflowExecutionStatus.RUNNING if running
                                       else WorkflowExecutionStatus.COMPLETED)
            return SimpleNamespace(describe=describe)
    with db.transaction():  # rolled back: a test's locks and events never reach the history
        assert rollout.lock(db, p, "canary", [h1, h5]) == [] and rollout.lock(db, live, "waves", [h3, h4]) == []
        rollout.insert(db, [{"at": "2026-12-01T10:00:00+00:00", "pipeline": live, "stage": "waves", "wave": "wave 1",
                             "host": h4, "step": "done", "state": "needs_attention"}])
        with (patch.object(rollout, "connect", lambda: contextlib.nullcontext(db)),
              patch.object(rollout, "push_event", lambda e, state: sent.append(e)),
              patch.object(activities.activity, "client", Client)):
            rows = asyncio.run(activities.unlock_hosts([h1, h2, h3, h4, h5], "cvag@lab"))
        assert rows == [(h1, f"released from {p}"), (h2, "no lock"),
                        (h3, f"kept: {live} still runs on it; make cancel, or wait for it to end"),
                        (h4, f"released from {live}"),
                        (h5, f"kept: its update {h5}@{activities.QUEUE} still runs; wait for it to end")], rows
        assert sorted(db.execute("SELECT host FROM host_locks WHERE host = ANY(%s)", ([h1, h2, h3, h4, h5],)).fetchall()
                      ) == [(h3,), (h5,)]  # the ones a running workflow may still update
        assert db.execute("SELECT stage, step, state, event->>'actor' FROM events WHERE pipeline = %s AND host = %s",
                          (p, h1)).fetchall() == [("canary", "unlock", "released", "cvag@lab")]
        assert [e["host"] for e in sent] == [h1, h4], sent
        raise rollout.psycopg.Rollback


# A host whose worker was lost mid-update (killed, restarted): its activity is never run again, as the push or reset
# isn't re-sent blindly; it ends needs_attention, recorded, and the gate halts
def test_worker_lost():
    def ends(host, attempt):
        if attempt == 1:
            raise RuntimeError("the worker went away")
        return "updated"
    out = run_workflow({"canary": ["c1"], "wave 1": ["a1"]}, {}, approve_all, ends=ends)
    if isinstance(out, str):
        return out
    recorded, updated, _ = out
    assert updated == ["c1"], updated  # once: not retried
    assert ("c1", "done", "needs_attention", "canary") in recorded and ("-", "gate", "halted", "canary") in recorded
    # the host's workflow itself failed, not a step (its end couldn't be recorded): the pipeline leaves it for a person
    recorded, updated, _ = run_workflow({"canary": ["c1"]}, {}, approve_all,
                                        ends=lambda host, attempt: RuntimeError("no record"))
    assert ("c1", "done", "needs_attention", "canary") in recorded and ("-", "gate", "halted", "canary") in recorded


# Temporal starts no second update of a host while one runs, its ID <host>@<task queue>: a pipeline that reaches a host
# whose update from elsewhere still runs leaves it blocked and untouched; the gate counts it as not tried
def test_host_busy():
    out = run_workflow({"canary": ["c1"], "wave 1": ["a1"]}, {}, approve_all, busy="c1")
    if isinstance(out, str):
        return out
    recorded, updated, _ = out
    assert updated == ["a1"] and ("c1", "pre-flight", "block", "canary") in recorded, (updated, recorded)


# The state database drops the run's connection (it restarted, the network dropped): the run goes on, its events
# wait, and after RETRY_AFTER a new connection, named after the pipeline, adds them in order. Needs the state database
def test_state_retry():
    try:
        db = rollout.state_db()
    except SystemExit as e:
        return str(e)
    lost, p = rollout.state_db(), f"test-{os.getpid()}-retry"
    db.execute("SELECT pg_terminate_backend(%s, 5000)", (lost.info.backend_pid,))
    event = lambda n: {"pipeline": p, "host": "h1", "stage": "canary", "wave": "canary", "step": "update",
                       "state": "start", "at": f"2026-11-25T10:00:0{n}+00:00", "n": n}
    state, named, now = {"db": lost}, [], [0.0]
    with (db.transaction(), patch.object(rollout, "connect", lambda: named.append(p) or db),
          patch.object(rollout, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]}))):
        rollout.save_event(state, event(1))  # the connection is gone: kept for later
        rollout.save_event(state, event(2))  # before RETRY_AFTER: not tried
        assert named == [] and len(state["pending"]) == 2
        now[0] += rollout.RETRY_AFTER
        rollout.save_event(state, event(3))
        assert named == [p] and state["pending"] == [] and state["db"] is db
        assert db.execute("SELECT array_agg(event->>'n' ORDER BY id) FROM events WHERE pipeline = %s",
                          (p,)).fetchone() == (["1", "2", "3"],)
        # a host's end with its events still waiting: they go in once the database is back, tried until then
        kept = SimpleNamespace(broken=False, transaction=db.transaction, cursor=db.cursor, close=lambda: None)
        tries = iter([lambda: lost, lambda: kept])  # the second, the test's connection, which flush can't close
        state = {"pending": [event(4)], "retry": now[0] + 1}
        with (patch.object(rollout, "connect", lambda: next(tries)()),
              patch.object(activities, "time", SimpleNamespace(sleep=lambda s: None))):
            activities.flush(state)
        assert state["pending"] == [] and db.execute("SELECT count(*) FROM events WHERE pipeline = %s AND "
                                                     "event->>'n' = '4'", (p,)).fetchone() == (1,)
        raise rollout.psycopg.Rollback  # a test's events never reach the history


# Loki down: a failed push waits RETRY_AFTER, then pushes again, for the whole run, not just once
def test_push_retry():
    tries = []

    def down(*args, **kwargs):
        tries.append(args[0])
        raise rollout.requests.ConnectionError("down")
    event = {"at": "2026-11-25T10:00:00+00:00", "host": "h1", "step": "done", "state": "updated", "pipeline": "p"}
    now, state = [0.0], {}
    with (patch.dict(os.environ, {"LOKI": "http://loki"}), patch.object(rollout.requests, "post", down),
          patch.object(rollout, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]}))):
        rollout.push_event(event, state)
        rollout.push_event(event, state)  # before RETRY_AFTER: not tried
        assert len(tries) == 1, tries
        now[0] += rollout.RETRY_AFTER
        rollout.push_event(event, state)
        assert len(tries) == 2, tries


# How a pipeline stands, as its report says: a stage started and not ended is running while Temporal runs its workflow,
# incomplete once it doesn't; a stage waiting for its approval is awaiting it; a stage that didn't start is refused
def test_report_results():
    at = lambda s: f"2026-11-25T10:00:{s}+00:00"
    plan = {"waves": {"canary": ["h1"], "wave 1": ["h2"]}, "verdicts": {}}
    waiting = [{"at": at("00"), "host": "-", "step": "plan", "state": "saved", "stage": "plan"},
               {"at": at("01"), "host": "-", "step": "approval", "state": "waiting", "stage": "canary"}]
    started = [*waiting[:1], {"at": at("02"), "host": "-", "step": "approval", "state": "approved", "stage": "canary",
                              "actor": "cvag"},
               {"at": at("03"), "host": "-", "step": "run", "state": "start", "stage": "canary"},
               {"at": at("04"), "host": "h1", "step": "update", "state": "start", "method": "push"}]
    doc = rollout.pipeline_report(plan, waiting, "p")
    assert (doc["result"], doc["waiting"]) == ("awaiting approval", "canary"), doc["result"]
    assert rollout.pipeline_report(plan, waiting, "p", alive=False)["result"] == "incomplete"
    doc = rollout.pipeline_report(plan, started, "p")
    assert (doc["result"], doc["run"]["approved"]) == ("running", {"canary": "cvag"}), doc["result"]
    doc = rollout.pipeline_report(plan, started, "p", alive=False)
    assert doc["result"] == "incomplete" and [d["host"] for d in doc["action_needed"]] == ["h1"], doc["result"]
    refused = [*waiting, {"at": at("02"), "host": "-", "step": "run", "state": "refused", "stage": "canary",
                          "detail": "locked: h1 by pipeline-x"}]
    doc = rollout.pipeline_report(plan, refused, "p")
    assert (doc["result"], doc["refused"]) == ("refused", "locked: h1 by pipeline-x"), doc["result"]
    assert any("REFUSED" in str(part) for part in rollout.render(doc))


# The pipeline dashboard reads the state database: each pipeline's result (pipeline_results) as its events go, a plan
# that blocked every host halted; every host of its plan where it is (pipeline_hosts); and make report reads its plan
# and events there, asking Temporal whether its workflow runs. Needs the state database
def test_pipeline_results():
    try:
        db = rollout.state_db()
    except SystemExit as e:
        return str(e)
    p = f"test-{os.getpid()}-results"

    def result(pipeline=p):
        return db.execute("SELECT result FROM pipeline_results WHERE pipeline = %s", (pipeline,)).fetchone()[0]

    def event(step, state, host="-", **detail):
        rollout.insert(db, [{"pipeline": p, "host": host, "stage": "canary", "wave": None, "step": step,
                             "state": state, "at": "2026-11-26T10:00:00+00:00", **detail}])
    plan = {"waves": {"canary": ["h1"], "wave 1": ["h2"]},
            "verdicts": {"h1": {"verdict": "go"}, "h2": {"verdict": "go"}, "h3": {"verdict": "block"}}}
    hosts = lambda: db.execute("SELECT host, wave, state FROM pipeline_hosts WHERE pipeline = %s ORDER BY host",
                               (p,)).fetchall()
    with db.transaction():  # rolled back: a test's plans and events never reach the history
        for pipeline_ in (p, f"{p}-plan"):
            db.execute("INSERT INTO plans (pipeline, site, plan) VALUES (%s, 'lab', %s::jsonb)",
                       (pipeline_, json.dumps(plan)))
        event("plan", "saved")
        assert result() == "nothing to do"
        assert hosts() == [("h1", "canary", "untouched"), ("h2", "wave 1", "untouched"), ("h3", None, "blocked")]
        event("approval", "waiting")
        assert result() == "awaiting approval"
        event("approval", "approved")
        event("run", "start")
        event("update", "start", host="h1")
        assert result() == "running" and hosts()[0] == ("h1", "canary", "running")
        event("done", "updated", host="h1")
        event("soak", "passed", host="h1")
        event("gate", "passed", wave="canary")
        event("run", "end")
        assert result() == "passed" and hosts()[0] == ("h1", "canary", "updated")
        event("approval", "waiting")
        assert result() == "awaiting approval"
        # make report: the plan and events from here, Temporal asked
        asked = []
        with patch.object(rollout, "state_db", lambda: contextlib.nullcontext(db)):
            saved = Path(tempfile.mkdtemp()) / "report.json"
            rollout.report(SimpleNamespace(pipeline=p, save=str(saved), details=False, host=None),
                           lambda name: asked.append(name) or False)
        assert asked == [p] and json.loads(saved.read_text())["result"] == "incomplete"
        event("run", "cancelled", wave="wave 1")
        assert result() == "cancelled"
        event("run", "refused")
        assert result() == "refused"
        event("gate", "halted", wave="wave 1")
        assert result() == "halted"
        rollout.insert(db, rollout.blocked_events(f"{p}-plan", 10, "every host is blocked"))
        assert result(f"{p}-plan") == "halted"
        raise rollout.psycopg.Rollback


# make cancel: a pipeline asked to stop starts no wave after the one under way, and a soak under way ends at once,
# checking nothing. Its report says CANCELLED and who asked, and the waves it never started didn't run
def test_cancel():
    at = lambda s: f"2026-10-15T10:00:{s}+00:00"
    why = "cancelled before wave 1, by cvag@lab at 2026-10-15T10:00:04Z"
    events = [
        {"at": at("00"), "host": "-", "step": "run", "state": "start", "waves": {"canary": ["h1"], "wave 1": ["h2"]},
         "failure_rate": 0.1},
        {"at": at("01"), "host": "h1", "step": "pre-flight", "state": "go", "running": "1.0", "target": "2.0"},
        {"at": at("02"), "host": "h1", "step": "done", "state": "updated", "running": "2.0", "target": "2.0",
         "before": "1.0"},
        {"at": at("03"), "host": "-", "step": "gate", "state": "passed", "wave": "canary", "failed": 0, "tried": 1,
         "limit": 0.1, "strict": True, "soak_failed": 0},
        {"at": at("04"), "host": "-", "step": "run", "state": "cancelled", "wave": "wave 1", "detail": why},
        {"at": at("05"), "host": "-", "step": "run", "state": "end", "detail": why}]
    doc = rollout.pipeline_report(None, events, "p")
    assert (doc["result"], doc["cancelled"]) == ("cancelled", why), doc["result"]
    wave1 = doc["waves"][1]
    assert wave1["gate"]["result"] == "not run" and wave1["hosts"][0]["why"] == "cancelled: its wave never started"
    assert any("CANCELLED" in str(part) for part in rollout.render(doc))

    # the workflow: the canary's soak runs its length and checks its host; wave 1's is cut by the cancel, which checks
    # nothing, and wave 2 never starts. The cancel, an Update, answers where the pipeline was; a second one, or one
    # without an actor, is refused before it reaches the history
    from temporalio.client import WorkflowUpdateFailedError
    answers = []

    async def refused(handle, actor):
        try:
            await handle.execute_update(workflows.Rollout.stop, actor)
        except WorkflowUpdateFailedError as e:
            return e.cause.message

    async def act(handle, wait):
        await wait()
        await handle.execute_update(workflows.Rollout.approve, "cvag")
        await wait()
        await handle.execute_update(workflows.Rollout.approve, "cvag")
        while "wave 1's soak" not in (await handle.query(workflows.Rollout.state))["status"]:
            await asyncio.sleep(0.05)
        answers.append(await refused(handle, " "))
        answers.append(await handle.execute_update(workflows.Rollout.stop, "cvag"))
        answers.append(await refused(handle, "cvag"))
    out = run_workflow({"canary": ["c1"], "wave 1": ["a1"], "wave 2": ["b1"]}, {"soak": 600}, act)
    if isinstance(out, str):
        return out
    recorded, updated, soaked = out
    assert answers[0] == "who cancels it: an actor is needed", answers
    assert answers[1].startswith("cancelled by cvag at ") and "during 'waves: wave 1's soak, 600s'" in answers[1], answers
    assert answers[2].startswith("cancelled already, by cvag at "), answers
    assert (updated, soaked) == (["c1", "a1"], ["canary"]), (updated, soaked)
    assert ("-", "run", "cancelled", "wave 2") in recorded, recorded
    assert not [r for r in recorded if r[1] == "gate" and r[3] == "wave 2"], recorded  # never begun, so no gate

    # a cancel during a wave: the host under way finishes, the wave's other hosts never start
    started = []

    def ends(host, attempt):
        if host != "c1":
            started.append(host)
            time.sleep(0.5)  # under way while the cancel comes
        return "updated"

    async def act_during(handle, wait):
        await approve_all_but_last(handle, wait)
        while not started:
            await asyncio.sleep(0.01)
        await handle.execute_update(workflows.Rollout.stop, "cvag")
    out = run_workflow({"canary": ["c1"], "wave 1": [f"w{n}" for n in range(6)]}, {"max_parallel": 1}, act_during,
                       ends=ends)
    recorded, updated, _ = out
    assert updated == ["c1", "w0"], updated
    assert ("-", "run", "cancelled", "wave 1") in recorded, recorded


# Both stages approved, the second without waiting for it to end
async def approve_all_but_last(handle, wait):
    await wait()
    await handle.execute_update(workflows.Rollout.approve, "cvag")
    await wait()
    await handle.execute_update(workflows.Rollout.approve, "cvag")


# Who: ROLLOUT_ACTOR when what started the run sets it, else the account sudo came from, else the account, at the host.
# The commit a catalog file was approved in, by whom, and whether it changed since; nothing for a file git doesn't track
def test_who():
    import subprocess
    with patch.dict(os.environ, {"ROLLOUT_ACTOR": "github:cvag"}):
        assert rollout.actor() == "github:cvag"
    with patch.dict(os.environ, {"ROLLOUT_ACTOR": "", "SUDO_USER": "alice"}):
        assert rollout.actor().startswith("alice@")
    repo = Path(tempfile.mkdtemp())
    git = lambda *a: subprocess.run(["git", "-C", repo, "-c", "user.name=Reviewer", "-c", "user.email=r@example.com",
                                     "-c", "commit.gpgsign=false", *a], capture_output=True, check=True)
    git("init", "-q")
    (repo / "baseline.yaml").write_text("approved\n")
    git("add", "baseline.yaml")
    git("commit", "-qm", "approve")
    approved = rollout.approval(repo / "baseline.yaml", repo)
    assert (approved["author"], approved["modified"], len(approved["commit"])) == ("Reviewer", False, 40), approved
    (repo / "baseline.yaml").write_text("changed\n")
    assert rollout.approval(repo / "baseline.yaml", repo)["modified"] is True
    (repo / "images.yaml").write_text("not in git\n")
    assert rollout.approval(repo / "images.yaml", repo) is None


# NetBox's devices as the tools' servers, page after page: a device's config context gives how its BMC is reached
# (else HTTPS, the certificate checked: every entry says, as each reader takes it), canary and writable come from its
# tags only; a device without an out-of-band IP, a usable BMC account (X_USERNAME and X_PASSWORD, set here: not any
# other of the tool's secrets) or HTTPS isn't read. No token, a site with no host, NetBox down or answering something
# else than JSON stops collect and plan with why
def test_netbox_inventory():
    lab = {"verify": False, "retries": 1, "deadline": 300, "username_env": "LAB_USERNAME",
           "password_env": "LAB_PASSWORD"}
    device = {"display": "bmc1", "name": "bmc1", "oob_ip": {"address": "127.1.0.1/32"}, "tenant": {"name": "lab"},
              "device_type": {"manufacturer": {"name": "NVIDIA"}}, "rack": {"name": "r1"},
              "tags": [{"slug": "canary"}, {"slug": "writable"}], "config_context": lab}
    # a platform's context names its account; its writable and workers are no connection keys: dropped
    bare = {**device, "display": "10.0.0.5", "name": "10.0.0.5", "oob_ip": {"address": "10.0.0.5/32"},
            "tenant": None, "rack": None, "tags": [], "device_type": {"manufacturer": {"name": "DELL"}},
            "config_context": {"username_env": "DELL_USERNAME", "password_env": "DELL_PASSWORD", "writable": True,
                               "workers": 4}}
    pages = {"http://nb/api/dcim/devices/?site=lab&limit=1000": {"results": [device], "next": "http://nb/2"},
             "http://nb/2": {"results": [bare, {**device, "display": "spare", "oob_ip": None},
                                         {**device, "display": "no account", "config_context": {"verify": False}},
                                         {**device, "display": "foreign", "config_context": {
                                             "username_env": "LAB_USERNAME", "password_env": "STATE_DB"}},
                                         {**device, "display": "unset", "config_context": {
                                             "username_env": "GONE_USERNAME", "password_env": "GONE_PASSWORD"}},
                                         {**device, "display": "plain", "config_context": {**lab, "scheme": "http"}}],
                             "next": None}}
    accounts = {"LAB_USERNAME": "u", "LAB_PASSWORD": "p", "DELL_USERNAME": "u", "DELL_PASSWORD": "p", "STATE_DB": "s"}

    class Answer:  # one page of NetBox's answer
        def __init__(self, url, **_):
            self.body = pages[url]

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    with patch.dict(os.environ, {"NETBOX_TOKEN": "nbt_key.token", **accounts}), patch("poller.requests.get", Answer):
        assert poller.load_servers("http://nb/", "lab") == [
            {"host": "127.1.0.1", "vendor": "NVIDIA", "project": "lab", "rack": "r1", "canary": True,
             "writable": True, "node": "bmc1", "scheme": "https", **lab},
            {"host": "10.0.0.5", "vendor": "DELL", "scheme": "https", "verify": True, "username_env": "DELL_USERNAME",
             "password_env": "DELL_PASSWORD"}]
    with patch.dict(os.environ, {"NETBOX_TOKEN": ""}):
        try:
            poller.load_servers("http://nb/", "lab")
        except SystemExit as e:
            assert ".tokens.env" in str(e), e
        else:
            raise AssertionError("NetBox read without a token")

    class Html(Answer):  # NETBOX_URL at something else than NetBox: a page, not JSON
        def json(self):
            raise poller.requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)

    def down(url, **_):
        raise poller.requests.ConnectionError("[Errno 111] Connection refused")
    for get in (Html, down):
        with patch.dict(os.environ, {"NETBOX_TOKEN": "nbt_key.token"}), patch("poller.requests.get", get):
            try:
                poller.load_servers("http://nb/", "lab")
            except SystemExit as e:
                assert str(e).startswith("NetBox at http://nb/:") and "make control-up" in str(e), e
            else:
                raise AssertionError(f"{get.__name__}: no answer from NetBox, yet no stop")
    with patch("rollout.load_servers", lambda: []):
        try:
            rollout.prepare(SimpleNamespace(hosts=None))
        except SystemExit as e:
            assert "no host of NetBox site" in str(e), e
        else:
            raise AssertionError("a site with no host planned")


# ---- Update methods, metrics, the exporter ----

# Push or pull, against what the BMC allows: a target or a URL scheme outside AllowableValues means no, before any drain
def test_ways_in():
    import poller
    real = poller.update_targets_of  # ways_in looks it up in poller
    poller.update_targets_of = lambda found, component: ["/redfish/v1/Managers/bmc"]
    found = {"/redfish/v1/UpdateService": {
        "@odata.type": "#UpdateService.v1_11_0.UpdateService", "MultipartHttpPushUri": "/redfish/v1/UpdateService/up",
        "Actions": {"#UpdateService.SimpleUpdate": {
            "target": "/redfish/v1/UpdateService/Actions/UpdateService.SimpleUpdate",
            "TransferProtocol@Redfish.AllowableValues": ["HTTPS"],
            "Targets@Redfish.AllowableValues": ["/redfish/v1/Managers/bmc"]}}}}
    push, pull = poller.ways_in(found, "Manager (BMC)", "https://mirror/bmc.tar")
    assert push == "yes · /redfish/v1/UpdateService/up" and pull.startswith("yes · HTTPS")
    assert poller.ways_in(found, "Manager (BMC)", "http://mirror/bmc.tar")[1].startswith("no: HTTP not in")
    poller.update_targets_of = lambda found, component: ["/redfish/v1/Systems/system/Bios"]
    assert "not in Targets@AllowableValues" in poller.ways_in(found, "System BIOS")[1]
    poller.update_targets_of = real


# The report mid-run, when a host can have a failed update task and no end yet: that must not raise
def test_report_mid_run():
    at = lambda s: f"2026-10-02T18:{s}+00:00"
    events = [
        {"at": at("00:00"), "host": "-", "step": "run", "state": "start", "waves": {"wave 1": ["h1"]},
         "failure_rate": 0.1},
        {"at": at("00:01"), "host": "h1", "step": "pre-flight", "state": "go", "running": "1.0", "target": "2.0"},
        {"at": at("00:02"), "host": "h1", "step": "update", "state": "start", "method": "push"},
        {"at": at("00:09"), "host": "h1", "step": "update", "state": "Exception", "task": {
            "uri": "/redfish/v1/TaskService/Tasks/0", "state": "Exception", "messages": [
                {"severity": "Critical", "message_id": "TaskEvent.1.0.TaskAborted", "message": "aborted"}]}}]
    doc = rollout.pipeline_report(None, events, "run")
    assert doc["result"] == "running" and doc["waves"][0]["hosts"][0]["state"] == "running"
    assert rollout.render(doc)


# Each event goes to Loki as one JSON line, labelled only job and site: the pipeline, wave and host are in the line
def test_events_to_loki():
    sent = []

    class Loki:
        def raise_for_status(self) -> None:
            pass
    event = {"at": "2026-10-06T00:00:00+00:00", "host": "h1", "step": "done", "state": "failed", "pipeline": "p",
             "wave": "wave 1"}
    with (patch.dict(os.environ, {"LOKI": "http://loki"}),
          patch.object(rollout.requests, "post", lambda url, json, timeout: sent.append((url, json)) or Loki())):
        rollout.push_event(event, {})
    url, body = sent[0]
    stream = body["streams"][0]
    assert url == "http://loki/loki/api/v1/push" and stream["stream"] == {"job": "rollout", "site": rollout.SITE.name}
    assert json.loads(stream["values"][0][1]) == {**event, "level": "error"}  # a failed host, coloured as an error


# The saved plan goes to Loki as the policy, then a verdict per host with its wave: the dashboard's Plan section
def test_plan_to_loki():
    sent = []

    class Loki:
        def raise_for_status(self) -> None:
            pass
    servers = [{"host": "h1"}, {"host": "h2"}]
    results = [{"verdict": "go", "running": "1.0", "want": "2.0", "reasons": [], "component": BMC,
                "rollback": "reinstall 1.0 from bmc/1.0.tar", "ab": "not reported: one image",
                "checks": [{"check": "image sha256", "ok": True, "detail": "matches"}]},
               {"verdict": "block", "running": "1.0", "want": "2.0", "reasons": ["no image"], "component": BMC,
                "rollback": "none", "ab": "not reported: one image",
                "checks": [{"check": "image in the catalog", "ok": False, "detail": "no image"}]}]
    with (patch.dict(os.environ, {"LOKI": "http://loki"}),
          patch.object(rollout.requests, "post", lambda url, json, timeout: sent.append(json) or Loki())):
        saved = {"at": "2026-11-26T10:00:00+00:00", "host": "-", "step": "plan", "state": "saved",
                 "pipeline": "pipeline-p", "stage": "plan"}
        rollout.push_plan(saved, {"servers": servers, "reads": [(lab(), 0.0)] * 2, "results": results,
                                  "planned": [("canary", [servers[0]])]})
    events = [json.loads(b["streams"][0]["values"][0][1]) for b in sent]
    assert [(e["host"], e["step"], e["state"], e.get("wave")) for e in events] == [
        ("-", "plan", "saved", None), ("h1", "plan", "go", "canary"), ("h1", "pre-flight check", "passed", "canary"),
        ("h2", "plan", "block", None), ("h2", "pre-flight check", "failed", None)], events
    assert (events[4]["check"], events[4]["detail"], events[4]["stage"]) == ("image in the catalog", "no image", "plan")
    assert events[0]["pipeline"] == "pipeline-p" and events[3]["detail"] == "no image" and events[3]["level"] == "error"
    # how the lab BMC's update activates, and how it would be rolled back: the BMC alone resets, the host runs on
    assert (events[1]["activation"], events[1]["host_restarts"], events[1]["rollback"]) == (
        "Manager.Reset GracefulRestart", False, "reinstall 1.0 from bmc/1.0.tar"), events[1]


# A plan that blocks every host stops the pipeline before any stage: its gate halts and it ends, as a stage would, so
# the dashboard lists it HALTED (test_pipeline_results) and its report says blocked
def test_blocked_plan_to_grafana():
    halt, end = rollout.blocked_events("pipeline-p", 10, "every host to update is blocked")
    assert (halt["step"], halt["state"], halt["wave"], halt["blocked"]) == ("gate", "halted", "plan", 10), halt
    assert (end["pipeline"], end["stage"], end["step"], end["state"]) == ("pipeline-p", "plan", "run", "end"), end
    doc = rollout.pipeline_report({"waves": {}, "verdicts": {"h1": {"verdict": "block", "reasons": ["no image"]}}},
                                  [halt, end], "pipeline-p")
    assert doc["result"] == "blocked" and doc["left_out"][0]["state"] == "blocked", doc["result"]


# The BMCs' metrics, as the collect worker serves them for Prometheus: each host's latest read; a host NetBox no
# longer has isn't served, nor one not read for 3 collects (the collect stopped: its old readings would look current);
# and when NetBox was last read
def test_served():
    now = [100.0]
    with patch.object(poller, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]})):
        served = poller.Served(900)
        served.put("a", [poller.sample("redfish_up", 1, host="a")])
        served.put("b", [poller.sample("redfish_up", 1, host="b")])
        assert served.keep({"a"}) == ["b"] and served.samples() == [poller.sample("redfish_up", 1, host="a")]
        served.inventory_at = 1795000000.0
        stamp = poller.sample("redfish_inventory_read_timestamp_seconds", 1795000000.0)
        assert served.samples()[-1] == stamp, served.samples()
        registry = CollectorRegistry()
        registry.register(served)
        scraped = generate_latest(registry).decode()
        assert 'redfish_up{host="a"} 1.0' in scraped and "# TYPE redfish_up gauge" in scraped, scraped
        now[0] += 900
        assert served.samples() == [stamp], served.samples()


# The plan and the dry run, a standalone activity in the collect worker: rollout.py's plan, read-only, its view written
# into <site>/reports/ as the terminal's text, JSON and HTML; a plan that can't be made (no host, no NetBox) fails, not
# retried
def test_plan_view():
    site = Path(tempfile.mkdtemp())
    options = {"component": BMC, "hosts": None, "baseline": "-", "images": "-", "allow_downgrade": True,
               "accept_no_rollback": False, "canary_per_model": None, "waves": None, "max_per_rack": None,
               "failure_rate": None, "width": 100}
    asked = []
    with (patch.object(activities, "SITE", site),
          patch.object(rollout, "plan", lambda args: asked.append(args) or [rollout.Text("10 hosts read · 10 go")])):
        result = activities.plan_view(options)
        # from the CLI, only what it wants: the rest as make plan has it
        assert activities.plan_view({"component": BMC})["summary"] == "10 hosts read · 10 go"
    assert [Path(f).name for f in result["files"]] == ["plan.txt", "plan.json", "plan.html"], result
    assert "10 hosts read" in (site / "reports" / "plan.txt").read_text()
    assert (asked[1].component, asked[1].allow_downgrade, asked[1].hosts) == (BMC, False, None), vars(asked[1])

    def no_host(args):
        raise SystemExit("no host of NetBox site lab")
    with patch.object(activities, "SITE", site), patch.object(rollout, "plan", no_host):
        try:
            activities.plan_view(options)
        except activities.ApplicationError as e:
            assert "no host" in str(e) and e.non_retryable, e
        else:
            raise AssertionError("a plan that couldn't be made didn't fail")


# The collect's NetBox read: a host NetBox no longer lists isn't served and its BMC session is logged out; NetBox down,
# the hosts it last listed are read on; down with no list yet, the read fails, to be tried again
def test_collect_inventory():
    forgotten = []
    reader = SimpleNamespace(forget=forgotten.append)
    served = poller.Served(900)
    lists = iter([[{"host": "a"}, {"host": "b"}], [{"host": "a"}]])

    def netbox():
        try:
            return next(lists)
        except StopIteration:
            raise SystemExit("NetBox at http://nb/: Connection refused. make control-up starts it") from None
    with (patch.object(activities, "READER", reader), patch.object(activities, "SERVED", served),
          patch.object(activities, "inventory_read", []), patch.object(poller, "load_servers", netbox)):
        assert [s["host"] for s in activities.read_inventory()] == ["a", "b"]
        served.put("a", ["a 1"]), served.put("b", ["b 1"])
        assert [s["host"] for s in activities.read_inventory()] == ["a"]
        assert forgotten == ["b"] and served.samples()[:1] == ["a 1"], (forgotten, served.samples())
        assert [s["host"] for s in activities.read_inventory()] == ["a"]  # NetBox down: the last list
    with (patch.object(activities, "inventory_read", []), patch.object(poller, "load_servers", netbox)):
        try:
            activities.read_inventory()
        except activities.ApplicationError as e:
            assert "NetBox" in str(e) and not e.non_retryable, e
        else:
            raise AssertionError("no NetBox and no list: the collect read nothing, yet didn't fail")


# The exporter's samples are one series each: two sensors of one name (iLO 4's power supplies) stay two series.
# Thresholds take DMTF's Sensor names and their reading's unit, a Fan's too (its schema gives them none)
def test_exposition():
    import poller
    poller.schema_file = lambda name: {}  # offline: the unit comes from ReadingUnits
    # lambda n: the n-th sensor, every one named PSU
    sensor = lambda n: {"@odata.type": "#Sensor.v1_2_0.Sensor", "Name": "PSU", "Reading": 30 + n, "ReadingUnits": "Cel",
                        "PhysicalContext": "PowerSupply", "Thresholds": {"UpperCritical": {"Reading": 90}},
                        "Status": {"Health": "Warning"}}
    fan = {"Name": "Fan1", "Reading": 5000, "ReadingUnits": "RPM", "LowerThresholdNonCritical": 600,
           "UpperThresholdCritical": 0}  # an upper 0: no threshold set (iLO 4)
    absent = {"@odata.type": "#Sensor.v1_2_0.Sensor", "Name": "PCI 1", "Reading": 0, "ReadingUnits": "Cel",
              "Status": {"State": "Absent"}}  # a part not there (iLO 4 reports 0 °C): no reading
    found = {poller.ROOT: {}, **{f"/redfish/v1/Chassis/1/Sensors/{n}": sensor(n) for n in (1, 2)},
             "/redfish/v1/Chassis/1/Sensors/absent": absent,
             "/redfish/v1/Chassis/1/Thermal": {"@odata.type": "#Thermal.v1_7_0.Thermal", "Fans": [fan]}}
    out = poller.exposition({"host": "h"}, found, 1.0)
    series = [(s.name, tuple(s.labels.items())) for s in out]
    assert len(series) == len(set(series)) and sum(s.name == "redfish_reading" for s in out) == 3, series
    # the fan's first: its kind, Rotation speed, before Temperature
    thresholds = sorted((s for s in out if s.name == "redfish_reading_threshold"),
                        key=lambda s: (s.labels["kind"], s.labels["resource"]))
    assert len(thresholds) == 3 and all(t.labels["threshold"] == "UpperCritical" and t.value == 90
                                        for t in thresholds[1:]), thresholds
    fan_limit = thresholds[0]
    assert ([fan_limit.labels[k] for k in ("sensor", "property", "unit", "threshold")], fan_limit.value) == \
        (["Fan1", "Reading", "RPM", "LowerCaution"], 600), thresholds
    # each reading's PhysicalContext as its context, the dashboards' component panels; '-' when it reports none
    assert all((t.labels["kind"], t.labels["context"]) == ("Temperature", "PowerSupply") for t in thresholds[1:])
    assert fan_limit.labels["context"] == "-", thresholds
    assert sum(s.name == "redfish_health" and s.labels["health"] == "Warning" for s in out) == 2
    crossed = sorted(s.value for s in out if s.name == "redfish_reading_crossed")
    assert crossed == [0, 0, 0], crossed  # the sensors under their 90, the fan over its 600
    fan["Reading"] = 500  # under its lower caution
    assert any(s.name == "redfish_reading_crossed" and s.labels["sensor"] == "Fan1" and s.value == 1
               for s in poller.exposition({"host": "h"}, found, 1.0))
    # a reading carries the SerialNumber of the part its RelatedItem names (a GPU's PCIeDevice); '-' without one
    found["/redfish/v1/Chassis/1/PCIeDevices/GPU1"] = {"SerialNumber": "SN1"}
    found["/redfish/v1/Chassis/1/Sensors/1"]["RelatedItem"] = [{"@odata.id": "/redfish/v1/Chassis/1/PCIeDevices/GPU1"}]
    serials = sorted(s.labels["serial_number"] for s in poller.exposition({"host": "h"}, found, 1.0)
                     if s.name == "redfish_reading")
    assert serials == ["-", "-", "SN1"], serials
    # and its PCIe Bus-Id, from the host's NetBox config context bus_ids, keyed by that serial number
    out = poller.exposition({"host": "h", "bus_ids": {"SN1": "00000000:98:00.0"}}, found, 1.0)
    assert sum((s.labels["serial_number"], s.labels["bus_id"]) == ("SN1", "00000000:98:00.0") for s in out
               if s.name == "redfish_reading") == 1, out
    # a PCIeDevice's link (PCIeInterface): its generation and lanes, the maximum as a label, the GPU's serial and bus
    found["/redfish/v1/Chassis/1/PCIeDevices/GPU1"] = {
        "@odata.type": "#PCIeDevice.v1_19_0.PCIeDevice", "Name": "GPU1Slot1", "SerialNumber": "SN1",
        "PCIeInterface": {"PCIeType": "Gen4", "MaxPCIeType": "Gen5", "LanesInUse": 16, "MaxLanes": 16}}
    out = poller.exposition({"host": "h", "bus_ids": {"SN1": "00000000:98:00.0"}}, found, 1.0)
    links = sorted((s for s in out if s.name.startswith("redfish_pcie_link_")), key=lambda s: s.name)
    assert [(s.name, s.value, s.labels["max"]) for s in links] == [("redfish_pcie_link_gen", 4, "Gen5"),
                                                                    ("redfish_pcie_link_lanes", 16, "16")] \
        and links[0].labels["bus_id"] == "00000000:98:00.0", links



# The firmware inventory's A/B bank, as the rollout's plan reads it: the lab BMC reports one image; a second, inactive
# one in the Manager's SoftwareImages is a bank, but not an empty slot (a Supermicro's Backup_BMC: "Not Present")
def test_firmware_info_ab_bank():
    import poller
    bmc = lambda found: next(s.labels["ab_bank"] for s in poller.exposition({"host": "h"}, found, 1.0)
                             if s.name == "redfish_firmware_info" and s.labels["component"] == BMC)
    found = lab()
    assert bmc(found) == "not reported: one image", bmc(found)
    found[f"{FW}b"] = {**found[FW], "@odata.id": f"{FW}b", "Version": "Not Present", "Active": False}
    found[MGR]["Links"]["SoftwareImages"].append({"@odata.id": f"{FW}b"})
    assert bmc(found) == "not reported: only empty slots", bmc(found)
    found[f"{FW}b"]["Version"] = RUNNING[:5]
    assert bmc(found) == f"yes: Inactive {RUNNING[:5]}", bmc(found)


# BMC events: a writable host gets one subscription to /events/<host>, the receiver's credentials in its HttpHeaders;
# run again it is kept, --remove deletes it; a host NetBox doesn't tag writable is never touched
def test_subscribe():
    subs = "/redfish/v1/EventService/Subscriptions"
    bmc = {rollout.ROOT: {"EventService": {"@odata.id": "/redfish/v1/EventService"}},
           "/redfish/v1/EventService": {"Subscriptions": {"@odata.id": subs}}, subs: {"Members": []}}
    sent = []

    def send(t, method, uri, **kw):  # the BMC: a POST adds a subscription, a DELETE removes it
        sent.append((method, uri, kw.get("json")))
        if method == "POST":
            new = f"{subs}/{len(sent)}"
            bmc[subs]["Members"].append({"@odata.id": new})
            bmc[new] = dict(kw["json"])
            return 201, {"Location": new}, {}
        bmc[subs]["Members"] = [m for m in bmc[subs]["Members"] if m["@odata.id"] != uri]
        return 204, {}, {}
    dest, auth = "http://172.19.0.1:8088/events/127.1.0.1", {"Authorization": "Basic eA=="}
    with patch.object(rollout, "call", lambda t, u: copy.deepcopy(bmc.get(u, {"error": "404"}))), \
         patch.object(rollout, "send", send):
        assert rollout.subscription(None, dest, auth) == ("created", f"{subs}/1"), sent
        assert sent[0][2] == {"Destination": dest, "Protocol": "Redfish", "EventFormatType": "Event",
                              "Context": "127.1.0.1", "HttpHeaders": [auth]}, sent
        assert rollout.subscription(None, dest, auth) == ("kept", f"{subs}/1") and len(sent) == 1, sent
        assert rollout.subscription(None, dest, auth, remove=True) == ("removed 1 of 1", f"{subs}/1")
        assert bmc[subs]["Members"] == [], bmc[subs]
    touched = []
    servers = [{"host": "127.1.0.1", "writable": True}, {"host": "10.0.0.9", "writable": False}]
    with patch.dict(os.environ, {"EVENT_PASSWORD": "p"}), patch.object(rollout, "load_servers", lambda: servers), \
         patch.object(rollout, "tunnel", lambda s: s), patch.object(rollout, "session", lambda t: contextlib.nullcontext()), \
         patch.object(rollout, "subscription", lambda t, d, h, r: touched.append((t["host"], d)) or ("created", "-")):
        rows = rollout.subscribe("http://172.19.0.1:8088/")
    assert touched == [("127.1.0.1", dest)], touched
    assert rows == [("127.1.0.1", "created", "-"), ("10.0.0.9", "skipped: not tagged writable", "-")], rows
    # the rollout worker's activity, without the receiver's credentials: failed, not tried again
    with patch.dict(os.environ, {"EVENT_PASSWORD": ""}):
        try:
            activities.subscribe_hosts("http://172.19.0.1:8088", False)
            raise AssertionError("subscribed without the receiver's credentials")
        except activities.ApplicationError as e:
            assert e.non_retryable, e


# The oem view's discovery: an Oem property and an Oem action of a standard resource, every property of a job only an
# Oem link leads to, a resource refused with 403; the update-related ones named so
def test_oem():
    import poller
    jobs = "/redfish/v1/Managers/1/Oem/Acme/Jobs"
    found = {poller.ROOT: {"Managers": {"@odata.id": "/redfish/v1/Managers"},
                           "UpdateService": {"@odata.id": "/redfish/v1/UpdateService"}},
             "/redfish/v1/Managers": {"Members": [{"@odata.id": "/redfish/v1/Managers/1"}]},
             "/redfish/v1/Managers/1": {"@odata.type": "#Manager.v1_19_0.Manager",
                                        "Oem": {"Acme": {"FanMode": "Full", "Jobs": {"@odata.id": jobs}}}},
             jobs: {"@odata.type": "#AcmeJobCollection.AcmeJobCollection", "Members": [{"@odata.id": f"{jobs}/7"}]},
             f"{jobs}/7": {"@odata.type": "#AcmeJob.v1_0_0.AcmeJob", "JobState": "Scheduled"},
             "/redfish/v1/UpdateService": {"@odata.type": "#UpdateService.v1_11_1.UpdateService", "Actions": {
                 "Oem": {"#AcmeUpdateService.Install": {"target": "/redfish/v1/UpdateService/Actions/Install"}}}},
             "/redfish/v1/Chassis/1/Drives/3": {"error": "HTTPError: 403 Client Error: Forbidden"}}
    assert poller.oem_only(found) == {jobs, f"{jobs}/7", "/redfish/v1/Chassis/1/Drives/3"}, poller.oem_only(found)
    got = {k: (v, poller.update_hint(k)) for k, v in poller.extensions(found).items()}
    assert got == {("Acme", "Manager", "FanMode"): ("Full", ""),
                   ("AcmeJob", "(Oem resource)", "JobState"): ("Scheduled", "job"),
                   ("#AcmeUpdateService.Install", "UpdateService", "Actions/target"):
                       ("/redfish/v1/UpdateService/Actions/Install", "update"),
                   ("(refused)", "/redfish/v1/Chassis/[]/Drives/[]", "-"):
                       ("HTTPError: 403 Client Error: Forbidden", "")}, got


# The network: every EthernetInterface and a NetworkAdapter's Ports, their LinkStatus and speed in Mbit/s; not the
# Manager's USB ports
def test_network():
    import poller
    port = lambda status, gbps: {"@odata.type": "#Port.v1_8_0.Port", "LinkStatus": status, "CurrentSpeedGbps": gbps,
                                 "Ethernet": {"AssociatedMACAddresses": ["6C:FE:54:9C:AD:D0"]}}
    found = {poller.ROOT: {},
             "/redfish/v1/Managers/1/EthernetInterfaces/eth0": {
                 "@odata.type": "#EthernetInterface.v1_9_0.EthernetInterface", "LinkStatus": "LinkUp",
                 "SpeedMbps": 1000, "MACAddress": "52:54:00:12:34:56", "IPv4Addresses": [{"Address": "10.0.2.15"}]},
             "/redfish/v1/Chassis/1/NetworkAdapters/1/Ports/1": port("LinkDown", 25),
             "/redfish/v1/Managers/1/USBPorts/usb0": port(None, None)}
    out = [s for s in poller.exposition({"host": "h"}, found, 1.0) if s.name.startswith("redfish_network")]
    assert len(out) == 4 and not any("USBPorts" in s.labels["resource"] for s in out), out
    assert any(s.name == "redfish_network_link" and s.labels["ipv4"] == "10.0.2.15" and s.value == 4 for s in out), out
    assert any(s.name == "redfish_network_link" and s.labels["mac"] == "6C:FE:54:9C:AD:D0" and s.value == 1
               for s in out), out
    assert sorted(s.value for s in out if s.name == "redfish_network_speed_mbps") == [1000, 25000], out


# The exporter's log passes on a fake BMC and Loki: an SEL listed oldest first, one page; a log listed newest first,
# two entries a page (iDRAC); one listed by link only (iLO 4); one whose BMC clock runs 5 hours ahead; the Journal. A
# first read sends the last days only, a later one only what is new; a clock 5 hours off is corrected, one at 1970 gets
# the read time; a log cleared between two reads gives a gap line; a Loki down sends it all again next pass, its 400
# counts as refused; a restart goes on from the state file, or without one from what Loki has: nothing goes again, not
# even what got the read time
def test_bmc_logs():
    from datetime import datetime, timedelta, timezone
    now, base = datetime.now(timezone.utc), "/redfish/v1/Managers/1/LogServices"
    ago = lambda **d: (now - timedelta(**d)).isoformat(timespec="seconds")
    entry = lambda log, n, created, severity="OK": {"@odata.id": f"{base}/{log}/Entries/{n}", "Created": created,
                                                    "Severity": severity, "Message": f"{log} {n}"}
    names = ("SEL", "Journal", "Lc", "IEL", "Ahead")
    bmc = {base: {"Members": [{"@odata.id": f"{base}/{x}"} for x in names]},
           **{f"{base}/{x}": {"Id": x, "Name": f"{x} log", "Entries": {"@odata.id": f"{base}/{x}/Entries"}}
              for x in names},
           f"{base}/IEL/Entries": {"Members": [{"@odata.id": f"{base}/IEL/Entries/{n}"} for n in (1, 2)]},
           f"{base}/IEL/Entries/1": entry("IEL", 1, ago(hours=3), "Warning"),
           # its clock: a time zone wrong by 5 hours, an entry made an hour ago by it
           f"{base}/Ahead/Entries": {"Members": [entry("Ahead", 1, ago(hours=1 - 5))]}}
    bmc[f"{base}/SEL"]["MaxNumberOfRecords"] = 4096
    bmc[f"{base}/Ahead"]["DateTime"] = ago(hours=-5)

    def logs(sel, lc):  # the SEL as one page; Lc newest first, two a page, each page linking the next
        bmc[f"{base}/SEL/Entries"] = {"Members": sel, "Members@odata.count": len(sel)}
        for i in range(0, len(lc), 2):
            more = {"Members@odata.nextLink": f"{base}/Lc/Entries?$skip={i + 2}"} if i + 2 < len(lc) else {}
            bmc[f"{base}/Lc/Entries" + (f"?$skip={i}" if i else "")] = {"Members": lc[i:i + 2], **more}
    lc = [entry("Lc", n, ago(hours=9 - n) if n > 4 else ago(days=45 - n)) for n in range(8, 0, -1)]
    fetched, pushed, held, loki = [], [], [], {"answer": (204, "")}

    class Answer:
        def __init__(self, status=204, text="", body=None):
            self.status_code, self.text, self.ok, self.body = status, text, status < 300, body

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return self.body

    def post(url, json, timeout):  # Loki takes the lines it is sent, held for its queries
        if loki["answer"] is None:
            raise rollout.requests.ConnectionError("Connection refused")
        pushed.append(json)
        held.extend((s["stream"], v) for s in json["streams"] for v in s["values"])
        return Answer(*loki["answer"])

    def get(url, timeout, params):  # one host's log, as in_loki asks
        log = params["query"].split('log="')[1].split('"')[0]
        return Answer(body={"data": {"result": [{"stream": s, "values": [v]} for s, v in held
                                                if s["log"] == log and int(v[0]) >= params["start"]]}})
    state = {"logs": {}, "refused": 0}
    # a crawl that stopped before the manager (iDRAC, at its deadline): the pass reads it itself
    found = {poller.ROOT: {"Managers": {"@odata.id": "/redfish/v1/Managers"}},
             "/redfish/v1/Managers": {"Members": [{"@odata.id": "/redfish/v1/Managers/1"}]}}
    bmc["/redfish/v1/Managers/1"] = {"@odata.type": "#Manager.v1_19_0.Manager", "LogServices": {"@odata.id": base}}

    def run():  # one pass: its samples, and what went to Loki as {message: (log, severity, timestamp)}
        fetched.clear(), pushed.clear()
        with (patch.object(poller, "call", lambda t, uri: fetched.append(uri) or copy.deepcopy(bmc.get(
                uri, {"error": "404 Not Found"}))),
              patch.object(poller.requests, "post", post), patch.object(poller.requests, "get", get)):
            samples = poller.read_logs({"host": "h"}, (None, "https://h", {}), found, state, "http://loki")
        return samples, {json.loads(line)["Message"]: (s["stream"]["log"].rsplit("/", 1)[1], s["stream"]["severity"],
                                                       int(t)) for b in pushed for s in b["streams"]
                         for t, line in s["values"]}
    stamp = lambda e, hours=0: poller.nanoseconds(datetime.fromisoformat(e["Created"]) - timedelta(hours=hours))
    sel = [entry("SEL", 1, ago(days=40)), entry("SEL", 2, ago(days=1), "Critical"), entry("SEL", 3, None)]
    logs(sel, lc)
    samples, sent = run()
    # the last 29 days, each at its Created on our clock; not 40 days back, nor an entry of no time. The Journal isn't
    # read, and Lc only up to its first page with nothing that recent
    assert sent == {"SEL 2": ("SEL", "Critical", stamp(sel[1])), "IEL 1": ("IEL", "Warning", stamp(
        bmc[f"{base}/IEL/Entries/1"])), "Ahead 1": ("Ahead", "OK", stamp(bmc[f"{base}/Ahead/Entries"]["Members"][0], 5)),
        **{e["Message"]: ("Lc", "OK", stamp(e)) for e in lc[:4]}}, sent
    assert f"{base}/Journal/Entries" not in fetched and f"{base}/Lc/Entries?$skip=6" not in fetched, fetched
    assert poller.sample("redfish_log_entries", 3, host="h", log=f"{base}/SEL", name="SEL log") in samples, samples
    assert poller.sample("redfish_log_max_entries", 4096, host="h", log=f"{base}/SEL", name="SEL log") in samples
    skew = [s.value for s in samples if s.name == "redfish_bmc_clock_skew_seconds" and s.labels == {"host": "h"}]
    assert len(skew) == 1 and abs(skew[0] - 18000) <= 1, samples  # 5 hours, to the second its clock is read at
    # what is new only: an IEL entry read once isn't read again, nor Lc past the page of the entries it knows; a clock
    # at 1970 gets the read time. The IEL entry that didn't answer is read now, still a first read: 40 days old, it's
    # history, not news
    sel += [entry("SEL", 4, ago(minutes=1), "Warning"), entry("SEL", 5, "1970-01-01T00:00:00Z")]
    bmc[f"{base}/IEL/Entries/2"] = entry("IEL", 2, ago(days=40))
    lc.insert(0, entry("Lc", 9, ago(seconds=30)))
    logs(sel, lc)
    samples, sent = run()
    assert set(sent) == {"SEL 4", "SEL 5", "Lc 9"} and sent["SEL 4"][2] == stamp(sel[3]), sent
    assert sent["SEL 5"][2] >= poller.nanoseconds(now), sent
    assert f"{base}/IEL/Entries/1" not in fetched and f"{base}/Lc/Entries?$skip=4" not in fetched, fetched
    assert f"{base}/IEL/Entries/2" in fetched and not state["logs"][f"{base}/IEL"]["first"], state["logs"]
    # the SEL cleared between two reads, its Ids taken again: a new entry, and a gap line
    logs([entry("SEL", 1, ago(seconds=20))], lc)
    samples, sent = run()
    assert sent.pop("SEL 1")[:2] == ("SEL", "OK") and len(sent) == 1, sent
    assert next(iter(sent)).startswith("Gap: none of the 5 entries") and [*sent.values()][0][:2] == ("SEL", "Warning")
    # Loki down: nothing counts as sent, the entry is pending, then sent next pass; its 400 counts as refused
    sel = [entry("SEL", 1, ago(seconds=20)), entry("SEL", 2, ago(seconds=10)), entry("SEL", 3, ago(seconds=5))]
    logs(sel, lc)
    loki["answer"] = None
    samples, sent = run()
    assert not sent and poller.sample("redfish_log_pending", 2, host="h") in samples, samples
    loki["answer"] = (400, "entry with timestamp ... ignored, reason: 'entry too far behind',\nuser 'fake', total "
                           "ignored: 1 out of 2 for stream: {host=\"h\"}\n")
    samples, sent = run()
    assert set(sent) == {"SEL 2", "SEL 3"} and poller.sample("redfish_log_refused", 1, host="h") in samples, \
        (sent, samples)
    loki["answer"] = (204, "")
    logs(sel + [entry("SEL", 4, "1970-01-01T00:00:00Z")], lc)
    assert set(run()[1]) == {"SEL 4"}
    # a restart from the state file: where the reads were, Loki not asked
    with tempfile.TemporaryDirectory() as folder:
        poller.save_log_state(folder, "h", state["logs"])
        assert poller.load_log_state(folder, "h") == state["logs"], state["logs"]
        state = {"logs": poller.load_log_state(folder, "h"), "refused": 0}
    with patch.object(poller, "in_loki", lambda *a: 1 / 0):
        samples, sent = run()
    assert sent == {} and f"{base}/IEL/Entries/1" not in fetched, (sent, fetched)
    # without one: each log's first read starts from what Loki has, so nothing goes again, not even the entry that got
    # the read time, which Loki couldn't have dropped as the same line at the same time
    state = {"logs": {}, "refused": 0}
    samples, sent = run()
    assert sent == {} and f"{base}/IEL/Entries/1" not in fetched, (sent, fetched)
    # a JobService's Log (JobService v1_1_0): read as the managers' logs are
    jobs = "/redfish/v1/JobService/Log"
    found[poller.ROOT]["JobService"] = {"@odata.id": "/redfish/v1/JobService"}
    bmc["/redfish/v1/JobService"] = {"@odata.type": "#JobService.v1_1_0.JobService", "Log": {"@odata.id": jobs}}
    bmc[jobs] = {"Id": "Log", "Name": "Job log", "Entries": {"@odata.id": f"{jobs}/Entries"}}
    job = {**entry("Job", 1, ago(minutes=2), "Warning"), "@odata.id": f"{jobs}/Entries/1"}
    bmc[f"{jobs}/Entries"] = {"Members": [job]}
    assert run()[1] == {"Job 1": ("Log", "Warning", stamp(job))}

if __name__ == "__main__":
    failed = 0
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            try:
                skipped = test()  # a test that can't run returns why
                print(f"skip  {name}: {skipped}" if skipped else f"ok    {name}")
            except Exception as e:
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    raise SystemExit(f"{failed} failed" if failed else 0)
