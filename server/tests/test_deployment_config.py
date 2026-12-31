"""Consistency between the code, the Deployments and the base ConfigMap.

See docs/deployment.md section 6.2.
"""

import importlib
import logging
import pathlib
import re
import subprocess
import sys

import pytest
import yaml

from cjob.config import (
    DISPATCHER_CONFIG_KEYS,
    SUBMIT_API_CONFIG_KEYS,
    WATCHER_CONFIG_KEYS,
    Settings,
    warn_missing_config_keys,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
K8S_BASE = REPO_ROOT / "k8s" / "base"

# Must not be optional: the code default has only the cpu flavor.
REQUIRED_KEYS = {"RESOURCE_FLAVORS"}

COMPONENTS = [
    ("submit-api", SUBMIT_API_CONFIG_KEYS),
    ("dispatcher", DISPATCHER_CONFIG_KEYS),
    ("watcher", WATCHER_CONFIG_KEYS),
]


def _container(component):
    manifest = (K8S_BASE / component / "deployment.yaml").read_text()
    deployment = next(
        doc for doc in yaml.safe_load_all(manifest) if doc["kind"] == "Deployment"
    )
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return container


def _env(component):
    return _container(component)["env"]


def _config_map_refs(component):
    """Map env var name -> configMapKeyRef."""
    return {
        env["name"]: env["valueFrom"]["configMapKeyRef"]
        for env in _env(component)
        if "configMapKeyRef" in env["valueFrom"]
    }


def _base_config_map():
    return yaml.safe_load((K8S_BASE / "configmap-cjob-config.yaml").read_text())["data"]


@pytest.mark.parametrize("component, keys", COMPONENTS)
class TestDeploymentEnv:
    def test_key_list_matches_deployment(self, component, keys):
        assert len(keys) == len(set(keys))
        assert set(keys) == set(_config_map_refs(component)) - REQUIRED_KEYS

    def test_env_name_equals_config_map_key(self, component, keys):
        for name, ref in _config_map_refs(component).items():
            assert (ref["name"], ref["key"]) == ("cjob-config", name)

    def test_only_required_keys_are_not_optional(self, component, keys):
        required = {
            name
            for name, ref in _config_map_refs(component).items()
            if not ref.get("optional", False)
        }
        assert required == REQUIRED_KEYS

    def test_secret_refs_are_not_optional(self, component, keys):
        refs = [
            env["valueFrom"]["secretKeyRef"]
            for env in _env(component)
            if "secretKeyRef" in env["valueFrom"]
        ]
        assert {ref["key"] for ref in refs} == {"POSTGRES_USER", "POSTGRES_PASSWORD"}
        assert not any(ref.get("optional", False) for ref in refs)

    def test_injected_keys_exist_in_base_config_map(self, component, keys):
        assert set(_config_map_refs(component)) <= set(_base_config_map())


def test_code_defaults_match_base_config_map():
    data = {
        key: value
        for key, value in _base_config_map().items()
        if key in Settings.model_fields and key not in REQUIRED_KEYS
    }
    parsed = Settings(**data)
    assert {key: getattr(parsed, key) for key in data} == {
        key: Settings.model_fields[key].default for key in data
    }


def _liveness_probe(component):
    """Return (probe, file path, staleness threshold in seconds)."""
    probe = _container(component)["livenessProbe"]
    match = re.search(r"stat -c %Y (\S+)\) \)\) -lt (\d+)", probe["exec"]["command"][-1])
    assert match is not None
    return probe, match[1], int(match[2])


@pytest.mark.parametrize("component", ["dispatcher", "watcher"])
class TestLivenessProbe:
    def test_probe_checks_the_file_the_main_loop_touches(self, component):
        main = importlib.import_module(f"cjob.{component}.main")
        _, path, _ = _liveness_probe(component)
        assert path == str(main.LIVENESS_PATH)

    def test_loop_interval_is_well_below_the_threshold(self, component):
        _, _, threshold = _liveness_probe(component)
        interval = int(_base_config_map()["DISPATCH_BUDGET_CHECK_INTERVAL_SEC"])
        assert interval * 2 <= threshold


def test_watcher_restarts_within_job_ttl():
    # docs/architecture/watcher.md section 3
    pod_restart_max = 120
    probe, _, threshold = _liveness_probe("watcher")
    detection_max = threshold + probe["periodSeconds"] * probe["failureThreshold"]
    ttl = int(_base_config_map()["TTL_SECONDS_AFTER_FINISHED"])
    assert ttl > detection_max + pod_restart_max


def _verify_script_constant(name):
    """Read a constant of scripts/verify-local-cluster.sh (docs/testing.md section 3)."""
    script = (REPO_ROOT / "scripts" / "verify-local-cluster.sh").read_text()
    (value,) = re.findall(rf'^{name}="?([^"\n]+)"?$', script, re.MULTILINE)
    return value


class TestLocalClusterScript:
    def test_kueue_version_matches_the_docs(self):
        docs = "".join(
            (REPO_ROOT / "docs" / path).read_text()
            for path in ("deployment.md", "architecture/monitoring.md")
        )
        documented = set(re.findall(r"kueue/releases/download/([^/]+)/", docs))
        assert documented == {_verify_script_constant("KUEUE_VERSION")}

    def test_kueue_feature_gates_match_the_docs(self):
        docs = (REPO_ROOT / "docs" / "deployment.md").read_text()
        (block,) = re.findall(r"^```yaml\n(featureGates:\n.*?)^```", docs, re.M | re.S)
        gates = yaml.safe_load(_verify_script_constant("KUEUE_FEATURE_GATES"))
        assert yaml.safe_load(block) == {"featureGates": gates}

    def test_loop_interval_is_well_below_the_max_loop_age(self):
        interval = int(_base_config_map()["DISPATCH_BUDGET_CHECK_INTERVAL_SEC"])
        assert interval * 2 <= int(_verify_script_constant("MAX_LOOP_AGE"))


@pytest.mark.parametrize(
    "path",
    [
        "docs/architecture/kueue.md",
        "docs/deployment.md",
        "docs/operations.md",
        "k8s/overlay-local-verify/cluster-resources.yaml",
    ],
)
def test_every_flavor_uses_the_topology(path):
    """docs/architecture/kueue.md section 1.4

    The docs are included because administrators copy the manifests from them.
    """

    def names(path, kind, *keys):
        text = (REPO_ROOT / path).read_text()
        if path.endswith(".md"):
            text = "---\n".join(re.findall(r"^```yaml\n(.*?)^```", text, re.M | re.S))
        manifests = re.split(r"^---$", text, flags=re.M)
        for manifest in manifests:
            if re.search(rf"^kind: {kind}$", manifest, re.M):
                value = yaml.safe_load(manifest)
                for key in keys:
                    value = value.get(key)
                yield value

    (topology,) = names("docs/architecture/kueue.md", "Topology", "metadata", "name")
    assert set(names(path, "ResourceFlavor", "spec", "topologyName")) == {topology}


def test_ci_uses_the_uv_and_python_versions_of_the_images():
    """docs/build.md and docs/testing.md section 1"""
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/test.yml").read_text())
    (setup_uv,) = [
        step["with"]
        for step in workflow["jobs"]["python"]["steps"]
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    for component in ("api", "dispatcher", "watcher"):
        dockerfile = (REPO_ROOT / "server" / f"Dockerfile.{component}").read_text()
        assert re.findall(r"\buv==(\S+)", dockerfile) == [setup_uv["version"]]
        assert re.findall(r"^FROM python:([\d.]+)", dockerfile, re.MULTILINE) == [
            setup_uv["python-version"]
        ]


class TestWarnMissingConfigKeys:
    KEYS = ("FAIR_SHARE_WINDOW_DAYS", "LOG_BASE_DIR")

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch):
        for key in (*self.KEYS, "USER_NAMESPACE_LABEL"):
            monkeypatch.delenv(key, raising=False)

    def test_warns_with_key_and_default(self, monkeypatch, caplog):
        monkeypatch.setenv("LOG_BASE_DIR", "/logs")
        with caplog.at_level(logging.WARNING, logger="cjob.config"):
            warn_missing_config_keys(Settings(), self.KEYS)
        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert "FAIR_SHARE_WINDOW_DAYS=7" in record.getMessage()
        assert "LOG_BASE_DIR" not in record.getMessage()
        # Keys the component does not inject are not reported
        assert "USER_NAMESPACE_LABEL" not in record.getMessage()

    def test_silent_when_all_keys_are_set(self, monkeypatch, caplog):
        # A value equal to the default, or empty, still counts as set
        monkeypatch.setenv("FAIR_SHARE_WINDOW_DAYS", "7")
        monkeypatch.setenv("LOG_BASE_DIR", "")
        with caplog.at_level(logging.WARNING, logger="cjob.config"):
            warn_missing_config_keys(Settings(), self.KEYS)
        assert caplog.records == []


# Same entrypoints as server/Dockerfile.*
ENTRYPOINTS = {
    "submit-api": ["-c", "from cjob.api.app import create_app; create_app()"],
    "dispatcher": ["-m", "cjob.dispatcher.main"],
    "watcher": ["-m", "cjob.watcher.main"],
}


def _container_env(component, config_map):
    """Resolve the Deployment env the way kubelet does."""
    secret = {"POSTGRES_USER": "cjob", "POSTGRES_PASSWORD": "test"}
    resolved = {}
    for env in _env(component):
        ((kind, ref),) = env["valueFrom"].items()
        source = {"configMapKeyRef": config_map, "secretKeyRef": secret}[kind]
        if ref["key"] in source:
            resolved[env["name"]] = source[ref["key"]]
        else:
            assert ref.get("optional", False), f"{ref['key']} is required"
    return resolved


def _start(component, config_map):
    """Start a component in a clean process and return its log.

    Only the manifest env is passed, so KUBERNETES_SERVICE_HOST is never set:
    Dispatcher / Watcher always stop at load_incluster_config(), before they
    touch the DB or the K8s API, even when the tests run inside a cluster.
    """
    result = subprocess.run(
        [sys.executable, *ENTRYPOINTS[component]],
        env=_container_env(component, config_map),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if component == "submit-api":
        assert result.returncode == 0, result.stderr
    else:
        assert "ConfigException: Service host/port is not set." in result.stderr
    return result.stderr


@pytest.mark.parametrize("component, keys", COMPONENTS)
class TestStartup:
    def test_no_warning_with_base_config_map(self, component, keys):
        assert "Config keys not set" not in _start(component, _base_config_map())

    def test_starts_with_defaults_when_optional_keys_are_missing(self, component, keys):
        config_map = {
            key: value
            for key, value in _base_config_map().items()
            if key in REQUIRED_KEYS
        }
        log = _start(component, config_map)
        (warning,) = [line for line in log.splitlines() if "Config keys not set" in line]
        assert "WARNING" in warning
        for key in keys:
            assert f"{key}=" in warning
