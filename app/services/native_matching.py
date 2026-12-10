"""Conservative, typed media matching; never guess from titles or filenames."""

from collections import Counter, defaultdict

PROVIDERS = ("imdb", "tmdb", "tvdb")


def fingerprint(item):
    result = {
        key: item.get(key)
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
    # Keep existing clean preview/write journals readable across this update.
    # New conflict evidence still changes the fingerprint and blocks a write.
    for key in ("provider_candidates", "metadata_conflict"):
        if item.get(key):
            result[key] = item[key]
    return result


def keys(item):
    if item.get("kind") not in ("movie", "episode"):
        return set()
    providers = item.get("providers") or {}
    observed = item.get("provider_candidates") or {}
    return {
        (item["kind"], name, str(value).strip().lower())
        for name in PROVIDERS
        for value in ([providers[name]] if providers.get(name) else [])
        + list(observed.get(name) or [])
    }


def protected(item):
    return bool(
        item.get("metadata_conflict")
        or item.get("edition")
        or item.get("unsupported")
        or item.get("multi_episode")
    )


def plan(source, target):
    """Return one preview entry per watched source item, with ambiguity explicit."""
    for rows in (source, target):
        ids = [row["id"] for row in rows]
        if len(ids) != len(set(ids)):
            raise ValueError(
                "The server returned duplicate item IDs. No migration was started."
            )
    source_counts = Counter(key for row in source for key in keys(row))
    index = defaultdict(list)
    for row in target:
        for key in keys(row):
            index[key].append(row)
    result = []
    for row in source:
        if not row["watched"]:
            continue
        entry = {
            "source_id": row["id"],
            "title": str(row.get("title") or "Untitled")[:500],
            "kind": row["kind"],
            "source_fingerprint": fingerprint(row),
            "target_id": None,
            "target_fingerprint": None,
            "state": "unmatched",
        }
        candidates = {
            candidate["id"]: candidate for key in keys(row) for candidate in index[key]
        }
        if row.get("metadata_conflict"):
            entry["state"] = "ambiguous"
            entry["message"] = "Conflicting provider IDs; review this item's metadata."
        elif protected(row):
            entry["state"] = "unsupported"
        elif any(source_counts[key] > 1 for key in keys(row)) or len(candidates) > 1:
            entry["state"] = "ambiguous"
        elif len(candidates) == 1:
            candidate = next(iter(candidates.values()))
            entry["target_id"] = candidate["id"]
            entry["target_fingerprint"] = fingerprint(candidate)
            shared = (
                set(row.get("providers") or {})
                & set(candidate.get("providers") or {})
                & set(PROVIDERS)
            )
            conflict = any(
                str(row["providers"][key]).lower()
                != str(candidate["providers"][key]).lower()
                for key in shared
            )
            if row["kind"] == "episode":
                source_series = row.get("series_providers") or {}
                target_series = candidate.get("series_providers") or {}
                conflict = (
                    conflict
                    or any(
                        str(source_series[key]).strip().lower()
                        != str(target_series[key]).strip().lower()
                        for key in set(source_series)
                        & set(target_series)
                        & set(PROVIDERS)
                    )
                    or any(
                        row.get(key) is not None
                        and candidate.get(key) is not None
                        and row[key] != candidate[key]
                        for key in ("season", "episode")
                    )
                )
            if candidate.get("metadata_conflict"):
                entry["state"] = "ambiguous"
                entry["message"] = (
                    "Conflicting provider IDs; review this item's metadata."
                )
            elif conflict:
                entry["state"] = "ambiguous"
            elif protected(candidate):
                entry["state"] = "unsupported"
            elif candidate["watched"]:
                entry["state"] = "already"
            elif candidate.get("progress_ms", 0) or candidate.get("playing"):
                entry["state"] = "progress"
            else:
                entry["state"] = "pending"
        result.append(entry)
    target_counts = Counter(row["target_id"] for row in result if row["target_id"])
    for entry in result:
        if entry["target_id"] and target_counts[entry["target_id"]] > 1:
            entry["state"] = "ambiguous"
    return result
