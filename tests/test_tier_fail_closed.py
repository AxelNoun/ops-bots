import pytest

import config
from context_engine.library_index import ContextLibrary
from models.library import max_tier_rank


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    for key in ("LIBRARY_BASE_DIR", "META_DIR", "STATE_DIR"):
        monkeypatch.setattr(config, key, str(tmp_path))
    ContextLibrary._instance = None
    library = ContextLibrary()
    for tier in ("public", "volunteer", "ec"):
        library.add_or_update(
            f"doc:{tier}", title=tier, date="2026-12-01", source_type="meeting_transcript",
            category_tag="x", source_path="", content_hash=tier, audience_tier=tier,
        )
    yield library
    ContextLibrary._instance = None


@pytest.mark.parametrize("bad", ["volunteers", "onr-dev", "", "admin"])
def test_unknown_max_tier_is_rejected_instead_of_returning_ec_documents(lib, bad):
    with pytest.raises(ValueError):
        lib.query(max_tier=bad)


def test_aliases_and_case_are_normalised(lib):
    assert sorted(e.id for e in lib.query(max_tier="Volunteer")) == ["doc:public", "doc:volunteer"]
    assert "doc:ec" in {e.id for e in lib.query(max_tier="core_leadership")}


def test_none_still_means_unfiltered(lib):
    assert len(lib.query(max_tier=None)) == 3


def test_max_tier_rank_orders_tiers():
    assert max_tier_rank("public") < max_tier_rank("volunteer") < max_tier_rank("onr_dev") < max_tier_rank("ec")
