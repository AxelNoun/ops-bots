"""Unit tests for Google Search Console + GA4 metrics service and ops CLI."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ops import metrics_snapshot
from services.google_metrics import (
    GA4AdminClient,
    GA4DataClient,
    GSCClient,
    GoogleMetricsError,
    ONM_FUNNEL_PRESETS,
    STANDARD_ONM_CUSTOM_DIMENSIONS,
    STANDARD_ONM_EVENT_RULES,
    STANDARD_ONM_KEY_EVENTS,
)


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")
        self.content = self.text.encode("utf-8") if self.text else b""

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def request(self, method: str, url: str, params=None, json=None, timeout=30):
        self.calls.append((method, url, json))
        return self.handler(method, url, json)


def test_gsc_site_resolution_and_cannibalization():
    def handler(method: str, url: str, body: dict[str, Any] | None):
        if url.endswith("/sites"):
            return FakeResponse(200, {"siteEntry": [{"siteUrl": "sc-domain:open-neuromorphic.org", "permissionLevel": "siteOwner"}]})
        if "searchAnalytics/query" in url:
            return FakeResponse(
                200,
                {
                    "rows": [
                        {
                            "keys": ["neuromorphic computing", "https://open-neuromorphic.org/"],
                            "clicks": 12,
                            "impressions": 400,
                            "ctr": 0.03,
                            "position": 14.2,
                        },
                        {
                            "keys": ["neuromorphic computing", "https://open-neuromorphic.org/neuromorphic-computing/"],
                            "clicks": 5,
                            "impressions": 100,
                            "ctr": 0.05,
                            "position": 19.5,
                        },
                    ]
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    session = FakeSession(handler)
    gsc = GSCClient(session)
    assert gsc.resolve_site_url("https://open-neuromorphic.org/") == "sc-domain:open-neuromorphic.org"

    report = gsc.analyze_cannibalization("sc-domain:open-neuromorphic.org", keyword="neuromorphic computing", days=28)
    assert report["total_query_page_rows"] == 2
    assert len(report["pages_competing_for_keyword"]) == 2
    assert report["pages_competing_for_keyword"][0]["page"] == "https://open-neuromorphic.org/"
    assert len(report["multi_page_queries"]) == 1
    assert report["multi_page_queries"][0]["top_page_impression_share_pct"] == 80.0


def test_gsc_submit_sitemap_guards_readonly_and_dry_run():
    session = FakeSession(lambda m, u, b: FakeResponse(200, {}))
    gsc_ro = GSCClient(session, allow_write=False)

    dry = gsc_ro.submit_sitemap("https://open-neuromorphic.org/", "https://open-neuromorphic.org/sitemap.xml", dry_run=True)
    assert dry["dry_run"] is True
    assert len(session.calls) == 0

    with pytest.raises(GoogleMetricsError, match="requires write credentials"):
        gsc_ro.submit_sitemap("https://open-neuromorphic.org/", "https://open-neuromorphic.org/sitemap.xml", dry_run=False)


def test_ga4_data_report_and_v1alpha_funnel():
    def handler(method: str, url: str, body: dict[str, Any] | None):
        if ":runReport" in url:
            return FakeResponse(
                200,
                {
                    "dimensionHeaders": [{"name": "sessionSource"}],
                    "metricHeaders": [{"name": "sessions"}, {"name": "engagementRate"}],
                    "rows": [
                        {
                            "dimensionValues": [{"value": "snntorch.readthedocs.io"}],
                            "metricValues": [{"value": "84"}, {"value": "0.725"}],
                        }
                    ],
                },
            )
        if ":runFunnelReport" in url:
            return FakeResponse(
                200,
                {
                    "funnelTable": {
                        "dimensionHeaders": [{"name": "funnelStepName"}],
                        "metricHeaders": [{"name": "activeUsers"}, {"name": "funnelStepCompletionRate"}],
                        "rows": [
                            {"dimensionValues": [{"value": "Viewed Hub"}], "metricValues": [{"value": "200"}, {"value": "1.0"}]},
                            {"dimensionValues": [{"value": "Explored Guides"}], "metricValues": [{"value": "90"}, {"value": "0.45"}]},
                        ],
                    }
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    session = FakeSession(handler)
    ga4 = GA4DataClient(session)

    rows = ga4.run_report("123456789", start_date="2026-12-01", end_date="2026-12-25", dimensions=["sessionSource"], metrics=["sessions", "engagementRate"])
    assert rows == [{"sessionSource": "snntorch.readthedocs.io", "sessions": 84, "engagementRate": 0.725}]

    funnel = ga4.run_funnel_report("123456789", start_date="2026-12-01", end_date="2026-12-25", steps=ONM_FUNNEL_PRESETS["hub_to_guides"]["steps"])
    assert len(funnel["steps"]) == 2
    assert funnel["steps"][1]["activeUsers"] == 90
    assert funnel["steps"][1]["funnelStepCompletionRate"] == 0.45

    assert "software_discovery" in ONM_FUNNEL_PRESETS
    sw_steps = ONM_FUNNEL_PRESETS["software_discovery"]["steps"]
    assert len(sw_steps) == 3
    assert "hacking-hours" in json.dumps(sw_steps[1])
    assert "ecosystem_outbound_click" in json.dumps(sw_steps[2])


def test_ga4_admin_property_discovery_and_gated_workflow_apply():
    created_posts: list[tuple[str, dict[str, Any]]] = []

    def handler(method: str, url: str, body: dict[str, Any] | None):
        if method == "GET" and url.endswith("/accountSummaries"):
            return FakeResponse(
                200,
                {
                    "accountSummaries": [
                        {
                            "displayName": "Open Neuromorphic",
                            "propertySummaries": [{"property": "properties/987654321", "displayName": "ONM Website"}],
                        }
                    ]
                },
            )
        if method == "GET" and url.endswith("/properties/987654321/dataStreams"):
            return FakeResponse(
                200,
                {
                    "dataStreams": [
                        {
                            "name": "properties/987654321/dataStreams/111222",
                            "type": "WEB_DATA_STREAM",
                            "webStreamData": {"measurementId": "G-WLX91Y92H4", "defaultUri": "https://open-neuromorphic.org"},
                        }
                    ]
                },
            )
        if method == "GET" and url.endswith("/eventCreateRules"):
            return FakeResponse(200, {"eventCreateRules": [{"destinationEvent": "discord_invite_click"}]})
        if method == "GET" and url.endswith("/keyEvents"):
            return FakeResponse(200, {"keyEvents": []})
        if method == "GET" and url.endswith("/customDimensions"):
            return FakeResponse(200, {"customDimensions": []})
        if method == "POST":
            created_posts.append((url, body or {}))
            return FakeResponse(200, body or {})
        raise AssertionError(f"Unexpected {method} {url}")

    session = FakeSession(handler)
    admin_ro = GA4AdminClient(session, allow_write=False)

    match = admin_ro.find_property_by_measurement_id("G-WLX91Y92H4")
    assert match is not None
    assert match["property_id"] == "987654321"
    assert match["data_stream"] == "properties/987654321/dataStreams/111222"

    # Dry-run succeeds even with read-only client and makes zero POSTs
    dry = admin_ro.apply_onm_workflows("987654321", match["data_stream"], dry_run=True)
    assert dry["dry_run"] is True
    assert dry["plan"]["event_create_rules"]["already_exists"] == ["discord_invite_click"]
    assert len(dry["plan"]["event_create_rules"]["to_create"]) == len(STANDARD_ONM_EVENT_RULES) - 1
    assert len(dry["plan"]["key_events"]["to_create"]) == len(STANDARD_ONM_KEY_EVENTS)
    assert len(dry["plan"]["custom_dimensions"]["to_create"]) == len(STANDARD_ONM_CUSTOM_DIMENSIONS)
    assert created_posts == []

    # Mutating without allow_write is rejected
    with pytest.raises(GoogleMetricsError, match="requires write credentials"):
        admin_ro.apply_onm_workflows("987654321", match["data_stream"], dry_run=False)

    # Mutating with allow_write creates only the missing resources idempotently
    admin_rw = GA4AdminClient(session, allow_write=True)
    applied = admin_rw.apply_onm_workflows("987654321", match["data_stream"], dry_run=False)
    assert applied["dry_run"] is False
    assert set(applied["created"]["event_create_rules"]) == {"github_onm_click", "hub_neuromorphic_view"}
    assert set(applied["created"]["key_events"]) == {"discord_invite_click", "github_onm_click"}
    assert set(applied["created"]["custom_dimensions"]) == {
        "search_category",
        "zero_results",
        "surface",
        "project_slug",
        "video_id",
    }
    assert len(created_posts) == 9


def test_query_surface_and_video_events():
    def handler(method, url, body):
        assert method == "POST"
        dim = (body.get("dimensions") or [{}])[0].get("name")
        if dim == "customEvent:surface":
            return FakeResponse(200, {
                "dimensionHeaders": [{"name": "customEvent:surface"}],
                "metricHeaders": [{"name": "eventCount"}, {"name": "totalUsers"}],
                "rows": [
                    {"dimensionValues": [{"value": "mission_board"}], "metricValues": [{"value": "42"}, {"value": "31"}]},
                    {"dimensionValues": [{"value": "(not set)"}], "metricValues": [{"value": "3"}, {"value": "2"}]},
                ],
            })
        if dim == "customEvent:project_slug":
            return FakeResponse(200, {
                "dimensionHeaders": [{"name": "customEvent:project_slug"}, {"name": "customEvent:surface"}],
                "metricHeaders": [{"name": "eventCount"}, {"name": "totalUsers"}],
                "rows": [
                    {"dimensionValues": [{"value": "snntorch"}, {"value": "software_at_a_glance"}], "metricValues": [{"value": "19"}, {"value": "15"}]},
                ],
            })
        if dim == "customEvent:video_id":
            return FakeResponse(200, {
                "dimensionHeaders": [{"name": "customEvent:video_id"}],
                "metricHeaders": [{"name": "eventCount"}, {"name": "totalUsers"}],
                "rows": [
                    {"dimensionValues": [{"value": "dQw4w9WgXcQ"}], "metricValues": [{"value": "12"}, {"value": "10"}]},
                ],
            })
        return FakeResponse(200, {"rows": []})

    ga4 = GA4DataClient(FakeSession(handler))
    res = ga4.query_surface_and_video_events("123", days=28)
    assert res["ecosystem_surface_clicks"] == [{"surface": "mission_board", "clicks": 42, "users": 31}]
    assert res["ecosystem_project_clicks"] == [
        {"project_slug": "snntorch", "surface": "software_at_a_glance", "clicks": 19, "users": 15}
    ]
    assert res["video_starts"] == [{"video_id": "dQw4w9WgXcQ", "starts": 12, "users": 10}]


def test_service_disabled_hint_is_actionable():
    session = FakeSession(
        lambda m, u, b: FakeResponse(
            403,
            {"error": {"message": "Google Analytics Data API has not been used in project 123 before or it is disabled."}},
        )
    )
    ga4 = GA4DataClient(session)
    with pytest.raises(GoogleMetricsError) as exc_info:
        ga4.run_report("123", start_date="7daysAgo", end_date="yesterday", metrics=["activeUsers"])
    assert "analyticsdata.googleapis.com" in str(exc_info.value)


def test_write_snapshot_artifacts_and_markdown_render(tmp_path: Path):
    sample = {
        "schema_version": 1,
        "generated_at": "2026-12-26T21:00:00+00:00",
        "lookback_days": 28,
        "local_planes": {
            "discord_human_members": 3388,
            "discord_self_tagged_pct": 80.4,
            "website_hardware_guides": 24,
            "website_software_guides": 44,
            "website_contributors": 60,
            "website_organizations": 21,
            "partner_pipeline_total": 14,
            "partner_pipeline_active": 1,
            "partner_pipeline_preview": 13,
        },
        "gsc": {
            "date_range": {"start_date": "2026-11-27", "end_date": "2026-12-24"},
            "totals": {"clicks": 1200, "impressions": 45000, "ctr_pct": 2.67, "position": 12.4},
            "deltas_pct": {"clicks": 15.0, "impressions": 22.5},
            "hub_page": {"summary": {"clicks": 40, "impressions": 1500, "ctr_pct": 2.67, "position": 18.2}},
            "head_term_cannibalization": {
                "pages_competing_for_keyword": [
                    {"page": "https://open-neuromorphic.org/neuromorphic-computing/", "clicks": 40, "impressions": 1500, "ctr_pct": 2.67, "avg_position": 18.2}
                ]
            },
            "striking_distance_queries": [
                {"query": "neuromorphic computing", "clicks": 40, "impressions": 1500, "ctr_pct": 2.67, "position": 18.2}
            ],
        },
        "ga4": {
            "date_range": {"start_date": "2026-11-28", "end_date": "2026-12-25"},
            "totals": {"activeUsers": 4200, "sessions": 5800, "screenPageViews": 13500, "engagementRate": 0.64},
            "hub_page": {"screenPageViews": 410, "activeUsers": 320, "engagementRate": 0.58, "averageSessionDuration": 95.2},
            "top_referral_sources": [{"sessionSource": "snntorch.readthedocs.io", "sessions": 84, "activeUsers": 71, "engagedSessions": 65}],
            "top_site_searches": [{"searchTerm": "spikingjelly", "eventCount": 14, "totalUsers": 11}],
            "zero_result_site_searches": [{"searchTerm": "akida 2.0 sdk", "eventCount": 5, "totalUsers": 4}],
            "funnels": {
                "hub_to_guides": {
                    "steps": [
                        {"funnelStepName": "Viewed Hub", "activeUsers": 320, "funnelStepCompletionRate": 1.0},
                        {"funnelStepName": "Explored Guides", "activeUsers": 144, "funnelStepCompletionRate": 0.45},
                    ]
                }
            },
        },
    }

    paths = metrics_snapshot.write_snapshot_artifacts(sample, out_dir=tmp_path)
    assert Path(paths["latest_json"]).is_file()
    assert Path(paths["history_json"]).is_file()
    md = Path(paths["latest_md"]).read_text(encoding="utf-8")
    assert "Open Neuromorphic Cross-Plane Metrics Snapshot" in md
    assert "snntorch.readthedocs.io" in md
    assert "hub_to_guides" in md
    assert "3388" in md


def test_metrics_snapshot_query_sections_and_surfaces_clis(tmp_path: Path, monkeypatch, capsys):
    reports_dir = tmp_path / "reports" / "2026"
    reports_dir.mkdir(parents=True)
    annual_file = reports_dir / "annual_snapshot_2026.json"
    annual_file.write_text(
        json.dumps({
            "schema_version": 1,
            "generated_at": "2026-12-28T15:56:51+00:00",
            "ga4": {
                "sections": [
                    {"section": "hardware_guides", "views": 5000},
                    {"section": "software_guides", "views": 4000},
                    {"section": "blog", "views": 3000},
                ],
                "primary_totals": {"sessions": 10000},
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(metrics_snapshot.config, "METRICS_STATE_DIR", str(tmp_path))

    assert metrics_snapshot.main(["query", "--source", "annual"]) == 0
    idx_out = json.loads(capsys.readouterr().out)
    assert idx_out["index"]["ga4"]["sections"] == "list[3]"

    assert metrics_snapshot.main(["query", "--source", "annual", "--section", "ga4.sections", "--limit", "2"]) == 0
    sec_out = json.loads(capsys.readouterr().out)
    assert len(sec_out["data"]) == 3
    assert sec_out["data"][0]["section"] == "hardware_guides"
    assert "_truncated" in sec_out["data"][2]

    payloads = iter([
        {
            "dimensionHeaders": [{"name": "pagePath"}],
            "metricHeaders": [
                {"name": "screenPageViews"},
                {"name": "activeUsers"},
                {"name": "engagedSessions"},
                {"name": "userEngagementDuration"},
            ],
            "rows": [
                {
                    "dimensionValues": [{"value": "/neuromorphic-computing/hardware/loihi/"}],
                    "metricValues": [{"value": "120"}, {"value": "90"}, {"value": "80"}, {"value": "7200"}],
                }
            ],
        },
        {
            "dimensionHeaders": [{"name": "customEvent:surface"}],
            "metricHeaders": [{"name": "eventCount"}, {"name": "totalUsers"}],
            "rows": [
                {
                    "dimensionValues": [{"value": "software_cards"}],
                    "metricValues": [{"value": "45"}, {"value": "30"}],
                }
            ],
        },
        {"dimensionHeaders": [{"name": "customEvent:project_slug"}, {"name": "customEvent:surface"}], "metricHeaders": [{"name": "eventCount"}, {"name": "totalUsers"}], "rows": []},
        {"dimensionHeaders": [{"name": "customEvent:video_id"}], "metricHeaders": [{"name": "eventCount"}, {"name": "totalUsers"}], "rows": []},
    ])
    fake_session = FakeSession(lambda method, url, body: FakeResponse(200, next(payloads)))
    monkeypatch.setattr(metrics_snapshot, "build_authorized_session", lambda write=False: fake_session)
    monkeypatch.setattr(metrics_snapshot, "_resolve_ga4_property", lambda admin, prop_id=None: ("421416786", "properties/421416786/dataStreams/1"))

    assert metrics_snapshot.main(["sections", "--days", "14", "--json"]) == 0
    live_sec = json.loads(capsys.readouterr().out)
    assert live_sec["sections"][0]["section"] == "hardware_guides"
    assert live_sec["sections"][0]["engagement_hours"] == 2.0

    assert metrics_snapshot.main(["surfaces-and-videos", "--days", "14"]) == 0
    live_sv = json.loads(capsys.readouterr().out)
    assert live_sv["ecosystem_surface_clicks"][0]["surface"] == "software_cards"
