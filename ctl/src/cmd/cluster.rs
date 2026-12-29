use anyhow::{bail, Context, Result};
use k8s_openapi::api::core::v1::ConfigMap;
use kube::api::{Api, ApiResource, DynamicObject, GroupVersionKind, PostParams};
use serde_json::Value;
use std::io::{self, Write};
use tokio_postgres::Client;

use super::usage::ClusterTotals;
use crate::quantity::{parse_count, parse_cpu_to_millicores, parse_memory_to_mib};

/// Fallback when the ConfigMap cannot be read or the key is absent. Matches the
/// base ConfigMap and `Settings.CLUSTER_QUEUE_NAME` on the server side.
const DEFAULT_CLUSTER_QUEUE_NAME: &str = "cjob-cluster-queue";

/// Resolve the ClusterQueue name from the `cjob-config` ConfigMap.
///
/// ClusterQueue is cluster-scoped, so deployments that place several CJob
/// instances on one cluster must give each a distinct name via
/// `CLUSTER_QUEUE_NAME`. Hardcoding the name here would make cjobctl read a
/// different ClusterQueue than the Watcher (cjobctl.md §5.5).
async fn cluster_queue_name(k8s_client: &kube::Client, system_ns: &str) -> String {
    let cms: Api<ConfigMap> = Api::namespaced(k8s_client.clone(), system_ns);
    match cms.get("cjob-config").await {
        Ok(cm) => cm
            .data
            .and_then(|d| d.get("CLUSTER_QUEUE_NAME").cloned())
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| DEFAULT_CLUSTER_QUEUE_NAME.to_string()),
        Err(_) => DEFAULT_CLUSTER_QUEUE_NAME.to_string(),
    }
}

pub async fn resources(client: &Client) -> Result<()> {
    let rows = client
        .query(
            "SELECT node_name, cpu_millicores, memory_mib, gpu, flavor, updated_at \
             FROM node_resources ORDER BY flavor, node_name",
            &[],
        )
        .await?;

    if rows.is_empty() {
        println!("No node resource data found. Is the Watcher running?");
        return Ok(());
    }

    println!("=== Node Resources ===");
    println!(
        "{:<24} {:<14} {:>12} {:>14} {:>6} {:>22}",
        "NODE", "FLAVOR", "CPU (cores)", "Memory (GiB)", "GPU", "Updated"
    );
    for row in &rows {
        let name: &str = row.get(0);
        let cpu: i32 = row.get(1);
        let mem: i32 = row.get(2);
        let gpu: i32 = row.get(3);
        let flv: &str = row.get(4);
        let updated: chrono::DateTime<chrono::Utc> = row.get(5);
        println!(
            "{:<24} {:<14} {:>12} {:>14.1} {:>6} {:>22}",
            name,
            flv,
            cpu as f64 / 1000.0,
            mem as f64 / 1024.0,
            gpu,
            updated.format("%Y-%m-%d %H:%M:%S"),
        );
    }

    // Cluster totals
    let totals = client
        .query_one(
            "SELECT COALESCE(SUM(cpu_millicores), 0)::BIGINT, \
                    COALESCE(SUM(memory_mib), 0)::BIGINT, \
                    COALESCE(SUM(gpu), 0)::BIGINT \
             FROM node_resources",
            &[],
        )
        .await?;
    let total_cpu: i64 = totals.get(0);
    let total_mem: i64 = totals.get(1);
    let total_gpu: i64 = totals.get(2);

    println!();
    println!("=== Cluster Totals (for DRF normalization) ===");
    println!("CPU:    {} cores ({}m)", total_cpu / 1000, total_cpu);
    println!("Memory: {:.1} GiB ({} MiB)", total_mem as f64 / 1024.0, total_mem);
    println!("GPU:    {}", total_gpu);

    // Per-flavor totals and max per node.
    // CPU SUM is floored per-node to whole cores to reflect the bin-packing
    // constraint used by `cjobctl cluster set-quota` validation (fractional
    // leftover per node cannot host whole-core jobs).
    let flavor_rows = client
        .query(
            "SELECT flavor, \
                    SUM((cpu_millicores / 1000) * 1000)::BIGINT, \
                    SUM(memory_mib)::BIGINT, SUM(gpu)::BIGINT, \
                    MAX(cpu_millicores), MAX(memory_mib), MAX(gpu) \
             FROM node_resources GROUP BY flavor ORDER BY flavor",
            &[],
        )
        .await?;

    // Fetch DRF weights from flavor_quotas
    let weight_rows = client
        .query(
            "SELECT flavor, drf_weight FROM flavor_quotas",
            &[],
        )
        .await?;
    let weights: std::collections::HashMap<String, f64> = weight_rows
        .iter()
        .map(|r| (r.get::<_, String>(0), r.get::<_, f32>(1) as f64))
        .collect();

    if !flavor_rows.is_empty() {
        println!();
        println!("=== Per-Flavor Totals (set-quota reference) ===");
        println!(
            "{:<14} {:>12} {:>14} {:>6} {:>12}",
            "FLAVOR", "CPU (cores)", "Memory (GiB)", "GPU", "DRF Weight"
        );
        for row in &flavor_rows {
            let flv: &str = row.get(0);
            let cpu: i64 = row.get(1);
            let mem: i64 = row.get(2);
            let gpu: i64 = row.get(3);
            let w = weights.get(flv).copied().unwrap_or(1.0);
            println!(
                "{:<14} {:>12} {:>14.1} {:>6} {:>12}",
                flv, cpu / 1000, mem as f64 / 1024.0, gpu, w,
            );
        }

        println!();
        println!("=== Per-Flavor Max Node Allocatable ===");
        println!(
            "{:<14} {:>12} {:>14} {:>6}",
            "FLAVOR", "CPU (cores)", "Memory (GiB)", "GPU"
        );
        for row in &flavor_rows {
            let flv: &str = row.get(0);
            let mc: Option<i32> = row.get(4);
            let mm: Option<i32> = row.get(5);
            let mg: Option<i32> = row.get(6);
            if let (Some(mc), Some(mm), Some(mg)) = (mc, mm, mg) {
                println!(
                    "{:<14} {:>12} {:>14.1} {:>6}",
                    flv, mc / 1000, mm as f64 / 1024.0, mg,
                );
            }
        }
    }

    Ok(())
}

// ---------------------------------------------------------------------------
// show-quota
// ---------------------------------------------------------------------------

fn cluster_queue_api(k8s_client: &kube::Client) -> Api<DynamicObject> {
    let gvk = GroupVersionKind::gvk("kueue.x-k8s.io", "v1beta2", "ClusterQueue");
    let ar = ApiResource::from_gvk(&gvk);
    Api::all_with(k8s_client.clone(), &ar)
}

struct FlavorResourceQuota {
    name: String,
    nominal_quota: String,
}

struct FlavorQuota {
    name: String,
    resources: Vec<FlavorResourceQuota>,
}

fn extract_flavor_quotas(cq: &DynamicObject) -> Vec<FlavorQuota> {
    let mut flavors = Vec::new();

    if let Some(groups) = cq.data["spec"]["resourceGroups"].as_array() {
        for group in groups {
            if let Some(flavor_list) = group["flavors"].as_array() {
                for flavor in flavor_list {
                    let flavor_name = flavor["name"].as_str().unwrap_or("unknown").to_string();
                    let mut resources = Vec::new();

                    if let Some(res_list) = flavor["resources"].as_array() {
                        for res in res_list {
                            let name = res["name"].as_str().unwrap_or("").to_string();
                            let nominal = res["nominalQuota"]
                                .as_str()
                                .unwrap_or("(not set)")
                                .to_string();
                            resources.push(FlavorResourceQuota {
                                name,
                                nominal_quota: nominal,
                            });
                        }
                    }

                    flavors.push(FlavorQuota {
                        name: flavor_name,
                        resources,
                    });
                }
            }
        }
    }

    flavors
}

fn resource_display_name(name: &str) -> &str {
    match name {
        "cpu" => "CPU",
        "memory" => "Memory",
        "nvidia.com/gpu" => "GPU",
        _ => name,
    }
}

pub async fn show_quota(k8s_client: &kube::Client, system_ns: &str) -> Result<()> {
    let queue_name = cluster_queue_name(k8s_client, system_ns).await;
    let api = cluster_queue_api(k8s_client);
    let cq = api
        .get(&queue_name)
        .await
        .context("Failed to get ClusterQueue")?;

    let flavors = extract_flavor_quotas(&cq);

    println!("=== ClusterQueue nominalQuota ({}) ===", queue_name);

    for flavor in &flavors {
        println!();
        println!("[{}]", flavor.name);
        for res in &flavor.resources {
            let label = resource_display_name(&res.name);
            println!(
                "  {:<7} {}",
                format!("{}:", label),
                res.nominal_quota,
            );
        }
    }

    Ok(())
}

// ---------------------------------------------------------------------------
// set-quota
// ---------------------------------------------------------------------------

fn validate_memory_format(s: &str) -> Result<()> {
    // Accept Kubernetes quantity formats: digits followed by Ki/Mi/Gi/Ti
    let suffixes = ["Ti", "Gi", "Mi", "Ki"];
    for suffix in &suffixes {
        if let Some(num_part) = s.strip_suffix(suffix) {
            if num_part.parse::<u64>().is_ok() {
                return Ok(());
            }
        }
    }
    // Also accept plain integer (bytes) — unlikely but valid in K8s
    if s.parse::<u64>().is_ok() {
        return Ok(());
    }
    bail!(
        "Invalid memory format: '{}'. Use a Kubernetes quantity like '1000Gi', '512Mi', etc.",
        s
    );
}

fn confirm(prompt: &str) -> bool {
    print!("{} [y/N]: ", prompt);
    io::stdout().flush().ok();
    let mut input = String::new();
    if io::stdin().read_line(&mut input).is_err() {
        return false;
    }
    matches!(input.trim(), "y" | "Y" | "yes" | "Yes")
}

// The flavor and its three optional resource values are a flat CLI surface;
// bundling them into a struct would only move the argument list elsewhere.
#[allow(clippy::too_many_arguments)]
pub async fn set_quota(
    db_client: &Client,
    k8s_client: &kube::Client,
    system_ns: &str,
    flavor: &str,
    cpu: Option<u32>,
    memory: Option<&str>,
    gpu: Option<u32>,
    force: bool,
) -> Result<()> {
    if cpu.is_none() && memory.is_none() && gpu.is_none() {
        bail!("Specify at least one of --cpu, --memory, or --gpu.");
    }

    // Validate memory format
    if let Some(mem) = memory {
        validate_memory_format(mem)?;
    }

    // Verify flavor exists in ClusterQueue before proceeding
    let queue_name = cluster_queue_name(k8s_client, system_ns).await;
    let api = cluster_queue_api(k8s_client);
    let cq = api
        .get(&queue_name)
        .await
        .context("Failed to get ClusterQueue")?;

    let flavor_quotas = extract_flavor_quotas(&cq);
    let current_flavor = flavor_quotas
        .iter()
        .find(|f| f.name == flavor)
        .with_context(|| {
            let available: Vec<&str> = flavor_quotas.iter().map(|f| f.name.as_str()).collect();
            format!(
                "Flavor '{}' not found in ClusterQueue. Available flavors: {}",
                flavor,
                available.join(", "),
            )
        })?;

    // Fetch allocatable totals for the flavor (Kueue name = DB name)
    let totals = ClusterTotals::from_db_by_flavor(db_client, flavor).await;
    let alloc_cpu_cores = totals.cpu_millicores / 1000;
    let alloc_mem_mib = totals.memory_mib;
    let alloc_gpu = totals.gpus;

    let mut exceeds = false;

    // Validate CPU
    if let Some(c) = cpu {
        if (c as i64) > alloc_cpu_cores {
            exceeds = true;
            eprintln!(
                "Error: CPU {} exceeds '{}' effective node allocatable total ({} cores)",
                c, flavor, alloc_cpu_cores,
            );
        } else if (c as i64) < alloc_cpu_cores / 10 {
            eprintln!(
                "Warning: CPU {} is very small compared to '{}' effective node allocatable total ({} cores)",
                c, flavor, alloc_cpu_cores,
            );
        }
    }

    // Validate memory
    if let Some(mem) = memory {
        let mem_mib = parse_memory_to_mib(mem)
            .with_context(|| format!("Memory quantity out of range: '{}'", mem))?;
        if mem_mib > alloc_mem_mib {
            exceeds = true;
            eprintln!(
                "Error: Memory {} exceeds '{}' effective node allocatable total ({:.1} GiB)",
                mem, flavor,
                alloc_mem_mib as f64 / 1024.0,
            );
        } else if mem_mib < alloc_mem_mib / 10 {
            eprintln!(
                "Warning: Memory {} is very small compared to '{}' effective node allocatable total ({:.1} GiB)",
                mem, flavor,
                alloc_mem_mib as f64 / 1024.0,
            );
        }
    }

    // Validate GPU
    if let Some(g) = gpu {
        if (g as i64) > alloc_gpu {
            exceeds = true;
            eprintln!(
                "Error: GPU {} exceeds '{}' effective node allocatable total ({})",
                g, flavor, alloc_gpu,
            );
        } else if alloc_gpu > 0 && (g as i64) < alloc_gpu / 10 {
            eprintln!(
                "Warning: GPU {} is very small compared to '{}' effective node allocatable total ({})",
                g, flavor, alloc_gpu,
            );
        }
    }

    if exceeds && !force {
        bail!("Specified values exceed effective cluster allocatable totals. Use --force to override.");
    }

    // Show current → new (only for specified resources)
    println!(
        "=== ClusterQueue nominalQuota change [{}] ===",
        flavor,
    );

    let current_cpu = current_flavor
        .resources
        .iter()
        .find(|r| r.name == "cpu")
        .map(|r| r.nominal_quota.as_str())
        .unwrap_or("(not set)");
    let current_memory = current_flavor
        .resources
        .iter()
        .find(|r| r.name == "memory")
        .map(|r| r.nominal_quota.as_str())
        .unwrap_or("(not set)");
    let current_gpu = current_flavor
        .resources
        .iter()
        .find(|r| r.name == "nvidia.com/gpu")
        .map(|r| r.nominal_quota.as_str());

    match cpu {
        Some(c) => println!("CPU:    {} → {}", current_cpu, c),
        None => println!("CPU:    {} (unchanged)", current_cpu),
    }
    match memory {
        Some(m) => println!("Memory: {} → {}", current_memory, m),
        None => println!("Memory: {} (unchanged)", current_memory),
    }
    match gpu {
        Some(g) => println!(
            "GPU:    {} → {}",
            current_gpu.unwrap_or("(not set)"),
            g,
        ),
        None => {
            if let Some(cur_gpu) = current_gpu {
                println!("GPU:    {} (unchanged)", cur_gpu);
            }
        }
    }

    if !confirm("Apply this change?") {
        println!("Aborted.");
        return Ok(());
    }

    // Build updated ClusterQueue
    let mut cq = cq;
    let spec = cq
        .data
        .as_object_mut()
        .and_then(|d| d.get_mut("spec"))
        .context("ClusterQueue has no spec")?;

    let groups = spec["resourceGroups"]
        .as_array_mut()
        .context("ClusterQueue has no resourceGroups")?;

    // Find the target flavor by name within resourceGroups
    let flavor_resources = groups
        .iter_mut()
        .flat_map(|g| {
            g["flavors"]
                .as_array_mut()
                .into_iter()
                .flat_map(|fs| fs.iter_mut())
        })
        .find(|f| f["name"].as_str() == Some(flavor))
        .and_then(|f| f["resources"].as_array_mut())
        .context("Failed to locate flavor resources in ClusterQueue")?;

    // Update only specified resources
    for res in flavor_resources.iter_mut() {
        match res["name"].as_str() {
            Some("cpu") => {
                if let Some(c) = cpu {
                    res["nominalQuota"] = Value::String(c.to_string());
                }
            }
            Some("memory") => {
                if let Some(m) = memory {
                    res["nominalQuota"] = Value::String(m.to_string());
                }
            }
            Some("nvidia.com/gpu") => {
                if let Some(g) = gpu {
                    if g > 0 {
                        res["nominalQuota"] = Value::String(g.to_string());
                    }
                }
            }
            _ => {}
        }
    }

    // Handle GPU addition/removal
    if let Some(g) = gpu {
        let has_gpu = flavor_resources
            .iter()
            .any(|r| r["name"].as_str() == Some("nvidia.com/gpu"));

        if g == 0 {
            // Remove GPU entry
            flavor_resources.retain(|r| r["name"].as_str() != Some("nvidia.com/gpu"));

            // Also remove from coveredResources
            if let Some(covered) = groups
                .get_mut(0)
                .and_then(|g| g["coveredResources"].as_array_mut())
            {
                covered.retain(|v| v.as_str() != Some("nvidia.com/gpu"));
            }
        } else if !has_gpu {
            // Add GPU entry
            flavor_resources.push(serde_json::json!({
                "name": "nvidia.com/gpu",
                "nominalQuota": g.to_string(),
            }));

            // Add to coveredResources
            if let Some(covered) = groups
                .get_mut(0)
                .and_then(|g| g["coveredResources"].as_array_mut())
            {
                if !covered.iter().any(|v| v.as_str() == Some("nvidia.com/gpu")) {
                    covered.push(Value::String("nvidia.com/gpu".to_string()));
                }
            }
        }
    }

    // Apply update
    let pp = PostParams::default();
    api.replace(&queue_name, &pp, &cq)
        .await
        .context("Failed to update ClusterQueue")?;

    println!(
        "ClusterQueue '{}' flavor '{}' updated successfully.",
        queue_name, flavor,
    );

    Ok(())
}

// ---------------------------------------------------------------------------
// flavor-usage
// ---------------------------------------------------------------------------

struct FlavorResource {
    flavor: String,
    resource: String,
    nominal: String,
    reserved: String,
}

pub async fn flavor_usage(k8s_client: &kube::Client, system_ns: &str) -> Result<()> {
    let queue_name = cluster_queue_name(k8s_client, system_ns).await;
    let api = cluster_queue_api(k8s_client);
    let cq = api
        .get(&queue_name)
        .await
        .context("Failed to get ClusterQueue")?;

    // Extract nominalQuota from spec
    let mut entries: Vec<FlavorResource> = Vec::new();
    if let Some(groups) = cq.data["spec"]["resourceGroups"].as_array() {
        for group in groups {
            if let Some(flavors) = group["flavors"].as_array() {
                for flavor in flavors {
                    let flavor_name = flavor["name"].as_str().unwrap_or("unknown");
                    if let Some(resources) = flavor["resources"].as_array() {
                        for res in resources {
                            let res_name = res["name"].as_str().unwrap_or("").to_string();
                            let nominal = res["nominalQuota"].as_str().unwrap_or("0").to_string();
                            entries.push(FlavorResource {
                                flavor: flavor_name.to_string(),
                                resource: res_name,
                                nominal,
                                reserved: "0".to_string(),
                            });
                        }
                    }
                }
            }
        }
    }

    // Extract reserved from status.flavorsReservation
    if let Some(reservations) = cq.data["status"]["flavorsReservation"].as_array() {
        for fr in reservations {
            let flavor_name = fr["name"].as_str().unwrap_or("");
            if let Some(resources) = fr["resources"].as_array() {
                for res in resources {
                    let res_name = res["name"].as_str().unwrap_or("");
                    let borrowed = res["borrowed"].as_str().unwrap_or("0");
                    let total_str = res["total"].as_str().unwrap_or("0");
                    // total includes borrowed; use total as reserved
                    let reserved = total_str;
                    for entry in &mut entries {
                        if entry.flavor == flavor_name && entry.resource == res_name {
                            entry.reserved = reserved.to_string();
                            let _ = borrowed; // available for future use
                        }
                    }
                }
            }
        }
    }

    println!("=== ResourceFlavor Usage ({}) ===", queue_name);
    println!(
        "{:<16} {:<18} {:>10} {:>10} {:>8}",
        "FLAVOR", "RESOURCE", "RESERVED", "NOMINAL", "USAGE"
    );

    for entry in &entries {
        let usage_str = format_quota_usage(&entry.resource, &entry.reserved, &entry.nominal);

        println!(
            "{:<16} {:<18} {:>10} {:>10} {:>8}",
            entry.flavor, entry.resource, entry.reserved, entry.nominal, usage_str
        );
    }

    Ok(())
}

/// Format reserved / nominal as a percentage. "-" if either value cannot be parsed.
fn format_quota_usage(resource: &str, reserved: &str, nominal: &str) -> String {
    let parse = |s: &str| match resource {
        "cpu" => parse_cpu_to_millicores(s),
        "memory" => parse_memory_to_mib(s),
        _ => parse_count(s), // GPUs
    };
    match (parse(reserved), parse(nominal)) {
        (Some(reserved), Some(nominal)) if nominal > 0 => {
            format!("{:.1}%", reserved as f64 / nominal as f64 * 100.0)
        }
        (Some(reserved), Some(_)) if reserved > 0 => "∞".to_string(),
        _ => "-".to_string(),
    }
}

// ---------------------------------------------------------------------------
// set-drf-weight
// ---------------------------------------------------------------------------

pub async fn set_drf_weight(client: &Client, flavor: &str, weight: f64) -> Result<()> {
    if weight <= 0.0 {
        bail!("DRF weight must be > 0");
    }

    let weight_f32 = weight as f32;
    let count = client
        .execute(
            "UPDATE flavor_quotas SET drf_weight = $1 WHERE flavor = $2",
            &[&weight_f32, &flavor],
        )
        .await?;

    if count == 0 {
        bail!(
            "Flavor '{}' not found in flavor_quotas. \
             Ensure the Watcher has synced the ClusterQueue.",
            flavor,
        );
    }

    println!("DRF weight for flavor '{}' set to {}", flavor, weight);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::format_quota_usage;

    #[test]
    fn format_quota_usage_handles_each_resource() {
        for (resource, reserved, nominal, expected) in [
            ("cpu", "48", "256", "18.8%"),
            ("cpu", "500m", "2", "25.0%"),
            ("cpu", "512", "1k", "51.2%"),
            ("memory", "192Gi", "1000Gi", "19.2%"),
            ("memory", "512Mi", "2G", "26.8%"),
            ("nvidia.com/gpu", "2", "4", "50.0%"),
        ] {
            assert_eq!(format_quota_usage(resource, reserved, nominal), expected);
        }
    }

    #[test]
    fn format_quota_usage_without_percentage() {
        assert_eq!(format_quota_usage("nvidia.com/gpu", "0", "0"), "-");
        assert_eq!(format_quota_usage("cpu", "1", "0"), "∞");
        // Not "∞" or "0.0%", which would mean that the value is 0
        assert_eq!(format_quota_usage("memory", "1Gi", "500X"), "-");
        assert_eq!(format_quota_usage("memory", "500X", "1Gi"), "-");
    }
}
