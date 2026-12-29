//! Parsing of Kubernetes resource quantities.
//!
//! cli/src/quantity.rs and ctl/src/quantity.rs must be identical (checked by the
//! tests below). The crates do not share a library, so apply changes to both.

/// Parse a K8s CPU quantity string (e.g. "64", "0.5", "1500m") to millicores.
///
/// Follows `parse_cpu_millicores()` in server/src/cjob/resource_utils.py, which
/// the Submit API uses to validate jobs.
pub fn parse_cpu_to_millicores(s: &str) -> Option<i64> {
    match s.strip_suffix('m') {
        Some(v) => v.parse().ok(),
        None => ceil_to_i64(s.parse::<f64>().ok()? * 1000.0),
    }
}

/// Parse a K8s memory quantity string (e.g. "1000Gi", "500G", "1048576") to MiB.
///
/// Follows `parse_memory_mib()` in server/src/cjob/resource_utils.py, which the
/// Submit API uses to validate jobs.
pub fn parse_memory_to_mib(s: &str) -> Option<i64> {
    const MIB: f64 = 1024.0 * 1024.0;
    const UNITS: [(&str, f64); 12] = [
        ("Ei", MIB * MIB * MIB),
        ("Pi", MIB * MIB * 1024.0),
        ("Ti", MIB * MIB),
        ("Gi", MIB * 1024.0),
        ("Mi", MIB),
        ("Ki", 1024.0),
        ("E", 1e18),
        ("P", 1e15),
        ("T", 1e12),
        ("G", 1e9),
        ("M", 1e6),
        ("k", 1e3),
    ];

    for (suffix, bytes) in UNITS {
        if let Some(v) = s.strip_suffix(suffix) {
            return ceil_to_i64(v.parse::<f64>().ok()? * bytes / MIB);
        }
    }
    // Milli-bytes and plain bytes only allow integers
    match s.strip_suffix('m') {
        Some(v) => ceil_to_i64(v.parse::<i64>().ok()? as f64 / 1000.0 / MIB),
        None => ceil_to_i64(s.parse::<i64>().ok()? as f64 / MIB),
    }
}

/// Round up to an integer. Returns None for infinity and NaN, which `f64::parse` accepts.
fn ceil_to_i64(v: f64) -> Option<i64> {
    v.is_finite().then(|| v.ceil() as i64)
}

#[cfg(test)]
mod tests {
    use super::{parse_cpu_to_millicores, parse_memory_to_mib};

    #[test]
    fn test_cli_and_ctl_copies_are_identical() {
        assert!(
            include_str!("../../cli/src/quantity.rs") == include_str!("../../ctl/src/quantity.rs"),
            "copy the change to the other crate"
        );
    }

    #[test]
    fn test_parse_cpu_to_millicores() {
        for (input, expected) in [
            ("64", 64000),
            ("0.5", 500),
            ("1.5", 1500),
            ("1500m", 1500),
            ("0", 0),
        ] {
            assert_eq!(parse_cpu_to_millicores(input), Some(expected), "{}", input);
        }
        for input in ["", "m", "abc", "1.5m", "1k", "inf", "NaN"] {
            assert_eq!(parse_cpu_to_millicores(input), None, "{}", input);
        }
    }

    // Includes the cases in server/tests/test_resource_utils.py
    #[test]
    fn test_parse_memory_to_mib() {
        for (input, expected) in [
            ("4Gi", 4096),
            ("256Gi", 262144),
            ("1.5Gi", 1536),
            ("500Mi", 500),
            ("1024Ki", 1),
            ("1Ti", 1024 * 1024),
            ("1Pi", 1024 * 1024 * 1024),
            ("1Ei", 1024 * 1024 * 1024 * 1024),
            ("1048576k", 1000),
            ("1000M", 954),
            ("4G", 3815),
            ("1T", 953675),
            ("1P", 953674317),
            ("1E", 953674316407),
            ("265428978892800m", 253133),
            ("1048576", 1),
            ("1048577", 2),
        ] {
            assert_eq!(parse_memory_to_mib(input), Some(expected), "{}", input);
        }
        for input in ["", "Gi", "abc", "1.5", "1.5m", "1Zi", "infGi"] {
            assert_eq!(parse_memory_to_mib(input), None, "{}", input);
        }
    }
}
