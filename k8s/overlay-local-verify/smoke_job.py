"""Submit one job through the Submit API and wait until it succeeds.

Runs inside the submit-client Pod (docs/testing.md section 3).
"""

import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

API = "http://submit-api.cjob-system.svc.cluster.local:8080/v1/jobs"
TOKEN_PATH = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
TIMEOUT_SEC = 90
MARKER = "cjob-local-verify-ok"


def call(url, payload=None):
    request = urllib.request.Request(
        url,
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
        sys.exit(f"{request.get_method()} {url}: {e.code} {e.read().decode()}")


def main():
    job_id = call(
        API,
        {
            "command": f"echo {MARKER}",
            "fallback_image": os.environ["CJOB_IMAGE"],
            "cwd": "/home/jovyan",
            "resources": {"cpu": "100m", "memory": "64Mi"},
            "time_limit_seconds": 300,
        },
    )["job_id"]
    print(f"submitted job {job_id}")

    deadline = time.monotonic() + TIMEOUT_SEC
    status = None
    while True:
        job = call(f"{API}/{job_id}")
        if job["status"] != status:
            status = job["status"]
            print(f"job {job_id}: {status}", flush=True)
        if status == "SUCCEEDED":
            break
        if status in ("FAILED", "CANCELLED") or time.monotonic() > deadline:
            sys.exit(f"job {job_id} did not succeed: {json.dumps(job, ensure_ascii=False)}")
        time.sleep(3)

    log = pathlib.Path(job["log_dir"], "stdout.log").read_text()
    if log.strip() != MARKER:
        sys.exit(f"unexpected job log: {log!r}")
    print(f"job {job_id}: log is on the PVC")


main()
