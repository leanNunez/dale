"""The address the IP counters key (log D70, D99): an IPv4 address whole, an IPv6 address's /64,
and an IPv4-mapped IPv6 address as the IPv4 address it carries."""

from datetime import date

import pytest

from dale.apps.demo.counters import ip_bucket, ip_subject


@pytest.mark.parametrize(
    ("ip", "bucket"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2::5", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("::ffff:cb00:7107", "203.0.113.7"),
    ],
)
def test_the_bucket_of_an_address(ip: str, bucket: str) -> None:
    assert ip_bucket(ip) == bucket


def test_mapped_addresses_of_two_hosts_do_not_share_a_bucket() -> None:
    assert ip_bucket("::ffff:1.2.3.4") != ip_bucket("::ffff:5.6.7.8")
    day, key = date(2026, 11, 27), b"k" * 32
    assert ip_subject(key, day, "::ffff:1.2.3.4") == ip_subject(key, day, "1.2.3.4")
