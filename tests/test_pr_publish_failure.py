import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

import config
from cogs.pr_automation import run_publish_draft
from pipeline.pr_automation.generate_content import ContentDraft
from services.cache import get as cache_get, put as cache_put

DRAFT_ID = "o-r-1_20261228"


@pytest.fixture
def cached_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path))
    draft = ContentDraft(
        issue_ref="o-r-1", target_path="content/a/index.md", content="text", branch_name="bot/issue-1",
        pr_title="t", pr_body="b", generated_at="2026-12-28T00:00:00Z", model_used="m",
    )
    cache_put(f"{DRAFT_ID}.json", draft.model_dump_json(), "pr_drafts")


def _publish(status: int, existing_pr: dict | None, lookup_error: Exception | None = None):
    error = aiohttp.ClientResponseError(MagicMock(), (), status=status, message="rejected")
    with patch("pipeline.pr_automation.submit_pr.create_pr", AsyncMock(side_effect=error)), \
         patch("pipeline.pr_automation.submit_pr.get_pr_by_branch", AsyncMock(return_value=existing_pr, side_effect=lookup_error)), \
         patch("pipeline.pr_automation.submit_pr.update_pr", AsyncMock()):
        return asyncio.run(run_publish_draft(DRAFT_ID))


@pytest.mark.parametrize("status", [401, 422, 500])
def test_draft_is_kept_when_no_pr_was_opened(cached_draft, status):
    with pytest.raises(RuntimeError, match=f"Status {status}"):
        _publish(status, existing_pr=None)
    assert cache_get(f"{DRAFT_ID}.json", "pr_drafts") is not None


def test_draft_is_kept_when_existing_pr_lookup_fails(cached_draft):
    with pytest.raises(RuntimeError, match="Status 422.*The draft was kept"):
        _publish(422, existing_pr=None, lookup_error=aiohttp.ClientConnectionError("down"))
    assert cache_get(f"{DRAFT_ID}.json", "pr_drafts") is not None


def test_existing_pr_is_updated_and_draft_cleared(cached_draft):
    _, message = _publish(422, existing_pr={"number": 7})
    assert "Pull Request Updated" in message
    assert cache_get(f"{DRAFT_ID}.json", "pr_drafts") is None
