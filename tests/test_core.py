"""Tests for tap-ticketswap-bing-ads.

These exercise discovery, configuration and schema shape without hitting the
Bing Ads API, so they run in CI without credentials.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tap_ticketswap_bing_ads.streams import _months_ago, _parse_datetime
from tap_ticketswap_bing_ads.tap import TapBingAds

SAMPLE_CONFIG = {
    "developer_token": "dummy",
    "oauth_client_id": "dummy",
    "oauth_client_secret": "dummy",
    "refresh_token": "dummy",
    "customer_id": "169953123",
    "account_ids": "180053963,180053964",
    "start_date": "2023-01-01T00:00:00Z",
}


def _tap() -> TapBingAds:
    return TapBingAds(config=SAMPLE_CONFIG, validate_config=False)


def test_discovers_expected_streams() -> None:
    """The tap exposes exactly the streams consumed by dbt."""
    names = {stream.name for stream in _tap().discover_streams()}
    assert names == {"campaigns", "campaign_performance_report", "ad_performance_report"}


def test_stream_replication() -> None:
    """Campaigns is full-table; the report is incremental on TimePeriod."""
    streams = {stream.name: stream for stream in _tap().discover_streams()}
    assert streams["campaigns"].replication_key is None
    assert streams["campaign_performance_report"].replication_key == "TimePeriod"
    # The report grain must be a primary key so the ReplacingMergeTree target
    # gets a real ORDER BY and does not collapse rows on OPTIMIZE.
    assert tuple(streams["campaign_performance_report"].primary_keys) == (
        "TimePeriod",
        "CampaignId",
        "DeviceType",
        "Network",
    )


def test_report_schema_contains_dbt_columns() -> None:
    """The report schema declares every column the staging model reads."""
    streams = {stream.name: stream for stream in _tap().discover_streams()}
    report_props = streams["campaign_performance_report"].schema["properties"]
    expected = {
        "TimePeriod",
        "CampaignId",
        "DeviceType",
        "Network",
        "Impressions",
        "Clicks",
        "Ctr",
        "AverageCpc",
        "AverageCpm",
        "Spend",
    }
    assert expected <= set(report_props)


def test_account_ids_parsed_from_csv() -> None:
    """Comma-separated account ids are split into a list."""
    stream = next(iter(_tap().discover_streams()))
    assert stream.account_ids == ["180053963", "180053964"]


def test_post_process_coerces_types() -> None:
    """Numeric strings are cast and placeholder/empty values become None/zero."""
    streams = {stream.name: stream for stream in _tap().discover_streams()}
    stream = streams["campaign_performance_report"]
    row = stream.post_process(
        {
            "TimePeriod": "2024-01-15",
            "CampaignId": "123",
            "DeviceType": "Computer",
            "Network": "Bing",
            "Impressions": "1,234",
            "Clicks": "--",
            "Ctr": "1.50%",
            "AverageCpc": "",
            "AverageCpm": "2.5",
            "Spend": "10.00",
        }
    )
    assert row is not None
    assert row["Impressions"] == 1234
    assert row["Clicks"] == 0
    assert row["Ctr"] == 1.5
    assert row["AverageCpc"] is None
    assert row["TimePeriod"] == "2024-01-15"
    assert row["CampaignId"] == "123"


def test_months_ago_snaps_to_first_of_month() -> None:
    """The retention clamp shifts back whole months to the first of the month."""
    now = datetime(2026, 7, 6, tzinfo=timezone.utc)
    assert _months_ago(now, 36) == datetime(2023, 7, 1, tzinfo=timezone.utc)
    # December boundary crossing.
    assert _months_ago(datetime(2026, 1, 15, tzinfo=timezone.utc), 1) == datetime(
        2025, 12, 1, tzinfo=timezone.utc
    )


def test_parse_datetime_handles_bookmarks() -> None:
    """Both the start_date (Z-suffixed) and a date-only bookmark parse to UTC."""
    assert _parse_datetime("2023-01-01T00:00:00Z") == datetime(2023, 1, 1, tzinfo=timezone.utc)
    # A stored TimePeriod bookmark is a bare date; it must become UTC-aware.
    assert _parse_datetime("2024-05-01") == datetime(2024, 5, 1, tzinfo=timezone.utc)


def test_ad_report_columns_match_schema() -> None:
    """Every requested ad report column is declared, and its grain is the primary key."""
    streams = {stream.name: stream for stream in _tap().discover_streams()}
    stream = streams["ad_performance_report"]
    assert set(stream.report_columns) == set(stream.schema["properties"])
    assert set(stream.primary_keys) <= set(stream.report_columns)
    assert stream.replication_key == "TimePeriod"


def test_date_range_never_starts_before_start_date() -> None:
    """The conversion window re-syncs recent days but never reaches before start_date."""
    start_date = datetime.now(tz=timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=60)
    config = {**SAMPLE_CONFIG, "start_date": start_date.isoformat()}
    stream = TapBingAds(config=config, validate_config=False).discover_streams()[-1]
    for bookmark in (None, (start_date + timedelta(days=5)).date().isoformat()):
        stream.get_starting_replication_key_value = lambda _context, b=bookmark: b  # type: ignore[method-assign]
        assert stream._date_range(None)[0] == start_date  # noqa: SLF001
    late = (start_date + timedelta(days=50)).date().isoformat()
    stream.get_starting_replication_key_value = lambda _context: late  # type: ignore[method-assign]
    assert stream._date_range(None)[0] == start_date + timedelta(days=20)  # noqa: SLF001
