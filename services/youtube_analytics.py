"""
YouTube Analytics API v2 + Data API v3 annual metrics service for ONM.

Design invariants:
- Strictly read-only queries against YouTube Analytics API v2 and Data API v3.
- Reuses `config.YOUTUBE_TOKEN_FILE` (`services.youtube._load_youtube_creds`).
- Gracefully degrades when the OAuth token is missing, expired/revoked, lacks
  `yt-analytics.readonly`, or when `youtubeAnalytics.googleapis.com` is disabled,
  returning actionable remediation instructions instead of crashing the annual report.
- Never prints or logs OAuth tokens, client secrets, or refresh tokens.
"""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import config
from services.youtube import _load_youtube_creds, get_authenticated_channel_info

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def parse_iso8601_duration(duration_str: str | None) -> int:
    """Converts an ISO-8601 YouTube duration (e.g. 'PT1H2M3S') into integer seconds."""
    if not duration_str:
        return 0
    m = _ISO_DURATION_RE.match(str(duration_str).strip())
    if not m:
        return 0
    days = int(m.group("days") or 0)
    hours = int(m.group("hours") or 0)
    minutes = int(m.group("minutes") or 0)
    seconds = int(m.group("seconds") or 0)
    return (((days * 24) + hours) * 60 + minutes) * 60 + seconds


def _pct_delta(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return round(((current - previous) / previous) * 100.0, 2)


def _rows_to_dicts(resp: dict[str, Any]) -> list[dict[str, Any]]:
    headers = [str(h.get("name") or "") for h in (resp.get("columnHeaders") or [])]
    out: list[dict[str, Any]] = []
    for row in resp.get("rows") or []:
        item: dict[str, Any] = {}
        for idx, val in enumerate(row):
            if idx < len(headers):
                item[headers[idx]] = val
        out.append(item)
    return out


def _classify_youtube_error(exc: Exception) -> dict[str, Any]:
    msg = str(exc)
    low = msg.lower()
    if "invalid_grant" in low or "expired or revoked" in low or "missing or invalid" in low:
        return {
            "status": "expired_or_revoked_token",
            "error": msg,
            "remediation": (
                "Re-run '.venv/bin/python ops/auth_youtube.py' and sign in as the "
                "@openneuromorphic channel owner / Brand Account."
            ),
        }
    if "insufficient" in low or "scope" in low or "yt-analytics" in low:
        return {
            "status": "missing_yt_analytics_scope",
            "error": msg,
            "remediation": (
                "Ensure 'https://www.googleapis.com/auth/yt-analytics.readonly' is in "
                "YOUTUBE_SCOPES (config.py) and re-run '.venv/bin/python ops/auth_youtube.py'."
            ),
        }
    if "has not been used in project" in low or "is disabled" in low or "accessnotconfigured" in low:
        return {
            "status": "api_disabled",
            "error": msg,
            "remediation": (
                "Enable 'YouTube Analytics API' (youtubeAnalytics.googleapis.com) in GCP "
                "project 'vital-stack-501909-f2'."
            ),
        }
    return {
        "status": "error",
        "error": msg,
        "remediation": "Check YouTube Data API v3 and YouTube Analytics API configuration and token status.",
    }


def _enrich_videos_metadata(yt_service: Any, video_ids: list[str]) -> dict[str, dict[str, Any]]:
    meta: dict[str, dict[str, Any]] = {}
    unique_ids = [vid for vid in dict.fromkeys(video_ids) if vid]
    for i in range(0, len(unique_ids), 50):
        batch = unique_ids[i : i + 50]
        resp = yt_service.videos().list(
            part="snippet,contentDetails,statistics",
            id=",".join(batch),
        ).execute()
        for item in resp.get("items") or []:
            vid = str(item.get("id") or "")
            snippet = item.get("snippet") or {}
            cd = item.get("contentDetails") or {}
            stats = item.get("statistics") or {}
            dur_s = parse_iso8601_duration(cd.get("duration"))
            title = str(snippet.get("title") or "")
            is_short = dur_s <= 180 and ("#short" in title.lower() or "#shorts" in title.lower() or dur_s <= 65)
            meta[vid] = {
                "title": title,
                "published_at": str(snippet.get("publishedAt") or "")[:10],
                "duration_seconds": dur_s,
                "format_guess": "short" if is_short else "long_form",
                "lifetime_views": int(stats.get("viewCount", 0) or 0),
                "lifetime_likes": int(stats.get("likeCount", 0) or 0),
                "lifetime_comments": int(stats.get("commentCount", 0) or 0),
            }
    return meta


def parse_youtube_studio_csv(csv_dir: Path | None) -> dict[str, Any] | None:
    """Optionally imports YouTube Studio reach metrics (Impressions & CTR) from exported CSVs."""
    if not csv_dir or not csv_dir.is_dir():
        return None
    candidates = sorted(
        p for p in csv_dir.rglob("*.csv")
        if any(tok in p.name.lower() for tok in ("youtube", "studio", "table data"))
    )
    if not candidates:
        return None

    results: list[dict[str, Any]] = []
    for path in candidates:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = reader.fieldnames or []
                lower_fields = {fn.lower(): fn for fn in fieldnames}
                impr_col = lower_fields.get("impressions")
                ctr_col = next((v for k, v in lower_fields.items() if "click-through" in k or "ctr" in k), None)
                if not impr_col and not ctr_col:
                    continue
                rows = list(reader)
                total_impr = 0
                ctr_vals: list[float] = []
                for row in rows:
                    if impr_col and row.get(impr_col):
                        cleaned = re.sub(r"[^\d.]", "", str(row[impr_col]))
                        if cleaned:
                            total_impr += int(float(cleaned))
                    if ctr_col and row.get(ctr_col):
                        cleaned = re.sub(r"[^\d.]", "", str(row[ctr_col]))
                        if cleaned:
                            ctr_vals.append(float(cleaned))
                results.append({
                    "file": path.name,
                    "row_count": len(rows),
                    "total_impressions": total_impr,
                    "avg_impressions_ctr_pct": round(sum(ctr_vals) / len(ctr_vals), 2) if ctr_vals else None,
                })
        except Exception:
            continue
    if not results:
        return None
    return {"files": results}


def check_youtube_analytics_access() -> dict[str, Any]:
    """Read-only probe checking YouTube token validity and `yt-analytics.readonly` scope."""
    try:
        creds = _load_youtube_creds()
    except Exception as exc:
        return _classify_youtube_error(exc)

    if hasattr(creds, "has_scopes") and not creds.has_scopes([config.YOUTUBE_ANALYTICS_SCOPE]):
        return {
            "status": "missing_yt_analytics_scope",
            "error": f"Token at '{config.YOUTUBE_TOKEN_FILE}' lacks '{config.YOUTUBE_ANALYTICS_SCOPE}'.",
            "remediation": (
                "Enable 'YouTube Analytics API' in GCP project 'vital-stack-501909-f2' "
                "and re-run '.venv/bin/python ops/auth_youtube.py'."
            ),
        }

    try:
        ch = get_authenticated_channel_info()
        yta = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
        yta.reports().query(
            ids=f"channel=={ch['id']}",
            startDate="2026-01-01",
            endDate="2026-01-07",
            metrics="views,estimatedMinutesWatched",
        ).execute()
        return {"status": "ok", "channel_id": ch["id"], "channel_title": ch["title"]}
    except HttpError as exc:
        return _classify_youtube_error(exc)
    except Exception as exc:
        return _classify_youtube_error(exc)


def fetch_youtube_annual_summary(
    start_date: str,
    end_date: str,
    prev_start_date: str,
    prev_end_date: str,
    *,
    csv_dir: Path | None = None,
    creds: Any | None = None,
    yt_service: Any | None = None,
    yta_service: Any | None = None,
    channel_info: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Collects annual YouTube reach, watch time, format split, traffic sources, and top videos.

    Supports dependency injection (`creds`, `yt_service`, `yta_service`, `channel_info`)
    for deterministic unit testing without hitting live APIs.
    """
    studio_csv = parse_youtube_studio_csv(csv_dir)

    try:
        resolved_creds = creds if creds is not None else _load_youtube_creds()
    except Exception as exc:
        out = _classify_youtube_error(exc)
        if studio_csv:
            out["studio_csv_import"] = studio_csv
        return out

    # Always attempt Data API v3 channel stats when creds are valid.
    channel_stats: dict[str, Any] = {}
    ch = channel_info
    yt = yt_service
    try:
        if yt is None:
            yt = build("youtube", "v3", credentials=resolved_creds, cache_discovery=False)
        if ch is None:
            resp_me = yt.channels().list(part="snippet,statistics", mine=True).execute()
            items = resp_me.get("items") or []
            if not items:
                raise RuntimeError("Authenticated Google account does not own a YouTube channel.")
            c0 = items[0]
            sn = c0.get("snippet") or {}
            st = c0.get("statistics") or {}
            ch = {"id": str(c0.get("id") or ""), "title": str(sn.get("title") or "")}
            channel_stats = {
                "subscribers": int(st.get("subscriberCount", 0) or 0),
                "lifetime_views": int(st.get("viewCount", 0) or 0),
                "videos": int(st.get("videoCount", 0) or 0),
            }
        else:
            resp_st = yt.channels().list(part="statistics", id=ch["id"]).execute()
            st = ((resp_st.get("items") or [{}])[0]).get("statistics") or {}
            channel_stats = {
                "subscribers": int(st.get("subscriberCount", 0) or 0),
                "lifetime_views": int(st.get("viewCount", 0) or 0),
                "videos": int(st.get("videoCount", 0) or 0),
            }
    except Exception as exc:
        out = _classify_youtube_error(exc)
        if studio_csv:
            out["studio_csv_import"] = studio_csv
        return out

    has_analytics_scope = (
        yta_service is not None
        or not hasattr(resolved_creds, "has_scopes")
        or resolved_creds.has_scopes([config.YOUTUBE_ANALYTICS_SCOPE])
    )
    if not has_analytics_scope:
        out = {
            "status": "missing_yt_analytics_scope",
            "channel": ch,
            "channel_totals": channel_stats,
            "error": f"Token lacks '{config.YOUTUBE_ANALYTICS_SCOPE}'.",
            "remediation": (
                "Enable 'YouTube Analytics API' (youtubeAnalytics.googleapis.com) in GCP "
                "project 'vital-stack-501909-f2' and re-run '.venv/bin/python ops/auth_youtube.py'."
            ),
        }
        if studio_csv:
            out["studio_csv_import"] = studio_csv
        return out

    yta = yta_service or build("youtubeAnalytics", "v2", credentials=resolved_creds, cache_discovery=False)
    ids = f"channel=={ch['id']}"
    core_metrics = (
        "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,"
        "subscribersGained,subscribersLost,likes,comments,shares"
    )

    def _normalize_totals(row: dict[str, Any]) -> dict[str, Any]:
        mins = float(row.get("estimatedMinutesWatched", 0) or 0)
        gained = int(row.get("subscribersGained", 0) or 0)
        lost = int(row.get("subscribersLost", 0) or 0)
        return {
            "views": int(row.get("views", 0) or 0),
            "watch_minutes": round(mins, 1),
            "watch_hours": round(mins / 60.0, 2),
            "avg_view_duration_seconds": round(float(row.get("averageViewDuration", 0) or 0), 1),
            "avg_view_percentage": round(float(row.get("averageViewPercentage", 0) or 0), 2),
            "subscribers_gained": gained,
            "subscribers_lost": lost,
            "subscribers_net": gained - lost,
            "likes": int(row.get("likes", 0) or 0),
            "comments": int(row.get("comments", 0) or 0),
            "shares": int(row.get("shares", 0) or 0),
        }

    try:
        cur_resp = yta.reports().query(ids=ids, startDate=start_date, endDate=end_date, metrics=core_metrics).execute()
        prev_resp = yta.reports().query(
            ids=ids, startDate=prev_start_date, endDate=prev_end_date, metrics=core_metrics
        ).execute()
        cur_rows = _rows_to_dicts(cur_resp)
        prev_rows = _rows_to_dicts(prev_resp)
        cur_tot = _normalize_totals(cur_rows[0] if cur_rows else {})
        prev_tot = _normalize_totals(prev_rows[0] if prev_rows else {})

        # Monthly series (query by `day` and roll up to `YYYY-MM` because YT Analytics
        # `dimensions="month"` rejects mid-month startDate/endDate values with HTTP 400).
        daily_resp = yta.reports().query(
            ids=ids,
            startDate=start_date,
            endDate=end_date,
            dimensions="day",
            metrics="views,estimatedMinutesWatched,subscribersGained,subscribersLost",
            sort="day",
        ).execute()
        month_buckets: dict[str, dict[str, Any]] = {}
        for r in _rows_to_dicts(daily_resp):
            d_str = str(r.get("day") or "")
            if len(d_str) < 7:
                continue
            ym = d_str[:7]
            mb = month_buckets.setdefault(ym, {"views": 0, "mins": 0.0, "sub_gain": 0, "sub_loss": 0})
            mb["views"] += int(r.get("views", 0) or 0)
            mb["mins"] += float(r.get("estimatedMinutesWatched", 0) or 0)
            mb["sub_gain"] += int(r.get("subscribersGained", 0) or 0)
            mb["sub_loss"] += int(r.get("subscribersLost", 0) or 0)
        monthly = [
            {
                "month": ym,
                "views": b["views"],
                "watch_hours": round(b["mins"] / 60.0, 2),
                "subscribers_net": b["sub_gain"] - b["sub_loss"],
            }
            for ym, b in sorted(month_buckets.items())
        ]

        # Format split (SHORTS vs VIDEO_ON_DEMAND vs LIVE_STREAM)
        format_split: list[dict[str, Any]] = []
        try:
            fmt_resp = yta.reports().query(
                ids=ids,
                startDate=start_date,
                endDate=end_date,
                dimensions="creatorContentType",
                metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,likes,shares",
                sort="-estimatedMinutesWatched",
            ).execute()
            for r in _rows_to_dicts(fmt_resp):
                mins = float(r.get("estimatedMinutesWatched", 0) or 0)
                format_split.append({
                    "content_type": str(r.get("creatorContentType") or "UNKNOWN"),
                    "views": int(r.get("views", 0) or 0),
                    "watch_hours": round(mins / 60.0, 2),
                    "avg_view_duration_seconds": round(float(r.get("averageViewDuration", 0) or 0), 1),
                    "avg_view_percentage": round(float(r.get("averageViewPercentage", 0) or 0), 2),
                    "subscribers_gained": int(r.get("subscribersGained", 0) or 0),
                    "likes": int(r.get("likes", 0) or 0),
                    "shares": int(r.get("shares", 0) or 0),
                })
        except Exception:
            format_split = []

        # Traffic sources
        traffic_sources: list[dict[str, Any]] = []
        try:
            ts_resp = yta.reports().query(
                ids=ids,
                startDate=start_date,
                endDate=end_date,
                dimensions="insightTrafficSourceType",
                metrics="views,estimatedMinutesWatched",
                sort="-estimatedMinutesWatched",
            ).execute()
            for r in _rows_to_dicts(ts_resp):
                mins = float(r.get("estimatedMinutesWatched", 0) or 0)
                traffic_sources.append({
                    "source": str(r.get("insightTrafficSourceType") or "UNKNOWN"),
                    "views": int(r.get("views", 0) or 0),
                    "watch_hours": round(mins / 60.0, 2),
                })
        except Exception:
            traffic_sources = []

        # Top videos by watch hours
        top_vid_resp = yta.reports().query(
            ids=ids,
            startDate=start_date,
            endDate=end_date,
            dimensions="video",
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,likes,comments",
            maxResults=25,
            sort="-estimatedMinutesWatched",
        ).execute()
        top_vid_rows = _rows_to_dicts(top_vid_resp)
        vid_ids = [str(r.get("video") or "") for r in top_vid_rows]
        vid_meta = _enrich_videos_metadata(yt, vid_ids) if vid_ids else {}

        top_videos = []
        for r in top_vid_rows:
            vid = str(r.get("video") or "")
            mins = float(r.get("estimatedMinutesWatched", 0) or 0)
            m = vid_meta.get(vid, {})
            top_videos.append({
                "video_id": vid,
                "title": m.get("title") or vid,
                "published_at": m.get("published_at") or "",
                "duration_seconds": m.get("duration_seconds", 0),
                "format_guess": m.get("format_guess", "unknown"),
                "views": int(r.get("views", 0) or 0),
                "watch_hours": round(mins / 60.0, 2),
                "avg_view_duration_seconds": round(float(r.get("averageViewDuration", 0) or 0), 1),
                "avg_view_percentage": round(float(r.get("averageViewPercentage", 0) or 0), 2),
                "subscribers_gained": int(r.get("subscribersGained", 0) or 0),
                "likes": int(r.get("likes", 0) or 0),
                "comments": int(r.get("comments", 0) or 0),
            })

        published_in_period = [
            v for v in top_videos if start_date <= (v.get("published_at") or "") <= end_date
        ]

        out: dict[str, Any] = {
            "status": "ok",
            "date_range": {"start_date": start_date, "end_date": end_date},
            "previous_range": {"start_date": prev_start_date, "end_date": prev_end_date},
            "channel": ch,
            "channel_totals": channel_stats,
            "period_totals": cur_tot,
            "previous_totals": prev_tot,
            "deltas_pct": {
                "views": _pct_delta(cur_tot["views"], prev_tot["views"]),
                "watch_hours": _pct_delta(cur_tot["watch_hours"], prev_tot["watch_hours"]),
                "subscribers_net": _pct_delta(cur_tot["subscribers_net"], prev_tot["subscribers_net"]),
                "likes": _pct_delta(cur_tot["likes"], prev_tot["likes"]),
                "shares": _pct_delta(cur_tot["shares"], prev_tot["shares"]),
            },
            "monthly": monthly,
            "format_split": format_split,
            "traffic_sources": traffic_sources,
            "top_videos_by_watch_hours": top_videos[:15],
            "top_videos_published_in_period": published_in_period[:10],
            "api_limitation_note": (
                "YouTube Analytics API v2 does not expose thumbnail Impressions or Impressions CTR; "
                "supply YouTube Studio CSV exports via --csv-dir to include them."
            ),
        }
        if studio_csv:
            out["studio_csv_import"] = studio_csv
        return out
    except Exception as exc:
        out = _classify_youtube_error(exc)
        out["channel"] = ch
        out["channel_totals"] = channel_stats
        if studio_csv:
            out["studio_csv_import"] = studio_csv
        return out
