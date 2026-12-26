use anyhow::{bail, Context, Result};
use k8s_openapi::api::core::v1::ConfigMap;
use kube::api::{Api, Patch, PatchParams};
use std::collections::BTreeMap;
use std::io::{self, Write};

#[derive(Clone, Copy)]
enum ValueType {
    String,
    Integer,
    Float,
    Boolean,
    Json,
}

struct ConfigKeyMeta {
    key: &'static str,
    value_type: ValueType,
    components: &'static [&'static str],
    updatable: bool,
}

const CONFIG_KEYS: &[ConfigKeyMeta] = &[
    // DB connection (not updatable)
    ConfigKeyMeta { key: "POSTGRES_HOST", value_type: ValueType::String, components: &["dispatcher", "watcher", "submit-api"], updatable: false },
    ConfigKeyMeta { key: "POSTGRES_PORT", value_type: ValueType::Integer, components: &["dispatcher", "watcher", "submit-api"], updatable: false },
    ConfigKeyMeta { key: "POSTGRES_DB", value_type: ValueType::String, components: &["dispatcher", "watcher", "submit-api"], updatable: false },
    ConfigKeyMeta { key: "POSTGRES_USER", value_type: ValueType::String, components: &["dispatcher", "watcher", "submit-api"], updatable: false },
    ConfigKeyMeta { key: "POSTGRES_PASSWORD", value_type: ValueType::String, components: &["dispatcher", "watcher", "submit-api"], updatable: false },
    // Dispatcher
    ConfigKeyMeta { key: "DISPATCH_BUDGET_PER_NAMESPACE", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCH_BATCH_SIZE", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCH_FETCH_MULTIPLIER", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCH_ROUND_SIZE", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCH_BUDGET_CHECK_INTERVAL_SEC", value_type: ValueType::Integer, components: &["dispatcher", "watcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCH_RETRY_INTERVAL_SEC", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCH_MAX_RETRIES", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "GAP_FILLING_ENABLED", value_type: ValueType::Boolean, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "GAP_FILLING_STALL_THRESHOLD_SEC", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "NODE_BIN_PACKING_ENABLED", value_type: ValueType::Boolean, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "FAIR_SHARE_WINDOW_DAYS", value_type: ValueType::Integer, components: &["dispatcher", "submit-api"], updatable: true },
    ConfigKeyMeta { key: "USAGE_RETENTION_DAYS", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "CPU_LIMIT_BUFFER_MULTIPLIER", value_type: ValueType::Float, components: &["dispatcher"], updatable: true },
    // ResourceFlavor
    ConfigKeyMeta { key: "RESOURCE_FLAVORS", value_type: ValueType::Json, components: &["dispatcher", "watcher", "submit-api"], updatable: true },
    ConfigKeyMeta { key: "DEFAULT_FLAVOR", value_type: ValueType::String, components: &["submit-api"], updatable: true },
    ConfigKeyMeta { key: "NODE_RESOURCE_SYNC_INTERVAL_SEC", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    // Watcher
    ConfigKeyMeta { key: "WATCHER_K8S_LIST_PAGE_SIZE", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "WATCHER_DISPATCH_GRACE_SEC", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "WATCHER_DISPATCH_TIMEOUT_SEC", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "WATCHER_DISPATCH_BACKOFF_MAX_SEC", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "WATCHER_IMAGE_PULL_TIMEOUT_SEC", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "CLUSTER_QUEUE_NAME", value_type: ValueType::String, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "RESOURCE_QUOTA_NAME", value_type: ValueType::String, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "RESOURCE_QUOTA_SYNC_INTERVAL_SEC", value_type: ValueType::Integer, components: &["watcher", "dispatcher"], updatable: true },
    ConfigKeyMeta { key: "WATCHER_METRICS_PORT", value_type: ValueType::Integer, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "DISPATCHER_METRICS_PORT", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    // Submit API
    ConfigKeyMeta { key: "MAX_QUEUED_JOBS_PER_NAMESPACE", value_type: ValueType::Integer, components: &["submit-api"], updatable: true },
    ConfigKeyMeta { key: "MAX_SWEEP_COMPLETIONS", value_type: ValueType::Integer, components: &["submit-api"], updatable: true },
    ConfigKeyMeta { key: "DEFAULT_TIME_LIMIT_SECONDS", value_type: ValueType::Integer, components: &["submit-api"], updatable: true },
    ConfigKeyMeta { key: "MAX_TIME_LIMIT_SECONDS", value_type: ValueType::Integer, components: &["submit-api"], updatable: true },
    // K8s / Kueue
    ConfigKeyMeta { key: "KUEUE_LOCAL_QUEUE_NAME", value_type: ValueType::String, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "USER_NAMESPACE_LABEL", value_type: ValueType::String, components: &["watcher"], updatable: true },
    ConfigKeyMeta { key: "TTL_SECONDS_AFTER_FINISHED", value_type: ValueType::Integer, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "JOB_NODE_TAINT", value_type: ValueType::String, components: &["dispatcher"], updatable: true },
    // Paths
    ConfigKeyMeta { key: "WORKSPACE_MOUNT_PATH", value_type: ValueType::String, components: &["dispatcher"], updatable: true },
    ConfigKeyMeta { key: "LOG_BASE_DIR", value_type: ValueType::String, components: &["submit-api"], updatable: true },
];

fn find_key(name: &str) -> Option<&'static ConfigKeyMeta> {
    CONFIG_KEYS.iter().find(|m| m.key == name)
}

fn validate_value(meta: &ConfigKeyMeta, value: &str) -> Result<String> {
    match meta.value_type {
        ValueType::String => Ok(value.to_string()),
        ValueType::Integer => {
            value
                .parse::<i64>()
                .with_context(|| format!("'{}' expects an integer value, got '{}'", meta.key, value))?;
            Ok(value.to_string())
        }
        ValueType::Float => {
            value
                .parse::<f64>()
                .with_context(|| format!("'{}' expects a numeric value, got '{}'", meta.key, value))?;
            Ok(value.to_string())
        }
        ValueType::Boolean => {
            match value.to_lowercase().as_str() {
                "true" | "false" => Ok(value.to_lowercase()),
                _ => bail!("'{}' expects 'true' or 'false', got '{}'", meta.key, value),
            }
        }
        ValueType::Json => {
            serde_json::from_str::<serde_json::Value>(value)
                .with_context(|| format!("'{}' expects valid JSON, got invalid input", meta.key))?;
            Ok(value.to_string())
        }
    }
}

/// Fields allowed in a `RESOURCE_FLAVORS` entry.
///
/// This list is the CLI-side mirror of the schema in
/// `docs/architecture/resources.md`; keep both in sync with the server-side
/// `FlavorDefinition` (which sets `extra="forbid"`).
const FLAVOR_FIELDS: &[&str] = &["name", "label_selector", "gpu_resource_name", "image"];

/// Structurally validate a `RESOURCE_FLAVORS` value and return the flavor
/// names in definition order.
///
/// All violations are collected and reported together rather than failing on
/// the first one, so an administrator can fix the whole file in one pass.
fn validate_resource_flavors(value: &str) -> Result<Vec<String>> {
    let parsed: serde_json::Value = serde_json::from_str(value)
        .context("'RESOURCE_FLAVORS' expects valid JSON, got invalid input")?;

    let items = parsed.as_array().ok_or_else(|| {
        anyhow::anyhow!("'RESOURCE_FLAVORS' must be a JSON array of flavor definitions")
    })?;

    if items.is_empty() {
        bail!("'RESOURCE_FLAVORS' must define at least one flavor");
    }

    let mut errors: Vec<String> = Vec::new();
    let mut names: Vec<String> = Vec::new();

    for (i, item) in items.iter().enumerate() {
        let Some(obj) = item.as_object() else {
            errors.push(format!("flavors[{}]: must be a JSON object", i));
            continue;
        };

        for field in ["name", "label_selector"] {
            match obj.get(field) {
                None => errors.push(format!("flavors[{}]: missing required field '{}'", i, field)),
                Some(v) => match v.as_str() {
                    None => errors.push(format!("flavors[{}]: '{}' must be a string", i, field)),
                    Some("") => errors.push(format!("flavors[{}]: '{}' must not be empty", i, field)),
                    Some(_) => {}
                },
            }
        }

        for field in ["gpu_resource_name", "image"] {
            match obj.get(field) {
                None => {}
                Some(v) if v.is_null() => {}
                Some(v) => match v.as_str() {
                    None => errors.push(format!("flavors[{}]: '{}' must be a string", i, field)),
                    Some("") => {
                        errors.push(format!("flavors[{}]: '{}' must not be empty", i, field))
                    }
                    Some(_) => {}
                },
            }
        }

        for key in obj.keys() {
            if !FLAVOR_FIELDS.contains(&key.as_str()) {
                errors.push(format!(
                    "flavors[{}]: unknown field '{}' (allowed: {})",
                    i,
                    key,
                    FLAVOR_FIELDS.join(", ")
                ));
            }
        }

        if let Some(sel) = obj.get("label_selector").and_then(|v| v.as_str()) {
            if !sel.is_empty() {
                let parts: Vec<&str> = sel.split('=').collect();
                if parts.len() != 2 || parts[0].is_empty() || parts[1].is_empty() {
                    errors.push(format!(
                        "flavors[{}]: 'label_selector' must be in 'key=value' form, got '{}'",
                        i, sel
                    ));
                }
            }
        }

        if let Some(name) = obj.get("name").and_then(|v| v.as_str()) {
            if !name.is_empty() {
                if names.iter().any(|n| n == name) {
                    errors.push(format!("flavors[{}]: duplicate 'name' value '{}'", i, name));
                } else {
                    names.push(name.to_string());
                }
            }
        }
    }

    if !errors.is_empty() {
        bail!(
            "'RESOURCE_FLAVORS' has invalid flavor definitions:\n  - {}",
            errors.join("\n  - ")
        );
    }

    Ok(names)
}

/// Code defaults of the server (`server/src/cjob/config.py`). Components run
/// with these when the key is absent from the ConfigMap.
pub(crate) const DEFAULT_FAIR_SHARE_WINDOW_DAYS: i32 = 7;
const DEFAULT_USAGE_RETENTION_DAYS: i32 = 7;

/// Validate an update of `USAGE_RETENTION_DAYS` or `FAIR_SHARE_WINDOW_DAYS`;
/// `key` is whichever of the two is being set.
///
/// Rejects values below 1, which would delete or ignore even today's usage, and
/// updates that result in `USAGE_RETENTION_DAYS < FAIR_SHARE_WINDOW_DAYS`, which
/// would delete usage rows still inside the DRF window.
fn validate_usage_days(
    key: &str,
    value: &str,
    data: &BTreeMap<String, String>,
    w: &mut dyn Write,
) -> Result<()> {
    let new: i64 = value.parse()?; // already checked by validate_value
    if new < 1 {
        bail!("'{}' must be 1 or more, got {}", key, new);
    }

    let setting_window = key == "FAIR_SHARE_WINDOW_DAYS";
    let (other_key, other_default) = if setting_window {
        ("USAGE_RETENTION_DAYS", DEFAULT_USAGE_RETENTION_DAYS)
    } else {
        ("FAIR_SHARE_WINDOW_DAYS", DEFAULT_FAIR_SHARE_WINDOW_DAYS)
    };

    let (other, source) = match data.get(other_key) {
        None => (i64::from(other_default), "not set, default"),
        Some(raw) => match raw.trim().parse::<i64>() {
            Ok(n) => (n, "current"),
            Err(_) => {
                writeln!(
                    w,
                    "Warning: the current '{}' in the ConfigMap is not an integer; skipping the consistency check.",
                    other_key
                )?;
                return Ok(());
            }
        },
    };

    let (violated, relation, bound, action) = if setting_window {
        (new > other, "exceeds", "less", "raise")
    } else {
        (new < other, "is less than", "more", "lower")
    };
    if violated {
        // No value is acceptable while the retention itself is below 1
        let range = if other < 1 {
            String::new()
        } else {
            format!("use {} or {}, or ", other, bound)
        };
        bail!(
            "'{}' value {} {} '{}' ({}: {}); {}{} '{}' first",
            key, new, relation, other_key, source, other, range, action, other_key
        );
    }
    Ok(())
}

/// Validate a value against the rest of the ConfigMap.
///
/// `USAGE_RETENTION_DAYS` and `FAIR_SHARE_WINDOW_DAYS` are delegated to
/// `validate_usage_days`.
///
/// `RESOURCE_FLAVORS` and `DEFAULT_FLAVOR` must stay consistent, so both keys
/// verify the post-update combination. When the counterpart key is missing or
/// unparsable the check is skipped with a warning instead of failing, so that a
/// broken `RESOURCE_FLAVORS` cannot block repairing `DEFAULT_FLAVOR` (and vice
/// versa). Warnings go to stderr; `w` is a parameter so tests can capture them.
fn validate_against_configmap(
    key: &str,
    value: &str,
    data: &BTreeMap<String, String>,
    w: &mut dyn Write,
) -> Result<()> {
    match key {
        "RESOURCE_FLAVORS" => {
            let names = validate_resource_flavors(value)?;
            match data.get("DEFAULT_FLAVOR") {
                None => {
                    writeln!(
                        w,
                        "Warning: 'DEFAULT_FLAVOR' is not set in the ConfigMap; skipping the consistency check."
                    )?;
                }
                Some(default) => {
                    let default = default.trim();
                    if !names.iter().any(|n| n == default) {
                        bail!(
                            "current 'DEFAULT_FLAVOR' value '{}' does not match any flavor name in the new RESOURCE_FLAVORS (available: {})",
                            default,
                            names.join(", ")
                        );
                    }
                }
            }
            Ok(())
        }
        "DEFAULT_FLAVOR" => {
            let Some(raw) = data.get("RESOURCE_FLAVORS") else {
                writeln!(
                    w,
                    "Warning: 'RESOURCE_FLAVORS' is not set in the ConfigMap; skipping the consistency check."
                )?;
                return Ok(());
            };
            let Ok(names) = validate_resource_flavors(raw) else {
                writeln!(
                    w,
                    "Warning: the current 'RESOURCE_FLAVORS' in the ConfigMap is not a valid flavor definition list; skipping the consistency check."
                )?;
                return Ok(());
            };
            let value = value.trim();
            if !names.iter().any(|n| n == value) {
                bail!(
                    "'DEFAULT_FLAVOR' value '{}' does not match any flavor name in RESOURCE_FLAVORS (available: {})",
                    value,
                    names.join(", ")
                );
            }
            Ok(())
        }
        "USAGE_RETENTION_DAYS" | "FAIR_SHARE_WINDOW_DAYS" => {
            validate_usage_days(key, value, data, w)
        }
        _ => Ok(()),
    }
}

fn truncate_display(s: &str, max_len: usize) -> String {
    let single_line = s.replace('\n', "\\n");
    if single_line.len() > max_len {
        format!("{}...", &single_line[..max_len])
    } else {
        single_line
    }
}

pub async fn run(
    k8s_client: &kube::Client,
    namespace: &str,
    key: &str,
    value: Option<&str>,
    from_file: Option<&str>,
    skip_confirm: bool,
) -> Result<()> {
    // Resolve value
    let raw_value = match (value, from_file) {
        (Some(v), None) => v.to_string(),
        (None, Some(path)) => {
            std::fs::read_to_string(path)
                .with_context(|| format!("Failed to read file '{}'", path))?
                .trim_end()
                .to_string()
        }
        (None, None) => bail!("Provide VALUE or --from-file <path>"),
        _ => unreachable!(), // conflicts_with prevents this
    };

    // Look up key metadata
    let meta = find_key(key)
        .ok_or_else(|| anyhow::anyhow!(
            "Unknown config key '{}'. Use 'cjobctl config show' to see valid keys.",
            key
        ))?;

    if !meta.updatable {
        bail!(
            "Key '{}' cannot be updated via this command (requires infrastructure change).",
            key
        );
    }

    // Validate value type
    let validated_value = validate_value(meta, &raw_value)?;

    // Fetch current ConfigMap to show old value and to cross-check related keys
    let cms: Api<ConfigMap> = Api::namespaced(k8s_client.clone(), namespace);
    let cm = cms.get("cjob-config").await
        .context("Failed to get ConfigMap 'cjob-config'")?;
    let data = cm.data.unwrap_or_default();

    // Key-specific structural validation (needs the rest of the ConfigMap)
    validate_against_configmap(key, &validated_value, &data, &mut io::stderr())?;

    let old_value = data.get(key).map(|s| s.as_str()).unwrap_or("<not set>");

    // Show change and confirm
    println!(
        "{}: {} \u{2192} {}",
        key,
        truncate_display(old_value, 60),
        truncate_display(&validated_value, 60),
    );

    if !skip_confirm {
        print!("Proceed? [y/N] ");
        io::stdout().flush()?;
        let mut input = String::new();
        io::stdin().read_line(&mut input)?;
        if !input.trim().eq_ignore_ascii_case("y") {
            println!("Aborted.");
            return Ok(());
        }
    }

    // Apply patch
    let patch = serde_json::json!({ "data": { key: &validated_value } });
    cms.patch("cjob-config", &PatchParams::default(), &Patch::Merge(&patch))
        .await
        .with_context(|| format!("Failed to update key '{}' in ConfigMap", key))?;

    println!("\nUpdated '{}' in cjob-config.", key);

    // Show restart guidance
    println!("\nRestart the following component(s) to apply:");
    for comp in meta.components {
        println!("  cjobctl system restart {}", comp);
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const VALID: &str = r#"[
        {"name": "cpu", "label_selector": "cjob.io/flavor=cpu"},
        {"name": "gpu", "label_selector": "cjob.io/flavor=gpu", "gpu_resource_name": "nvidia.com/gpu"}
    ]"#;

    fn errors_of(value: &str) -> String {
        validate_resource_flavors(value).unwrap_err().to_string()
    }

    fn cm(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    /// Runs validate_against_configmap capturing warnings, returning
    /// (result, captured stderr).
    fn check(key: &str, value: &str, data: &BTreeMap<String, String>) -> (Result<()>, String) {
        let mut buf: Vec<u8> = Vec::new();
        let result = validate_against_configmap(key, value, data, &mut buf);
        (result, String::from_utf8(buf).unwrap())
    }

    // --- structural validation: happy path ---

    #[test]
    fn valid_flavors_return_names_in_order() {
        let names = validate_resource_flavors(VALID).unwrap();
        assert_eq!(names, vec!["cpu".to_string(), "gpu".to_string()]);
    }

    #[test]
    fn gpu_resource_name_may_be_omitted_or_null() {
        let value = r#"[
            {"name": "cpu", "label_selector": "k=cpu"},
            {"name": "gpu", "label_selector": "k=gpu", "gpu_resource_name": null}
        ]"#;
        assert_eq!(validate_resource_flavors(value).unwrap().len(), 2);
    }

    #[test]
    fn multiline_configmap_style_value_is_accepted() {
        // ConfigMap block scalars keep the trailing newline
        let value = format!("{}\n", VALID);
        assert!(validate_resource_flavors(&value).is_ok());
    }

    // --- structural validation: errors ---

    #[test]
    fn invalid_json_is_rejected() {
        let err = errors_of("[{");
        assert!(err.contains("expects valid JSON"), "{}", err);
    }

    #[test]
    fn top_level_must_be_an_array() {
        let err = errors_of(r#"{"name": "cpu", "label_selector": "k=cpu"}"#);
        assert!(err.contains("must be a JSON array"), "{}", err);
    }

    #[test]
    fn empty_array_is_rejected() {
        let err = errors_of("[]");
        assert!(err.contains("at least one flavor"), "{}", err);
    }

    #[test]
    fn element_must_be_an_object() {
        let err = errors_of(r#"["cpu"]"#);
        assert!(err.contains("flavors[0]: must be a JSON object"), "{}", err);
    }

    #[test]
    fn missing_required_fields_are_reported() {
        let err = errors_of(r#"[{"gpu_resource_name": "nvidia.com/gpu"}]"#);
        assert!(err.contains("missing required field 'name'"), "{}", err);
        assert!(
            err.contains("missing required field 'label_selector'"),
            "{}",
            err
        );
    }

    #[test]
    fn empty_required_fields_are_reported() {
        let err = errors_of(r#"[{"name": "", "label_selector": ""}]"#);
        assert!(err.contains("'name' must not be empty"), "{}", err);
        assert!(err.contains("'label_selector' must not be empty"), "{}", err);
    }

    #[test]
    fn non_string_required_fields_are_reported() {
        let err = errors_of(r#"[{"name": 1, "label_selector": ["k=v"]}]"#);
        assert!(err.contains("'name' must be a string"), "{}", err);
        assert!(err.contains("'label_selector' must be a string"), "{}", err);
    }

    #[test]
    fn unknown_field_is_rejected() {
        let err = errors_of(
            r#"[{"name": "gpu", "label_selector": "k=gpu", "gpu_resouce_name": "nvidia.com/gpu"}]"#,
        );
        assert!(
            err.contains("unknown field 'gpu_resouce_name'"),
            "{}",
            err
        );
        assert!(
            err.contains("allowed: name, label_selector, gpu_resource_name"),
            "{}",
            err
        );
    }

    #[test]
    fn duplicate_name_is_rejected() {
        let err = errors_of(
            r#"[{"name": "gpu", "label_selector": "k=a"}, {"name": "gpu", "label_selector": "k=b"}]"#,
        );
        assert!(
            err.contains("flavors[1]: duplicate 'name' value 'gpu'"),
            "{}",
            err
        );
    }

    #[test]
    fn label_selector_without_equals_is_rejected() {
        let err = errors_of(r#"[{"name": "cpu", "label_selector": "cjob.io/flavor"}]"#);
        assert!(err.contains("must be in 'key=value' form"), "{}", err);
    }

    #[test]
    fn label_selector_with_two_equals_is_rejected() {
        let err = errors_of(r#"[{"name": "cpu", "label_selector": "a=b=c"}]"#);
        assert!(err.contains("must be in 'key=value' form"), "{}", err);
    }

    #[test]
    fn label_selector_with_empty_side_is_rejected() {
        let err = errors_of(r#"[{"name": "cpu", "label_selector": "=cpu"}]"#);
        assert!(err.contains("must be in 'key=value' form"), "{}", err);
        let err = errors_of(r#"[{"name": "cpu", "label_selector": "cjob.io/flavor="}]"#);
        assert!(err.contains("must be in 'key=value' form"), "{}", err);
    }

    #[test]
    fn empty_gpu_resource_name_is_rejected() {
        let err = errors_of(r#"[{"name": "gpu", "label_selector": "k=gpu", "gpu_resource_name": ""}]"#);
        assert!(err.contains("'gpu_resource_name' must not be empty"), "{}", err);
    }

    #[test]
    fn image_is_accepted() {
        let value = r#"[
            {"name": "cpu", "label_selector": "k=cpu"},
            {"name": "gpu", "label_selector": "k=gpu", "image": "registry/cuda:1.0"}
        ]"#;
        assert_eq!(validate_resource_flavors(value).unwrap().len(), 2);
    }

    #[test]
    fn image_may_be_omitted_or_null() {
        let value = r#"[
            {"name": "cpu", "label_selector": "k=cpu"},
            {"name": "gpu", "label_selector": "k=gpu", "image": null}
        ]"#;
        assert_eq!(validate_resource_flavors(value).unwrap().len(), 2);
    }

    #[test]
    fn empty_image_is_rejected() {
        let err = errors_of(r#"[{"name": "gpu", "label_selector": "k=gpu", "image": ""}]"#);
        assert!(err.contains("'image' must not be empty"), "{}", err);
    }

    #[test]
    fn non_string_image_is_rejected() {
        let err = errors_of(r#"[{"name": "gpu", "label_selector": "k=gpu", "image": 42}]"#);
        assert!(err.contains("'image' must be a string"), "{}", err);
    }

    #[test]
    fn all_violations_are_reported_together() {
        let value = r#"[
            {"name": "cpu", "label_selector": "cjob.io/flavor=cpu"},
            {"name": "gpu", "label_selector": "cjob.io/flavor=gpu", "gpu_resouce_name": "nvidia.com/gpu"},
            {"name": "gpu", "label_selector": "cjob.io/flavor"}
        ]"#;
        let err = errors_of(value);
        assert!(err.contains("flavors[1]: unknown field 'gpu_resouce_name'"), "{}", err);
        assert!(err.contains("flavors[2]: 'label_selector' must be in 'key=value' form"), "{}", err);
        assert!(err.contains("flavors[2]: duplicate 'name' value 'gpu'"), "{}", err);
    }

    // --- DEFAULT_FLAVOR consistency: setting RESOURCE_FLAVORS ---

    #[test]
    fn setting_flavors_accepts_matching_default() {
        let data = cm(&[("DEFAULT_FLAVOR", "cpu")]);
        let (result, warnings) = check("RESOURCE_FLAVORS", VALID, &data);
        assert!(result.is_ok());
        assert_eq!(warnings, "");
    }

    #[test]
    fn setting_flavors_rejects_orphaned_default() {
        let data = cm(&[("DEFAULT_FLAVOR", "gpu-a100")]);
        let (result, _) = check("RESOURCE_FLAVORS", VALID, &data);
        let err = result.unwrap_err().to_string();
        assert!(err.contains("current 'DEFAULT_FLAVOR' value 'gpu-a100'"), "{}", err);
        assert!(err.contains("available: cpu, gpu"), "{}", err);
    }

    #[test]
    fn setting_flavors_warns_when_default_is_unset() {
        let data = cm(&[]);
        let (result, warnings) = check("RESOURCE_FLAVORS", VALID, &data);
        assert!(result.is_ok());
        assert!(warnings.contains("'DEFAULT_FLAVOR' is not set"), "{}", warnings);
    }

    #[test]
    fn setting_flavors_ignores_surrounding_whitespace_in_default() {
        let data = cm(&[("DEFAULT_FLAVOR", "cpu\n")]);
        let (result, _) = check("RESOURCE_FLAVORS", VALID, &data);
        assert!(result.is_ok());
    }

    // --- DEFAULT_FLAVOR consistency: setting DEFAULT_FLAVOR ---

    #[test]
    fn setting_default_accepts_existing_flavor() {
        let data = cm(&[("RESOURCE_FLAVORS", VALID)]);
        let (result, warnings) = check("DEFAULT_FLAVOR", "gpu", &data);
        assert!(result.is_ok());
        assert_eq!(warnings, "");
    }

    #[test]
    fn setting_default_rejects_unknown_flavor() {
        let data = cm(&[("RESOURCE_FLAVORS", VALID)]);
        let (result, _) = check("DEFAULT_FLAVOR", "gpu-a100", &data);
        let err = result.unwrap_err().to_string();
        assert!(err.contains("'DEFAULT_FLAVOR' value 'gpu-a100'"), "{}", err);
        assert!(err.contains("available: cpu, gpu"), "{}", err);
    }

    #[test]
    fn setting_default_warns_when_flavors_are_unset() {
        let data = cm(&[]);
        let (result, warnings) = check("DEFAULT_FLAVOR", "gpu-a100", &data);
        assert!(result.is_ok());
        assert!(warnings.contains("'RESOURCE_FLAVORS' is not set"), "{}", warnings);
    }

    #[test]
    fn setting_default_warns_when_flavors_are_broken() {
        // A broken RESOURCE_FLAVORS must not block repairing DEFAULT_FLAVOR
        let data = cm(&[("RESOURCE_FLAVORS", "[{")]);
        let (result, warnings) = check("DEFAULT_FLAVOR", "cpu", &data);
        assert!(result.is_ok());
        assert!(
            warnings.contains("not a valid flavor definition list"),
            "{}",
            warnings
        );
    }

    // --- USAGE_RETENTION_DAYS / FAIR_SHARE_WINDOW_DAYS: at least 1 ---

    #[test]
    fn usage_days_below_one_are_rejected_regardless_of_counterpart() {
        for (key, other) in [
            ("FAIR_SHARE_WINDOW_DAYS", "USAGE_RETENTION_DAYS"),
            ("USAGE_RETENTION_DAYS", "FAIR_SHARE_WINDOW_DAYS"),
        ] {
            for data in [cm(&[]), cm(&[(other, "7d")]), cm(&[(other, "0")]), cm(&[(other, "7")])] {
                for value in ["0", "-1"] {
                    let (result, warnings) = check(key, value, &data);
                    assert_eq!(
                        result.unwrap_err().to_string(),
                        format!("'{}' must be 1 or more, got {}", key, value)
                    );
                    assert_eq!(warnings, "");
                }
            }
        }
    }

    #[test]
    fn usage_days_of_one_are_accepted() {
        for (key, other) in [
            ("FAIR_SHARE_WINDOW_DAYS", "USAGE_RETENTION_DAYS"),
            ("USAGE_RETENTION_DAYS", "FAIR_SHARE_WINDOW_DAYS"),
        ] {
            let (result, _) = check(key, "1", &cm(&[(other, "1")]));
            assert!(result.is_ok(), "{}", key);
        }
    }

    #[test]
    fn setting_window_suggests_no_range_when_retention_is_below_one() {
        let data = cm(&[("USAGE_RETENTION_DAYS", "0")]);
        let (result, _) = check("FAIR_SHARE_WINDOW_DAYS", "7", &data);
        assert_eq!(
            result.unwrap_err().to_string(),
            "'FAIR_SHARE_WINDOW_DAYS' value 7 exceeds 'USAGE_RETENTION_DAYS' (current: 0); raise 'USAGE_RETENTION_DAYS' first"
        );
    }

    #[test]
    fn setting_retention_can_repair_when_both_are_below_one() {
        let data = cm(&[("USAGE_RETENTION_DAYS", "0"), ("FAIR_SHARE_WINDOW_DAYS", "0")]);
        let (result, warnings) = check("USAGE_RETENTION_DAYS", "7", &data);
        assert!(result.is_ok());
        assert_eq!(warnings, "");
    }

    // --- USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS ---

    #[test]
    fn setting_window_accepts_up_to_retention() {
        let data = cm(&[("USAGE_RETENTION_DAYS", "30")]);
        for value in ["7", "30"] {
            let (result, warnings) = check("FAIR_SHARE_WINDOW_DAYS", value, &data);
            assert!(result.is_ok(), "{}", value);
            assert_eq!(warnings, "");
        }
    }

    #[test]
    fn setting_window_rejects_longer_than_retention() {
        let data = cm(&[("USAGE_RETENTION_DAYS", "7")]);
        let (result, _) = check("FAIR_SHARE_WINDOW_DAYS", "8", &data);
        assert_eq!(
            result.unwrap_err().to_string(),
            "'FAIR_SHARE_WINDOW_DAYS' value 8 exceeds 'USAGE_RETENTION_DAYS' (current: 7); use 7 or less, or raise 'USAGE_RETENTION_DAYS' first"
        );
    }

    #[test]
    fn setting_retention_accepts_down_to_window() {
        let data = cm(&[("FAIR_SHARE_WINDOW_DAYS", "14")]);
        for value in ["14", "30"] {
            let (result, warnings) = check("USAGE_RETENTION_DAYS", value, &data);
            assert!(result.is_ok(), "{}", value);
            assert_eq!(warnings, "");
        }
    }

    #[test]
    fn setting_retention_rejects_shorter_than_window() {
        let data = cm(&[("FAIR_SHARE_WINDOW_DAYS", "14")]);
        let (result, _) = check("USAGE_RETENTION_DAYS", "13", &data);
        assert_eq!(
            result.unwrap_err().to_string(),
            "'USAGE_RETENTION_DAYS' value 13 is less than 'FAIR_SHARE_WINDOW_DAYS' (current: 14); use 14 or more, or lower 'FAIR_SHARE_WINDOW_DAYS' first"
        );
    }

    #[test]
    fn retention_check_uses_code_default_when_counterpart_is_unset() {
        // Components run with the code default (7), so the check must not be skipped
        let data = cm(&[]);
        for (key, rejected) in [("FAIR_SHARE_WINDOW_DAYS", "8"), ("USAGE_RETENTION_DAYS", "6")] {
            let (result, warnings) = check(key, "7", &data);
            assert!(result.is_ok(), "{}", key);
            assert_eq!(warnings, "");

            let (result, _) = check(key, rejected, &data);
            let err = result.unwrap_err().to_string();
            assert!(err.contains("(not set, default: 7)"), "{}", err);
        }
    }

    #[test]
    fn retention_check_warns_when_counterpart_is_not_an_integer() {
        for (key, other, value) in [
            ("FAIR_SHARE_WINDOW_DAYS", "USAGE_RETENTION_DAYS", "30"),
            ("USAGE_RETENTION_DAYS", "FAIR_SHARE_WINDOW_DAYS", "3"),
        ] {
            let (result, warnings) = check(key, value, &cm(&[(other, "7d")]));
            assert!(result.is_ok(), "{}", key);
            assert!(
                warnings.contains(&format!("'{}' in the ConfigMap is not an integer", other)),
                "{}",
                warnings
            );
        }
    }

    #[test]
    fn retention_check_ignores_surrounding_whitespace_in_counterpart() {
        let data = cm(&[("USAGE_RETENTION_DAYS", "7\n")]);
        let (result, warnings) = check("FAIR_SHARE_WINDOW_DAYS", "8", &data);
        assert!(result.is_err());
        assert_eq!(warnings, "");
    }

    #[test]
    fn retention_defaults_match_base_configmap() {
        // The server tests check that the base ConfigMap matches the code defaults
        let data = base_config_data();
        assert_eq!(
            data["FAIR_SHARE_WINDOW_DAYS"],
            DEFAULT_FAIR_SHARE_WINDOW_DAYS.to_string()
        );
        assert_eq!(
            data["USAGE_RETENTION_DAYS"],
            DEFAULT_USAGE_RETENTION_DAYS.to_string()
        );
    }

    // --- CONFIG_KEYS vs. k8s/base manifests ---

    fn read_base(path: &str) -> String {
        let full = format!("{}/../k8s/base/{}", env!("CARGO_MANIFEST_DIR"), path);
        std::fs::read_to_string(&full).unwrap_or_else(|e| panic!("{}: {}", full, e))
    }

    fn base_config_data() -> BTreeMap<String, String> {
        let cm: ConfigMap = serde_yaml::from_str(&read_base("configmap-cjob-config.yaml")).unwrap();
        cm.data.unwrap()
    }

    #[test]
    fn base_configmap_keys_are_all_known() {
        let unknown: Vec<String> = base_config_data()
            .into_keys()
            // Only documents the value hardcoded in the NetworkPolicy; no component reads it
            .filter(|k| k != "PROMETHEUS_NAMESPACE_LABEL")
            .filter(|k| find_key(k).is_none())
            .collect();
        assert!(unknown.is_empty(), "missing from CONFIG_KEYS: {:?}", unknown);
    }

    #[test]
    fn restart_targets_actually_receive_the_key() {
        // Restarting a component has no effect unless its Deployment injects the key
        for meta in CONFIG_KEYS {
            for component in meta.components {
                let manifest = read_base(&format!("{}/deployment.yaml", component));
                let injected = manifest
                    .lines()
                    .any(|l| l.trim() == format!("- name: {}", meta.key));
                assert!(injected, "{} is not injected into {}", meta.key, component);
            }
        }
    }

    // --- other keys are untouched ---

    #[test]
    fn unrelated_keys_skip_structural_validation() {
        let data = cm(&[("RESOURCE_FLAVORS", VALID), ("DEFAULT_FLAVOR", "cpu")]);
        let (result, warnings) = check("DISPATCH_BATCH_SIZE", "100", &data);
        assert!(result.is_ok());
        assert_eq!(warnings, "");
    }
}
