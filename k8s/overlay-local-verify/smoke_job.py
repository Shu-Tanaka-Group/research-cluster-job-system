"""Submit jobs through the Submit API and check their results and resource usage.

Runs inside the submit-client Pod (docs/testing.md section 3).
"""

import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

API = "http://submit-api.cjob-system.svc.cluster.local:8080/v1"
TOKEN_PATH = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
TIMEOUT_SEC = 90
MARKER = "cjob-local-verify-ok"
IMAGE_WITHOUT_BASH = "busybox:1.37.0"

CPU_MILLICORES = 100
MEMORY_MIB = 64
TIME_LIMIT_SEC = 300

# How often to run the failing job until the Watcher misses its RUNNING state
FALLBACK_ATTEMPTS = 3


def call(path, payload=None):
    request = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Authorization": f"Bearer {TOKEN_PATH.read_text()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        sys.exit(f"{request.get_method()} {path}: {e.code} {e.read().decode()}")


def get_usage():
    """Return the total (CPU millicore-seconds, memory MiB-seconds)."""
    usage = call("/usage")
    return usage["total_cpu_millicores_seconds"], usage["total_memory_mib_seconds"]


def wait_until_finished(job_id):
    deadline = time.monotonic() + TIMEOUT_SEC
    status = None
    while True:
        job = call(f"/jobs/{job_id}")
        if job["status"] != status:
            status = job["status"]
            print(f"job {job_id}: {status}", flush=True)
        if status in ("SUCCEEDED", "FAILED", "CANCELLED"):
            return job
        if time.monotonic() > deadline:
            sys.exit(f"job {job_id} did not finish: {json.dumps(job, ensure_ascii=False)}")
        time.sleep(3)


def run(name, command, *, expect, charged_pods, path="/jobs", **fields):
    """Run a job and check its final status and the usage it adds.

    charged_pods is the number of Pods whose usage must be added.
    """
    before = get_usage()
    job_id = call(
        path,
        {
            "command": command,
            "fallback_image": os.environ["CJOB_IMAGE"],
            "cwd": "/home/jovyan",
            "resources": {"cpu": f"{CPU_MILLICORES}m", "memory": f"{MEMORY_MIB}Mi"},
            "time_limit_seconds": TIME_LIMIT_SEC,
            **fields,
        },
    )["job_id"]
    print(f"submitted job {job_id} ({name})", flush=True)

    job = wait_until_finished(job_id)
    if job["status"] != expect:
        sys.exit(f"job {job_id} is not {expect}: {json.dumps(job, ensure_ascii=False)}")

    # The Watcher records the usage no later than the final status, in the same
    # transaction, so there is no need to wait for it. Compare the difference,
    # because earlier checks on the same cluster have added usage too.
    added = tuple(a - b for a, b in zip(get_usage(), before))
    expected = tuple(
        TIME_LIMIT_SEC * amount * charged_pods for amount in (CPU_MILLICORES, MEMORY_MIB)
    )
    if added != expected:
        sys.exit(f"job {job_id} added the usage {added}, expected {expected} (CPU, memory)")
    print(f"job {job_id}: added the usage {added}", flush=True)
    return job


def check_succeeding_job():
    job = run("succeeds", f"echo {MARKER}", expect="SUCCEEDED", charged_pods=1)
    log = pathlib.Path(job["log_dir"], "stdout.log").read_text()
    if log.strip() != MARKER:
        sys.exit(f"unexpected job log: {log!r}")
    print(f"job {job['job_id']}: log is on the PVC")


def check_failing_job():
    # If the Watcher observes RUNNING, it adds the usage at that point and does
    # not examine the Pod when the job fails. Retry until it does.
    for _ in range(FALLBACK_ATTEMPTS):
        job = run("fails", "exit 1", expect="FAILED", charged_pods=1)
        if job["started_at"] is None:
            print(f"job {job['job_id']}: the usage was added on completion")
            return
        print(f"job {job['job_id']}: the usage was added on RUNNING")
    sys.exit(f"RUNNING was observed in all {FALLBACK_ATTEMPTS} attempts")


def check_unstarted_job():
    run(
        "cannot start",
        "true",
        expect="FAILED",
        charged_pods=0,
        image=IMAGE_WITHOUT_BASH,
    )


def check_sweep():
    # Only index 0 fails. completions differs from parallelism, because only the
    # latter multiplies the usage.
    job = run(
        "sweep with a failing task",
        '[ "$CJOB_INDEX" -ne 0 ]',
        expect="FAILED",
        charged_pods=2,
        path="/sweep",
        completions=3,
        parallelism=2,
    )
    progress = (job["succeeded_count"], job["failed_count"], job["failed_indexes"])
    if progress != (2, 1, "0"):
        sys.exit(f"unexpected sweep progress: {json.dumps(job, ensure_ascii=False)}")
    print(f"job {job['job_id']}: the sweep progress is correct")


check_succeeding_job()
check_failing_job()
check_unstarted_job()
check_sweep()
