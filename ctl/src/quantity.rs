//! Parsing of Kubernetes resource quantities (docs/architecture/resources.md section 3).
//!
//! Follows server/src/cjob/resource_utils.py, which the Submit API uses to validate jobs.
//!
//! cli/src/quantity.rs and ctl/src/quantity.rs must be identical (checked by the
//! tests below). The crates do not share a library, so apply changes to both.

const DECIMAL_SUFFIXES: [(char, f64); 6] =
    [('k', 1e3), ('M', 1e6), ('G', 1e9), ('T', 1e12), ('P', 1e15), ('E', 1e18)];

/// Split a quantity into its number and the multiplier of its decimal suffix.
fn split_decimal_suffix(s: &str) -> Option<(f64, f64)> {
    let (number, multiplier) = DECIMAL_SUFFIXES
        .iter()
        .find_map(|&(suffix, multiplier)| Some((s.strip_suffix(suffix)?, multiplier)))
        .unwrap_or((s, 1.0));
    Some((number.parse().ok()?, multiplier))
}

/// Parse a K8s CPU quantity string (e.g. "64", "0.5", "1500m", "1k") to millicores.
pub fn parse_cpu_to_millicores(s: &str) -> Option<i64> {
    if let Some(v) = s.strip_suffix('m') {
        return v.parse().ok();
    }
    let (number, multiplier) = split_decimal_suffix(s)?;
    ceil_to_i64(number * (multiplier * 1000.0))
}

/// Parse a count of GPUs (e.g. "4", "1k"). Returns None if it is not an integer.
pub fn parse_count(s: &str) -> Option<i64> {
    let (number, multiplier) = split_decimal_suffix(s)?;
    let value = number * multiplier;
    let count = value.round();
    // Allow for rounding errors: 2.01 * 1000.0 is not exactly 2010.
    // The difference is NaN for infinity and NaN, so they are rejected.
    ((value - count).abs() <= 1e-6).then_some(count as i64)
}

/// Parse a K8s memory quantity string (e.g. "1000Gi", "500G", "1048576") to MiB.
pub fn parse_memory_to_mib(s: &str) -> Option<i64> {
    const MIB: f64 = 1024.0 * 1024.0;
    const BINARY_SUFFIXES: [(&str, f64); 6] = [
        ("Ei", MIB * MIB * MIB),
        ("Pi", MIB * MIB * 1024.0),
        ("Ti", MIB * MIB),
        ("Gi", MIB * 1024.0),
        ("Mi", MIB),
        ("Ki", 1024.0),
    ];

    for (suffix, bytes) in BINARY_SUFFIXES {
        if let Some(v) = s.strip_suffix(suffix) {
            return ceil_to_i64(v.parse::<f64>().ok()? * bytes / MIB);
        }
    }
    if let Some(v) = s.strip_suffix('m') {
        return ceil_to_i64(v.parse::<i64>().ok()? as f64 / 1000.0 / MIB);
    }
    let (number, multiplier) = split_decimal_suffix(s)?;
    ceil_to_i64(number * multiplier / MIB)
}

/// Round up to an integer. Returns None for infinity and NaN, which `f64::parse` accepts.
fn ceil_to_i64(v: f64) -> Option<i64> {
    v.is_finite().then(|| v.ceil() as i64)
}

#[cfg(test)]
mod tests {
    use super::{parse_count, parse_cpu_to_millicores, parse_memory_to_mib};

    #[test]
    fn test_cli_and_ctl_copies_are_identical() {
        assert!(
            include_str!("../../cli/src/quantity.rs") == include_str!("../../ctl/src/quantity.rs"),
            "copy the change to the other crate"
        );
    }

    // The tests below include the cases in server/tests/test_resource_utils.py

    #[test]
    fn test_parse_cpu_to_millicores() {
        for (input, expected) in [
            ("64", 64000),
            ("0.5", 500),
            ("1.5", 1500),
            ("1500m", 1500),
            ("0", 0),
            ("1k", 1_000_000),
            ("1.5k", 1_500_000),
            ("1e3", 1_000_000),
            ("1M", 1_000_000_000),
            ("1G", 1_000_000_000_000),
            ("1T", 1_000_000_000_000_000),
            ("1P", 1_000_000_000_000_000_000),
        ] {
            assert_eq!(parse_cpu_to_millicores(input), Some(expected), "{}", input);
        }
        for input in ["", "m", "abc", "1.5m", "k", "1Ki", "1K", "100u", "inf", "NaN"] {
            assert_eq!(parse_cpu_to_millicores(input), None, "{}", input);
        }
    }

    #[test]
    fn test_parse_count() {
        for (input, expected) in [
            ("0", 0),
            ("4", 4),
            ("1k", 1000),
            ("1.5k", 1500),
            ("2.01k", 2010),
            ("16.1k", 16100),
            ("1e3", 1000),
        ] {
            assert_eq!(parse_count(input), Some(expected), "{}", input);
        }
        for input in ["", "k", "abc", "1.5", "0.0001k", "1Ki", "500m", "inf", "NaN"] {
            assert_eq!(parse_count(input), None, "{}", input);
        }
    }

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
            ("129e6", 124),
            ("1.5", 1),
        ] {
            assert_eq!(parse_memory_to_mib(input), Some(expected), "{}", input);
        }
        for input in ["", "Gi", "abc", "1.5m", "1Zi", "4K", "infGi", "inf", "NaN"] {
            assert_eq!(parse_memory_to_mib(input), None, "{}", input);
        }
    }
}
