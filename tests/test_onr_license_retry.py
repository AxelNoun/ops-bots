import asyncio
from unittest.mock import AsyncMock, patch

import pytest

import config
from models.onr import ArxivPaper
from pipeline.onr import scraper

CC_BY = "http://creativecommons.org/licenses/by/4.0/"
RAW = [{
    "arxiv_id": "2612.00001",
    "title": "Test Paper",
    "summary": "Summary",
    "authors": ["Alice Smith"],
    "published_date": "2026-12-01T00:00:00Z",
    "url": "http://arxiv.org/abs/2612.00001v1",
    "pdf_url": None,
}]


@pytest.fixture()
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(scraper.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(scraper, "fetch_arxiv_feed", AsyncMock(return_value=RAW))
    return tmp_path


def test_transient_license_failure_is_not_cached_and_retried_next_run(isolated_state):
    scrape = AsyncMock(side_effect=[None, CC_BY])
    with patch.object(scraper, "scrape_paper_license", scrape):
        first = asyncio.run(scraper.fetch_and_filter_new_papers(query="all:neuromorphic"))
        assert first == []
        assert asyncio.run(scraper.onr_papers_store.get_async("2612.00001")) is None

        second = asyncio.run(scraper.fetch_and_filter_new_papers(query="all:neuromorphic"))

    assert [p.arxiv_id for p in second] == ["2612.00001"]
    assert scrape.await_count == 2
    cached = asyncio.run(scraper.onr_papers_store.get_async("2612.00001"))
    assert cached.license == CC_BY and cached.is_open_license is True


def test_manual_lookup_rechecks_cached_unknown_license(isolated_state):
    asyncio.run(scraper.onr_papers_store.put_async("2612.00001", ArxivPaper(
        arxiv_id="2612.00001", title="Test Paper", summary="Summary", authors=["Alice Smith"],
        published_date="2026-12-01T00:00:00Z", url="http://arxiv.org/abs/2612.00001v1",
        license="unknown", is_open_license=False,
    )))
    scrape = AsyncMock(return_value=CC_BY)
    with patch.object(scraper, "scrape_paper_license", scrape):
        papers = asyncio.run(scraper.fetch_and_filter_new_papers(id_list="2612.00001"))

    assert [p.arxiv_id for p in papers] == ["2612.00001"]
    scrape.assert_awaited_once_with("2612.00001")


def test_scheduled_poll_still_skips_cached_papers(isolated_state):
    asyncio.run(scraper.onr_papers_store.put_async("2612.00001", ArxivPaper(
        arxiv_id="2612.00001", title="Test Paper", summary="Summary", authors=["Alice Smith"],
        published_date="2026-12-01T00:00:00Z", url="http://arxiv.org/abs/2612.00001v1",
        license="unknown", is_open_license=False,
    )))
    scrape = AsyncMock(return_value=CC_BY)
    with patch.object(scraper, "scrape_paper_license", scrape):
        papers = asyncio.run(scraper.fetch_and_filter_new_papers(query="all:neuromorphic"))

    assert papers == []
    scrape.assert_not_awaited()
