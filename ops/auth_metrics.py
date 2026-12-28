#!/usr/bin/env python3
"""
Interactive OAuth 2.0 bootstrap for Open Neuromorphic GSC + GA4 metrics.

Usage:
  .venv/bin/python ops/auth_metrics.py          # Read-only token (recommended default)
  .venv/bin/python ops/auth_metrics.py --write  # Elevated read-write token (GA4 Admin + GSC sitemap writes)
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import config
from services.google_metrics import (
    GA4AdminClient,
    GSCClient,
    GoogleMetricsError,
    build_authorized_session,
    load_metrics_credentials,
)

logger = logging.getLogger(__name__)


def run_auth(*, write: bool = False) -> int:
    mode = "READ-WRITE (analytics.edit + webmasters)" if write else "READ-ONLY (analytics.readonly + webmasters.readonly)"
    token_path = config.METRICS_WRITE_TOKEN_FILE if write else config.METRICS_TOKEN_FILE
    logger.info("Initializing Google Search Console & GA4 OAuth authentication [%s]...", mode)
    logger.info("Sign in with the ONM Google account that holds Search Console & GA4 access (e.g. open.neuromorphic@gmail.com).")

    try:
        creds = load_metrics_credentials(write=write, allow_interactive=True)
    except Exception as exc:
        logger.error("Authentication failed: %s", exc)
        return 1

    logger.info("Token saved to '%s'", token_path)
    session = build_authorized_session(write=write, creds=creds)

    gsc = GSCClient(session, allow_write=write)
    try:
        sites = gsc.list_sites()
        site_list = [f"{s.get('siteUrl')} ({s.get('permissionLevel')})" for s in sites]
        logger.info("Search Console sites (%d): %s", len(site_list), ", ".join(site_list) or "none")
    except GoogleMetricsError as exc:
        logger.warning("Search Console check failed: %s", exc)

    admin = GA4AdminClient(session, allow_write=write)
    try:
        matched = admin.find_property_by_measurement_id(config.GA4_MEASUREMENT_ID)
        if matched:
            logger.info(
                "Matched GA4 Property for %s -> property_id=%s (%s) | stream=%s",
                config.GA4_MEASUREMENT_ID,
                matched["property_id"],
                matched["property_display_name"],
                matched["data_stream"],
            )
            logger.info(
                "Tip: Set analytics.ga4_property_id to '%s' in bot_config.json to skip discovery on future runs.",
                matched["property_id"],
            )
        else:
            summaries = admin.list_account_summaries()
            logger.warning(
                "GA4 Admin API reachable (%d account summaries), but no web data stream matched %s.",
                len(summaries),
                config.GA4_MEASUREMENT_ID,
            )
    except GoogleMetricsError as exc:
        logger.warning("GA4 Admin discovery check failed: %s", exc)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Authenticate ONM Google Search Console & GA4 metrics token.")
    parser.add_argument(
        "--write",
        action="store_true",
        help="Request read-write scopes (webmasters + analytics.edit) into a separate write token file.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    return run_auth(write=args.write)


if __name__ == "__main__":
    raise SystemExit(main())
