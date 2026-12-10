"""Conservative migration matches must never infer an unrelated media item."""

import copy

import pytest

from app.services.native_matching import plan


def media(item_id, *, watched=True, providers=None, kind="movie", **extra):
    return {
        "id": item_id,
        "title": "Identical display title",
        "kind": kind,
        "providers": {"tmdb": "100"} if providers is None else providers,
        "watched": watched,
        "progress_ms": 0,
        "playing": False,
        "edition": None,
        "unsupported": False,
        "multi_episode": False,
        **extra,
    }


def test_exact_unique_match_is_preview_only_and_input_is_unchanged():
    source, target = [media("source")], [media("target", watched=False)]
    before = copy.deepcopy((source, target))
    entry = plan(source, target)[0]
    assert entry["state"] == "pending"
    assert entry["source_id"] == "source" and entry["target_id"] == "target"
    assert (source, target) == before


@pytest.mark.parametrize("side", ["source", "target"])
def test_duplicate_provider_id_is_ambiguous_even_when_other_copy_unwatched(side):
    source, target = [media("source")], [media("target", watched=False)]
    (source if side == "source" else target).append(media("duplicate", watched=False))
    assert plan(source, target)[0]["state"] == "ambiguous"


def test_conflicting_additional_provider_id_is_never_resolved_by_first_match():
    assert (
        plan(
            [media("source", providers={"tmdb": "100", "imdb": "tt123"})],
            [
                media(
                    "target", watched=False, providers={"tmdb": "100", "imdb": "tt456"}
                )
            ],
        )[0]["state"]
        == "ambiguous"
    )


def test_two_source_records_cannot_select_one_target_using_different_providers():
    rows = plan(
        [
            media("a", providers={"tmdb": "100"}),
            media("b", providers={"imdb": "tt123"}),
        ],
        [media("target", watched=False, providers={"tmdb": "100", "imdb": "tt123"})],
    )
    assert [row["state"] for row in rows] == ["ambiguous", "ambiguous"]


@pytest.mark.parametrize(
    "source_kind,target_kind", [("movie", "episode"), ("episode", "movie")]
)
def test_provider_numbers_are_scoped_to_media_type(source_kind, target_kind):
    assert (
        plan(
            [media("source", kind=source_kind)],
            [media("target", watched=False, kind=target_kind)],
        )[0]["state"]
        == "unmatched"
    )


def test_title_or_series_and_episode_numbers_are_never_a_match():
    assert (
        plan(
            [
                media(
                    "source",
                    kind="episode",
                    providers={},
                    series_providers={"tvdb": "100"},
                    season=1,
                    episode=1,
                )
            ],
            [
                media(
                    "target",
                    watched=False,
                    kind="episode",
                    providers={},
                    series_providers={"tvdb": "100"},
                    season=1,
                    episode=1,
                )
            ],
        )[0]["state"]
        == "unmatched"
    )


def test_exact_episode_provider_id_matches_without_guessing_order():
    assert (
        plan(
            [media("source", kind="episode")],
            [media("target", watched=False, kind="episode")],
        )[0]["state"]
        == "pending"
    )


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize(
    "field,value",
    [("edition", "Director's cut"), ("unsupported", True), ("multi_episode", True)],
)
def test_editions_versions_and_multi_episode_items_require_review(side, field, value):
    source, target = media("source"), media("target", watched=False)
    (source if side == "source" else target)[field] = value
    assert plan([source], [target])[0]["state"] == "unsupported"


@pytest.mark.parametrize(
    "field,value,state",
    [
        ("watched", True, "already"),
        ("progress_ms", 500, "progress"),
        ("playing", True, "progress"),
    ],
)
def test_existing_target_history_is_preserved(field, value, state):
    target = media("target", watched=False)
    target[field] = value
    assert plan([media("source")], [target])[0]["state"] == state


@pytest.mark.parametrize("side", ["source", "target"])
def test_repeated_remote_item_ids_reject_the_entire_snapshot(side):
    source, target = [media("source")], [media("target", watched=False)]
    (source if side == "source" else target).append(
        copy.deepcopy((source if side == "source" else target)[0])
    )
    with pytest.raises(ValueError, match="duplicate item IDs"):
        plan(source, target)


def test_unwatched_source_never_generates_unwatch_operations():
    assert plan([media("source", watched=False)], [media("target", watched=True)]) == []


@pytest.mark.parametrize("contradiction", ["series", "season", "episode"])
def test_episode_metadata_contradictions_require_review_even_with_direct_id(
    contradiction,
):
    source = media(
        "s",
        kind="episode",
        providers={"tvdb": "1234"},
        series_providers={"tvdb": "55"},
        season=1,
        episode=2,
    )
    target = media(
        "t",
        watched=False,
        kind="episode",
        providers={"tvdb": "1234"},
        series_providers={"tvdb": "55"},
        season=1,
        episode=2,
    )
    if contradiction == "series":
        target["series_providers"] = {"tvdb": "66"}
    else:
        target[contradiction] = 3
    assert plan([source], [target])[0]["state"] == "ambiguous"


@pytest.mark.parametrize("side", ["source", "target"])
def test_conflicting_item_still_counts_all_candidates_for_other_items_uniqueness(side):
    source, target = [media("source")], [media("target", watched=False)]
    collision = media(
        "conflicting",
        watched=False,
        providers={},
        metadata_conflict=True,
        provider_candidates={"tmdb": ["100", "200"], "imdb": ["tt123"]},
    )
    (source if side == "source" else target).append(collision)
    assert plan(source, target)[0]["state"] == "ambiguous"


def test_conflicting_item_candidate_keys_include_nonconflicting_provider_observations():
    # Even the item's one uncontested IMDb ID cannot be used to hide its collision.
    source = [media("source", providers={"imdb": "tt123"})]
    target = [
        media("target", watched=False, providers={"imdb": "tt123"}),
        media(
            "conflict",
            watched=False,
            providers={},
            metadata_conflict=True,
            provider_candidates={"tmdb": ["100", "200"], "imdb": ["tt123"]},
        ),
    ]
    assert plan(source, target)[0]["state"] == "ambiguous"


def test_metadata_conflict_and_candidates_participate_in_fresh_write_protection():
    from app.services.native_matching import fingerprint, protected

    before = media("source")
    after = {
        **before,
        "providers": {},
        "metadata_conflict": True,
        "provider_candidates": {"tmdb": ["100", "200"]},
    }
    assert fingerprint(before) != fingerprint(after)
    assert protected(after) is True
    assert plan([after], [media("target", watched=False)])[0]["state"] == "ambiguous"


def test_clean_metadata_keeps_previously_saved_fingerprint_compatible():
    from app.services.native_matching import fingerprint

    previous = media("source")
    current = {**previous, "metadata_conflict": False, "provider_candidates": {}}
    saved = {
        key: previous.get(key)
        for key in (
            "kind",
            "providers",
            "series_providers",
            "season",
            "episode",
            "edition",
            "unsupported",
            "multi_episode",
        )
    }
    assert fingerprint(current) == saved
    assert "metadata_conflict" not in fingerprint(current)
