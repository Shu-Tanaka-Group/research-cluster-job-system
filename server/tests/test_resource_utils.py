import pytest

from cjob.resource_utils import (
    count_placeable_pods,
    parse_count,
    parse_cpu_millicores,
    parse_memory_mib,
)


class TestParseCpuMillicores:
    def test_integer_cores(self):
        assert parse_cpu_millicores("2") == 2000

    def test_fractional_cores(self):
        assert parse_cpu_millicores("0.5") == 500

    def test_millicores_suffix(self):
        assert parse_cpu_millicores("500m") == 500

    def test_one_core(self):
        assert parse_cpu_millicores("1") == 1000

    def test_large_cores(self):
        assert parse_cpu_millicores("64") == 64000

    def test_small_millicores(self):
        assert parse_cpu_millicores("100m") == 100

    @pytest.mark.parametrize(("value", "expected"), [
        ("1k", 1_000_000),  # Kubernetes stores 1000 in a ResourceQuota as 1k
        ("1.5k", 1_500_000),
        ("1e3", 1_000_000),
        ("1M", 10**9),
        ("1G", 10**12),
        ("1T", 10**15),
        ("1P", 10**18),
        ("1E", 10**21),
    ])
    def test_decimal_suffixes_and_exponent(self, value, expected):
        assert parse_cpu_millicores(value) == expected

    @pytest.mark.parametrize(
        "value", ["", "m", "k", "abc", "1.5m", "1Ki", "1K", "100u", "inf", "nan"]
    )
    def test_invalid(self, value):
        with pytest.raises((ValueError, OverflowError)):
            parse_cpu_millicores(value)


class TestParseCount:
    @pytest.mark.parametrize(("value", "expected"), [
        ("0", 0), ("4", 4), ("1k", 1000), ("1.5k", 1500), ("1e3", 1000),
        ("2.01k", 2010), ("16.1k", 16100),  # not exact in floating point
    ])
    def test_valid(self, value, expected):
        assert parse_count(value) == expected

    @pytest.mark.parametrize(
        "value", ["", "k", "abc", "1.5", "0.0001k", "1Ki", "500m", "inf", "nan"]
    )
    def test_invalid(self, value):
        with pytest.raises((ValueError, OverflowError)):
            parse_count(value)


class TestParseMemoryMib:
    def test_gi_suffix(self):
        assert parse_memory_mib("4Gi") == 4096

    def test_mi_suffix(self):
        assert parse_memory_mib("500Mi") == 500

    def test_ki_suffix(self):
        assert parse_memory_mib("1024Ki") == 1

    def test_plain_bytes(self):
        assert parse_memory_mib("1048576") == 1  # 1 MiB

    def test_large_gi(self):
        assert parse_memory_mib("256Gi") == 262144

    def test_fractional_gi(self):
        assert parse_memory_mib("1.5Gi") == 1536

    def test_ti_suffix(self):
        assert parse_memory_mib("1Ti") == 1048576  # 1 TiB = 1024^2 MiB

    def test_milli_bytes_suffix(self):
        # 265428978892800m = 265428978892.8 bytes ≈ 253133 MiB
        assert parse_memory_mib("265428978892800m") == 253133

    def test_decimal_k_suffix(self):
        # 1048576k = 1048576000 bytes ≈ 1000 MiB
        assert parse_memory_mib("1048576k") == 1000

    def test_decimal_M_suffix(self):
        # 1000M = 10^9 bytes ≈ 954 MiB
        assert parse_memory_mib("1000M") == 954

    def test_decimal_G_suffix(self):
        # 4G = 4 * 10^9 bytes ≈ 3815 MiB
        assert parse_memory_mib("4G") == 3815

    def test_decimal_T_suffix(self):
        # 1T = 10^12 bytes ≈ 953674 MiB
        assert parse_memory_mib("1T") == 953675

    def test_plain_bytes_with_exponent_or_fraction(self):
        assert parse_memory_mib("129e6") == 124
        assert parse_memory_mib("1.5") == 1

    @pytest.mark.parametrize(
        "value", ["", "Gi", "abc", "1.5m", "1Zi", "4K", "infGi", "inf", "nan"]
    )
    def test_invalid(self, value):
        with pytest.raises((ValueError, OverflowError)):
            parse_memory_mib(value)


class TestCountPlaceablePods:
    NODES = [
        {"cpu": 127_633, "mem": 500_000, "gpu": 4},
        {"cpu": 64_000, "mem": 100_000, "gpu": 0},
    ]

    @pytest.mark.parametrize(("requested", "expected"), [
        ((1000, 1, 0), 127 + 64),  # the fraction of a core is not usable
        ((1000, 50_000, 0), 10 + 2),
        ((1000, 1, 2), 2),
        ((100_000, 1, 0), 1),
        ((200_000, 1, 0), 0),
        ((0, 50_000, 0), 10 + 2),
    ])
    def test_count(self, requested, expected):
        assert count_placeable_pods(self.NODES, *requested) == expected

    def test_no_nodes(self):
        assert count_placeable_pods([], 1000, 1024, 0) == 0
