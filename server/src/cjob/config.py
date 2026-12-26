import json
import logging
from functools import cached_property, lru_cache

from pydantic import BaseModel, ConfigDict
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


class FlavorDefinition(BaseModel):
    # Unknown fields are rejected so that a typo in an optional field
    # (e.g. "gpu_resouce_name") fails at startup instead of being silently
    # dropped. See docs/architecture/resources.md.
    model_config = ConfigDict(extra="forbid")

    name: str
    label_selector: str
    gpu_resource_name: str | None = None
    # Default container image for jobs on this flavor. When unset, the job
    # falls back to the submitting pod's image. See docs/architecture/api.md
    # section 2.2 for the full resolution order.
    image: str | None = None


class Settings(BaseSettings):
    # PostgreSQL
    POSTGRES_HOST: str = "postgres.cjob-system.svc.cluster.local"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "cjob"
    POSTGRES_USER: str = "cjob"
    POSTGRES_PASSWORD: str = ""

    # Dispatcher
    DISPATCH_BUDGET_PER_NAMESPACE: int = 32
    DISPATCH_BATCH_SIZE: int = 50
    DISPATCH_FETCH_MULTIPLIER: int = 10            # SQL over-fetch factor; filters cap to BATCH_SIZE
    DISPATCH_BUDGET_CHECK_INTERVAL_SEC: int = 10
    DISPATCH_ROUND_SIZE: int = 1                   # jobs per namespace per round-robin round
    DISPATCH_RETRY_INTERVAL_SEC: int = 30
    DISPATCH_MAX_RETRIES: int = 5

    # Dispatcher - Gap Filling
    GAP_FILLING_ENABLED: bool = True
    GAP_FILLING_STALL_THRESHOLD_SEC: int = 300  # 5 minutes

    # Dispatcher - per-node bin-packing precheck
    NODE_BIN_PACKING_ENABLED: bool = True

    # Dispatcher - Fair Sharing
    FAIR_SHARE_WINDOW_DAYS: int = 7
    USAGE_RETENTION_DAYS: int = 7

    # ResourceFlavor
    RESOURCE_FLAVORS: str = '[{"name": "cpu", "label_selector": "cjob.io/flavor=cpu"}]'
    DEFAULT_FLAVOR: str = "cpu"
    NODE_RESOURCE_SYNC_INTERVAL_SEC: int = 300     # 5 minutes

    # Watcher - K8s API pagination (watcher.md §5.5)
    WATCHER_K8S_LIST_PAGE_SIZE: int = 500
    # Grace period before Step 8 marks a DISPATCHED job as FAILED for
    # missing K8s Job. Must be >= 2x DISPATCH_BUDGET_CHECK_INTERVAL_SEC so
    # that a Job created mid-cycle is always visible in the next list call.
    WATCHER_DISPATCH_GRACE_SEC: int = 30
    # DISPATCHED stall guard (watcher.md §3 Step 10). Jobs that stay
    # DISPATCHED longer than this without reaching RUNNING are treated as
    # unschedulable: their K8s Job is deleted and they are requeued with an
    # exponential backoff capped at WATCHER_DISPATCH_BACKOFF_MAX_SEC.
    # Must be well above GAP_FILLING_STALL_THRESHOLD_SEC so gap filling gets
    # a chance to rescue the job before the guard fires.
    WATCHER_DISPATCH_TIMEOUT_SEC: int = 1800        # 30 minutes
    WATCHER_DISPATCH_BACKOFF_MAX_SEC: int = 7200    # 2 hours
    # Image pull failure detection (watcher.md §3 Step 11). Measured from when
    # the Pod was placed on a node. 0 or less disables it, except for
    # InvalidImageName.
    WATCHER_IMAGE_PULL_TIMEOUT_SEC: int = 600       # 10 minutes

    # Submit API
    MAX_QUEUED_JOBS_PER_NAMESPACE: int = 500
    MAX_SWEEP_COMPLETIONS: int = 1000
    DEFAULT_TIME_LIMIT_SECONDS: int = 86400   # 24 hours
    MAX_TIME_LIMIT_SECONDS: int = 604800      # 7 days

    # CLI binary distribution
    CLI_BINARY_DIR: str = "/cli-binary"

    # K8s Job
    TTL_SECONDS_AFTER_FINISHED: int = 300
    CPU_LIMIT_BUFFER_MULTIPLIER: float = 1.0

    # Kueue
    KUEUE_LOCAL_QUEUE_NAME: str = "default"
    CLUSTER_QUEUE_NAME: str = "cjob-cluster-queue"

    # ResourceQuota
    RESOURCE_QUOTA_NAME: str = "computing-quota"
    RESOURCE_QUOTA_SYNC_INTERVAL_SEC: int = 10

    # Node Taint
    JOB_NODE_TAINT: str = "role=computing:NoSchedule"

    # Namespace
    USER_NAMESPACE_LABEL: str = "cjob.io/user-namespace=true"

    # Paths
    WORKSPACE_MOUNT_PATH: str = "/home/jovyan"
    LOG_BASE_DIR: str = "/home/jovyan/.cjob/logs"

    # Metrics
    WATCHER_METRICS_PORT: int = 9090
    DISPATCHER_METRICS_PORT: int = 9090

    # Logging
    LOG_LEVEL: str = "INFO"

    @cached_property
    def flavors(self) -> list[FlavorDefinition]:
        return [FlavorDefinition(**item) for item in json.loads(self.RESOURCE_FLAVORS)]

    def get_flavor_definition(self, name: str) -> FlavorDefinition | None:
        for f in self.flavors:
            if f.name == name:
                return f
        return None

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+psycopg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )


# Keys each component's Deployment injects from the cjob-config ConfigMap with
# "optional: true". Keep in sync with k8s/base/*/deployment.yaml (checked by
# tests/test_deployment_config.py). RESOURCE_FLAVORS is absent because it is a
# required reference: without it the Pod does not start. See
# docs/deployment.md section 6.2.
SUBMIT_API_CONFIG_KEYS = (
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "DEFAULT_FLAVOR",
    "MAX_QUEUED_JOBS_PER_NAMESPACE",
    "MAX_SWEEP_COMPLETIONS",
    "FAIR_SHARE_WINDOW_DAYS",
    "LOG_BASE_DIR",
    "DEFAULT_TIME_LIMIT_SECONDS",
    "MAX_TIME_LIMIT_SECONDS",
)
DISPATCHER_CONFIG_KEYS = (
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "DISPATCH_BUDGET_PER_NAMESPACE",
    "DISPATCH_BATCH_SIZE",
    "DISPATCH_FETCH_MULTIPLIER",
    "DISPATCH_ROUND_SIZE",
    "DISPATCH_BUDGET_CHECK_INTERVAL_SEC",
    "DISPATCH_RETRY_INTERVAL_SEC",
    "DISPATCH_MAX_RETRIES",
    "GAP_FILLING_ENABLED",
    "GAP_FILLING_STALL_THRESHOLD_SEC",
    "NODE_BIN_PACKING_ENABLED",
    "FAIR_SHARE_WINDOW_DAYS",
    "RESOURCE_QUOTA_SYNC_INTERVAL_SEC",
    "USAGE_RETENTION_DAYS",
    "DEFAULT_FLAVOR",
    "KUEUE_LOCAL_QUEUE_NAME",
    "WORKSPACE_MOUNT_PATH",
    "LOG_BASE_DIR",
    "TTL_SECONDS_AFTER_FINISHED",
    "CPU_LIMIT_BUFFER_MULTIPLIER",
    "JOB_NODE_TAINT",
    "DISPATCHER_METRICS_PORT",
)
WATCHER_CONFIG_KEYS = (
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "DISPATCH_BUDGET_CHECK_INTERVAL_SEC",
    "DEFAULT_FLAVOR",
    "CLUSTER_QUEUE_NAME",
    "NODE_RESOURCE_SYNC_INTERVAL_SEC",
    "WATCHER_K8S_LIST_PAGE_SIZE",
    "WATCHER_DISPATCH_GRACE_SEC",
    "WATCHER_DISPATCH_TIMEOUT_SEC",
    "WATCHER_DISPATCH_BACKOFF_MAX_SEC",
    "WATCHER_IMAGE_PULL_TIMEOUT_SEC",
    "RESOURCE_QUOTA_NAME",
    "RESOURCE_QUOTA_SYNC_INTERVAL_SEC",
    "USER_NAMESPACE_LABEL",
    "WATCHER_METRICS_PORT",
)


def warn_missing_config_keys(settings: Settings, keys: tuple[str, ...]) -> None:
    """Warn about ConfigMap keys that were not injected and fell back to defaults."""
    missing = [key for key in keys if key not in settings.model_fields_set]
    if missing:
        logger.warning(
            "Config keys not set in ConfigMap, using code defaults: %s",
            ", ".join(f"{key}={getattr(settings, key)!r}" for key in missing),
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
