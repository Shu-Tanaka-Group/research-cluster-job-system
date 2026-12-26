"""Consistency between config.py, the Deployments and the base ConfigMap.

See docs/deployment.md section 6.2.
"""

import logging
import pathlib

import pytest
import yaml

from cjob.config import (
    DISPATCHER_CONFIG_KEYS,
    SUBMIT_API_CONFIG_KEYS,
    WATCHER_CONFIG_KEYS,
    Settings,
    warn_missing_config_keys,
)

K8S_BASE = pathlib.Path(__file__).resolve().parents[2] / "k8s" / "base"

# Must not be optional: the code default has only the cpu flavor.
REQUIRED_KEYS = {"RESOURCE_FLAVORS"}

COMPONENTS = [
    ("submit-api", SUBMIT_API_CONFIG_KEYS),
    ("dispatcher", DISPATCHER_CONFIG_KEYS),
    ("watcher", WATCHER_CONFIG_KEYS),
]


def _env(component):
    manifest = (K8S_BASE / component / "deployment.yaml").read_text()
    deployment = next(
        doc for doc in yaml.safe_load_all(manifest) if doc["kind"] == "Deployment"
    )
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return container["env"]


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
