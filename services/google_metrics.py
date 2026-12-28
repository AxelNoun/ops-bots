"""
Google Search Console (GSC) & Google Analytics 4 (GA4) telemetry service for ONM.

Design invariants:
- Zero extra third-party dependencies beyond already-installed `google-auth`,
  `google-auth-oauthlib`, and `requests` (uses `AuthorizedSession` over REST).
- Strict least-privilege token separation:
  - Read-only snapshots & GA4 funnel queries use `token_metrics.json`
    (`webmasters.readonly` + `analytics.readonly`).
  - GA4 Admin / GSC write mutations require explicit `write=True` backed by
    `token_metrics_write.json` (`webmasters` + `analytics.edit`) OR a service
    account with Editor/Full access, AND default to `dry_run=True`.
- Never log or print raw tokens, refresh tokens, client secrets, or private keys.
"""
from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

import config
from utils import google_api_utils

GSC_WEBMASTERS_BASE = "https://searchconsole.googleapis.com/webmasters/v3"
GSC_INSPECTION_BASE = "https://searchconsole.googleapis.com/v1"
GA4_DATA_V1BETA = "https://analyticsdata.googleapis.com/v1beta"
GA4_DATA_V1ALPHA = "https://analyticsdata.googleapis.com/v1alpha"
GA4_ADMIN_V1BETA = "https://analyticsadmin.googleapis.com/v1beta"
GA4_ADMIN_V1ALPHA = "https://analyticsadmin.googleapis.com/v1alpha"

DEFAULT_TIMEOUT_SECONDS = 30


class GoogleMetricsError(RuntimeError):
    """Actionable error raised on Google Search Console / GA4 API failures."""

    def __init__(self, message: str, *, status_code: int | None = None, api_hint: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.api_hint = api_hint


def _extract_error_hint(status_code: int, body_text: str, url: str) -> str:
    low = body_text.lower()
    if "service_disabled" in low or "has not been used in project" in low or "is disabled" in low:
        if "analyticsdata" in url or "analyticsdata" in low:
            return "Enable 'Google Analytics Data API' (analyticsdata.googleapis.com) in GCP project."
        if "analyticsadmin" in url or "analyticsadmin" in low:
            return "Enable 'Google Analytics Admin API' (analyticsadmin.googleapis.com) in GCP project."
        if "searchconsole" in url or "webmasters" in low:
            return "Enable 'Google Search Console API' (searchconsole.googleapis.com) in GCP project."
    if status_code == 403 and ("insufficient" in low or "permission" in low):
        if "analyticsadmin" in url:
            return "Grant Viewer (read) or Editor (write) role on the GA4 property in GA4 Admin -> Property Access Management."
        if "analyticsdata" in url:
            return "Grant Viewer role on the GA4 property in GA4 Admin -> Property Access Management."
        if "searchconsole" in url:
            return "Verify account/service-account access in Google Search Console -> Settings -> Users and permissions."
    return ""


def load_metrics_credentials(
    *,
    write: bool = False,
    allow_interactive: bool = False,
    token_file: str | None = None,
    service_account_file: str | None = None,
):
    """Load credentials for GSC + GA4 with strict read-only vs read-write separation."""
    scopes = list(config.METRICS_WRITE_SCOPES if write else config.METRICS_READONLY_SCOPES)
    sa_path = service_account_file or config.METRICS_SERVICE_ACCOUNT_FILE
    if sa_path and os.path.isfile(sa_path):
        return service_account.Credentials.from_service_account_file(sa_path, scopes=scopes)

    resolved_token = token_file or (config.METRICS_WRITE_TOKEN_FILE if write else config.METRICS_TOKEN_FILE)
    try:
        return google_api_utils.get_credentials(resolved_token, scopes, allow_interactive=allow_interactive)
    except RuntimeError as exc:
        flag = " --write" if write else ""
        raise GoogleMetricsError(
            f"Google metrics credentials missing or expired at '{resolved_token}'. "
            f"Run '.venv/bin/python ops/auth_metrics.py{flag}' interactively to authenticate."
        ) from exc


def build_authorized_session(*, write: bool = False, creds: Any | None = None) -> AuthorizedSession:
    credentials = creds if creds is not None else load_metrics_credentials(write=write, allow_interactive=False)
    return AuthorizedSession(credentials)


def _request_json(
    session: Any,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    resp = session.request(method, url, params=params, json=json_body, timeout=timeout)
    if resp.status_code >= 400:
        detail = ""
        try:
            payload = resp.json()
            err = payload.get("error") or {}
            detail = str(err.get("message") or payload)
        except Exception:
            detail = (resp.text or "")[:400]
        hint = _extract_error_hint(resp.status_code, detail, url)
        msg = f"HTTP {resp.status_code} calling {method} {url}: {detail}"
        if hint:
            msg = f"{msg} | Hint: {hint}"
        raise GoogleMetricsError(msg, status_code=resp.status_code, api_hint=hint or None)
    if not resp.content:
        return {}
    return resp.json()


def _date_window(days: int, end_offset_days: int = 0) -> tuple[str, str]:
    end_d = date.today() - timedelta(days=end_offset_days)
    start_d = end_d - timedelta(days=max(days, 1) - 1)
    return start_d.isoformat(), end_d.isoformat()


def _pct_delta(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return round(((current - previous) / previous) * 100.0, 2)


# ---------------------------------------------------------------------------
# Google Search Console Client
# ---------------------------------------------------------------------------


class GSCClient:
    """Thin REST client for Google Search Console (read-only default, gated writes)."""

    def __init__(self, session: Any, *, allow_write: bool = False):
        self.session = session
        self.allow_write = allow_write

    def list_sites(self) -> list[dict[str, Any]]:
        data = _request_json(self.session, "GET", f"{GSC_WEBMASTERS_BASE}/sites")
        return list(data.get("siteEntry") or [])

    def resolve_site_url(self, preferred: str | None = None) -> str:
        sites = self.list_sites()
        site_urls = [str(s.get("siteUrl") or "") for s in sites if s.get("siteUrl")]
        if preferred and preferred in site_urls:
            return preferred
        if preferred:
            stripped = preferred.rstrip("/")
            for candidate in site_urls:
                if candidate.rstrip("/") == stripped:
                    return candidate
            domain = stripped.replace("https://", "").replace("http://", "")
            sc_domain = f"sc-domain:{domain}"
            if sc_domain in site_urls:
                return sc_domain
        for candidate in site_urls:
            if "open-neuromorphic.org" in candidate:
                return candidate
        if preferred:
            return preferred
        raise GoogleMetricsError("No verified Search Console sites found for the authenticated account.")

    def query_search_analytics(
        self,
        site_url: str,
        *,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
        row_limit: int = 100,
        dimension_filter_groups: list[dict[str, Any]] | None = None,
        search_type: str = "web",
    ) -> list[dict[str, Any]]:
        encoded_site = quote(site_url, safe="")
        body: dict[str, Any] = {
            "startDate": start_date,
            "endDate": end_date,
            "rowLimit": row_limit,
            "type": search_type,
        }
        if dimensions:
            body["dimensions"] = dimensions
        if dimension_filter_groups:
            body["dimensionFilterGroups"] = dimension_filter_groups
        data = _request_json(
            self.session,
            "POST",
            f"{GSC_WEBMASTERS_BASE}/sites/{encoded_site}/searchAnalytics/query",
            json_body=body,
        )
        return list(data.get("rows") or [])

    def list_sitemaps(self, site_url: str) -> list[dict[str, Any]]:
        encoded_site = quote(site_url, safe="")
        data = _request_json(self.session, "GET", f"{GSC_WEBMASTERS_BASE}/sites/{encoded_site}/sitemaps")
        return list(data.get("sitemap") or [])

    def inspect_url(self, site_url: str, inspection_url: str) -> dict[str, Any]:
        return _request_json(
            self.session,
            "POST",
            f"{GSC_INSPECTION_BASE}/urlInspection/index:inspect",
            json_body={"inspectionUrl": inspection_url, "siteUrl": site_url},
        )

    def submit_sitemap(self, site_url: str, feedpath: str, *, dry_run: bool = True) -> dict[str, Any]:
        if dry_run:
            return {"dry_run": True, "action": "submit_sitemap", "site_url": site_url, "feedpath": feedpath}
        if not self.allow_write:
            raise GoogleMetricsError(
                "submit_sitemap requires write credentials (`allow_write=True` with `webmasters` scope)."
            )
        encoded_site = quote(site_url, safe="")
        encoded_feed = quote(feedpath, safe="")
        _request_json(self.session, "PUT", f"{GSC_WEBMASTERS_BASE}/sites/{encoded_site}/sitemaps/{encoded_feed}")
        return {"dry_run": False, "action": "submit_sitemap", "site_url": site_url, "feedpath": feedpath, "status": "submitted"}

    def analyze_cannibalization(
        self,
        site_url: str,
        *,
        keyword: str = "neuromorphic computing",
        days: int = 28,
        row_limit: int = 250,
    ) -> dict[str, Any]:
        # GSC has a ~2 day lag; anchor end_date 2 days ago for stable full-day totals.
        start_date, end_date = _date_window(days, end_offset_days=2)
        rows = self.query_search_analytics(
            site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=["query", "page"],
            row_limit=row_limit,
            dimension_filter_groups=[
                {
                    "filters": [
                        {
                            "dimension": "query",
                            "operator": "contains",
                            "expression": keyword,
                        }
                    ]
                }
            ],
        )
        by_query: dict[str, list[dict[str, Any]]] = {}
        by_page: dict[str, dict[str, Any]] = {}
        for r in rows:
            keys = r.get("keys") or ["", ""]
            q = str(keys[0])
            page = str(keys[1]) if len(keys) > 1 else ""
            clicks = float(r.get("clicks", 0))
            impressions = float(r.get("impressions", 0))
            ctr = round(float(r.get("ctr", 0)) * 100.0, 2)
            pos = round(float(r.get("position", 0)), 2)
            entry = {"page": page, "clicks": int(clicks), "impressions": int(impressions), "ctr_pct": ctr, "position": pos}
            by_query.setdefault(q, []).append(entry)

            agg = by_page.setdefault(page, {"page": page, "clicks": 0, "impressions": 0, "weighted_pos": 0.0, "queries": 0})
            agg["clicks"] += int(clicks)
            agg["impressions"] += int(impressions)
            agg["weighted_pos"] += pos * impressions
            agg["queries"] += 1

        page_summary = []
        for agg in by_page.values():
            impr = agg["impressions"]
            avg_pos = round(agg["weighted_pos"] / impr, 2) if impr else 0.0
            ctr_pct = round((agg["clicks"] / impr) * 100.0, 2) if impr else 0.0
            page_summary.append({
                "page": agg["page"],
                "clicks": agg["clicks"],
                "impressions": impr,
                "ctr_pct": ctr_pct,
                "avg_position": avg_pos,
                "matching_queries": agg["queries"],
            })
        page_summary.sort(key=lambda x: (x["impressions"], x["clicks"]), reverse=True)

        cannibalized_queries = []
        for q, pages in by_query.items():
            pages_sorted = sorted(pages, key=lambda x: (x["impressions"], x["clicks"]), reverse=True)
            total_impr = sum(p["impressions"] for p in pages_sorted)
            if len(pages_sorted) > 1 and total_impr > 0:
                top_share = round((pages_sorted[0]["impressions"] / total_impr) * 100.0, 1)
                cannibalized_queries.append({
                    "query": q,
                    "total_impressions": total_impr,
                    "total_clicks": sum(p["clicks"] for p in pages_sorted),
                    "competing_pages_count": len(pages_sorted),
                    "top_page_impression_share_pct": top_share,
                    "pages": pages_sorted[:5],
                })
        cannibalized_queries.sort(key=lambda x: x["total_impressions"], reverse=True)

        return {
            "keyword": keyword,
            "date_range": {"start_date": start_date, "end_date": end_date},
            "total_query_page_rows": len(rows),
            "pages_competing_for_keyword": page_summary[:20],
            "multi_page_queries": cannibalized_queries[:20],
        }

    def summarize_seo_snapshot(
        self,
        site_url: str,
        *,
        days: int = 28,
        hub_path_prefix: str | None = None,
    ) -> dict[str, Any]:
        hub_prefix = hub_path_prefix or config.ANALYTICS_HUB_PATH_PREFIX
        start_date, end_date = _date_window(days, end_offset_days=2)
        prev_end = date.fromisoformat(start_date) - timedelta(days=1)
        prev_start = prev_end - timedelta(days=max(days, 1) - 1)

        def _totals(s_date: str, e_date: str) -> dict[str, Any]:
            rows = self.query_search_analytics(site_url, start_date=s_date, end_date=e_date, dimensions=[], row_limit=1)
            if not rows:
                return {"clicks": 0, "impressions": 0, "ctr_pct": 0.0, "position": 0.0}
            r = rows[0]
            return {
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }

        cur_totals = _totals(start_date, end_date)
        prev_totals = _totals(prev_start.isoformat(), prev_end.isoformat())

        top_queries_raw = self.query_search_analytics(
            site_url, start_date=start_date, end_date=end_date, dimensions=["query"], row_limit=200
        )
        top_queries = [
            {
                "query": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }
            for r in top_queries_raw
        ]

        striking_distance = sorted(
            [q for q in top_queries if 4.0 <= q["position"] <= 20.0 and q["impressions"] >= 20],
            key=lambda x: x["impressions"],
            reverse=True,
        )[:25]

        top_pages_raw = self.query_search_analytics(
            site_url, start_date=start_date, end_date=end_date, dimensions=["page"], row_limit=100
        )
        top_pages = [
            {
                "page": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }
            for r in top_pages_raw
        ]

        hub_exact_url = f"https://open-neuromorphic.org{hub_prefix}"
        hub_queries_raw = self.query_search_analytics(
            site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=["query"],
            row_limit=50,
            dimension_filter_groups=[
                {"filters": [{"dimension": "page", "operator": "equals", "expression": hub_exact_url}]}
            ],
        )
        hub_queries = [
            {
                "query": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }
            for r in hub_queries_raw
        ]

        head_term = self.analyze_cannibalization(site_url, keyword="neuromorphic computing", days=days)
        sitemaps = self.list_sitemaps(site_url)

        return {
            "site_url": site_url,
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "previous_range": {"start_date": prev_start.isoformat(), "end_date": prev_end.isoformat()},
            "totals": cur_totals,
            "previous_totals": prev_totals,
            "deltas_pct": {
                "clicks": _pct_delta(cur_totals["clicks"], prev_totals["clicks"]),
                "impressions": _pct_delta(cur_totals["impressions"], prev_totals["impressions"]),
            },
            "hub_page": {
                "url": hub_exact_url,
                "summary": next((p for p in top_pages if p["page"] == hub_exact_url), None),
                "top_queries": hub_queries[:25],
            },
            "head_term_cannibalization": head_term,
            "top_queries": top_queries[:30],
            "top_pages": top_pages[:30],
            "striking_distance_queries": striking_distance,
            "sitemaps": [
                {
                    "path": sm.get("path"),
                    "last_submitted": sm.get("lastSubmitted"),
                    "is_pending": sm.get("isPending"),
                    "warnings": int(sm.get("warnings", 0) or 0),
                    "errors": int(sm.get("errors", 0) or 0),
                }
                for sm in sitemaps
            ],
        }


# ---------------------------------------------------------------------------
# Google Analytics 4 Data & Funnel Client (Pure Read-Only)
# ---------------------------------------------------------------------------


def _page_path_filter(match_type: str, value: str) -> dict[str, Any]:
    return {
        "andGroup": {
            "expressions": [
                {"funnelEventFilter": {"eventName": "page_view"}},
                {
                    "funnelFieldFilter": {
                        "fieldName": "unifiedPagePathScreen",
                        "stringFilter": {"matchType": match_type, "value": value},
                    }
                },
            ]
        }
    }


def _build_onm_funnel_presets() -> dict[str, dict[str, Any]]:
    """Pre-built ONM conversion/navigation funnels runnable with pure read-only analytics.readonly."""
    return {
        "hub_to_guides": {
            "description": "Users landing on /neuromorphic-computing/ -> Hardware/Software/Ecosystem -> Outbound/Community action",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed /neuromorphic-computing/ Hub",
                    "filterExpression": _page_path_filter("EXACT", "/neuromorphic-computing/"),
                },
                {
                    "name": "Explored Hardware, Software, or Ecosystem",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/hardware"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/organizations"),
                                _page_path_filter("BEGINS_WITH", "/ecosystem/directory"),
                            ]
                        }
                    },
                },
                {
                    "name": "Clicked Outbound Link or Visited Getting Involved",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                {"funnelEventFilter": {"eventName": "click"}},
                                _page_path_filter("BEGINS_WITH", "/getting-involved"),
                            ]
                        }
                    },
                },
            ],
        },
        "guides_to_community": {
            "description": "Users entering via Hardware/Software Guides -> Exploring Hub/Community -> Outbound action",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed Hardware or Software Guide",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/hardware"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software"),
                            ]
                        }
                    },
                },
                {
                    "name": "Navigated to Hub, Getting Involved, or Supporters",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("EXACT", "/neuromorphic-computing/"),
                                _page_path_filter("BEGINS_WITH", "/getting-involved"),
                                _page_path_filter("BEGINS_WITH", "/supporters"),
                            ]
                        }
                    },
                },
                {
                    "name": "Outbound Click (Discord / GitHub / Partner)",
                    "filterExpression": {"funnelEventFilter": {"eventName": "click"}},
                },
            ],
        },
        "research_landscape_journey": {
            "description": "Readers of Research Landscape pillar -> Hub or Guides",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed Research Landscape Article",
                    "filterExpression": _page_path_filter("CONTAINS", "research-landscape-neuromorphic-science"),
                },
                {
                    "name": "Visited Hub, Hardware, or Software Guides",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("EXACT", "/neuromorphic-computing/"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/hardware"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software"),
                            ]
                        }
                    },
                },
            ],
        },
    }


ONM_FUNNEL_PRESETS = _build_onm_funnel_presets()


def _parse_ga4_report_rows(resp: dict[str, Any]) -> list[dict[str, Any]]:
    dim_headers = [h.get("name", "") for h in (resp.get("dimensionHeaders") or [])]
    met_headers = [h.get("name", "") for h in (resp.get("metricHeaders") or [])]
    out: list[dict[str, Any]] = []
    for row in resp.get("rows") or []:
        item: dict[str, Any] = {}
        for idx, d in enumerate(row.get("dimensionValues") or []):
            if idx < len(dim_headers):
                item[dim_headers[idx]] = d.get("value", "")
        for idx, m in enumerate(row.get("metricValues") or []):
            if idx < len(met_headers):
                raw_val = m.get("value", "0")
                try:
                    num = float(raw_val)
                    item[met_headers[idx]] = int(num) if num.is_integer() else round(num, 4)
                except (TypeError, ValueError):
                    item[met_headers[idx]] = raw_val
        out.append(item)
    return out


class GA4DataClient:
    """Read-only client for GA4 Data API v1beta reports and v1alpha funnel reports."""

    def __init__(self, session: Any):
        self.session = session

    @staticmethod
    def _norm_property(property_id: str) -> str:
        clean = str(property_id).strip()
        if clean.startswith("properties/"):
            return clean
        return f"properties/{clean}"

    def run_report(
        self,
        property_id: str,
        *,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
        metrics: list[str],
        dimension_filter: dict[str, Any] | None = None,
        order_bys: list[dict[str, Any]] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        body: dict[str, Any] = {
            "dateRanges": [{"startDate": start_date, "endDate": end_date}],
            "metrics": [{"name": m} for m in metrics],
            "limit": limit,
        }
        if dimensions:
            body["dimensions"] = [{"name": d} for d in dimensions]
        if dimension_filter:
            body["dimensionFilter"] = dimension_filter
        if order_bys:
            body["orderBys"] = order_bys
        data = _request_json(self.session, "POST", f"{GA4_DATA_V1BETA}/{prop}:runReport", json_body=body)
        return _parse_ga4_report_rows(data)

    def run_funnel_report(
        self,
        property_id: str,
        *,
        start_date: str,
        end_date: str,
        steps: list[dict[str, Any]],
        is_open_funnel: bool = False,
    ) -> dict[str, Any]:
        prop = self._norm_property(property_id)
        body = {
            "dateRanges": [{"startDate": start_date, "endDate": end_date}],
            "funnel": {
                "isOpenFunnel": bool(is_open_funnel),
                "steps": steps,
            },
        }
        data = _request_json(self.session, "POST", f"{GA4_DATA_V1ALPHA}/{prop}:runFunnelReport", json_body=body)
        table = data.get("funnelTable") or {}
        parsed_steps = _parse_ga4_report_rows(table)
        return {
            "date_range": {"start_date": start_date, "end_date": end_date},
            "is_open_funnel": bool(is_open_funnel),
            "steps": parsed_steps,
        }

    def summarize_ga4_snapshot(
        self,
        property_id: str,
        *,
        days: int = 28,
        hub_path_prefix: str | None = None,
        run_funnels: bool = True,
    ) -> dict[str, Any]:
        hub_prefix = hub_path_prefix or config.ANALYTICS_HUB_PATH_PREFIX
        start_date, end_date = _date_window(days, end_offset_days=1)

        totals_rows = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            metrics=[
                "activeUsers",
                "sessions",
                "engagedSessions",
                "engagementRate",
                "averageSessionDuration",
                "screenPageViews",
                "eventCount",
            ],
            limit=1,
        )
        totals = totals_rows[0] if totals_rows else {}

        channels = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionDefaultChannelGroup"],
            metrics=["sessions", "activeUsers", "engagedSessions", "engagementRate"],
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=15,
        )

        referrers = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionSource"],
            metrics=["sessions", "activeUsers", "engagedSessions"],
            dimension_filter={
                "filter": {
                    "fieldName": "sessionDefaultChannelGroup",
                    "stringFilter": {"matchType": "EXACT", "value": "Referral"},
                }
            },
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=30,
        )

        landing_pages = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["landingPagePlusQueryString"],
            metrics=["sessions", "activeUsers", "engagedSessions", "engagementRate", "averageSessionDuration"],
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=30,
        )

        hub_rows = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["pagePath"],
            metrics=["screenPageViews", "activeUsers", "sessions", "engagementRate", "averageSessionDuration"],
            dimension_filter={
                "filter": {
                    "fieldName": "pagePath",
                    "stringFilter": {"matchType": "EXACT", "value": hub_prefix},
                }
            },
            limit=5,
        )

        top_events = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["eventName"],
            metrics=["eventCount", "totalUsers"],
            order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
            limit=20,
        )

        site_search_summary = self.query_site_searches(property_id, days=days, limit=30)

        funnels: dict[str, Any] = {}
        if run_funnels:
            for name, spec in ONM_FUNNEL_PRESETS.items():
                try:
                    funnels[name] = self.run_funnel_report(
                        property_id,
                        start_date=start_date,
                        end_date=end_date,
                        steps=spec["steps"],
                        is_open_funnel=bool(spec.get("isOpenFunnel", False)),
                    )
                    funnels[name]["description"] = spec["description"]
                except GoogleMetricsError as exc:
                    funnels[name] = {"error": str(exc), "description": spec["description"]}

        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "totals": totals,
            "hub_page": hub_rows[0] if hub_rows else None,
            "channels": channels,
            "top_referral_sources": referrers,
            "top_landing_pages": landing_pages,
            "top_events": top_events,
            "top_site_searches": site_search_summary["top_searches"],
            "zero_result_site_searches": site_search_summary["zero_result_searches"],
            "funnels": funnels,
        }

    def query_site_searches(
        self,
        property_id: str,
        *,
        days: int = 28,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return top on-site search terms (and zero-result gaps once custom dimension is registered)."""
        start_date, end_date = _date_window(days, end_offset_days=1)
        raw_terms = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["searchTerm"],
            metrics=["eventCount", "totalUsers"],
            dimension_filter={
                "filter": {
                    "fieldName": "eventName",
                    "stringFilter": {"matchType": "EXACT", "value": "search"},
                }
            },
            order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
            limit=limit,
        )
        top_searches = [
            row for row in raw_terms
            if str(row.get("searchTerm") or "").strip() not in {"", "(not set)"}
        ]

        zero_result_searches: list[dict[str, Any]] = []
        try:
            raw_zero = self.run_report(
                property_id,
                start_date=start_date,
                end_date=end_date,
                dimensions=["searchTerm"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "andGroup": {
                        "expressions": [
                            {
                                "filter": {
                                    "fieldName": "eventName",
                                    "stringFilter": {"matchType": "EXACT", "value": "search"},
                                }
                            },
                            {
                                "filter": {
                                    "fieldName": "customEvent:zero_results",
                                    "stringFilter": {"matchType": "EXACT", "value": "true"},
                                }
                            },
                        ]
                    }
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=limit,
            )
            zero_result_searches = [
                row for row in raw_zero
                if str(row.get("searchTerm") or "").strip() not in {"", "(not set)"}
            ]
        except GoogleMetricsError:
            # Gracefully degrade before the `zero_results` custom dimension is registered in GA4.
            zero_result_searches = []

        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "top_searches": top_searches,
            "zero_result_searches": zero_result_searches,
        }


# ---------------------------------------------------------------------------
# Google Analytics 4 Admin Client (Read Discovery + Gated Dry-Run Writes)
# ---------------------------------------------------------------------------

STANDARD_ONM_EVENT_RULES: list[dict[str, Any]] = [
    {
        "destinationEvent": "discord_invite_click",
        "sourceCopyParameters": True,
        "eventConditions": [
            {"field": "event_name", "comparisonType": "EQUALS", "value": "click"},
            {"field": "link_url", "comparisonType": "CONTAINS", "value": "discord.gg"},
        ],
    },
    {
        "destinationEvent": "github_onm_click",
        "sourceCopyParameters": True,
        "eventConditions": [
            {"field": "event_name", "comparisonType": "EQUALS", "value": "click"},
            {"field": "link_url", "comparisonType": "CONTAINS", "value": "github.com/open-neuromorphic"},
        ],
    },
    {
        "destinationEvent": "hub_neuromorphic_view",
        "sourceCopyParameters": True,
        "eventConditions": [
            {"field": "event_name", "comparisonType": "EQUALS", "value": "page_view"},
            {"field": "page_location", "comparisonType": "CONTAINS", "value": "/neuromorphic-computing/"},
        ],
    },
]

STANDARD_ONM_KEY_EVENTS: list[dict[str, Any]] = [
    {"eventName": "discord_invite_click", "countingMethod": "ONCE_PER_SESSION"},
    {"eventName": "github_onm_click", "countingMethod": "ONCE_PER_SESSION"},
]

STANDARD_ONM_CUSTOM_DIMENSIONS: list[dict[str, Any]] = [
    {
        "parameterName": "search_category",
        "displayName": "Search Category",
        "description": "Active facet category filter in the ONM site search modal",
        "scope": "EVENT",
    },
    {
        "parameterName": "zero_results",
        "displayName": "Search Zero Results",
        "description": "Whether an ONM site search returned zero results (true/false)",
        "scope": "EVENT",
    },
]


class GA4AdminClient:
    """GA4 Admin client supporting read-only property discovery and strictly gated workflow writes."""

    def __init__(self, session: Any, *, allow_write: bool = False):
        self.session = session
        self.allow_write = allow_write

    @staticmethod
    def _norm_property(property_id: str) -> str:
        clean = str(property_id).strip()
        return clean if clean.startswith("properties/") else f"properties/{clean}"

    def list_account_summaries(self) -> list[dict[str, Any]]:
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/accountSummaries")
        return list(data.get("accountSummaries") or [])

    def list_data_streams(self, property_id: str) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/dataStreams")
        return list(data.get("dataStreams") or [])

    def find_property_by_measurement_id(self, measurement_id: str) -> dict[str, Any] | None:
        target = measurement_id.strip().upper()
        for acct in self.list_account_summaries():
            for psum in acct.get("propertySummaries") or []:
                prop = str(psum.get("property") or "")
                if not prop:
                    continue
                for stream in self.list_data_streams(prop):
                    web = stream.get("webStreamData") or {}
                    mid = str(web.get("measurementId") or "").strip().upper()
                    if mid == target:
                        return {
                            "account": acct.get("displayName"),
                            "property": prop,
                            "property_id": prop.split("/")[-1],
                            "property_display_name": psum.get("displayName"),
                            "data_stream": stream.get("name"),
                            "measurement_id": mid,
                            "default_uri": web.get("defaultUri"),
                        }
        return None

    def list_key_events(self, property_id: str) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/keyEvents")
        return list(data.get("keyEvents") or [])

    def list_custom_dimensions(self, property_id: str) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/customDimensions")
        return list(data.get("customDimensions") or [])

    def list_event_create_rules(self, data_stream_name: str) -> list[dict[str, Any]]:
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1ALPHA}/{data_stream_name}/eventCreateRules")
        return list(data.get("eventCreateRules") or [])

    def plan_onm_workflows(self, property_id: str, data_stream_name: str) -> dict[str, Any]:
        """Inspect live GA4 config and return an idempotent diff plan before mutating anything."""
        existing_rules = self.list_event_create_rules(data_stream_name)
        existing_rule_names = {str(r.get("destinationEvent") or "") for r in existing_rules}
        existing_key_events = self.list_key_events(property_id)
        existing_ke_names = {str(k.get("eventName") or "") for k in existing_key_events}
        existing_dims = self.list_custom_dimensions(property_id)
        existing_dim_params = {str(d.get("parameterName") or "") for d in existing_dims}

        rules_to_create = [r for r in STANDARD_ONM_EVENT_RULES if r["destinationEvent"] not in existing_rule_names]
        rules_existing = [r["destinationEvent"] for r in STANDARD_ONM_EVENT_RULES if r["destinationEvent"] in existing_rule_names]

        ke_to_create = [k for k in STANDARD_ONM_KEY_EVENTS if k["eventName"] not in existing_ke_names]
        ke_existing = [k["eventName"] for k in STANDARD_ONM_KEY_EVENTS if k["eventName"] in existing_ke_names]

        dims_to_create = [d for d in STANDARD_ONM_CUSTOM_DIMENSIONS if d["parameterName"] not in existing_dim_params]
        dims_existing = [d["parameterName"] for d in STANDARD_ONM_CUSTOM_DIMENSIONS if d["parameterName"] in existing_dim_params]

        return {
            "property": self._norm_property(property_id),
            "data_stream": data_stream_name,
            "event_create_rules": {"already_exists": rules_existing, "to_create": rules_to_create},
            "key_events": {"already_exists": ke_existing, "to_create": ke_to_create},
            "custom_dimensions": {"already_exists": dims_existing, "to_create": dims_to_create},
        }

    def apply_onm_workflows(self, property_id: str, data_stream_name: str, *, dry_run: bool = True) -> dict[str, Any]:
        plan = self.plan_onm_workflows(property_id, data_stream_name)
        if dry_run:
            return {
                "dry_run": True,
                "plan": plan,
                "created": {"event_create_rules": [], "key_events": [], "custom_dimensions": []},
            }
        if not self.allow_write:
            raise GoogleMetricsError(
                "Applying GA4 workflows requires write credentials (`allow_write=True` with `analytics.edit` scope)."
            )

        prop = self._norm_property(property_id)
        created_rules: list[str] = []
        created_ke: list[str] = []
        created_dims: list[str] = []

        for rule in plan["event_create_rules"]["to_create"]:
            _request_json(
                self.session,
                "POST",
                f"{GA4_ADMIN_V1ALPHA}/{data_stream_name}/eventCreateRules",
                json_body=rule,
            )
            created_rules.append(rule["destinationEvent"])

        for ke in plan["key_events"]["to_create"]:
            _request_json(
                self.session,
                "POST",
                f"{GA4_ADMIN_V1BETA}/{prop}/keyEvents",
                json_body=ke,
            )
            created_ke.append(ke["eventName"])

        for dim in plan["custom_dimensions"]["to_create"]:
            _request_json(
                self.session,
                "POST",
                f"{GA4_ADMIN_V1BETA}/{prop}/customDimensions",
                json_body=dim,
            )
            created_dims.append(dim["parameterName"])

        return {
            "dry_run": False,
            "plan": plan,
            "created": {
                "event_create_rules": created_rules,
                "key_events": created_ke,
                "custom_dimensions": created_dims,
            },
        }
