"""Parsing of Kubernetes quantities (docs/architecture/resources.md section 3).

The functions raise ValueError or OverflowError for a value that cannot be parsed.
cli/src/quantity.rs and ctl/src/quantity.rs implement the same rules.
"""

import logging
import math
from collections.abc import Iterable, Mapping

logger = logging.getLogger(__name__)

# Maximum of PostgreSQL INTEGER, the type of the columns that store parsed values
MAX_INTEGER = 2**31 - 1

_DECIMAL_SUFFIXES = {
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "E": 10**18,
}

# In MiB
_BINARY_SUFFIXES = {
    "Ki": 1 / 1024,
    "Mi": 1,
    "Gi": 1024,
    "Ti": 1024**2,
    "Pi": 1024**3,
    "Ei": 1024**4,
}


def _split_decimal_suffix(value: str) -> tuple[str, int]:
    """Split a quantity into its number and the multiplier of its decimal suffix."""
    multiplier = _DECIMAL_SUFFIXES.get(value[-1:])
    if multiplier is None:
        return value, 1
    return value[:-1], multiplier


def parse_cpu_millicores(cpu: str) -> int:
    """Convert CPU string (e.g. "2", "0.5", "500m", "1k") to millicores."""
    if cpu.endswith("m"):
        return int(cpu[:-1])
    number, multiplier = _split_decimal_suffix(cpu)
    return int(math.ceil(float(number) * (multiplier * 1000)))


def parse_count(count: str) -> int:
    """Convert a count (GPUs, count/jobs.batch; e.g. "4", "1k") to an integer."""
    number, multiplier = _split_decimal_suffix(count)
    value = float(number) * multiplier
    result = round(value)
    # Allow for rounding errors: float("2.01") * 1000 is not exactly 2010
    if abs(value - result) > 1e-6:
        raise ValueError(f"not an integer count: '{count}'")
    return result


def parse_memory_mib(memory: str) -> int:
    """Convert Kubernetes memory quantity string to MiB.

    Supports these Kubernetes resource.Quantity suffixes:
    - Binary: Ki, Mi, Gi, Ti, Pi, Ei
    - Decimal: m (milli), k, M, G, T, P, E
    - Plain number (bytes)
    """
    MIB = 1024 * 1024  # bytes per MiB

    binary_multiplier = _BINARY_SUFFIXES.get(memory[-2:])
    if binary_multiplier is not None:
        return int(math.ceil(float(memory[:-2]) * binary_multiplier))

    if memory.endswith("m"):
        return int(math.ceil(int(memory[:-1]) / 1000 / MIB))

    # Decimal suffixes and plain bytes
    number, multiplier = _split_decimal_suffix(memory)
    return int(math.ceil(float(number) * multiplier / MIB))


def count_placeable_pods(
    nodes: Iterable[Mapping], cpu: int, mem: int, gpu: int
) -> int:
    """Count the pods of one size that fit on the nodes, each on a single node.

    ``nodes`` holds {"cpu", "mem", "gpu"} in millicores, MiB, and GPUs. Resources
    requested as 0 do not limit the count, but at least one must be positive.
    """
    requested = {
        res: amount
        for res, amount in (("cpu", cpu), ("mem", mem), ("gpu", gpu))
        if amount > 0
    }
    return sum(
        min(node[res] // amount for res, amount in requested.items()) for node in nodes
    )


def parse_flavor_quota(row: Mapping) -> dict[str, int] | None:
    """Convert the nominalQuota in a flavor_quotas row to {"cpu", "mem", "gpu"}.

    Returns None if any value cannot be parsed. Callers then treat the flavor as
    having no quota, so that one bad value does not stop the other flavors.
    """
    try:
        return {
            "cpu": parse_cpu_millicores(row["cpu"]),
            "mem": parse_memory_mib(row["memory"]),
            "gpu": parse_count(row["gpu"]),
        }
    except (ValueError, OverflowError) as e:
        logger.error(
            "Ignoring the nominalQuota of flavor '%s' (cpu=%s, memory=%s, gpu=%s): %s",
            row["flavor"], row["cpu"], row["memory"], row["gpu"], e,
        )
        return None
