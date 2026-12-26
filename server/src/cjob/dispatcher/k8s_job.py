import json
import logging
import math

from kubernetes import client as k8s_client
from kubernetes.client.rest import ApiException

from cjob.config import Settings
from cjob.models import Job
from cjob.resource_utils import parse_cpu_millicores

logger = logging.getLogger(__name__)

TEMPORARY_STATUS_CODES = {429, 500, 503}


class TemporaryK8sError(Exception):
    """Retryable K8s API error (429 / 500 / 503 etc.)."""


class PermanentK8sError(Exception):
    """Permanent K8s API error (RBAC, validation, etc.)."""


class QuotaExceededError(Exception):
    """K8s ResourceQuota admission rejection.

    Raised when create_namespaced_job receives a 403 whose body message
    contains "exceeded quota". Distinguished from PermanentK8sError so
    dispatch_one can defer the job back to QUEUED without consuming the
    retry budget (see docs/architecture/dispatcher.md §2.5).
    """


def _extract_k8s_error_message(e: ApiException) -> str:
    """Extract the K8s API Status message from an ApiException body.

    Falls back to ``e.reason`` if the body is missing or not valid JSON.
    """
    if e.body:
        try:
            parsed = json.loads(e.body)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            message = parsed.get("message")
            if message:
                return message
    return e.reason or ""


VALID_TAINT_EFFECTS = {"NoSchedule", "PreferNoSchedule", "NoExecute"}


def _parse_taint(taint_str: str) -> k8s_client.V1Toleration | None:
    """Parse a taint string (key=value:effect) into a V1Toleration.

    Returns None if taint_str is empty.
    Raises ValueError if the format is invalid.
    """
    if not taint_str:
        return None

    if ":" not in taint_str:
        raise ValueError(
            f"Invalid taint format '{taint_str}': expected 'key=value:effect'"
        )

    kv_part, effect = taint_str.rsplit(":", 1)
    if effect not in VALID_TAINT_EFFECTS:
        raise ValueError(
            f"Invalid taint effect '{effect}': must be one of {VALID_TAINT_EFFECTS}"
        )

    if "=" not in kv_part:
        raise ValueError(
            f"Invalid taint format '{taint_str}': expected 'key=value:effect'"
        )

    key, value = kv_part.split("=", 1)
    if not key:
        raise ValueError(f"Invalid taint format '{taint_str}': key must not be empty")

    return k8s_client.V1Toleration(
        key=key,
        operator="Equal",
        value=value,
        effect=effect,
    )


def _build_resource_requirements(job, settings: Settings) -> k8s_client.V1ResourceRequirements:
    requests = {"cpu": job.cpu, "memory": job.memory}
    cpu_limit = job.cpu
    if settings.CPU_LIMIT_BUFFER_MULTIPLIER > 1.0:
        buffered = int(math.ceil(
            parse_cpu_millicores(job.cpu) * settings.CPU_LIMIT_BUFFER_MULTIPLIER
        ))
        cpu_limit = f"{buffered}m"
    limits = {"cpu": cpu_limit, "memory": job.memory}
    if job.gpu > 0:
        flavor_def = settings.get_flavor_definition(job.flavor)
        gpu_resource = flavor_def.gpu_resource_name if flavor_def else "nvidia.com/gpu"
        gpu_str = str(job.gpu)
        requests[gpu_resource] = gpu_str
        limits[gpu_resource] = gpu_str
    return k8s_client.V1ResourceRequirements(requests=requests, limits=limits)


def build_k8s_job(job: Job, settings: Settings) -> k8s_client.V1Job:
    """Build a K8s Job manifest from a DB job row."""
    username = job.user
    k8s_job_name = f"cjob-{username}-{job.job_id}"
    log_dir = job.log_dir
    is_sweep = job.completions is not None

    # Build tee-wrapped command
    user_command = job.command
    if is_sweep:
        wrapped_command = (
            f'export CJOB_INDEX=$JOB_COMPLETION_INDEX\n'
            f'LOG_DIR={log_dir}/$CJOB_INDEX\n'
            f'mkdir -p "$LOG_DIR"\n'
            f'exec > >(tee "$LOG_DIR/stdout.log") '
            f'2> >(tee "$LOG_DIR/stderr.log" >&2)\n'
            f'{user_command}\n'
            f'EXIT_CODE=$?\n'
            f'exec >&- 2>&-\n'
            f'wait\n'
            f'exit $EXIT_CODE'
        )
    else:
        wrapped_command = (
            f'LOG_DIR={log_dir}\n'
            f'mkdir -p "$LOG_DIR"\n'
            f'exec > >(tee "$LOG_DIR/stdout.log") '
            f'2> >(tee "$LOG_DIR/stderr.log" >&2)\n'
            f'{user_command}\n'
            f'EXIT_CODE=$?\n'
            f'exec >&- 2>&-\n'
            f'wait\n'
            f'exit $EXIT_CODE'
        )

    # Build env vars from job.env_json
    env_vars = [
        k8s_client.V1EnvVar(name="PYTHONUNBUFFERED", value="1"),
    ]
    env_data = job.env_json if isinstance(job.env_json, dict) else {}
    for key, value in env_data.items():
        env_vars.append(k8s_client.V1EnvVar(name=key, value=str(value)))

    container = k8s_client.V1Container(
        name="worker",
        image=job.image,
        working_dir=job.cwd,
        command=["/bin/bash", "-lc"],
        args=[wrapped_command],
        env=env_vars,
        volume_mounts=[
            k8s_client.V1VolumeMount(
                name="workspace",
                mount_path=settings.WORKSPACE_MOUNT_PATH,
            )
        ],
        resources=_build_resource_requirements(job, settings),
    )

    toleration = _parse_taint(settings.JOB_NODE_TAINT)
    tolerations = [toleration] if toleration else None

    flavor_def = settings.get_flavor_definition(job.flavor)
    node_selector = None
    if flavor_def:
        key, value = flavor_def.label_selector.split("=", 1)
        node_selector = {key: value}

    pod_spec = k8s_client.V1PodSpec(
        restart_policy="Never",
        node_selector=node_selector,
        tolerations=tolerations,
        containers=[container],
        volumes=[
            k8s_client.V1Volume(
                name="workspace",
                persistent_volume_claim=k8s_client.V1PersistentVolumeClaimVolumeSource(
                    claim_name=username,
                ),
            )
        ],
    )

    # activeDeadlineSeconds は設定しない。K8s は .status.startTime (Kueue の
    # unsuspend 時点) から計測するため、admit 後にノードの空き待ちで Pod が
    # Pending のまま滞留した時間まで制限時間に算入されてしまう。制限時間は
    # Watcher が started_at 起点で強制する (watcher.md §3 ステップ 9)。
    job_spec_kwargs = {
        "ttl_seconds_after_finished": settings.TTL_SECONDS_AFTER_FINISHED,
        "template": k8s_client.V1PodTemplateSpec(spec=pod_spec),
    }
    if is_sweep:
        # backoff_limit は設定しない。backoff_limit_per_index と併用しても Job
        # 全体の失敗回数の上限として働き、0 では最初のタスクの失敗で残りの
        # タスクが打ち切られる (dispatcher.md §3.2)。
        job_spec_kwargs["completion_mode"] = "Indexed"
        job_spec_kwargs["completions"] = job.completions
        job_spec_kwargs["parallelism"] = job.parallelism
        job_spec_kwargs["backoff_limit_per_index"] = 0
    else:
        job_spec_kwargs["backoff_limit"] = 0

    return k8s_client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=k8s_client.V1ObjectMeta(
            name=k8s_job_name,
            namespace=job.namespace,
            labels={
                "kueue.x-k8s.io/queue-name": settings.KUEUE_LOCAL_QUEUE_NAME,
                "cjob.io/job-id": str(job.job_id),
                "cjob.io/namespace": job.namespace,
            },
        ),
        spec=k8s_client.V1JobSpec(**job_spec_kwargs),
    )


def create_k8s_job(job_manifest: k8s_client.V1Job) -> str:
    """Create a K8s Job. Returns k8s_job_name.

    Raises TemporaryK8sError or PermanentK8sError.
    """
    batch_v1 = k8s_client.BatchV1Api()
    namespace = job_manifest.metadata.namespace
    name = job_manifest.metadata.name

    try:
        batch_v1.create_namespaced_job(namespace=namespace, body=job_manifest)
        logger.info("Created K8s Job %s in %s", name, namespace)
        return name
    except ApiException as e:
        message = _extract_k8s_error_message(e)
        detail = f"{e.status}: {message}" if message else f"{e.status}: {e.reason}"
        if e.status == 403 and "exceeded quota" in message.lower():
            raise QuotaExceededError(
                f"ResourceQuota exceeded for K8s Job {name}: {message}"
            )
        if e.status in TEMPORARY_STATUS_CODES:
            raise TemporaryK8sError(f"K8s API temporary error {detail}")
        raise PermanentK8sError(f"K8s API permanent error {detail}")
