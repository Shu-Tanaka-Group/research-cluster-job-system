mod auth;
mod client;
mod config;
mod display;
mod job_ids;
mod logs;
mod quantity;

use anyhow::Result;
use clap::{Parser, Subcommand};
use quantity::{parse_count, parse_cpu_to_millicores, parse_memory_to_mib};

#[derive(Parser)]
#[command(name = "cjob", about = "CJob - Job queue system CLI", version)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Submit a job
    Add {
        /// Command (specify after --)
        #[arg(trailing_var_arg = true, required = true)]
        command: Vec<String>,

        /// CPU resource (e.g. "2")
        #[arg(long, default_value = "1")]
        cpu: String,

        /// Memory resource (e.g. "4Gi")
        #[arg(long, default_value = "1Gi")]
        memory: String,

        /// Number of GPUs (e.g. 1)
        #[arg(long, default_value = "0")]
        gpu: u32,

        /// ResourceFlavor name (e.g. "cpu", "gpu-a100")
        #[arg(long)]
        flavor: Option<String>,

        /// Time limit (e.g. 3600, 1h, 6h, 1d, 3d)
        #[arg(long = "time-limit")]
        time_limit: Option<String>,

        /// Container image for the Job Pod (overrides the flavor default)
        #[arg(long)]
        image: Option<String>,
    },
    /// Submit a parameter sweep
    Sweep {
        /// Number of tasks
        #[arg(short = 'n', long = "count")]
        count: u32,

        /// Parallelism
        #[arg(long = "parallel", default_value = "1")]
        parallel: u32,

        /// Time limit (e.g. 3600, 1h, 6h, 1d, 3d)
        #[arg(long = "time-limit")]
        time_limit: Option<String>,

        /// CPU resource (e.g. "2")
        #[arg(long, default_value = "1")]
        cpu: String,

        /// Memory resource (e.g. "4Gi")
        #[arg(long, default_value = "1Gi")]
        memory: String,

        /// Number of GPUs (e.g. 1)
        #[arg(long, default_value = "0")]
        gpu: u32,

        /// ResourceFlavor name (e.g. "cpu", "gpu-a100")
        #[arg(long)]
        flavor: Option<String>,

        /// Container image for the Job Pod (overrides the flavor default)
        #[arg(long)]
        image: Option<String>,

        /// Command (specify after --)
        #[arg(trailing_var_arg = true, required = true)]
        command: Vec<String>,
    },
    /// List jobs
    List {
        /// Filter by status
        #[arg(long)]
        status: Option<String>,

        /// Filter by flavor
        #[arg(long)]
        flavor: Option<String>,

        /// Filter by time_limit range (e.g. 6h:12h, :12h, 6h:)
        #[arg(long = "time-limit")]
        time_limit: Option<String>,

        /// Output format (ids: print job IDs comma-separated)
        #[arg(long)]
        format: Option<String>,

        /// Limit the number of results
        #[arg(long)]
        limit: Option<u32>,

        /// Display in descending JOB_ID order
        #[arg(long)]
        reverse: bool,

        /// Show all jobs
        #[arg(long)]
        all: bool,
    },
    /// Show job details
    Status {
        /// Job ID
        job_id: u32,
    },
    /// Cancel a job
    Cancel {
        /// Job ID (e.g. 1, 1-5, 1,3,5, 1-5,8,10-12)
        job_ids: String,
    },
    /// Hold job execution
    Hold {
        /// Job ID (e.g. 1, 1-5, 1,3,5, 1-5,8,10-12)
        job_ids: Option<String>,

        /// Hold all QUEUED jobs
        #[arg(long)]
        all: bool,
    },
    /// Re-queue held jobs
    Release {
        /// Job ID (e.g. 1, 1-5, 1,3,5, 1-5,8,10-12)
        job_ids: Option<String>,

        /// Re-queue all HELD jobs
        #[arg(long)]
        all: bool,
    },
    /// Modify job parameters
    Set {
        /// Job ID (e.g. 1, 1-5, 1,3,5, 1-5,8,10-12)
        job_ids: String,

        /// CPU resource (e.g. "2", "4")
        #[arg(long)]
        cpu: Option<String>,

        /// Memory resource (e.g. "4Gi", "16Gi")
        #[arg(long)]
        memory: Option<String>,

        /// Number of GPUs (e.g. 1)
        #[arg(long)]
        gpu: Option<u32>,

        /// ResourceFlavor name (e.g. "cpu-sub", "gpu-a100")
        #[arg(long)]
        flavor: Option<String>,

        /// Container image for the Job Pod
        #[arg(long)]
        image: Option<String>,

        /// Time limit (e.g. 3600, 1h, 6h, 1d, 3d)
        #[arg(long = "time-limit")]
        time_limit: Option<String>,
    },
    /// Delete completed jobs
    Delete {
        /// Job ID (e.g. 1, 1-5, 1,3,5)
        job_ids: Option<String>,

        /// Delete all completed jobs
        #[arg(long)]
        all: bool,
    },
    /// Show resource usage
    Usage,
    /// Reset all job history
    Reset,
    /// Show job logs
    Logs {
        /// Job ID
        job_id: u32,

        /// Follow logs in real time
        #[arg(long)]
        follow: bool,

        /// Sweep index
        #[arg(long)]
        index: Option<u32>,
    },
    /// Show available resource flavors
    Flavor {
        #[command(subcommand)]
        action: FlavorCommands,
    },
    /// Manage user settings
    Config {
        #[command(subcommand)]
        action: ConfigCommands,
    },
    /// Update CLI to the latest version
    Update {
        /// Include pre-release versions
        #[arg(long = "pre")]
        pre: bool,

        /// Skip confirmation
        #[arg(short = 'y', long = "yes")]
        yes: bool,

        /// List available versions
        #[arg(long = "list", conflicts_with = "version")]
        list: bool,

        /// Install a specific version
        #[arg(long = "version")]
        version: Option<String>,
    },
}

#[derive(Subcommand)]
enum FlavorCommands {
    /// List available flavors
    List,
    /// Show resource limits for a flavor
    Info {
        /// Flavor name (e.g. cpu, gpu)
        name: String,
    },
}

#[derive(Subcommand)]
enum ConfigCommands {
    /// Show all settings
    List,
    /// Add a value to a list setting
    Add {
        /// Table name (e.g. env)
        table: String,
        /// Key name (e.g. exclude)
        key: String,
        /// Value to add
        value: String,
    },
    /// Remove a value from a list setting
    Remove {
        /// Table name (e.g. env)
        table: String,
        /// Key name (e.g. exclude)
        key: String,
        /// Value to remove
        value: String,
    },
    /// Set a scalar setting value
    Set {
        /// Table name
        table: String,
        /// Key name
        key: String,
        /// Value to set
        value: String,
    },
    /// Unset a scalar setting value
    Unset {
        /// Table name
        table: String,
        /// Key name
        key: String,
    },
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();

    if let Commands::Update { pre, yes, list, version } = cli.command {
        let api_client = client::CjobClient::new_without_auth()?;
        return cmd_update(&api_client, pre, yes, list, version).await;
    }

    if let Commands::Flavor { action } = cli.command {
        let api_client = client::CjobClient::new_without_auth()?;
        return match action {
            FlavorCommands::List => cmd_flavor_list(&api_client).await,
            FlavorCommands::Info { name } => cmd_flavor_info(&api_client, &name).await,
        };
    }

    if let Commands::Config { action } = cli.command {
        return match action {
            ConfigCommands::List => cmd_config_list(),
            ConfigCommands::Add { table, key, value } => cmd_config_add(&table, &key, &value),
            ConfigCommands::Remove { table, key, value } => cmd_config_remove(&table, &key, &value),
            ConfigCommands::Set { table, key, value } => cmd_config_set(&table, &key, &value),
            ConfigCommands::Unset { table, key } => cmd_config_unset(&table, &key),
        };
    }

    let token = auth::read_token()?;
    let api_client = client::CjobClient::new(token)?;

    match cli.command {
        Commands::Add {
            command,
            cpu,
            memory,
            gpu,
            flavor,
            time_limit,
            image,
        } => cmd_add(&api_client, command, cpu, memory, gpu, flavor, time_limit, image).await,
        Commands::Sweep {
            count,
            parallel,
            time_limit,
            cpu,
            memory,
            gpu,
            flavor,
            image,
            command,
        } => cmd_sweep(&api_client, command, count, parallel, cpu, memory, gpu, flavor, time_limit, image).await,
        Commands::List { status, flavor, time_limit, format, limit, reverse, all } => {
            let (time_limit_ge, time_limit_lt) = match time_limit {
                Some(ref s) => parse_time_limit_range(s)?,
                None => (None, None),
            };
            cmd_list(&api_client, status.map(|s| s.to_uppercase()), flavor, time_limit_ge, time_limit_lt, format, limit, reverse, all).await
        },
        Commands::Status { job_id } => cmd_status(&api_client, job_id).await,
        Commands::Cancel { job_ids } => cmd_cancel(&api_client, &job_ids).await,
        Commands::Hold { job_ids, all } => cmd_hold(&api_client, job_ids, all).await,
        Commands::Release { job_ids, all } => cmd_release(&api_client, job_ids, all).await,
        Commands::Set { job_ids, cpu, memory, gpu, flavor, image, time_limit } => {
            cmd_set(&api_client, &job_ids, cpu, memory, gpu, flavor, image, time_limit).await
        },
        Commands::Delete { job_ids, all } => cmd_delete(&api_client, job_ids, all).await,
        Commands::Usage => cmd_usage(&api_client).await,
        Commands::Reset => cmd_reset(&api_client).await,
        Commands::Logs { job_id, follow, index } => logs::show_logs(job_id, follow, index, &api_client).await,
        Commands::Update { .. } => unreachable!(),
        Commands::Flavor { .. } => unreachable!(),
        Commands::Config { .. } => unreachable!(),
    }
}

/// Quote a command argument for safe embedding in a bash -lc string.
/// Uses double quotes so that shell variables (e.g. $CJOB_INDEX) expand
/// in the Job Pod. Characters special inside double quotes are escaped.
fn shell_quote(arg: &str) -> String {
    if !arg.is_empty()
        && !arg.contains(|c: char| c.is_whitespace() || "\"'\\$`!#&|;(){}".contains(c))
    {
        return arg.to_string();
    }
    let escaped = arg
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('`', "\\`")
        .replace('!', "\\!");
    format!("\"{}\"", escaped)
}

fn build_command_string(args: &[String]) -> String {
    args.iter()
        .map(|arg| shell_quote(arg))
        .collect::<Vec<_>>()
        .join(" ")
}

fn parse_duration(s: &str) -> Result<u32> {
    let s = s.trim();
    if let Ok(secs) = s.parse::<u32>() {
        return Ok(secs);
    }
    let (num_str, multiplier) = if s.ends_with('d') {
        (&s[..s.len() - 1], 86400u32)
    } else if s.ends_with('h') {
        (&s[..s.len() - 1], 3600u32)
    } else if s.ends_with('m') {
        (&s[..s.len() - 1], 60u32)
    } else if s.ends_with('s') {
        (&s[..s.len() - 1], 1u32)
    } else {
        anyhow::bail!("invalid duration: {} (e.g. 3600, 30m, 1h, 6h, 1d, 3d)", s);
    };
    let num: u32 = num_str.parse().map_err(|_| {
        anyhow::anyhow!("invalid duration: {} (e.g. 3600, 30m, 1h, 6h, 1d, 3d)", s)
    })?;
    num.checked_mul(multiplier)
        .ok_or_else(|| anyhow::anyhow!("duration too large: {}", s))
}

fn parse_time_limit_range(s: &str) -> Result<(Option<u32>, Option<u32>)> {
    let Some((min_str, max_str)) = s.split_once(':') else {
        anyhow::bail!(
            "invalid range format: {} (e.g. 6h:12h, :12h, 6h:)",
            s
        );
    };
    let ge = if min_str.is_empty() {
        None
    } else {
        Some(parse_duration(min_str)?)
    };
    let lt = if max_str.is_empty() {
        None
    } else {
        Some(parse_duration(max_str)?)
    };
    if ge.is_none() && lt.is_none() {
        anyhow::bail!("invalid range format: {} (e.g. 6h:12h, :12h, 6h:)", s);
    }
    if let (Some(g), Some(l)) = (ge, lt) {
        if g >= l {
            anyhow::bail!(
                "range lower bound must be less than upper bound: {}",
                s
            );
        }
    }
    Ok((ge, lt))
}

/// Pick the submitting pod's image from the two environment variables.
///
/// `CJOB_IMAGE` wins; `JUPYTER_IMAGE` is the JupyterHub-injected fallback.
/// An empty value counts as unset.
fn pick_fallback_image(cjob_image: Option<String>, jupyter_image: Option<String>) -> Option<String> {
    let non_empty = |v: String| if v.is_empty() { None } else { Some(v) };
    cjob_image
        .and_then(non_empty)
        .or_else(|| jupyter_image.and_then(non_empty))
}

/// Read the submitting pod's own image from the environment.
///
/// This is sent as `fallback_image` and is the lowest-priority source: the
/// Submit API prefers `--image` and the flavor default over it. Returning None
/// is not an error, because the flavor default may still resolve the image.
/// See docs/architecture/cli.md section 4.
fn submitting_pod_image() -> Option<String> {
    pick_fallback_image(
        std::env::var("CJOB_IMAGE").ok(),
        std::env::var("JUPYTER_IMAGE").ok(),
    )
}

async fn cmd_add(
    client: &client::CjobClient,
    command: Vec<String>,
    cpu: String,
    memory: String,
    gpu: u32,
    flavor: Option<String>,
    time_limit: Option<String>,
    image: Option<String>,
) -> Result<()> {
    let cwd = std::env::current_dir()?
        .to_string_lossy()
        .to_string();

    let fallback_image = submitting_pod_image();

    // Collect exported environment variables, filtering by user config
    let user_config = config::load()?;
    let env = config::filter_env(std::env::vars().collect(), &user_config);

    let cmd_str = build_command_string(&command);

    let time_limit_seconds = match time_limit {
        Some(ref s) => Some(parse_duration(s)?),
        None => None,
    };

    let req = client::JobSubmitRequest {
        command: cmd_str,
        image,
        fallback_image,
        cwd,
        env,
        resources: client::ResourceSpec {
            cpu,
            memory,
            gpu,
            flavor,
        },
        time_limit_seconds,
    };

    let resp = client.submit_job(&req).await?;
    println!("Submitted job {}. ({})", resp.job_id, resp.status);
    Ok(())
}

async fn cmd_sweep(
    client: &client::CjobClient,
    command: Vec<String>,
    count: u32,
    parallel: u32,
    cpu: String,
    memory: String,
    gpu: u32,
    flavor: Option<String>,
    time_limit: Option<String>,
    image: Option<String>,
) -> Result<()> {
    let cwd = std::env::current_dir()?
        .to_string_lossy()
        .to_string();

    let fallback_image = submitting_pod_image();

    // Collect exported environment variables, filtering by user config
    let user_config = config::load()?;
    let env = config::filter_env(std::env::vars().collect(), &user_config);

    // Replace _INDEX_ placeholder with $CJOB_INDEX before quoting.
    // Double-quote strategy ensures $CJOB_INDEX expands in the Job Pod.
    let quoted_args: Vec<String> = command
        .iter()
        .map(|arg| arg.replace("_INDEX_", "$CJOB_INDEX"))
        .collect();
    let cmd_str = build_command_string(&quoted_args);

    let time_limit_seconds = match time_limit {
        Some(ref s) => Some(parse_duration(s)?),
        None => None,
    };

    let req = client::SweepSubmitRequest {
        command: cmd_str,
        image,
        fallback_image,
        cwd,
        env,
        resources: client::ResourceSpec {
            cpu,
            memory,
            gpu,
            flavor,
        },
        completions: count,
        parallelism: parallel,
        time_limit_seconds,
    };

    let resp = client.submit_sweep(&req).await?;
    println!(
        "Submitted sweep {}. ({}, {} tasks, parallelism {})",
        resp.job_id, resp.status, count, parallel
    );
    Ok(())
}

const DEFAULT_LIST_LIMIT: u32 = 50;

async fn cmd_list(
    client: &client::CjobClient,
    status: Option<String>,
    flavor: Option<String>,
    time_limit_ge: Option<u32>,
    time_limit_lt: Option<u32>,
    format: Option<String>,
    limit: Option<u32>,
    reverse: bool,
    all: bool,
) -> Result<()> {
    if let Some(0) = limit {
        anyhow::bail!("--limit must be at least 1");
    }
    if let Some(ref f) = format {
        if f != "ids" {
            anyhow::bail!("--format must be 'ids'");
        }
    }

    let effective_limit = if all {
        None
    } else {
        Some(limit.unwrap_or(DEFAULT_LIST_LIMIT))
    };
    let order = if reverse { "desc" } else { "asc" };

    let resp = client
        .list_jobs(status.as_deref(), flavor.as_deref(), time_limit_ge, time_limit_lt, effective_limit, Some(order))
        .await?;

    if format.as_deref() == Some("ids") {
        display::print_job_ids(&resp.jobs);
    } else {
        display::print_job_table(&resp.jobs);

        if let Some(lim) = effective_limit {
            if resp.total_count > lim {
                eprintln!(
                    "(Showing {} of {} jobs. Use --all to show all.)",
                    lim, resp.total_count
                );
            }
        }
    }

    Ok(())
}

async fn cmd_status(client: &client::CjobClient, job_id: u32) -> Result<()> {
    let resp = client.get_job(job_id).await?;
    display::print_job_detail(&resp);
    Ok(())
}

async fn cmd_cancel(client: &client::CjobClient, job_ids_expr: &str) -> Result<()> {
    let ids = job_ids::parse_job_ids(job_ids_expr)?;

    if ids.len() == 1 {
        let resp = client.cancel_single(ids[0]).await?;
        let status = resp
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown");
        println!("Job {}: {}", ids[0], status);
    } else {
        let resp = client.cancel_bulk(&ids).await?;
        if !resp.cancelled.is_empty() {
            println!("Cancelled: {:?}", resp.cancelled);
        }
        if !resp.skipped.is_empty() {
            println!("Skipped (already completed or cancelled): {:?}", resp.skipped);
        }
        if !resp.not_found.is_empty() {
            println!("Not found: {:?}", resp.not_found);
        }
    }
    Ok(())
}

async fn cmd_hold(
    client: &client::CjobClient,
    job_ids_expr: Option<String>,
    all: bool,
) -> Result<()> {
    let job_ids = if all {
        None
    } else if let Some(expr) = job_ids_expr {
        Some(job_ids::parse_job_ids(&expr)?)
    } else {
        anyhow::bail!("specify job_id or use --all");
    };

    if let Some(ref ids) = job_ids {
        if ids.len() == 1 {
            let resp = client.hold_single(ids[0]).await?;
            let status = resp
                .get("status")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            println!("Job {}: {}", ids[0], status);
            return Ok(());
        }
    }

    let resp = client.hold_bulk(job_ids).await?;
    if !resp.held.is_empty() {
        println!("Held: {:?}", resp.held);
    }
    if !resp.skipped.is_empty() {
        println!("Skipped (not QUEUED): {:?}", resp.skipped);
    }
    if !resp.not_found.is_empty() {
        println!("Not found: {:?}", resp.not_found);
    }
    Ok(())
}

async fn cmd_release(
    client: &client::CjobClient,
    job_ids_expr: Option<String>,
    all: bool,
) -> Result<()> {
    let job_ids = if all {
        None
    } else if let Some(expr) = job_ids_expr {
        Some(job_ids::parse_job_ids(&expr)?)
    } else {
        anyhow::bail!("specify job_id or use --all");
    };

    if let Some(ref ids) = job_ids {
        if ids.len() == 1 {
            let resp = client.release_single(ids[0]).await?;
            let status = resp
                .get("status")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            println!("Job {}: {}", ids[0], status);
            return Ok(());
        }
    }

    let resp = client.release_bulk(job_ids).await?;
    if !resp.released.is_empty() {
        println!("Released: {:?}", resp.released);
    }
    if !resp.skipped.is_empty() {
        println!("Skipped (not HELD): {:?}", resp.skipped);
    }
    if !resp.not_found.is_empty() {
        println!("Not found: {:?}", resp.not_found);
    }
    Ok(())
}

async fn cmd_set(
    client: &client::CjobClient,
    job_ids_expr: &str,
    cpu: Option<String>,
    memory: Option<String>,
    gpu: Option<u32>,
    flavor: Option<String>,
    image: Option<String>,
    time_limit: Option<String>,
) -> Result<()> {
    if cpu.is_none()
        && memory.is_none()
        && gpu.is_none()
        && flavor.is_none()
        && image.is_none()
        && time_limit.is_none()
    {
        anyhow::bail!(
            "specify at least one parameter to modify (--cpu, --memory, --gpu, --flavor, --image, --time-limit)"
        );
    }

    let time_limit_seconds = match time_limit {
        Some(ref s) => Some(parse_duration(s)?),
        None => None,
    };

    let ids = job_ids::parse_job_ids(job_ids_expr)?;

    if ids.len() == 1 {
        let params = client::SetParams {
            cpu,
            memory,
            gpu,
            flavor,
            image,
            time_limit_seconds,
        };
        let resp = client.set_single(ids[0], &params).await?;
        let status = resp
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown");
        println!("Job {}: {}", ids[0], status);
        // Only present when the image actually changed (e.g. a --flavor change
        // re-resolved it to the new flavor's default).
        if let Some(new_image) = resp.get("image").and_then(|v| v.as_str()) {
            println!("image: {}", new_image);
        }
    } else {
        let req = client::SetRequest {
            job_ids: ids,
            cpu,
            memory,
            gpu,
            flavor,
            image,
            time_limit_seconds,
        };
        let resp = client.set_bulk(&req).await?;
        if !resp.modified.is_empty() {
            println!("Modified: {:?}", resp.modified);
        }
        if !resp.skipped.is_empty() {
            println!("Skipped (not QUEUED / HELD): {:?}", resp.skipped);
        }
        if !resp.not_found.is_empty() {
            println!("Not found: {:?}", resp.not_found);
        }
        if let Some(ref new_image) = resp.image {
            println!("image: {}", new_image);
        }
    }
    Ok(())
}

async fn cmd_delete(
    client: &client::CjobClient,
    job_ids_expr: Option<String>,
    all: bool,
) -> Result<()> {
    let job_ids = if all {
        None
    } else if let Some(expr) = job_ids_expr {
        Some(job_ids::parse_job_ids(&expr)?)
    } else {
        anyhow::bail!("specify job_id or use --all");
    };

    let resp = client.delete_jobs(job_ids).await?;

    if !resp.deleted.is_empty() {
        // Delete log directories for deleted jobs
        for log_dir in &resp.log_dirs {
            let _ = std::fs::remove_dir_all(log_dir);
        }
        println!("Deleted: {:?}", resp.deleted);
    }
    for item in &resp.skipped {
        match item.reason.as_str() {
            "running" => println!(
                "Job {}: cannot delete while running. Run cjob cancel first.",
                item.job_id
            ),
            "held" => println!(
                "Job {}: cannot delete while held. Run cjob cancel or cjob release first.",
                item.job_id
            ),
            "deleting" => println!(
                "Job {}: cannot delete during reset",
                item.job_id
            ),
            _ => println!("Job {}: skipped ({})", item.job_id, item.reason),
        }
    }
    if !resp.not_found.is_empty() {
        println!("Not found: {:?}", resp.not_found);
    }
    Ok(())
}

async fn cmd_reset(client: &client::CjobClient) -> Result<()> {
    // Check current job status
    let list_resp = client.list_jobs(None, None, None, None, None, None).await?;

    // Check for DELETING jobs
    let has_deleting = list_resp.jobs.iter().any(|j| j.status == "DELETING");
    if has_deleting {
        println!("Previous reset is still in progress. Please wait and try again.");
        return Ok(());
    }

    // Check for active jobs
    let active: Vec<u32> = list_resp
        .jobs
        .iter()
        .filter(|j| matches!(j.status.as_str(), "QUEUED" | "DISPATCHING" | "DISPATCHED" | "RUNNING" | "HELD"))
        .map(|j| j.job_id)
        .collect();
    if !active.is_empty() {
        println!("Cannot reset: there are incomplete jobs.");
        let active_str: Vec<String> = active.iter().map(|id| id.to_string()).collect();
        println!("Pending jobs: {}", active_str.join(", "));
        return Ok(());
    }

    let total = list_resp.jobs.len();
    if total == 0 {
        println!("No jobs to reset.");
        return Ok(());
    }

    // Confirmation prompt
    if !confirm(&format!("Delete all {} jobs and their logs. Are you sure?", total))? {
        println!("Aborted.");
        return Ok(());
    }

    // Delete log directory before API call
    let _ = std::fs::remove_dir_all(&list_resp.log_base_dir);

    // Call reset API
    client.reset().await?;
    println!("Reset started. Please wait for background cleanup to complete.");
    Ok(())
}

async fn cmd_usage(client: &client::CjobClient) -> Result<()> {
    let resp = client.get_usage().await?;

    if let Some(ref q) = resp.resource_quota {
        println!("\nResource Quota");
        println!("{}", "─".repeat(50));
        println!(
            "  {:<10} {:>10} {:>10} {:>10} {:>8}",
            "Resource", "Used", "Hard", "Remaining", "Use%"
        );

        // CPU row
        let used_cpu = q.used_cpu_millicores as f64 / 1000.0;
        let hard_cpu = q.hard_cpu_millicores as f64 / 1000.0;
        let remaining_cpu = (q.hard_cpu_millicores - q.used_cpu_millicores) as f64 / 1000.0;
        let pct_cpu = if q.hard_cpu_millicores > 0 {
            used_cpu / hard_cpu * 100.0
        } else {
            0.0
        };
        println!(
            "  {:<10} {:>10.1} {:>10.1} {:>10.1} {:>7.1}%",
            "CPU", used_cpu, hard_cpu, remaining_cpu, pct_cpu
        );

        // Memory row
        let used_gib = q.used_memory_mib as f64 / 1024.0;
        let hard_gib = q.hard_memory_mib as f64 / 1024.0;
        let remaining_gib = (q.hard_memory_mib - q.used_memory_mib) as f64 / 1024.0;
        let pct_mem = if q.hard_memory_mib > 0 {
            used_gib / hard_gib * 100.0
        } else {
            0.0
        };
        let used_mem_str = format!("{:.0}Gi", used_gib);
        let hard_mem_str = format!("{:.0}Gi", hard_gib);
        let remaining_mem_str = format!("{:.0}Gi", remaining_gib);
        println!(
            "  {:<10} {:>10} {:>10} {:>10} {:>7.1}%",
            "Memory", used_mem_str, hard_mem_str, remaining_mem_str, pct_mem
        );

        // GPU row (hidden when hard_gpu == 0)
        if q.hard_gpu > 0 {
            let pct_gpu = q.used_gpu as f64 / q.hard_gpu as f64 * 100.0;
            println!(
                "  {:<10} {:>10} {:>10} {:>10} {:>7.1}%",
                "GPU", q.used_gpu, q.hard_gpu, q.hard_gpu - q.used_gpu, pct_gpu
            );
        }

        // Jobs row (hidden when hard_count is None)
        if let Some(hard) = q.hard_count {
            let used = q.used_count.unwrap_or(0);
            if hard > 0 {
                let pct = used as f64 / hard as f64 * 100.0;
                println!(
                    "  {:<10} {:>10} {:>10} {:>10} {:>7.1}%",
                    "Jobs", used, hard, hard - used, pct
                );
            }
        }
    }

    println!(
        "\nResource Usage (past {} days)",
        resp.window_days
    );
    println!("{}", "─".repeat(50));

    if resp.daily.is_empty() {
        println!("  No usage data.");
    } else {
        // Check if GPU column is needed
        let has_gpu = resp.total_gpu_seconds > 0;

        if has_gpu {
            println!(
                "  {:<12} {:>14} {:>14} {:>10}",
                "Date", "CPU (core·h)", "Mem (GiB·h)", "GPU (h)"
            );
        } else {
            println!(
                "  {:<12} {:>14} {:>14}",
                "Date", "CPU (core·h)", "Mem (GiB·h)"
            );
        }

        for d in &resp.daily {
            let cpu_h = d.cpu_millicores_seconds as f64 / 1000.0 / 3600.0;
            let mem_h = d.memory_mib_seconds as f64 / 1024.0 / 3600.0;
            if has_gpu {
                let gpu_h = d.gpu_seconds as f64 / 3600.0;
                println!("  {:<12} {:>14.1} {:>14.1} {:>10.1}", d.date, cpu_h, mem_h, gpu_h);
            } else {
                println!("  {:<12} {:>14.1} {:>14.1}", d.date, cpu_h, mem_h);
            }
        }

        println!("  {}", "─".repeat(48));

        let total_cpu_h = resp.total_cpu_millicores_seconds as f64 / 1000.0 / 3600.0;
        let total_mem_h = resp.total_memory_mib_seconds as f64 / 1024.0 / 3600.0;
        if has_gpu {
            let total_gpu_h = resp.total_gpu_seconds as f64 / 3600.0;
            println!("  {:<12} {:>14.1} {:>14.1} {:>10.1}", "Total", total_cpu_h, total_mem_h, total_gpu_h);
        } else {
            println!("  {:<12} {:>14.1} {:>14.1}", "Total", total_cpu_h, total_mem_h);
        }
    }

    println!();
    Ok(())
}

fn confirm(message: &str) -> Result<bool> {
    eprint!("{} [y/N] ", message);
    std::io::Write::flush(&mut std::io::stderr())?;
    let mut input = String::new();
    std::io::stdin().read_line(&mut input)?;
    Ok(input.trim().to_lowercase() == "y")
}

async fn cmd_update(
    client: &client::CjobClient,
    pre: bool,
    yes: bool,
    list: bool,
    version: Option<String>,
) -> Result<()> {
    let current_version = env!("CARGO_PKG_VERSION");

    if list {
        return cmd_update_list(client, pre, current_version).await;
    }

    let target_version = if let Some(ref v) = version {
        v.clone()
    } else if pre {
        let resp = client.get_cli_versions().await?;
        match resp.versions.first() {
            Some(v) => v.clone(),
            None => anyhow::bail!("no versions available"),
        }
    } else {
        let resp = client.get_cli_version().await?;
        resp.version
    };

    if current_version == target_version {
        println!("Already up to date ({})", current_version);
        return Ok(());
    }

    if !yes {
        if !confirm(&format!(
            "Update? {} -> {}",
            current_version, target_version
        ))? {
            println!("Aborted.");
            return Ok(());
        }
    }

    let binary = client.download_cli_binary(Some(&target_version)).await?;
    replace_binary(&binary)?;

    println!("Update complete. ({})", target_version);
    Ok(())
}

async fn cmd_update_list(
    client: &client::CjobClient,
    pre: bool,
    current_version: &str,
) -> Result<()> {
    let resp = client.get_cli_versions().await?;

    let versions: Vec<&str> = if pre {
        resp.versions.iter().map(|s| s.as_str()).collect()
    } else {
        resp.versions.iter().filter(|v| !v.contains('-')).map(|s| s.as_str()).collect()
    };

    if versions.is_empty() {
        println!("No versions available.");
        return Ok(());
    }

    for v in &versions {
        let mut markers = Vec::new();
        if *v == resp.latest {
            markers.push("latest");
        }
        if *v == current_version {
            markers.push("current");
        }
        if markers.is_empty() {
            println!("{}", v);
        } else {
            println!("{} ({})", v, markers.join(", "));
        }
    }

    Ok(())
}

async fn cmd_flavor_list(client: &client::CjobClient) -> Result<()> {
    let resp = client.get_flavors().await?;

    println!(
        "{:<16} {:<6} {:<8} {:<34} {}",
        "NAME", "GPU", "NODES", "IMAGE", "DEFAULT"
    );
    for f in &resp.flavors {
        let gpu = if f.has_gpu { "yes" } else { "-" };
        let image = f.image.as_deref().unwrap_or("-");
        let default_marker = if f.name == resp.default_flavor { "  *" } else { "" };
        println!(
            "{:<16} {:<6} {:<8} {:<34} {}",
            f.name,
            gpu,
            f.nodes.len(),
            image,
            default_marker
        );
    }
    Ok(())
}

/// Format millicores as whole cores ("64") when possible, otherwise as is ("63750m").
fn format_cpu(millicores: i64) -> String {
    if millicores % 1000 == 0 {
        (millicores / 1000).to_string()
    } else {
        format!("{}m", millicores)
    }
}

/// Format MiB as GiB, rounded down to one decimal place.
///
/// Rounding up would show a limit that the Submit API rejects.
fn format_memory_gib(mib: i64) -> String {
    let tenths = mib * 10 / 1024;
    if tenths % 10 == 0 {
        format!("{}Gi", tenths / 10)
    } else {
        format!("{}.{}Gi", tenths / 10, tenths % 10)
    }
}

// TASK LIMIT = min(max node allocatable, nominalQuota). "-" if either is unknown
// (docs/architecture/cli.md, `cjob flavor info <name>`).

fn task_limit_cpu(quota: &str, max_node_millicores: Option<i64>) -> String {
    match (parse_cpu_to_millicores(quota), max_node_millicores) {
        (Some(quota), Some(max_node)) => format_cpu(quota.min(max_node)),
        _ => "-".to_string(),
    }
}

fn task_limit_memory(quota: &str, max_node_mib: Option<i64>) -> String {
    match (parse_memory_to_mib(quota), max_node_mib) {
        (Some(quota_mib), Some(max_node)) if quota_mib <= max_node => quota.to_string(),
        (Some(_), Some(max_node)) => format_memory_gib(max_node),
        _ => "-".to_string(),
    }
}

fn task_limit_gpu(quota: &str, max_node_gpu: Option<i64>) -> String {
    match (parse_count(quota), max_node_gpu) {
        (Some(quota), Some(max_node)) => quota.min(max_node).to_string(),
        _ => "-".to_string(),
    }
}

async fn cmd_flavor_info(client: &client::CjobClient, name: &str) -> Result<()> {
    let resp = client.get_flavors().await?;

    let flavor = resp.flavors.iter().find(|f| f.name == name);
    let flavor = match flavor {
        Some(f) => f,
        None => {
            let available: Vec<&str> = resp.flavors.iter().map(|f| f.name.as_str()).collect();
            anyhow::bail!(
                "flavor '{}' does not exist. Available flavors: {}",
                name,
                available.join(", ")
            );
        }
    };

    println!("name:   {}", flavor.name);
    println!("GPU:    {}", if flavor.has_gpu { "yes" } else { "no" });
    println!("image:  {}", flavor.image.as_deref().unwrap_or("-"));

    let quota = match &flavor.quota {
        Some(q) => q,
        None => {
            println!();
            println!("(Resource information is not available yet)");
            return Ok(());
        }
    };

    // Compute max node allocatable
    let max_cpu_millicores = flavor.nodes.iter().map(|n| n.cpu_millicores).max();
    let max_memory_mib = flavor.nodes.iter().map(|n| n.memory_mib).max();
    let max_gpu = flavor.nodes.iter().map(|n| n.gpu).max();

    println!();
    println!("{:<10} {:>10} {:>12}", "RESOURCE", "QUOTA", "TASK LIMIT");
    println!(
        "{:<10} {:>10} {:>12}",
        "CPU",
        &quota.cpu,
        task_limit_cpu(&quota.cpu, max_cpu_millicores)
    );
    println!(
        "{:<10} {:>10} {:>12}",
        "Memory",
        &quota.memory,
        task_limit_memory(&quota.memory, max_memory_mib)
    );
    if flavor.has_gpu {
        println!(
            "{:<10} {:>10} {:>12}",
            "GPU",
            &quota.gpu,
            task_limit_gpu(&quota.gpu, max_gpu)
        );
    }

    Ok(())
}

fn cmd_config_list() -> Result<()> {
    let cfg = config::load()?;
    let toml_str = toml::to_string_pretty(&cfg)
        .map_err(|e| anyhow::anyhow!("failed to serialize config: {}", e))?;
    print!("{}", toml_str);
    Ok(())
}

fn cmd_config_add(table: &str, key: &str, value: &str) -> Result<()> {
    match config::lookup_key_type(table, key) {
        None => anyhow::bail!("unknown setting: {}.{}", table, key),
        Some(config::KeyType::Scalar) => {
            anyhow::bail!("{}.{} is a scalar setting. Use set / unset instead", table, key);
        }
        Some(config::KeyType::List) => {}
    }

    let mut cfg = config::load()?;
    match (table, key) {
        ("env", "exclude") => {
            if !cfg.env.exclude.contains(&value.to_string()) {
                cfg.env.exclude.push(value.to_string());
            }
        }
        _ => unreachable!(),
    }
    config::save(&cfg)?;
    Ok(())
}

fn cmd_config_remove(table: &str, key: &str, value: &str) -> Result<()> {
    match config::lookup_key_type(table, key) {
        None => anyhow::bail!("unknown setting: {}.{}", table, key),
        Some(config::KeyType::Scalar) => {
            anyhow::bail!("{}.{} is a scalar setting. Use set / unset instead", table, key);
        }
        Some(config::KeyType::List) => {}
    }

    let mut cfg = config::load()?;
    match (table, key) {
        ("env", "exclude") => {
            cfg.env.exclude.retain(|v| v != value);
        }
        _ => unreachable!(),
    }
    config::save(&cfg)?;
    Ok(())
}

fn cmd_config_set(table: &str, key: &str, _value: &str) -> Result<()> {
    match config::lookup_key_type(table, key) {
        None => anyhow::bail!("unknown setting: {}.{}", table, key),
        Some(config::KeyType::List) => {
            anyhow::bail!("{}.{} is a list setting. Use add / remove instead", table, key);
        }
        Some(config::KeyType::Scalar) => {
            // Future: implement scalar set
            todo!("scalar settings are not implemented yet")
        }
    }
}

fn cmd_config_unset(table: &str, key: &str) -> Result<()> {
    match config::lookup_key_type(table, key) {
        None => anyhow::bail!("unknown setting: {}.{}", table, key),
        Some(config::KeyType::List) => {
            anyhow::bail!("{}.{} is a list setting. Use add / remove instead", table, key);
        }
        Some(config::KeyType::Scalar) => {
            // Future: implement scalar unset
            todo!("scalar settings are not implemented yet")
        }
    }
}

fn replace_binary(binary: &[u8]) -> Result<()> {
    use anyhow::Context;
    use std::os::unix::fs::PermissionsExt;

    let current_exe = std::env::current_exe()
        .context("failed to get executable path")?;
    let tmp_path = current_exe
        .parent()
        .ok_or_else(|| anyhow::anyhow!("failed to get parent directory of executable"))?
        .join(".cjob.update.tmp");

    std::fs::write(&tmp_path, binary)
        .context("failed to write temporary file")?;
    std::fs::set_permissions(&tmp_path, std::fs::Permissions::from_mode(0o755))
        .context("failed to set executable permissions")?;

    if let Err(e) = std::fs::rename(&tmp_path, &current_exe) {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(anyhow::anyhow!(e).context("failed to replace binary"));
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{
        format_cpu, format_memory_gib, parse_cpu_to_millicores, parse_memory_to_mib,
        pick_fallback_image, task_limit_cpu, task_limit_gpu, task_limit_memory,
    };

    #[test]
    fn test_format_memory_gib_rounds_down() {
        assert_eq!(format_memory_gib(515440), "503.3Gi"); // 503.36
        assert_eq!(format_memory_gib(515072), "503Gi");
        assert_eq!(format_memory_gib(515071), "502.9Gi"); // 502.999
        assert_eq!(format_memory_gib(515123), "503Gi"); // 503.05
    }

    #[test]
    fn test_formatted_limits_do_not_exceed_the_limit() {
        for limit in 1..=1024 * 1024 {
            assert_eq!(parse_cpu_to_millicores(&format_cpu(limit)), Some(limit));
            let memory = format_memory_gib(limit);
            assert!(parse_memory_to_mib(&memory).unwrap() <= limit, "{}", memory);
        }
    }

    #[test]
    fn test_task_limit_cpu() {
        assert_eq!(task_limit_cpu("256", Some(128000)), "128");
        assert_eq!(task_limit_cpu("256", Some(63750)), "63750m");
        assert_eq!(task_limit_cpu("1500m", Some(64000)), "1500m");
        assert_eq!(task_limit_cpu("1.5", Some(64000)), "1500m");
        assert_eq!(task_limit_cpu("2000m", Some(64000)), "2");
        assert_eq!(task_limit_cpu("abc", Some(64000)), "-");
        assert_eq!(task_limit_cpu("256", None), "-");
    }

    #[test]
    fn test_task_limit_memory() {
        assert_eq!(task_limit_memory("1000Gi", Some(515440)), "503.3Gi");
        assert_eq!(task_limit_memory("500Gi", Some(515440)), "500Gi");
        // 500G = 476838 MiB
        assert_eq!(task_limit_memory("500G", Some(476838)), "500G");
        assert_eq!(task_limit_memory("500G", Some(476837)), "465.6Gi");
        assert_eq!(task_limit_memory("abc", Some(515440)), "-");
        assert_eq!(task_limit_memory("1000Gi", None), "-");
    }

    #[test]
    fn test_task_limit_gpu() {
        assert_eq!(task_limit_gpu("4", Some(8)), "4");
        assert_eq!(task_limit_gpu("16", Some(8)), "8");
        assert_eq!(task_limit_gpu("0", Some(8)), "0");
        assert_eq!(task_limit_gpu("1k", Some(8)), "8");
        assert_eq!(task_limit_gpu("abc", Some(8)), "-");
        assert_eq!(task_limit_gpu("4", None), "-");
    }

    #[test]
    fn test_pick_fallback_image_prefers_cjob_image() {
        assert_eq!(
            pick_fallback_image(Some("a:1".to_string()), Some("b:1".to_string())),
            Some("a:1".to_string())
        );
    }

    #[test]
    fn test_pick_fallback_image_falls_back_to_jupyter_image() {
        assert_eq!(
            pick_fallback_image(None, Some("b:1".to_string())),
            Some("b:1".to_string())
        );
    }

    #[test]
    fn test_pick_fallback_image_treats_empty_as_unset() {
        assert_eq!(
            pick_fallback_image(Some(String::new()), Some("b:1".to_string())),
            Some("b:1".to_string())
        );
        assert_eq!(
            pick_fallback_image(Some(String::new()), Some(String::new())),
            None
        );
    }

    #[test]
    fn test_pick_fallback_image_none_when_both_unset() {
        // Not an error: the flavor default may still resolve the image.
        assert_eq!(pick_fallback_image(None, None), None);
    }

    use super::*;

    #[test]
    fn test_parse_duration_raw_seconds() {
        assert_eq!(parse_duration("3600").unwrap(), 3600);
        assert_eq!(parse_duration("1").unwrap(), 1);
        assert_eq!(parse_duration("0").unwrap(), 0);
    }

    #[test]
    fn test_parse_duration_seconds_suffix() {
        assert_eq!(parse_duration("60s").unwrap(), 60);
        assert_eq!(parse_duration("3600s").unwrap(), 3600);
    }

    #[test]
    fn test_parse_duration_minutes() {
        assert_eq!(parse_duration("1m").unwrap(), 60);
        assert_eq!(parse_duration("30m").unwrap(), 1800);
        assert_eq!(parse_duration("90m").unwrap(), 5400);
    }

    #[test]
    fn test_parse_duration_hours() {
        assert_eq!(parse_duration("1h").unwrap(), 3600);
        assert_eq!(parse_duration("6h").unwrap(), 21600);
        assert_eq!(parse_duration("24h").unwrap(), 86400);
    }

    #[test]
    fn test_parse_duration_days() {
        assert_eq!(parse_duration("1d").unwrap(), 86400);
        assert_eq!(parse_duration("3d").unwrap(), 259200);
        assert_eq!(parse_duration("7d").unwrap(), 604800);
    }

    #[test]
    fn test_parse_duration_whitespace() {
        assert_eq!(parse_duration(" 1h ").unwrap(), 3600);
    }

    #[test]
    fn test_parse_duration_invalid_suffix() {
        assert!(parse_duration("1x").is_err());
        assert!(parse_duration("abc").is_err());
    }

    #[test]
    fn test_parse_duration_invalid_number() {
        assert!(parse_duration("abch").is_err());
        assert!(parse_duration("-1h").is_err());
    }

    #[test]
    fn test_parse_duration_overflow() {
        assert!(parse_duration("99999999d").is_err());
    }

    // ── shell_quote / build_command_string ──

    #[test]
    fn test_shell_quote_simple() {
        assert_eq!(shell_quote("echo"), "echo");
        assert_eq!(shell_quote("main.py"), "main.py");
        assert_eq!(shell_quote("--alpha"), "--alpha");
    }

    #[test]
    fn test_shell_quote_with_spaces() {
        assert_eq!(shell_quote("hello world"), "\"hello world\"");
    }

    #[test]
    fn test_shell_quote_with_double_quote() {
        assert_eq!(shell_quote("say \"hi\""), "\"say \\\"hi\\\"\"");
    }

    #[test]
    fn test_shell_quote_with_single_quote() {
        assert_eq!(shell_quote("it's"), "\"it's\"");
    }

    #[test]
    fn test_shell_quote_with_dollar() {
        // $ is not escaped — allows shell variable expansion in Job Pod
        assert_eq!(shell_quote("$HOME"), "\"$HOME\"");
    }

    #[test]
    fn test_shell_quote_with_backslash() {
        assert_eq!(shell_quote("a\\b"), "\"a\\\\b\"");
    }

    #[test]
    fn test_shell_quote_with_backtick() {
        assert_eq!(shell_quote("a`b"), "\"a\\`b\"");
    }

    #[test]
    fn test_shell_quote_empty() {
        assert_eq!(shell_quote(""), "\"\"");
    }

    #[test]
    fn test_build_command_string_simple() {
        let args = vec!["echo".into(), "hello".into()];
        assert_eq!(build_command_string(&args), "echo hello");
    }

    #[test]
    fn test_build_command_string_with_spaces() {
        let args = vec!["echo".into(), "hello world".into()];
        assert_eq!(build_command_string(&args), "echo \"hello world\"");
    }

    #[test]
    fn test_build_command_string_sweep_placeholder() {
        // Simulates what cmd_sweep does: replace _INDEX_ then build
        let args: Vec<String> = vec!["python".into(), "main.py".into(), "--trial".into(), "$CJOB_INDEX".into()];
        assert_eq!(
            build_command_string(&args),
            "python main.py --trial \"$CJOB_INDEX\""
        );
    }

    #[test]
    fn test_build_command_string_sweep_placeholder_in_phrase() {
        let args: Vec<String> = vec!["echo".into(), "index=$CJOB_INDEX".into()];
        assert_eq!(
            build_command_string(&args),
            "echo \"index=$CJOB_INDEX\""
        );
    }

    // ── parse_time_limit_range ──

    #[test]
    fn test_parse_time_limit_range_both_hours() {
        let (ge, lt) = parse_time_limit_range("6h:12h").unwrap();
        assert_eq!(ge, Some(21600));
        assert_eq!(lt, Some(43200));
    }

    #[test]
    fn test_parse_time_limit_range_both_minutes() {
        let (ge, lt) = parse_time_limit_range("30m:90m").unwrap();
        assert_eq!(ge, Some(1800));
        assert_eq!(lt, Some(5400));
    }

    #[test]
    fn test_parse_time_limit_range_both_days() {
        let (ge, lt) = parse_time_limit_range("1d:3d").unwrap();
        assert_eq!(ge, Some(86400));
        assert_eq!(lt, Some(259200));
    }

    #[test]
    fn test_parse_time_limit_range_mixed_units() {
        let (ge, lt) = parse_time_limit_range("30m:2h").unwrap();
        assert_eq!(ge, Some(1800));
        assert_eq!(lt, Some(7200));
    }

    #[test]
    fn test_parse_time_limit_range_ge_only() {
        let (ge, lt) = parse_time_limit_range("6h:").unwrap();
        assert_eq!(ge, Some(21600));
        assert_eq!(lt, None);
    }

    #[test]
    fn test_parse_time_limit_range_ge_only_days() {
        let (ge, lt) = parse_time_limit_range("1d:").unwrap();
        assert_eq!(ge, Some(86400));
        assert_eq!(lt, None);
    }

    #[test]
    fn test_parse_time_limit_range_lt_only() {
        let (ge, lt) = parse_time_limit_range(":12h").unwrap();
        assert_eq!(ge, None);
        assert_eq!(lt, Some(43200));
    }

    #[test]
    fn test_parse_time_limit_range_lt_only_minutes() {
        let (ge, lt) = parse_time_limit_range(":30m").unwrap();
        assert_eq!(ge, None);
        assert_eq!(lt, Some(1800));
    }

    #[test]
    fn test_parse_time_limit_range_seconds() {
        let (ge, lt) = parse_time_limit_range("3600:86400").unwrap();
        assert_eq!(ge, Some(3600));
        assert_eq!(lt, Some(86400));
    }

    #[test]
    fn test_parse_time_limit_range_no_colon() {
        assert!(parse_time_limit_range("6h").is_err());
    }

    #[test]
    fn test_parse_time_limit_range_empty_both() {
        assert!(parse_time_limit_range(":").is_err());
    }

    #[test]
    fn test_parse_time_limit_range_invalid_duration() {
        assert!(parse_time_limit_range("abc:12h").is_err());
        assert!(parse_time_limit_range("6h:xyz").is_err());
    }

    #[test]
    fn test_parse_time_limit_range_ge_greater_than_lt() {
        assert!(parse_time_limit_range("12h:6h").is_err());
        assert!(parse_time_limit_range("1d:5h").is_err());
    }

    #[test]
    fn test_parse_time_limit_range_ge_equal_lt() {
        assert!(parse_time_limit_range("6h:6h").is_err());
    }
}
