"""Unit tests for ONM Annual / YoY Ecosystem & Community Impact Report pipeline."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ops.annual_report import (
    find_community_pii_violations,
    render_community_report,
    render_leadership_report,
    resolve_date_windows,
)
from services.ecosystem_metrics import (
    collect_bluesky_metrics,
    collect_discord_annual_metrics,
    collect_github_ecosystem_metrics,
    collect_onr_metrics,
)
from services.google_metrics import (
    GA4DataClient,
    GSCClient,
    classify_issue_surface,
    classify_outbound_link,
    classify_page_section,
)
from services.youtube_analytics import (
    fetch_youtube_annual_summary,
    parse_iso8601_duration,
)


class FakeHTTPResp:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | list[Any] | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)
        self.content = self.text.encode("utf-8")

    def json(self):
        return self._payload


class FakeGA4Session:
    def __init__(self):
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(self, method: str, url: str, params=None, json=None, timeout=30):
        body = json or {}
        self.calls.append((method, url, body))
        dims = [d["name"] for d in (body.get("dimensions") or [])]
        mets = [m["name"] for m in (body.get("metrics") or [])]
        d_filter = str(body.get("dimensionFilter") or "")

        if "runFunnelReport" in url:
            return FakeHTTPResp(200, {"funnelTable": {"dimensionHeaders": [{"name": "funnelStepName"}], "metricHeaders": [{"name": "activeUsers"}, {"name": "funnelStepCompletionRate"}], "rows": []}})

        def _row(dvals, mvals):
            return {
                "dimensionValues": [{"value": str(v)} for v in dvals],
                "metricValues": [{"value": str(v)} for v in mvals],
            }

        dh = [{"name": d} for d in dims]
        mh = [{"name": m} for m in mets]

        if dims == ["yearMonth"]:
            rows = [_row(["202601"], [100, 150, 80, 0.53, 250, 7200])]
        elif dims == ["country"]:
            rows = [
                _row(["United States"], [500, 700, 400, 36000]),
                _row(["Singapore"], [400, 405, 5, 400]),
            ]
        elif dims == ["sessionDefaultChannelGroup"]:
            rows = [_row(["Organic Search"], [600, 350, 28800])]
        elif dims == ["sessionSource", "sessionDefaultChannelGroup"]:
            rows = [
                _row(["chatgpt.com", "AI Assistant"], [40, 20, 1800]),
                _row(["github.com", "Referral"], [30, 18, 900]),
            ]
        elif dims == ["pagePath"]:
            rows = [_row(["/neuromorphic-computing/hardware/loihi-2-intel/"], [200, 150, 100, 7200])]
        elif dims == ["linkDomain"]:
            rows = [
                _row(["github.com"], [50, 40]),
                _row(["intel.com"], [25, 20]),
                _row(["discord.gg"], [15, 12]),
            ]
        elif dims == ["pagePath", "linkUrl"]:
            rows = [
                _row(["/getting-involved/solving-neuromorphic-computings-key-challenges/", "https://github.com/neuromorphs/NIR/issues/136"], [6, 5]),
                _row(["/neuromorphic-computing/software/snn-frameworks/snntorch/", "https://github.com/jeshraghian/snntorch/issues/495"], [4, 4]),
            ]
        elif dims == ["searchTerm"]:
            rows = [_row(["spiking"], [10, 8])]
        elif not dims and "eventCount" in mets:
            rows = [_row([], [10, 9])]
        else:
            rows = [_row([], [1000, 1500, 750, 0.50, 2200, 36000])]

        # Verify we NEVER filter derived event names for historical annual queries
        assert "discord_invite_click" not in d_filter
        assert "github_onm_click" not in d_filter
        assert "hub_neuromorphic_view" not in d_filter
        return FakeHTTPResp(200, {"dimensionHeaders": dh, "metricHeaders": mh, "rows": rows})


def test_classifiers():
    assert classify_outbound_link("github.com", "https://github.com/open-neuromorphic/communications") == "github_onm"
    assert classify_outbound_link("github.com", "https://github.com/neuromorphs/NIR/issues/136") == "github_ecosystem_issues"
    assert classify_outbound_link("github.com", "https://github.com/jeshraghian/snntorch") == "github_ecosystem_repo"
    assert classify_outbound_link("snntorch.readthedocs.io") == "oss_docs"
    assert classify_outbound_link("intel.com") == "hardware_vendors_and_labs"
    assert classify_outbound_link("arxiv.org") == "scientific_literature"
    assert classify_outbound_link("discord.gg") == "discord_community"
    assert classify_outbound_link("youtube.com") == "media_and_social"

    assert classify_page_section("/neuromorphic-computing/hardware/loihi-2-intel/") == "hardware_guides"
    assert classify_page_section("/neuromorphic-computing/software/snn-frameworks/snntorch/") == "software_guides"
    assert classify_page_section("/neuromorphic-computing/software/hacking-hours/kade-heckel-jax-pallas-optimization/") == "workshops_and_talks"
    assert classify_page_section("/neuromorphic-computing/software/hacking-hours/") == "workshops_and_talks"
    assert classify_page_section("/neuromorphic-computing/hacking-hours/") == "workshops_and_talks"
    assert classify_page_section("/getting-involved/solving-neuromorphic-computings-key-challenges/") == "mission_board"
    assert classify_page_section("/neuromorphic-computing/") == "hub"

    assert classify_issue_surface("/getting-involved/solving-neuromorphic-computings-key-challenges/") == "mission_board_page"
    assert classify_issue_surface("/neuromorphic-computing/software/snn-frameworks/snntorch/") == "software_mission_board_promo"
    assert classify_issue_surface("/neuromorphic-computing/software/hacking-hours/test-session/") == "other"
    assert classify_issue_surface("/") == "homepage_live_widget"


def test_ga4_annual_bot_anomaly_and_outbound():
    sess = FakeGA4Session()
    client = GA4DataClient(sess)
    res = client.summarize_ga4_annual(
        "421416786",
        start_date="2026-01-01",
        end_date="2026-12-27",
        prev_start_date="2025-01-01",
        prev_end_date="2025-12-27",
        compare_years=[2025, 2026],
        include_recent_funnel_sample=False,
    )
    flagged = [c["country"] for c in res["geo_flagged_anomalies"]]
    assert flagged == ["Singapore"]
    assert res["bot_adjusted_totals"]["excluded_sessions"] == 405
    assert res["ai_assistant_sources"][0]["source"] == "chatgpt.com"
    assert res["github_issues_routing"]["current"]["by_surface"]["mission_board_page"] == 6
    assert res["github_issues_routing"]["current"]["by_surface"]["software_mission_board_promo"] == 4
    assert res["outbound_current"]["clicks_per_1k_engaged_sessions"] > 0


def test_gsc_annual_overlap():
    class FakeGSCSession:
        def request(self, method, url, params=None, json=None, timeout=30):
            body = json or {}
            dims = body.get("dimensions") or []
            if dims == ["date"]:
                rows = [
                    {"keys": ["2025-08-15"], "clicks": 10, "impressions": 1000, "ctr": 0.01, "position": 8.0},
                    {"keys": ["2026-08-15"], "clicks": 15, "impressions": 1200, "ctr": 0.0125, "position": 6.5},
                    {"keys": ["2026-12-20"], "clicks": 20, "impressions": 1500, "ctr": 0.013, "position": 6.0},
                ]
            else:
                rows = [{"keys": ["neuromorphic computing"], "clicks": 10, "impressions": 500, "ctr": 0.02, "position": 8.2}]
            return FakeHTTPResp(200, {"rows": rows})

    gsc = GSCClient(FakeGSCSession())
    res = gsc.summarize_gsc_annual("https://open-neuromorphic.org/", start_date="2026-01-01", end_date="2026-12-20")
    assert res["available_range"]["earliest_date"] == "2025-08-15"
    assert res["yoy_overlap"]["previous"]["clicks"] == 10
    assert res["yoy_overlap"]["current"]["clicks"] == 35


def test_youtube_analytics_parsing_and_scope_fallback():
    assert parse_iso8601_duration("PT1H2M3S") == 3723
    assert parse_iso8601_duration("PT45S") == 45

    class FakeCredsNoScope:
        def has_scopes(self, scopes):
            return False

    class FakeYT:
        def channels(self):
            class _C:
                def list(self, **kw):
                    class _E:
                        def execute(self):
                            return {"items": [{"id": "UC123", "snippet": {"title": "ONM"}, "statistics": {"subscriberCount": "2500", "viewCount": "60000", "videoCount": "50"}}]}
                    return _E()
            return _C()

        def videos(self):
            class _V:
                def list(self, **kw):
                    class _E:
                        def execute(self):
                            return {"items": [{"id": "vid1", "snippet": {"title": "Workshop #1", "publishedAt": "2026-03-01T00:00:00Z"}, "contentDetails": {"duration": "PT40M"}, "statistics": {"viewCount": "500", "likeCount": "30", "commentCount": "5"}}]}
                    return _E()
            return _V()

    # Missing scope degrades gracefully while keeping Data API channel totals
    no_scope = fetch_youtube_annual_summary(
        "2026-01-01", "2026-12-27", "2025-01-01", "2025-12-27",
        creds=FakeCredsNoScope(), yt_service=FakeYT(), channel_info={"id": "UC123", "title": "ONM"},
    )
    assert no_scope["status"] == "missing_yt_analytics_scope"
    assert no_scope["channel_totals"]["subscribers"] == 2500

    class FakeYTA:
        def reports(self):
            class _R:
                def query(self, **kw):
                    dims = kw.get("dimensions", "")
                    class _E:
                        def execute(self):
                            if dims in ("month", "day"):
                                return {"columnHeaders": [{"name": "day"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "subscribersGained"}, {"name": "subscribersLost"}], "rows": [["2026-03-01", 500, 3600, 20, 2]]}
                            if dims == "creatorContentType":
                                return {"columnHeaders": [{"name": "creatorContentType"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "averageViewDuration"}, {"name": "averageViewPercentage"}, {"name": "subscribersGained"}, {"name": "likes"}, {"name": "shares"}], "rows": [["VIDEO_ON_DEMAND", 1000, 6000, 360, 45.0, 40, 50, 10], ["SHORTS", 2000, 600, 18, 82.0, 30, 80, 5]]}
                            if dims == "insightTrafficSourceType":
                                return {"columnHeaders": [{"name": "insightTrafficSourceType"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}], "rows": [["EXT_URL", 300, 1200]]}
                            if dims == "video":
                                return {"columnHeaders": [{"name": "video"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "averageViewDuration"}, {"name": "averageViewPercentage"}, {"name": "subscribersGained"}, {"name": "likes"}, {"name": "comments"}], "rows": [["vid1", 500, 3600, 420, 50.0, 20, 30, 5]]}
                            return {"columnHeaders": [{"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "averageViewDuration"}, {"name": "averageViewPercentage"}, {"name": "subscribersGained"}, {"name": "subscribersLost"}, {"name": "likes"}, {"name": "comments"}, {"name": "shares"}], "rows": [[3000, 6600, 132, 48.0, 70, 5, 130, 12, 15]]}
                    return _E()
            return _R()

    ok = fetch_youtube_annual_summary(
        "2026-01-01", "2026-12-27", "2025-01-01", "2025-12-27",
        creds=FakeCredsNoScope(), yt_service=FakeYT(), yta_service=FakeYTA(), channel_info={"id": "UC123", "title": "ONM"},
    )
    assert ok["status"] == "ok"
    assert ok["period_totals"]["watch_hours"] == 110.0
    assert ok["format_split"][0]["content_type"] == "VIDEO_ON_DEMAND"
    assert ok["top_videos_by_watch_hours"][0]["title"] == "Workshop #1"


def test_ecosystem_collectors_and_pii_firewall(tmp_path: Path):
    # ONR SQLite DB test
    db_path = tmp_path / "onr.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE state_items (namespace TEXT, key TEXT, data TEXT, message_id INTEGER, status TEXT)")
    conn.execute(
        "INSERT INTO state_items VALUES (?, ?, ?, ?, ?)",
        ("onr_papers", "2601.00001", json.dumps({"arxiv_id": "2601.00001", "title": "Test SNN", "is_open_license": True, "license": "CC-BY-4.0", "published_date": "2026-02-01"}), 1, None),
    )
    conn.execute(
        "INSERT INTO state_items VALUES (?, ?, ?, ?, ?)",
        ("onr_stats", "2601.00001", json.dumps({"status": "completed", "proposed_at": "2026-02-02", "thumbs_up": 7, "thread_messages": 4, "participants": ["alice"]}), 1, "completed"),
    )
    conn.commit()
    conn.close()
    onr_res = collect_onr_metrics(start_date="2026-01-01", end_date="2026-12-27", db_path=db_path)
    assert onr_res["papers_total_in_db"] == 1
    assert onr_res["open_license_pct"] == 100.0
    assert onr_res["total_votes_flames"] == 7

    # Discord anonymization test (no IDs or handles in output)
    disc_res = collect_discord_annual_metrics(
        start_date="2026-01-01",
        end_date="2026-12-27",
        include_live=False,
        cross_plane_path=tmp_path / "missing.json",
        members_override=[
            {"user": {"id": "123456789012345678", "username": "secret_user", "bot": False}, "joined_at": "2026-03-14T10:00:00Z"},
            {"user": {"id": "999999999999999999", "username": "bot_user", "bot": True}, "joined_at": "2026-03-15T10:00:00Z"},
        ],
        public_channel_messages_override={
            "general": [
                {"id": "1", "timestamp": "2026-05-01T12:00:00Z", "author": {"id": "123456789012345678", "username": "secret_user", "bot": False}, "content": "private text"},
                {"id": "2", "timestamp": "2026-05-02T12:00:00Z", "author": {"id": "999999999999999999", "username": "bot_user", "bot": True}, "content": "bot text"},
            ],
        },
    )
    serialized = json.dumps(disc_res)
    assert "123456789012345678" not in serialized
    assert "secret_user" not in serialized
    assert "private text" not in serialized
    assert disc_res["retained_joins_by_month"] == {"2026-03": 1}
    assert disc_res["public_activity"]["human_messages"] == 1
    assert disc_res["public_activity"]["unique_human_authors"] == 1
    assert disc_res["public_activity"]["human_messages_by_month"] == {"2026-05": 1}

    # Mocked GitHub + Bluesky
    class FakeGH:
        def get(self, url, headers=None, params=None, timeout=15):
            if "/orgs/" in url and "/repos" in url:
                return FakeHTTPResp(200, [{"name": "open-neuromorphic", "stargazers_count": 300, "forks_count": 20, "open_issues_count": 3, "pushed_at": "2026-12-01T00:00:00Z"}])
            if "search/issues" in url:
                return FakeHTTPResp(200, {"total_count": 12})
            if "/commits" in url:
                return FakeHTTPResp(200, [{"author": {"login": "alice"}}])
            if "/issues/136" in url:
                return FakeHTTPResp(200, {"state": "closed", "closed_at": "2026-09-10T00:00:00Z", "comments": 4, "title": "Add opset"})
            return FakeHTTPResp(404, {})

    gh_res = collect_github_ecosystem_metrics(
        website_dir=tmp_path,
        start_date="2026-01-01",
        end_date="2026-12-27",
        prev_start_date="2025-01-01",
        prev_end_date="2025-12-27",
        clicked_issue_urls=["https://github.com/neuromorphs/NIR/issues/136"],
        token="fake",
        session=FakeGH(),
    )
    assert gh_res["issue_outcomes"]["closed_count"] == 1
    assert gh_res["issue_outcomes"]["resolution_rate_pct"] == 100.0

    class FakeBSKY:
        def post(self, url, json=None, timeout=15):
            return FakeHTTPResp(200, {"did": "did:plc:abc", "accessJwt": "tok", "didDoc": {}})

        def get(self, url, params=None, headers=None, timeout=15):
            if "getProfile" in url:
                return FakeHTTPResp(200, {"handle": "onm.bsky.social", "followersCount": 50, "postsCount": 10})
            return FakeHTTPResp(200, {"feed": [{"post": {"record": {"createdAt": "2026-12-20T00:00:00Z", "text": "New Short"}, "likeCount": 5, "repostCount": 2, "replyCount": 1, "quoteCount": 0}}]})

    bsky_res = collect_bluesky_metrics(start_date="2026-01-01", end_date="2026-12-27", handle="onm.bsky.social", app_password="pw", session=FakeBSKY())
    assert bsky_res["followers"] == 50
    assert bsky_res["total_likes"] == 5

    # PII firewall checks
    assert find_community_pii_violations("Contact alice@example.com or ID 123456789012345678")
    snapshot = {
        "label": "2026",
        "generated_at": "2026-12-28T00:00:00Z",
        "date_range": {"start_date": "2026-01-01", "end_date": "2026-12-27"},
        "previous_range": {"start_date": "2025-01-01", "end_date": "2025-12-27"},
        "ga4": {
            "primary_totals": {"engaged_sessions": 100, "engagement_hours": 10.5, "screen_page_views": 300, "sessions": 200},
            "bot_adjusted_totals": {"sessions": 150, "excluded_flagged_countries": ["Singapore"], "excluded_sessions": 50, "engagement_rate_pct": 66.7, "avg_seconds_per_session": 25.0},
            "geo_flagged_anomalies": [{"country": "Singapore", "active_users": 50, "sessions": 50, "engaged_sessions": 0, "engagement_rate_pct": 0.0, "avg_seconds_per_session": 0.5}],
        },
        "gsc": {},
        "youtube": {"status": "missing_yt_analytics_scope", "channel_totals": {"subscribers": 2440, "lifetime_views": 58703, "videos": 49}},
        "github": gh_res,
        "bluesky": bsky_res,
        "onr": onr_res,
        "discord": disc_res,
        "website_inventory": {
            "governance": {"core_leadership_team_count": 3, "voting_members_count": 14, "policy_docs": ["open-definition.md"]},
            "partner_pipeline_leadership_only": {"total": 15, "active_count": 1, "preview_count": 14, "by_stage": {"confirmed_verbal": 1}},
        },
        "llm_ops": {"status": "ok", "calls": 50, "total_tokens": 100000, "estimated_cost_usd": 4.25, "by_model": {"gemini-4-neon": 10}},
    }
    comm_md = render_community_report(snapshot)
    assert find_community_pii_violations(comm_md) == []
    lead_md = render_leadership_report(snapshot)
    assert "Leadership Strategic Diagnostics" in lead_md
    assert "4.25" in lead_md
    assert "confirmed_verbal" in lead_md


def test_resolve_date_windows():
    label, s, e, ps, pe, yrs = resolve_date_windows(2025, None)
    assert label == "2025"
    assert (s, e) == ("2025-01-01", "2025-12-31")
    assert (ps, pe) == ("2024-01-01", "2024-12-31")
    assert 2024 in yrs and 2025 in yrs
