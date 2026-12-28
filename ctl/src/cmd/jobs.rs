use anyhow::{bail, Result};
use std::io::{self, Write};
use tokio_postgres::Client;

#[derive(Debug, Clone, Copy, PartialEq)]
enum SortField {
    Namespace,
    Created,
    Dispatched,
    Started,
    Finished,
}

fn parse_sort_field(s: &str, allowed: &[SortField]) -> Result<SortField> {
    let field = match s.to_uppercase().as_str() {
        "NAMESPACE" => SortField::Namespace,
        "CREATED" => SortField::Created,
        "DISPATCHED" => SortField::Dispatched,
        "STARTED" => SortField::Started,
        "FINISHED" => SortField::Finished,
        _ => bail!(
            "Unknown sort field '{}'. Valid values: {}",
            s,
            allowed.iter().map(|f| format!("{:?}", f).to_uppercase()).collect::<Vec<_>>().join(", ")
        ),
    };
    if !allowed.contains(&field) {
        bail!(
            "--sort {} is not available for this command. Valid values: {}",
            s.to_uppercase(),
            allowed.iter().map(|f| format!("{:?}", f).to_uppercase()).collect::<Vec<_>>().join(", ")
        );
    }
    Ok(field)
}

pub async fn list(client: &Client, namespace: Option<&str>, status: Option<&str>, sort: Option<&str>, reverse: bool, wide: bool) -> Result<()> {
    let allowed = [SortField::Namespace, SortField::Created, SortField::Dispatched, SortField::Started, SortField::Finished];
    let sort_field = sort.map(|s| parse_sort_field(s, &allowed)).transpose()?;

    let dir = if reverse { "DESC" } else { "ASC" };
    let nulls = if reverse { "NULLS FIRST" } else { "NULLS LAST" };
    let order_clause = match sort_field {
        Some(SortField::Created) => format!("ORDER BY created_at {dir}"),
        Some(SortField::Dispatched) => format!("ORDER BY dispatched_at {dir} {nulls}"),
        Some(SortField::Started) => format!("ORDER BY started_at {dir} {nulls}"),
        Some(SortField::Finished) => format!("ORDER BY finished_at {dir} {nulls}"),
        Some(SortField::Namespace) | None => {
            let secondary_dir = if reverse { "DESC" } else { "ASC" };
            format!("ORDER BY namespace {dir}, job_id {secondary_dir}")
        }
    };

    let select_cols = if wide {
        "namespace, job_id, completions, status, flavor, command, created_at, dispatched_at, started_at, finished_at, cpu, memory, gpu, node_name"
    } else {
        "namespace, job_id, completions, status, flavor, command, created_at, finished_at"
    };

    let query = format!(
        "SELECT {select_cols} \
         FROM jobs \
         WHERE ($1::TEXT IS NULL OR namespace = $1) \
           AND ($2::TEXT IS NULL OR status = $2) \
         {order_clause}"
    );
    let rows = client
        .query(&query, &[&namespace, &status])
        .await?;

    if rows.is_empty() {
        println!("No jobs found.");
        return Ok(());
    }

    if wide {
        println!(
            "{:<20} {:<8} {:<6} {:<12} {:<14} {:<40} {:<20} {:<20} {:<20} {:<20} {:<6} {:<8} {:<4} {}",
            "NAMESPACE", "JOB_ID", "TYPE", "STATUS", "FLAVOR", "COMMAND", "CREATED", "DISPATCHED", "STARTED", "FINISHED",
            "CPU", "MEMORY", "GPU", "NODE"
        );
    } else {
        println!(
            "{:<20} {:<8} {:<6} {:<12} {:<12} {:<40} {:<20} {}",
            "NAMESPACE", "JOB_ID", "TYPE", "STATUS", "FLAVOR", "COMMAND", "CREATED", "FINISHED"
        );
    }

    let fmt_ts = |t: Option<chrono::DateTime<chrono::Utc>>| -> String {
        t.map(|t| t.format("%Y-%m-%dT%H:%M").to_string())
            .unwrap_or_else(|| "-".to_string())
    };

    for row in &rows {
        let ns: &str = row.get(0);
        let job_id: i32 = row.get(1);
        let completions: Option<i32> = row.get(2);
        let status: &str = row.get(3);

        let job_type = if completions.is_some() { "sweep" } else { "job" };

        if wide {
            let flv: &str = row.get(4);
            let command: &str = row.get(5);
            let created_at: chrono::DateTime<chrono::Utc> = row.get(6);
            let dispatched_at: Option<chrono::DateTime<chrono::Utc>> = row.get(7);
            let started_at: Option<chrono::DateTime<chrono::Utc>> = row.get(8);
            let finished_at: Option<chrono::DateTime<chrono::Utc>> = row.get(9);
            let cpu: &str = row.get(10);
            let memory: &str = row.get(11);
            let gpu: i32 = row.get(12);
            let node_name: Option<&str> = row.get(13);
            let cmd_display = if command.len() > 40 {
                format!("{}...", &command[..37])
            } else {
                command.to_string()
            };
            let gpu_display = if gpu > 0 { gpu.to_string() } else { "-".to_string() };
            let node_display = node_name.unwrap_or("-");

            println!(
                "{:<20} {:<8} {:<6} {:<12} {:<14} {:<40} {:<20} {:<20} {:<20} {:<20} {:<6} {:<8} {:<4} {}",
                ns, job_id, job_type, status, flv, cmd_display,
                created_at.format("%Y-%m-%dT%H:%M"),
                fmt_ts(dispatched_at), fmt_ts(started_at), fmt_ts(finished_at),
                cpu, memory, gpu_display, node_display
            );
        } else {
            let flv: &str = row.get(4);
            let command: &str = row.get(5);
            let created_at: chrono::DateTime<chrono::Utc> = row.get(6);
            let finished_at: Option<chrono::DateTime<chrono::Utc>> = row.get(7);
            let cmd_display = if command.len() > 40 {
                format!("{}...", &command[..37])
            } else {
                command.to_string()
            };

            println!(
                "{:<20} {:<8} {:<6} {:<12} {:<12} {:<40} {:<20} {}",
                ns, job_id, job_type, status, flv, cmd_display,
                created_at.format("%Y-%m-%dT%H:%M"), fmt_ts(finished_at)
            );
        }
    }
    Ok(())
}

const JOB_EVENT_DETAIL_LIMIT: i64 = 10;

pub async fn status(client: &Client, namespace: &str, job_id: i32) -> Result<()> {
    let row = client
        .query_opt(
            "SELECT namespace, job_id, status, command, cwd, flavor, cpu, memory, gpu, \
                    time_limit_seconds, completions, parallelism, \
                    succeeded_count, failed_count, failed_indexes, \
                    created_at, dispatched_at, started_at, finished_at, \
                    k8s_job_name, log_dir, last_error, node_name, \
                    retry_count, retry_after \
             FROM jobs \
             WHERE namespace = $1 AND job_id = $2",
            &[&namespace, &job_id],
        )
        .await?;

    let row = match row {
        Some(r) => r,
        None => {
            bail!("Job not found: namespace={}, job_id={}", namespace, job_id);
        }
    };

    let ns: &str = row.get(0);
    let jid: i32 = row.get(1);
    let status: &str = row.get(2);
    let command: &str = row.get(3);
    let cwd: &str = row.get(4);
    let flavor: &str = row.get(5);
    let cpu: &str = row.get(6);
    let memory: &str = row.get(7);
    let gpu: i32 = row.get(8);
    let time_limit_seconds: i32 = row.get(9);
    let completions: Option<i32> = row.get(10);
    let parallelism: Option<i32> = row.get(11);
    let succeeded_count: Option<i32> = row.get(12);
    let failed_count: Option<i32> = row.get(13);
    let failed_indexes: Option<&str> = row.get(14);
    let created_at: chrono::DateTime<chrono::Utc> = row.get(15);
    let dispatched_at: Option<chrono::DateTime<chrono::Utc>> = row.get(16);
    let started_at: Option<chrono::DateTime<chrono::Utc>> = row.get(17);
    let finished_at: Option<chrono::DateTime<chrono::Utc>> = row.get(18);
    let k8s_job_name: Option<&str> = row.get(19);
    let log_dir: Option<&str> = row.get(20);
    let last_error: Option<&str> = row.get(21);
    let node_name: Option<&str> = row.get(22);
    let retry_count: i32 = row.get(23);
    let retry_after: Option<chrono::DateTime<chrono::Utc>> = row.get(24);

    // Fetch the most recent events (limit + 1 to detect overflow).
    let event_rows = client
        .query(
            "SELECT event_type, created_at FROM job_events \
             WHERE namespace = $1 AND job_id = $2 \
             ORDER BY id DESC LIMIT $3",
            &[&namespace, &job_id, &(JOB_EVENT_DETAIL_LIMIT + 1)],
        )
        .await?;
    let (mut events, earlier_events_count) =
        if event_rows.len() as i64 > JOB_EVENT_DETAIL_LIMIT {
            let total: i64 = client
                .query_one(
                    "SELECT COUNT(*) FROM job_events \
                     WHERE namespace = $1 AND job_id = $2",
                    &[&namespace, &job_id],
                )
                .await?
                .get(0);
            let mut trimmed = event_rows;
            trimmed.truncate(JOB_EVENT_DETAIL_LIMIT as usize);
            (trimmed, (total - JOB_EVENT_DETAIL_LIMIT).max(0))
        } else {
            (event_rows, 0i64)
        };
    events.reverse(); // DESC -> ascending

    let is_sweep = completions.is_some();
    let fmt_ts = |t: Option<chrono::DateTime<chrono::Utc>>| -> String {
        t.map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
            .unwrap_or_else(|| "-".to_string())
    };

    println!("namespace:     {}", ns);
    println!("job_id:        {}", jid);
    println!("type:          {}", if is_sweep { "sweep" } else { "job" });
    println!("status:        {}", status);
    println!("command:       {}", command);
    println!("cwd:           {}", cwd);
    println!("flavor:        {}", flavor);
    println!("cpu:           {}", cpu);
    println!("memory:        {}", memory);
    println!("gpu:           {}", gpu);
    if let (Some(comp), Some(par)) = (completions, parallelism) {
        println!("completions:   {}", comp);
        println!("parallelism:   {}", par);
        if let (Some(succ), Some(fail)) = (succeeded_count, failed_count) {
            println!("progress:      {}/{}/{} (succeeded/failed/total)", succ, fail, comp);
        }
        if let Some(fi) = failed_indexes {
            if !fi.is_empty() {
                println!("failed_indexes: {}", fi);
            }
        }
    }

    println!(
        "time_limit:    {}",
        format_time_limit(time_limit_seconds, status, started_at, chrono::Utc::now())
    );

    println!("created_at:    {}", created_at.to_rfc3339_opts(chrono::SecondsFormat::Secs, true));
    println!("dispatched_at: {}", fmt_ts(dispatched_at));
    println!("started_at:    {}", fmt_ts(started_at));
    println!("finished_at:   {}", fmt_ts(finished_at));
    println!("k8s_job_name:  {}", k8s_job_name.unwrap_or("-"));
    println!("node_name:     {}", node_name.unwrap_or("-"));
    println!("log_dir:       {}", log_dir.unwrap_or("-"));
    if let Some(err) = last_error {
        println!("last_error:    {}", err);
    }
    if retry_count > 0 || retry_after.is_some() {
        println!("retry_count:   {}", retry_count);
        println!("retry_after:   {}", fmt_ts(retry_after));
    }
    if !events.is_empty() {
        println!("events:");
        if earlier_events_count > 0 {
            println!("  ... {} earlier events", earlier_events_count);
        }
        for ev in &events {
            let etype: &str = ev.get(0);
            let ts: chrono::DateTime<chrono::Utc> = ev.get(1);
            println!(
                "  {}  {}",
                ts.to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
                etype
            );
        }
    }

    Ok(())
}

pub async fn stalled(client: &Client, sort: Option<&str>, reverse: bool) -> Result<()> {
    let allowed = [SortField::Namespace, SortField::Created];
    let sort_field = sort.map(|s| parse_sort_field(s, &allowed)).transpose()?;

    let dir = if reverse { "DESC" } else { "ASC" };
    let order_clause = match sort_field {
        Some(SortField::Namespace) => {
            let secondary_dir = if reverse { "DESC" } else { "ASC" };
            format!("ORDER BY namespace {dir}, job_id {secondary_dir}")
        }
        Some(SortField::Created) | None => format!("ORDER BY dispatched_at {dir}"),
        _ => unreachable!(),
    };

    let query = format!(
        "SELECT namespace, job_id, dispatched_at, \
           EXTRACT(EPOCH FROM NOW() - dispatched_at)::INT AS elapsed_sec \
         FROM jobs \
         WHERE status = 'DISPATCHED' \
         {order_clause}"
    );
    let rows = client.query(&query, &[]).await?;

    if rows.is_empty() {
        println!("No stalled jobs.");
        return Ok(());
    }

    println!(
        "{:<20} {:<8} {:<24} {}",
        "NAMESPACE", "JOB_ID", "DISPATCHED_AT", "ELAPSED"
    );
    for row in &rows {
        let ns: &str = row.get(0);
        let job_id: i32 = row.get(1);
        let dispatched_at: chrono::DateTime<chrono::Utc> = row.get(2);
        let elapsed_sec: i32 = row.get(3);

        println!(
            "{:<20} {:<8} {:<24} {}s",
            ns,
            job_id,
            dispatched_at.format("%Y-%m-%dT%H:%M:%S"),
            elapsed_sec
        );
    }
    Ok(())
}

pub async fn remaining(client: &Client, sort: Option<&str>, reverse: bool) -> Result<()> {
    let allowed = [SortField::Namespace, SortField::Created];
    let sort_field = sort.map(|s| parse_sort_field(s, &allowed)).transpose()?;

    let dir = if reverse { "DESC" } else { "ASC" };
    let order_clause = match sort_field {
        Some(SortField::Namespace) => {
            let secondary_dir = if reverse { "DESC" } else { "ASC" };
            format!("ORDER BY namespace {dir}, job_id {secondary_dir}")
        }
        Some(SortField::Created) => format!("ORDER BY started_at {dir}"),
        None => format!("ORDER BY remaining_sec {dir}"),
        _ => unreachable!(),
    };

    let query = format!(
        "SELECT namespace, job_id, command, time_limit_seconds, \
           EXTRACT(EPOCH FROM \
             (started_at + MAKE_INTERVAL(secs => time_limit_seconds)) - NOW() \
           )::INT AS remaining_sec \
         FROM jobs \
         WHERE status = 'RUNNING' AND started_at IS NOT NULL \
         {order_clause}"
    );
    let rows = client.query(&query, &[]).await?;

    if rows.is_empty() {
        println!("No running jobs.");
        return Ok(());
    }

    println!(
        "{:<20} {:<8} {:<30} {:<12} {}",
        "NAMESPACE", "JOB_ID", "COMMAND", "TIME_LIMIT", "REMAINING"
    );
    for row in &rows {
        let ns: &str = row.get(0);
        let job_id: i32 = row.get(1);
        let command: &str = row.get(2);
        let time_limit: i32 = row.get(3);
        let remaining: i32 = row.get(4);

        let cmd_display = if command.len() > 30 {
            format!("{}...", &command[..27])
        } else {
            command.to_string()
        };

        println!(
            "{:<20} {:<8} {:<30} {:<12} {}",
            ns,
            job_id,
            cmd_display,
            format_duration(time_limit),
            format_duration(remaining.max(0))
        );
    }
    Ok(())
}

pub async fn summary(client: &Client) -> Result<()> {
    let rows = client
        .query(
            "SELECT namespace, status, COUNT(*)::INT AS count \
             FROM jobs \
             GROUP BY namespace, status \
             ORDER BY namespace, status",
            &[],
        )
        .await?;

    if rows.is_empty() {
        println!("No jobs found.");
        return Ok(());
    }

    // Collect all statuses and namespaces
    let mut statuses: Vec<String> = Vec::new();
    let mut namespaces: Vec<String> = Vec::new();
    let mut data: std::collections::HashMap<(String, String), i32> = std::collections::HashMap::new();

    for row in &rows {
        let ns: String = row.get(0);
        let status: String = row.get(1);
        let count: i32 = row.get(2);

        if !namespaces.contains(&ns) {
            namespaces.push(ns.clone());
        }
        if !statuses.contains(&status) {
            statuses.push(status.clone());
        }
        data.insert((ns, status), count);
    }

    // Print pivot table
    print!("{:<20}", "NAMESPACE");
    for s in &statuses {
        print!(" {:>10}", s);
    }
    println!();

    for ns in &namespaces {
        print!("{:<20}", ns);
        for s in &statuses {
            let count = data.get(&(ns.clone(), s.clone())).unwrap_or(&0);
            print!(" {:>10}", count);
        }
        println!();
    }
    Ok(())
}

/// Statuses that can be cancelled. Must match `CANCELLABLE_STATUSES` of the
/// Submit API (`server/src/cjob/api/services.py`).
const CANCELLABLE_STATUSES: [&str; 5] = ["QUEUED", "DISPATCHING", "DISPATCHED", "RUNNING", "HELD"];

pub async fn cancel(
    client: &Client,
    namespace: &str,
    job_id: Option<i32>,
    status: Option<&str>,
    all: bool,
) -> Result<()> {
    // Validate arguments: exactly one of --job-id, --status, or --all must be specified
    let specified = [job_id.is_some(), status.is_some(), all]
        .iter()
        .filter(|&&v| v)
        .count();
    if specified != 1 {
        bail!("Specify exactly one of --job-id, --status, or --all");
    }

    // Find target jobs
    let rows = if let Some(id) = job_id {
        client
            .query(
                "SELECT job_id, status FROM jobs \
                 WHERE namespace = $1 AND job_id = $2",
                &[&namespace, &id],
            )
            .await?
    } else if let Some(s) = status {
        if !CANCELLABLE_STATUSES.contains(&s) {
            bail!(
                "Cannot cancel jobs with status '{}'. Cancellable statuses: {}",
                s,
                CANCELLABLE_STATUSES.join(", ")
            );
        }
        client
            .query(
                "SELECT job_id, status FROM jobs \
                 WHERE namespace = $1 AND status = $2 \
                 ORDER BY job_id",
                &[&namespace, &s],
            )
            .await?
    } else {
        // --all
        client
            .query(
                "SELECT job_id, status FROM jobs \
                 WHERE namespace = $1 AND status = ANY($2) \
                 ORDER BY job_id",
                &[&namespace, &CANCELLABLE_STATUSES.as_slice()],
            )
            .await?
    };

    if rows.is_empty() {
        println!("No matching jobs found.");
        return Ok(());
    }

    // Filter to cancellable jobs and report skipped ones
    let mut targets: Vec<(i32, &str)> = Vec::new();
    for row in &rows {
        let id: i32 = row.get(0);
        let st: &str = row.get(1);
        if CANCELLABLE_STATUSES.contains(&st) {
            targets.push((id, st));
        } else {
            println!("Skipping job {} (status: {})", id, st);
        }
    }

    if targets.is_empty() {
        println!("No cancellable jobs found.");
        return Ok(());
    }

    // Confirmation prompt
    println!(
        "Will cancel {} job(s) in namespace '{}':",
        targets.len(),
        namespace
    );
    for (id, st) in &targets {
        println!("  job_id: {} ({})", id, st);
    }
    print!("Proceed? [y/N] ");
    io::stdout().flush()?;
    let mut input = String::new();
    io::stdin().read_line(&mut input)?;
    if !input.trim().eq_ignore_ascii_case("y") {
        println!("Cancelled.");
        return Ok(());
    }

    // Execute cancel
    let target_ids: Vec<i32> = targets.iter().map(|(id, _)| *id).collect();
    let updated = client
        .execute(
            "UPDATE jobs SET status = 'CANCELLED' \
             WHERE namespace = $1 AND job_id = ANY($2) \
               AND status = ANY($3)",
            &[&namespace, &target_ids, &CANCELLABLE_STATUSES.as_slice()],
        )
        .await?;

    println!("{} job(s) cancelled.", updated);
    Ok(())
}

/// Format the time limit, with the remaining time for RUNNING jobs.
fn format_time_limit(
    time_limit_seconds: i32,
    status: &str,
    started_at: Option<chrono::DateTime<chrono::Utc>>,
    now: chrono::DateTime<chrono::Utc>,
) -> String {
    let limit = format_duration(time_limit_seconds);
    match started_at {
        Some(started_at) if status == "RUNNING" => {
            let elapsed = now.signed_duration_since(started_at).num_seconds() as i32;
            let remaining = (time_limit_seconds - elapsed).max(0);
            format!("{} ({} remaining)", limit, format_duration(remaining))
        }
        _ => limit,
    }
}

fn format_duration(secs: i32) -> String {
    if secs < 0 {
        return "0s".to_string();
    }
    let secs = secs as u32;
    let days = secs / 86400;
    let hours = (secs % 86400) / 3600;
    let minutes = (secs % 3600) / 60;
    if days > 0 {
        format!("{}d {}h", days, hours)
    } else if hours > 0 {
        format!("{}h {}m", hours, minutes)
    } else {
        format!("{}m", minutes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{DateTime, Duration, Utc};

    const DAY: i32 = 86400;

    fn started_at() -> DateTime<Utc> {
        "2026-01-01T00:00:00Z".parse().unwrap()
    }

    #[test]
    fn format_time_limit_running_shows_remaining() {
        let now = started_at() + Duration::minutes(10);
        assert_eq!(
            format_time_limit(DAY, "RUNNING", Some(started_at()), now),
            "1d 0h (23h 50m remaining)"
        );
    }

    #[test]
    fn format_time_limit_running_past_limit() {
        let now = started_at() + Duration::days(2);
        assert_eq!(
            format_time_limit(DAY, "RUNNING", Some(started_at()), now),
            "1d 0h (0m remaining)"
        );
    }

    #[test]
    fn format_time_limit_running_without_started_at() {
        assert_eq!(format_time_limit(DAY, "RUNNING", None, started_at()), "1d 0h");
    }

    #[test]
    fn format_time_limit_finished_hides_remaining() {
        let now = started_at() + Duration::minutes(10);
        assert_eq!(
            format_time_limit(DAY, "SUCCEEDED", Some(started_at()), now),
            "1d 0h"
        );
    }

    #[test]
    fn cancellable_statuses_match_submit_api() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../server/src/cjob/api/services.py");
        let source = std::fs::read_to_string(path).unwrap_or_else(|e| panic!("{}: {}", path, e));
        let mut server: Vec<&str> = source
            .lines()
            .find_map(|l| l.strip_prefix("CANCELLABLE_STATUSES = {"))
            .and_then(|l| l.strip_suffix('}'))
            .expect("CANCELLABLE_STATUSES is not a one-line set in services.py")
            .split(',')
            .map(|s| s.trim().trim_matches('"'))
            .collect();
        let mut ctl = CANCELLABLE_STATUSES.to_vec();
        server.sort_unstable();
        ctl.sort_unstable();
        assert_eq!(ctl, server);
    }

    #[test]
    fn parse_sort_field_valid_namespace() {
        let allowed = [SortField::Namespace, SortField::Created, SortField::Finished];
        assert_eq!(parse_sort_field("NAMESPACE", &allowed).unwrap(), SortField::Namespace);
    }

    #[test]
    fn parse_sort_field_valid_created() {
        let allowed = [SortField::Namespace, SortField::Created, SortField::Finished];
        assert_eq!(parse_sort_field("CREATED", &allowed).unwrap(), SortField::Created);
    }

    #[test]
    fn parse_sort_field_valid_dispatched() {
        let allowed = [SortField::Namespace, SortField::Created, SortField::Dispatched, SortField::Started, SortField::Finished];
        assert_eq!(parse_sort_field("DISPATCHED", &allowed).unwrap(), SortField::Dispatched);
    }

    #[test]
    fn parse_sort_field_valid_started() {
        let allowed = [SortField::Namespace, SortField::Created, SortField::Dispatched, SortField::Started, SortField::Finished];
        assert_eq!(parse_sort_field("STARTED", &allowed).unwrap(), SortField::Started);
    }

    #[test]
    fn parse_sort_field_valid_finished() {
        let allowed = [SortField::Namespace, SortField::Created, SortField::Finished];
        assert_eq!(parse_sort_field("FINISHED", &allowed).unwrap(), SortField::Finished);
    }

    #[test]
    fn parse_sort_field_case_insensitive() {
        let allowed = [SortField::Namespace, SortField::Created];
        assert_eq!(parse_sort_field("namespace", &allowed).unwrap(), SortField::Namespace);
        assert_eq!(parse_sort_field("Created", &allowed).unwrap(), SortField::Created);
    }

    #[test]
    fn parse_sort_field_unknown_field() {
        let allowed = [SortField::Namespace, SortField::Created];
        let err = parse_sort_field("INVALID", &allowed).unwrap_err();
        assert!(err.to_string().contains("Unknown sort field"));
    }

    #[test]
    fn parse_sort_field_finished_not_allowed() {
        let allowed = [SortField::Namespace, SortField::Created];
        let err = parse_sort_field("FINISHED", &allowed).unwrap_err();
        assert!(err.to_string().contains("not available"));
    }

    #[test]
    fn parse_sort_field_dispatched_not_allowed_for_stalled() {
        let allowed = [SortField::Namespace, SortField::Created];
        let err = parse_sort_field("DISPATCHED", &allowed).unwrap_err();
        assert!(err.to_string().contains("not available"));
    }

    #[test]
    fn parse_sort_field_started_not_allowed_for_stalled() {
        let allowed = [SortField::Namespace, SortField::Created];
        let err = parse_sort_field("STARTED", &allowed).unwrap_err();
        assert!(err.to_string().contains("not available"));
    }
}
