#!/usr/bin/env python3
"""
Open Neuromorphic (ONM) Annual Ecosystem & Community Impact Report CLI.

Generates two strictly separated Markdown reports plus a canonical JSON snapshot in
local private storage (`~/Documents/onm-library/state/metrics/reports/<label>/`):
  - `annual_snapshot_<label>.json`
  - `leadership_annual_report_<label>.md` (unfiltered strategic diagnostics)
  - `community_annual_report_<label>.md`  (PII-firewalled public-ready summary)

Default operations are strictly READ-ONLY. Never prints or leaks secrets.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from models.meta import atomic_write_text
from services.ecosystem_metrics import (
    DEFAULT_COMMS_DIR,
    DEFAULT_WEBSITE_DIR,
    collect_bluesky_metrics,
    collect_discord_annual_metrics,
    collect_github_ecosystem_metrics,
    collect_llm_ops_summary,
    collect_onr_metrics,
    collect_social_editions_metrics,
    collect_website_inventory_and_cadence,
    parse_optional_manual_csvs,
)
from services.google_metrics import (
    GA4AdminClient,
    GA4DataClient,
    GSCClient,
    GoogleMetricsError,
    build_authorized_session,
)
from services.youtube_analytics import fetch_youtube_annual_summary

_SNOWFLAKE_RE = re.compile(r"\b\d{17,20}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_INTERNAL_LEAK_TOKENS = (
    "usage_ledger.jsonl",
    "partner_pipeline.json",
    "estimated_cost_usd",
    "LLM API Spend",
    "confirmed_verbal",
    "call_scheduled",
    "internal_review",
    "outreach_lead",
)


def _fmt_int(val: Any) -> str:
    try:
        return f"{int(val):,}"
    except (TypeError, ValueError):
        return "n/a"


def resolve_date_windows(year: int | None, days: int | None) -> tuple[str, str, str, str, str, list[int]]:
    """Computes (label, start, end, prev_start, prev_end, compare_years)."""
    yesterday = date.today() - timedelta(days=1)
    if year is not None:
        start_d = date(year, 1, 1)
        end_d = min(date(year, 12, 31), yesterday)
        prev_start_d = date(year - 1, 1, 1)
        if end_d.month == 12 and end_d.day == 31:
            prev_end_d = date(year - 1, 12, 31)
        else:
            try:
                prev_end_d = end_d.replace(year=year - 1)
            except ValueError:
                prev_end_d = end_d.replace(year=year - 1, day=28)
        compare_years = [y for y in (year - 2, year - 1, year) if y >= 2024]
        return str(year), start_d.isoformat(), end_d.isoformat(), prev_start_d.isoformat(), prev_end_d.isoformat(), compare_years

    lookback = max(1, int(days or 365))
    end_d = yesterday
    start_d = end_d - timedelta(days=lookback - 1)
    prev_end_d = start_d - timedelta(days=1)
    prev_start_d = prev_end_d - timedelta(days=lookback - 1)
    compare_years = [y for y in (end_d.year - 2, end_d.year - 1, end_d.year) if y >= 2024]
    return f"rolling_{lookback}d_{end_d.isoformat()}", start_d.isoformat(), end_d.isoformat(), prev_start_d.isoformat(), prev_end_d.isoformat(), compare_years


def find_community_pii_violations(markdown_text: str) -> list[str]:
    """Scans rendered community report text for accidental PII or internal-ops leaks."""
    violations: list[str] = []
    snowflakes = _SNOWFLAKE_RE.findall(markdown_text)
    if snowflakes:
        violations.append(f"Discord snowflake-like ID(s) detected: {len(snowflakes)}")
    emails = _EMAIL_RE.findall(markdown_text)
    if emails:
        violations.append(f"Email address(es) detected: {', '.join(sorted(set(emails))[:3])}")
    for tok in _INTERNAL_LEAK_TOKENS:
        if tok in markdown_text:
            violations.append(f"Internal-only token detected: '{tok}'")
    return violations


def _render_section_table(ga4: dict[str, Any]) -> list[str]:
    sections = ga4.get("sections") or []
    if not sections:
        return ["*Section breakdown unavailable.*"]
    lines = [
        "| Section | Pages | Views | Engaged Sessions | Reading Hours |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for s in sections:
        lines.append(
            f"| `{s['section']}` | {_fmt_int(s['distinct_pages'])} | {_fmt_int(s['views'])} | "
            f"{_fmt_int(s['engaged_sessions'])} | **{s['engagement_hours']}h** |"
        )
    return lines


def _render_onboarding_summary(discord_data: dict[str, Any]) -> list[str]:
    prompts = discord_data.get("onboarding_prompts") or []
    if not prompts:
        return ["- *Discord onboarding distributions unavailable.*"]
    lines: list[str] = []
    for p in prompts:
        title = str(p.get("title") or "Prompt")
        opts = sorted(
            (o for o in (p.get("options") or []) if o.get("member_count") is not None),
            key=lambda x: int(x.get("member_count") or 0),
            reverse=True,
        )
        if not opts:
            continue
        lines.append(f"**{title}**")
        lines.append("| Segment | Members |")
        lines.append("| :--- | ---: |")
        for o in opts:
            lines.append(f"| {o.get('title')} | {_fmt_int(o.get('member_count'))} |")
        lines.append("")
    return lines


def render_community_report(snapshot: dict[str, Any]) -> str:
    """Renders the public-ready, PII-firewalled Community & Ecosystem Impact Report."""
    label = snapshot.get("label", "annual")
    dr = snapshot.get("date_range") or {}
    ga4 = snapshot.get("ga4") or {}
    gsc = snapshot.get("gsc") or {}
    yt = snapshot.get("youtube") or {}
    gh = snapshot.get("github") or {}
    bsky = snapshot.get("bluesky") or {}
    se = snapshot.get("social_editions") or {}
    onr = snapshot.get("onr") or {}
    disc = snapshot.get("discord") or {}
    inv = snapshot.get("website_inventory") or {}

    lines: list[str] = [
        f"# Open Neuromorphic — {label} Community & Ecosystem Impact Report",
        "",
        f"- **Reporting Window:** `{dr.get('start_date')}` to `{dr.get('end_date')}`",
        f"- **Generated (UTC):** `{snapshot.get('generated_at')}`",
        "",
        "> Open Neuromorphic (ONM) is a vendor-neutral, community-governed open commons for neuromorphic computing. This report summarizes our shared reach, educational impact, open-source routing, and governance milestones.",
        "",
        "## 1. Highlights at a Glance",
    ]

    ga_cur = ga4.get("primary_totals") or {}
    ga_adj = ga4.get("bot_adjusted_totals") or {}
    out_cur = ga4.get("outbound_current") or {}
    gh_iss = (ga4.get("github_issues_routing") or {}).get("current") or {}
    mb_cur = (ga4.get("mission_board_page") or {}).get("current") or {}
    stars = gh.get("mission_board_stars") or {}
    gov = inv.get("governance") or {}
    sg_counts = inv.get("site_graph_counts") or {}

    if ga_cur:
        lines.append(
            f"- **Website Reading & Learning:** **{ga_cur.get('engagement_hours', 0)} hours** spent reading guides, deep dives, and docs across **{_fmt_int(ga_cur.get('engaged_sessions'))} engaged sessions** "
            f"({_fmt_int(ga_cur.get('screen_page_views'))} pageviews; *{_fmt_int(ga_adj.get('sessions'))} sessions after excluding automated scraper anomalies*)."
        )
    if out_cur:
        lines.append(
            f"- **Ecosystem Outbound Routing:** **{_fmt_int(out_cur.get('total_clicks'))} direct outbound referrals** sent across **{_fmt_int(out_cur.get('distinct_domains'))} external domains** "
            f"(open-source code, docs, hardware labs, vendors, and research papers)."
        )
    if gh_iss:
        lines.append(
            f"- **Developer Help-Wanted Funnel:** **{_fmt_int(gh_iss.get('total_clicks'))} clicks** from **{_fmt_int(gh_iss.get('unique_users'))} unique developers** "
            f"directly to GitHub `/issues` across ecosystem repositories."
        )
    if disc.get("human_members"):
        lines.append(
            f"- **Global Community:** **{_fmt_int(disc.get('human_members'))} Discord members** ({disc.get('self_tagged_pct', 'n/a')}% self-tagged through onboarding) across academia, industry, and students."
        )
    if yt.get("status") == "ok":
        pt = yt.get("period_totals") or {}
        lines.append(
            f"- **YouTube Education:** **{pt.get('watch_hours', 0)} watch hours** across **{_fmt_int(pt.get('views'))} views** "
            f"(**{_fmt_int(pt.get('subscribers_net'))}** net subscribers)."
        )
    elif yt.get("channel_totals"):
        ct = yt["channel_totals"]
        lines.append(
            f"- **YouTube Channel:** **{_fmt_int(ct.get('subscribers'))} subscribers**, **{_fmt_int(ct.get('lifetime_views'))} lifetime views**, **{_fmt_int(ct.get('videos'))} videos** *(annual watch-time breakdown pending YouTube Analytics API authorization)*."
        )
    if stars.get("total_stars"):
        lines.append(
            f"- **Indexed Open-Source Ecosystem:** **{_fmt_int(stars.get('total_stars'))} GitHub stars** tracked across **{_fmt_int(stars.get('tracked_repos_count'))} neuromorphic software repositories**."
        )
    lines.append("")

    # Section 2: Knowledge Commons & Reading Time
    lines.extend(["## 2. Knowledge Commons & Reading Time", ""])
    if ga4.get("error"):
        lines.append(f"*GA4 data unavailable: `{ga4['error']}`*")
    else:
        period_totals = ga_cur or (ga4.get("yearly_totals") or {}).get(str(label)) or {}
        if period_totals:
            eng_rate = period_totals.get("engagement_rate_pct")
            if eng_rate is None and period_totals.get("sessions"):
                eng_rate = round((float(period_totals.get("engaged_sessions") or 0) / float(period_totals["sessions"])) * 100.0, 2)
            lines.extend([
                "| Period | Engaged Sessions | Engagement Rate | Reading Hours | Pageviews | Raw Sessions |",
                "| :--- | ---: | ---: | ---: | ---: | ---: |",
                f"| `{label}` | {_fmt_int(period_totals.get('engaged_sessions'))} | {eng_rate if eng_rate is not None else 'n/a'}% | "
                f"**{period_totals.get('engagement_hours', 0)}h** | {_fmt_int(period_totals.get('screen_page_views'))} | {_fmt_int(period_totals.get('sessions'))} |",
                "",
            ])
        lines.extend(["### Reading Time by Section", ""])
        lines.extend(_render_section_table(ga4))
        lines.append("")

        top_pages = (ga4.get("top_pages_by_reading_hours") or [])[:12]
        if top_pages:
            lines.extend([
                "### Top Pages by Reading Time",
                "| Page | Views | Engaged Sessions | Reading Hours | Avg s / User |",
                "| :--- | ---: | ---: | ---: | ---: |",
            ])
            for p in top_pages:
                lines.append(
                    f"| `{p['page_path']}` | {_fmt_int(p['views'])} | {_fmt_int(p['engaged_sessions'])} | "
                    f"**{p['engagement_hours']}h** | {p['avg_seconds_per_user']}s |"
                )
            lines.append("")

        countries = (ga4.get("geo_verified_countries") or [])[:12]
        if countries:
            lines.extend([
                "### Global Practitioner Footprint (Top Engaged Regions)",
                "| Country | Engaged Sessions | Reading Hours | Avg s / Session |",
                "| :--- | ---: | ---: | ---: |",
            ])
            for c in countries:
                lines.append(
                    f"| {c['country']} | {_fmt_int(c['engaged_sessions'])} | **{c['engagement_hours']}h** | {c['avg_seconds_per_session']}s |"
                )
            lines.append("")

        ai_src = ga4.get("ai_assistant_sources") or []
        if ai_src:
            tot_ai = sum(int(x.get("sessions", 0)) for x in ai_src)
            lines.append(
                f"### Discovery via AI Assistants (GEO)\nOpen Neuromorphic's structured resources (`/llms.txt`, `/graph.json`, JSON-LD) drove **{_fmt_int(tot_ai)} AI-assisted referral sessions** this period:"
            )
            lines.extend(["| Source | Sessions | Engaged Sessions | Engagement Rate |", "| :--- | ---: | ---: | ---: |"])
            for s in ai_src[:8]:
                lines.append(f"| `{s['source']}` | {_fmt_int(s['sessions'])} | {_fmt_int(s['engaged_sessions'])} | {s['engagement_rate_pct']}% |")
            lines.append("")

    # Section 3: Ecosystem Routing & Mission Board
    lines.extend(["## 3. Ecosystem Routing, Collaboration Network & Mission Board", ""])
    if out_cur:
        lines.extend([
            "ONM acts as an open router—connecting readers directly to open-source repositories, documentation, academic labs, hardware vendors, and primary papers.",
            "",
            "| Outbound Category | Clicks | Share |",
            "| :--- | ---: | ---: |",
        ])
        tot_c = max(1, int(out_cur.get("total_clicks") or 0))
        for cat, data in sorted((out_cur.get("by_category") or {}).items(), key=lambda kv: kv[1]["clicks"], reverse=True):
            share = round((data["clicks"] / tot_c) * 100.0, 1)
            lines.append(f"| `{cat}` | **{_fmt_int(data['clicks'])}** | {share}% |")
        lines.append("")

        lines.extend([
            "### Mission Board & Help-Wanted Developer Routing",
            f"- **Mission Board Page:** {_fmt_int(mb_cur.get('views'))} views, **{mb_cur.get('engagement_hours', 0)}h** reading time.",
            f"- **Direct GitHub `/issues` Clicks:** **{_fmt_int(gh_iss.get('total_clicks'))} clicks** from **{_fmt_int(gh_iss.get('unique_users'))} unique developers**.",
        ])
        by_surf = gh_iss.get("by_surface") or {}
        if by_surf:
            lines.append("- **By Website Surface:** " + ", ".join(f"`{k}`: {_fmt_int(v)}" for k, v in by_surf.items()))
        outcomes = gh.get("issue_outcomes") or {}
        if outcomes.get("checked_count"):
            lines.append(
                f"- **Featured Issue Resolution:** **{outcomes.get('closed_count', 0)} / {outcomes.get('checked_count', 0)}** checked issues "
                f"(**{outcomes.get('resolution_rate_pct', 0)}%**) are now resolved across **{outcomes.get('repos_with_resolved_issues', 0)}** repositories "
                f"({outcomes.get('closed_in_window_count', 0)} closed during this reporting period)."
            )
        top_repos = (gh_iss.get("top_repos") or [])[:10]
        if top_repos:
            lines.extend(["", "| Ecosystem Repository | `/issues` Clicks Sent |", "| :--- | ---: |"])
            for r in top_repos:
                lines.append(f"| `{r['repo']}` | {_fmt_int(r['clicks'])} |")
        resolved_samples = outcomes.get("resolved_samples") or []
        if resolved_samples:
            lines.extend(["", "### Recently Resolved Featured / Clicked Issues", "| Issue | Closed | Comments | Title |", "| :--- | :--- | ---: | :--- |"])
            for rs in resolved_samples[:8]:
                lines.append(f"| `{rs['repo']}#{rs['number']}` | `{rs['closed_at']}` | {rs['comments']} | {rs['title']} |")
        lines.append("")

    top_doms = (out_cur.get("top_domains") or [])[:15]
    if top_doms:
        lines.extend(["### Top Outbound Ecosystem Destinations", "| Domain | Category | Clicks |", "| :--- | :--- | ---: |"])
        for d in top_doms:
            lines.append(f"| `{d['domain']}` | `{d['category']}` | {_fmt_int(d['clicks'])} |")
        lines.append("")

    surf_clicks = ga4.get("ecosystem_surface_clicks") or []
    if surf_clicks:
        lines.extend(["### Attributed Ecosystem Outbound Clicks by Surface", "| Surface | Clicks | Unique Users |", "| :--- | ---: | ---: |"])
        for s in surf_clicks[:15]:
            lines.append(f"| `{s['surface']}` | {_fmt_int(s['clicks'])} | {_fmt_int(s['users'])} |")
        lines.append("")

    vid_starts = ga4.get("video_starts") or []
    if vid_starts:
        lines.extend(["### Embedded Website Video Starts", "| Video ID | Starts | Unique Users |", "| :--- | ---: | ---: |"])
        for v in vid_starts[:12]:
            lines.append(f"| `{v['video_id']}` | {_fmt_int(v['starts'])} | {_fmt_int(v['users'])} |")
        lines.append("")

    # Section 4: Video & Social Reach
    lines.extend(["## 4. Video Education & Social Reach", ""])
    if yt.get("status") == "ok":
        pt = yt.get("period_totals") or {}
        lines.extend([
            f"- **YouTube Watch Time:** **{pt.get('watch_hours', 0)} hours** across **{_fmt_int(pt.get('views'))} views**.",
            f"- **Average View Duration:** {pt.get('avg_view_duration_seconds', 0)}s ({pt.get('avg_view_percentage', 0)}% avg viewed) | **Net Subscribers:** {_fmt_int(pt.get('subscribers_net'))}.",
        ])
        fmts = yt.get("format_split") or []
        if fmts:
            lines.extend(["", "| Content Format | Views | Watch Hours | Avg View Duration | Subs Gained |", "| :--- | ---: | ---: | ---: | ---: |"])
            for f in fmts:
                lines.append(
                    f"| `{f['content_type']}` | {_fmt_int(f['views'])} | **{f['watch_hours']}h** | "
                    f"{f['avg_view_duration_seconds']}s | {_fmt_int(f['subscribers_gained'])} |"
                )
        vids = (yt.get("top_videos_by_watch_hours") or [])[:10]
        if vids:
            lines.extend(["", "### Top Videos by Watch Hours", "| Title | Format | Views | Watch Hours |", "| :--- | :--- | ---: | ---: |"])
            for v in vids:
                lines.append(f"| {v['title'][:70]} | `{v['format_guess']}` | {_fmt_int(v['views'])} | **{v['watch_hours']}h** |")
        lines.append("")
    else:
        ct = yt.get("channel_totals") or {}
        if ct:
            lines.append(
                f"- **YouTube Channel Snapshot:** {_fmt_int(ct.get('subscribers'))} subscribers | {_fmt_int(ct.get('lifetime_views'))} lifetime views | {_fmt_int(ct.get('videos'))} videos."
            )
        lines.append("- *Annual YouTube watch-time analytics are pending YouTube Analytics API authorization.*")
        lines.append("")

    if se.get("total_editions"):
        series_fmt = ", ".join(f"{v} {k}" for k, v in (se.get("by_series") or {}).items())
        plat_fmt = ", ".join(f"{k}: {v}" for k, v in (se.get("published_by_platform") or {}).items())
        lines.append(
            f"- **Automated Video Editions:** {se['total_editions']} editions generated ({series_fmt}) across {plat_fmt}."
        )
    if bsky.get("status") == "ok":
        lines.append(
            f"- **Bluesky (`@{bsky.get('handle')}`):** {_fmt_int(bsky.get('followers'))} followers | {bsky.get('posts_in_window', 0)} posts this period | "
            f"{bsky.get('total_likes', 0)} likes, {bsky.get('total_reposts', 0)} reposts, {bsky.get('total_replies', 0)} replies."
        )
    lines.append("")

    # Section 5: Community Demographics & Yearly Discord Activity
    lines.extend([
        "## 5. Community Composition, Growth & Discord Activity",
        f"- **Discord Human Members:** {_fmt_int(disc.get('human_members'))} ({disc.get('self_tagged_pct', 'n/a')}% self-tagged) | **Active Threads:** {disc.get('active_threads_count', 0)}",
    ])
    joins_pub = disc.get("retained_joins_by_month") or {}
    if joins_pub:
        recent_joins_pub = list(joins_pub.items())[-12:]
        tot_joins_pub = sum(int(v or 0) for _, v in recent_joins_pub)
        lines.append(f"- **New Retained Members (Last 12 Months):** **{_fmt_int(tot_joins_pub)}**")
    pub_act = disc.get("public_activity") or {}
    if pub_act.get("status") == "ok":
        lines.append(
            f"- **Public Channel Activity ({pub_act.get('channels_scanned', 0)} public & OSS channels):** "
            f"**{_fmt_int(pub_act.get('human_messages'))} human messages** from **{_fmt_int(pub_act.get('unique_human_authors'))} unique active members**"
            + (f" *(note: {len(pub_act.get('capped_channels') or [])} high-volume channel(s) capped at recent window)*" if pub_act.get("capped_channels") else "")
            + "."
        )
        m_msgs = pub_act.get("human_messages_by_month") or {}
        if m_msgs:
            lines.extend(["", "### Monthly Public Discord Messages & Retained Joins", "| Month | Public Human Messages | Retained Joins |", "| :--- | ---: | ---: |"])
            months_union = sorted(set(m_msgs.keys()) | {ym for ym, _ in (list(joins_pub.items())[-12:] if joins_pub else [])})
            for ym in months_union[-12:]:
                lines.append(f"| `{ym}` | {_fmt_int(m_msgs.get(ym, 0))} | {_fmt_int(joins_pub.get(ym, 0))} |")
        top_chs = (pub_act.get("top_channels") or [])[:12]
        if top_chs:
            lines.extend(["", "### Most Active Public & Open-Source Project Channels", "| Channel | Human Messages | Unique Active Members |", "| :--- | ---: | ---: |"])
            for tc in top_chs:
                cap_mark = " *(capped)*" if tc.get("capped") else ""
                lines.append(f"| `{tc['channel']}`{cap_mark} | {_fmt_int(tc['human_messages'])} | {_fmt_int(tc['unique_human_authors'])} |")
    lines.append("")
    lines.extend(_render_onboarding_summary(disc))

    # Section 6: Research, Content Catalog & Live Events
    lines.extend(["## 6. Research Curation, Content Catalog & Event Cadence", ""])
    if onr.get("status") == "ok":
        lines.append(
            f"- **Open Neuromorphic Research (ONR):** **{_fmt_int(onr.get('papers_total_in_db'))} arXiv papers tracked** "
            f"({onr.get('open_license_pct', 0)}% verified permissive open-license compliant under ONM's Definition of Open), "
            f"**{_fmt_int(onr.get('total_votes_flames'))}** community votes, and **{_fmt_int(onr.get('total_thread_messages'))}** discussion messages."
        )
    lines.append(
        f"- **Website Catalog:** {sg_counts.get('hardware', 'n/a')} hardware guides, {sg_counts.get('software', 'n/a')} software guides, "
        f"{sg_counts.get('organizations', 'n/a')} canonical organizations, {sg_counts.get('contributors', 'n/a')} listed contributors."
    )
    cadence = inv.get("content_cadence_by_year") or {}
    if cadence:
        target_year = str(label) if str(label).isdigit() else str(dr.get("end_date") or "")[:4]
        if target_year.isdigit():
            lines.extend(["", f"| Series | {target_year} |", "| :--- | ---: |"])
            for series, mapping in cadence.items():
                lines.append(f"| `{series}` | {mapping.get(target_year, 0)} |")
    lines.append("")

    # Section 7: Open Source & Governance
    lines.extend(["## 7. Open-Source Engineering & Governance Transparency", ""])
    org_sum = gh.get("org_repos_summary") or {}
    org_act = gh.get("org_activity") or {}
    if org_sum:
        lines.append(
            f"- **`github.com/{gh.get('org', 'open-neuromorphic')}`:** {_fmt_int(org_sum.get('public_repo_count'))} public repositories | "
            f"{_fmt_int(org_sum.get('total_stars'))} total stars | {_fmt_int(org_sum.get('total_forks'))} forks."
        )
    if org_act:
        lines.append(
            f"- **Org Engineering Velocity:** {_fmt_int(org_act.get('prs_merged_current'))} PRs merged | "
            f"{_fmt_int(org_act.get('issues_closed_current'))} issues closed | "
            f"{_fmt_int(org_act.get('unique_human_commit_authors_count'))} unique human commit authors."
        )
        q_rows = org_act.get("quarterly") or []
        if q_rows:
            lines.extend(["", "### Quarterly GitHub Org Activity", "| Quarter | PRs Merged | Issues Closed |", "| :--- | ---: | ---: |"])
            for qr in q_rows:
                lines.append(f"| `{qr['quarter']}` | {_fmt_int(qr['prs_merged'])} | {_fmt_int(qr['issues_closed'])} |")
    top_org_repos = (gh.get("org_top_repos") or [])[:8]
    if top_org_repos:
        lines.extend(["", "### Top ONM GitHub Repositories", "| Repository | Stars | Forks | Open Issues | Last Pushed |", "| :--- | ---: | ---: | ---: | :--- |"])
        for rp in top_org_repos:
            lines.append(
                f"| `{rp['name']}` | {_fmt_int(rp['stars'])} | {_fmt_int(rp['forks'])} | {_fmt_int(rp['open_issues'])} | `{rp['pushed_at']}` |"
            )
    lines.extend([
        "",
        f"- **Governance Structure:** **{gov.get('core_leadership_team_count', 3)} unpaid Core Leadership Team** chairs (Governance, Technical, Operations), "
        f"**{gov.get('voting_members_count', 'n/a')} Voting Members**, and ratified Organisational Charter + open policies (`{', '.join(gov.get('policy_docs') or [])}`).",
        f"- **Collaboration Network:** {inv.get('foundational_supporters_count', 0)} Foundational OSS & infrastructure supporters | {inv.get('mission_board_projects_count', 0)} Mission Board repositories.",
        "",
    ])

    # Search summary (non-spam aggregate)
    if not gsc.get("error") and gsc.get("available_range"):
        ar = gsc["available_range"]
        pt_gsc = gsc.get("primary_totals") or {}
        lines.extend([
            "## 8. Search Visibility Snapshot",
            f"- **Search Console ({ar.get('earliest_date')}–{ar.get('latest_date')} available):** **{_fmt_int(pt_gsc.get('clicks'))} clicks** and **{_fmt_int(pt_gsc.get('impressions'))} impressions** in primary window (avg position `{pt_gsc.get('avg_position')}`).",
            "",
        ])

    return "\n".join(lines).rstrip() + "\n"


def render_leadership_report(snapshot: dict[str, Any]) -> str:
    """Renders the unfiltered Core Leadership Team & Voting Members strategic diagnostic report."""
    base_md = render_community_report(snapshot)
    ga4 = snapshot.get("ga4") or {}
    gsc = snapshot.get("gsc") or {}
    yt = snapshot.get("youtube") or {}
    disc = snapshot.get("discord") or {}
    inv = snapshot.get("website_inventory") or {}
    gh = snapshot.get("github") or {}
    llm = snapshot.get("llm_ops") or {}

    extra: list[str] = [
        "",
        "---",
        "",
        "# Leadership Strategic Diagnostics (Internal Only)",
        "",
        "> This appendix contains internal analytics diagnostics, SEO cannibalization data, unconfirmed pipeline stages, and operational cost tracking. **Do not publish verbatim** without human redaction.",
        "",
        "## L1. Data Quality, Bot-Noise & Retention Diagnostics",
    ]

    ret = ga4.get("data_retention") or {}
    if ret:
        extra.append(
            f"- **GA4 Data Retention:** `eventDataRetention={ret.get('eventDataRetention')}`, `userDataRetention={ret.get('userDataRetention')}`. "
            + ("**ACTION REQUIRED:** Raise `eventDataRetention` to `FOURTEEN_MONTHS` in GA4 Admin to preserve future YoY `runFunnelReport` funnels." if ret.get("eventDataRetention") == "TWO_MONTHS" else "")
        )
    adj = ga4.get("bot_adjusted_totals") or {}
    if adj:
        extra.append(
            f"- **Bot/Scraper Noise Estimate:** Excluding **{len(adj.get('excluded_flagged_countries') or [])}** anomalous origin(s) "
            f"(`{', '.join(adj.get('excluded_flagged_countries') or []) or 'none'}`) removes **{_fmt_int(adj.get('excluded_sessions'))} low-engagement sessions**, "
            f"lifting estimated engagement rate to **{adj.get('engagement_rate_pct')}%** ({adj.get('avg_seconds_per_session')}s avg/session)."
        )
    anoms = ga4.get("geo_flagged_anomalies") or []
    if anoms:
        extra.extend(["", "| Flagged Country | Active Users | Sessions | Engaged Sessions | Eng % | Avg s / Session |", "| :--- | ---: | ---: | ---: | ---: | ---: |"])
        for a in anoms:
            extra.append(
                f"| `{a['country']}` | {_fmt_int(a['active_users'])} | {_fmt_int(a['sessions'])} | "
                f"{_fmt_int(a['engaged_sessions'])} | {a['engagement_rate_pct']}% | {a['avg_seconds_per_session']}s |"
            )

    if yt.get("status") != "ok":
        extra.extend([
            "",
            f"- **YouTube Analytics Gap (`{yt.get('status', 'unavailable')}`):** {yt.get('error', 'unknown')}",
            f"  - **Remediation:** {yt.get('remediation', 'Re-run ops/auth_youtube.py with yt-analytics.readonly scope.')}",
        ])

    # L2: Acquisition Channels
    ch_cur = ga4.get("channels_current") or []
    if ch_cur:
        extra.extend(["", "## L2. Acquisition Channels", "| Channel | Sessions | Engaged Sessions | Reading Hours |", "| :--- | ---: | ---: | ---: |"])
        for c in ch_cur:
            extra.append(
                f"| `{c['channel']}` | {_fmt_int(c['sessions'])} | "
                f"{_fmt_int(c['engaged_sessions'])} | {c['engagement_hours']}h |"
            )

    # L3: GSC Diagnostics & Cannibalization
    comp = ((gsc.get("head_term_cannibalization_90d") or {}).get("pages_competing_for_keyword")) or []
    striking = gsc.get("striking_distance_queries") or []
    if comp or striking:
        extra.extend(["", "## L3. Search Console Diagnostics & Head-Term Cannibalization"])
    if comp:
        extra.extend(["", "### Pages Competing for `neuromorphic computing` (90d)", "| Page | Clicks | Impressions | CTR % | Avg Pos |", "| :--- | ---: | ---: | ---: | ---: |"])
        for p in comp[:8]:
            extra.append(f"| `{p['page']}` | {p['clicks']} | {_fmt_int(p['impressions'])} | {p['ctr_pct']}% | {p['avg_position']} |")
    if striking:
        extra.extend(["", "### Striking-Distance Queries (Pos 4–20)", "| Query | Clicks | Impressions | CTR % | Pos |", "| :--- | ---: | ---: | ---: | ---: |"])
        for q in striking[:12]:
            extra.append(f"| `{q['query']}` | {q['clicks']} | {_fmt_int(q['impressions'])} | {q['ctr_pct']}% | {q['position']} |")

    # L4: Site Searches & Content Gaps
    srch = ga4.get("site_searches") or {}
    if srch.get("top_searches") or srch.get("zero_result_searches"):
        extra.extend(["", "## L4. On-Site Search Demand & Content Gaps"])
        if srch.get("top_searches"):
            extra.extend(["| Search Term | Searches | Users |", "| :--- | ---: | ---: |"])
            for s in srch["top_searches"][:15]:
                extra.append(f"| `{s.get('searchTerm')}` | {s.get('eventCount')} | {s.get('totalUsers')} |")
        if srch.get("zero_result_searches"):
            extra.extend(["", "**Zero-Result Gaps:**"])
            for s in srch["zero_result_searches"][:15]:
                extra.append(f"- `{s.get('searchTerm')}` ({s.get('eventCount')} searches)")

    # L5: Partner Pipeline & Reciprocal Referrals
    pipe = inv.get("partner_pipeline_leadership_only") or {}
    refs = (ga4.get("top_referral_sources") or [])[:15]
    extra.extend([
        "",
        "## L5. Partner Pipeline & Reciprocal Referral Traffic",
        f"- **Partner Pipeline (`partner_pipeline.json`):** {pipe.get('active_count', 0)} active / {pipe.get('preview_count', 0)} preview ({pipe.get('total', 0)} tracked) | Stages: `{pipe.get('by_stage')}`.",
    ])
    if refs:
        extra.extend(["", "| Inbound Referral Source | Sessions | Engaged Sessions | Eng % |", "| :--- | ---: | ---: | ---: |"])
        for r in refs:
            extra.append(f"| `{r['source']}` | {_fmt_int(r['sessions'])} | {_fmt_int(r['engaged_sessions'])} | {r['engagement_rate_pct']}% |")

    # L6: Recent 56-day Funnel Sample (explicit retention caveat)
    fs = ga4.get("recent_56d_funnel_sample") or {}
    if fs:
        extra.extend(["", "## L6. Recent 56-Day Behavioral Funnel Sample (Capped by `eventDataRetention`)"])
        for fname, fdata in fs.items():
            if fdata.get("error"):
                extra.append(f"- `{fname}`: error `{fdata['error']}`")
            else:
                steps_txt = " -> ".join(
                    f"{s.get('funnelStepName')}: {s.get('activeUsers')} ({round(float(s.get('funnelStepCompletionRate', 0)) * 100, 1)}%)"
                    for s in (fdata.get("steps") or [])
                )
                extra.append(f"- **`{fname}`:** {steps_txt}")

    # L7: Discord Channel Staleness, Local Git Velocity & LLM Ops
    stale = disc.get("stale_channels_90d_plus") or []
    extra.extend(["", "## L7. Operational Health, Engineering vs. Events & AI Costs"])
    local_git = gh.get("local_git_commits") or {}
    if local_git:
        extra.append("- **Local Repo Commits:** " + ", ".join(
            f"`{k}`: {v.get('current')}" for k, v in local_git.items()
        ))
    local_git_m = gh.get("local_git_commits_by_month") or {}
    if local_git_m:
        m_keys = sorted({ym for mp in local_git_m.values() for ym in mp.keys()})
        repo_names = sorted(local_git_m.keys())
        extra.extend(["", "### Monthly Commits Across Core Repos", "| Month | " + " | ".join(repo_names) + " |", "| :--- | " + " | ".join(["---:"] * len(repo_names)) + " |"])
        for ym in m_keys:
            extra.append(f"| `{ym}` | " + " | ".join(str(local_git_m[rn].get(ym, 0)) for rn in repo_names) + " |")
    internal_disc = disc.get("internal_volunteer_message_counts_leadership_only") or {}
    if internal_disc:
        extra.extend(["", "### Internal Leadership & Volunteer Channel Activity (Archived Locally)", "| Channel Key | Messages in Period |", "| :--- | ---: |"])
        for ch_k, cnt in internal_disc.items():
            extra.append(f"| `{ch_k}` | {_fmt_int(cnt)} |")
    if stale:
        extra.append("")
        extra.append("- **Stale Discord Channels (≥90d inactive):** " + ", ".join(
            f"`{c['name']}` ({c['days_since_activity']}d)" for c in stale[:10]
        ))
    if llm.get("status") == "ok":
        extra.append(
            f"- **LLM API Spend (`usage_ledger.jsonl`):** {llm.get('calls')} calls | {_fmt_int(llm.get('total_tokens'))} tokens | **${llm.get('estimated_cost_usd'):.2f}** est. | Models: `{llm.get('by_model')}`."
        )
    joins = disc.get("retained_joins_by_month") or {}
    if joins:
        recent_joins = list(joins.items())[-12:]
        total_recent = sum(int(cnt or 0) for _, cnt in recent_joins)
        extra.extend([
            "",
            f"### Discord Retained Member Joins (Last 12 Months: {_fmt_int(total_recent)} total)",
            "| Month | Retained Joins |",
            "| :--- | ---: |",
        ])
        for ym, cnt in recent_joins:
            extra.append(f"| `{ym}` | {_fmt_int(cnt)} |")

    return base_md + "\n".join(extra) + "\n"


def collect_annual_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    label, start_d, end_d, prev_start_d, prev_end_d, compare_years = resolve_date_windows(args.year, args.days)
    csv_dir = Path(args.csv_dir).expanduser() if args.csv_dir else None
    website_dir = Path(args.website_dir).expanduser()
    comms_dir = Path(args.communications_dir).expanduser()

    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "label": label,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date_range": {"start_date": start_d, "end_date": end_d},
        "previous_range": {"start_date": prev_start_d, "end_date": prev_end_d},
        "compare_years": compare_years,
    }

    session = None
    if not (args.skip_ga4 and args.skip_gsc):
        try:
            session = build_authorized_session(write=False)
        except GoogleMetricsError as exc:
            if not args.skip_ga4:
                snapshot["ga4"] = {"error": str(exc)}
            if not args.skip_gsc:
                snapshot["gsc"] = {"error": str(exc)}

    clicked_issue_urls: list[str] = []
    if not args.skip_ga4 and session is not None:
        try:
            admin = GA4AdminClient(session)
            ga4 = GA4DataClient(session)
            prop_id = (args.property_id or config.GA4_PROPERTY_ID or "").strip()
            if not prop_id:
                matched = admin.find_property_by_measurement_id(config.GA4_MEASUREMENT_ID)
                if not matched:
                    raise GoogleMetricsError("Could not resolve GA4 property ID.")
                prop_id = matched["property_id"]
            retention = None
            try:
                retention = admin.get_data_retention_settings(prop_id)
            except GoogleMetricsError:
                retention = None
            snapshot["ga4"] = ga4.summarize_ga4_annual(
                prop_id,
                start_date=start_d,
                end_date=end_d,
                prev_start_date=prev_start_d,
                prev_end_date=prev_end_d,
                compare_years=compare_years,
                data_retention=retention,
            )
            clicked_issue_urls = [
                str(it.get("link_url") or "")
                for it in (((snapshot["ga4"].get("github_issues_routing") or {}).get("current") or {}).get("items") or [])
            ]
        except Exception as exc:
            snapshot["ga4"] = {"error": str(exc)}

    if not args.skip_gsc and session is not None:
        try:
            gsc = GSCClient(session)
            site_url = gsc.resolve_site_url(args.site_url or config.GSC_SITE_URL)
            gsc_end = min(end_d, (date.today() - timedelta(days=2)).isoformat())
            snapshot["gsc"] = gsc.summarize_gsc_annual(
                site_url,
                start_date=start_d,
                end_date=gsc_end,
                csv_dir=csv_dir,
            )
        except Exception as exc:
            snapshot["gsc"] = {"error": str(exc)}

    if not args.skip_youtube:
        snapshot["youtube"] = fetch_youtube_annual_summary(start_d, end_d, prev_start_d, prev_end_d, csv_dir=csv_dir)

    if not args.skip_github:
        snapshot["github"] = collect_github_ecosystem_metrics(
            website_dir=website_dir,
            start_date=start_d,
            end_date=end_d,
            prev_start_date=prev_start_d,
            prev_end_date=prev_end_d,
            clicked_issue_urls=clicked_issue_urls,
        )

    if not args.skip_bluesky:
        snapshot["bluesky"] = collect_bluesky_metrics(start_date=start_d, end_date=end_d)

    snapshot["social_editions"] = collect_social_editions_metrics(start_date=start_d, end_date=end_d)
    snapshot["onr"] = collect_onr_metrics(start_date=start_d, end_date=end_d)
    snapshot["discord"] = collect_discord_annual_metrics(
        start_date=start_d,
        end_date=end_d,
        include_live=not args.skip_discord,
    )
    snapshot["website_inventory"] = collect_website_inventory_and_cadence(
        website_dir=website_dir,
        communications_dir=comms_dir,
    )
    snapshot["llm_ops"] = collect_llm_ops_summary(start_date=start_d, end_date=end_d)
    manual = parse_optional_manual_csvs(csv_dir)
    if manual:
        snapshot["manual_csv_imports"] = manual

    return snapshot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ONM Annual Ecosystem & Community Impact Report CLI.")
    parser.add_argument("--year", type=int, default=None, help="Calendar year to report (e.g. 2026).")
    parser.add_argument("--days", type=int, default=365, help="Rolling lookback days when --year is omitted (default: 365).")
    parser.add_argument("--audience", choices=("both", "leadership", "community"), default="both")
    parser.add_argument("--out-dir", default=None, help="Override output directory (default: onm-library/state/metrics/reports/<label>/).")
    parser.add_argument("--csv-dir", default=None, help="Optional folder of manual Studio/GSC/LinkedIn/Discord CSV exports.")
    parser.add_argument("--website-dir", default=str(DEFAULT_WEBSITE_DIR))
    parser.add_argument("--communications-dir", default=str(DEFAULT_COMMS_DIR))
    parser.add_argument("--site-url", default=None)
    parser.add_argument("--property-id", default=None)
    parser.add_argument("--skip-ga4", action="store_true")
    parser.add_argument("--skip-gsc", action="store_true")
    parser.add_argument("--skip-youtube", action="store_true")
    parser.add_argument("--skip-github", action="store_true")
    parser.add_argument("--skip-discord", action="store_true")
    parser.add_argument("--skip-bluesky", action="store_true")
    parser.add_argument("--no-write", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    snapshot = collect_annual_snapshot(args)
    label = snapshot["label"]

    community_md = render_community_report(snapshot) if args.audience in ("both", "community") else None
    leadership_md = render_leadership_report(snapshot) if args.audience in ("both", "leadership") else None

    if community_md is not None:
        violations = find_community_pii_violations(community_md)
        if violations:
            print(f"ERROR: Community report PII firewall triggered: {'; '.join(violations)}", file=sys.stderr)
            return 2

    written: dict[str, str] = {}
    if not args.no_write:
        target_dir = Path(args.out_dir).expanduser() if args.out_dir else (Path(config.ANNUAL_REPORTS_DIR) / label)
        target_dir.mkdir(parents=True, exist_ok=True)
        snap_path = target_dir / f"annual_snapshot_{label}.json"
        atomic_write_text(snap_path, json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n")
        written["snapshot_json"] = str(snap_path)
        if community_md is not None:
            cp = target_dir / f"community_annual_report_{label}.md"
            atomic_write_text(cp, community_md)
            written["community_md"] = str(cp)
        if leadership_md is not None:
            lp = target_dir / f"leadership_annual_report_{label}.md"
            atomic_write_text(lp, leadership_md)
            written["leadership_md"] = str(lp)

    if args.json:
        print(json.dumps({"written": written, "label": label, "date_range": snapshot["date_range"]}, indent=2))
    else:
        if written:
            print("Generated annual report artifacts:")
            for k, v in written.items():
                print(f"  - {k}: {v}")
        else:
            print(community_md or leadership_md or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
