"""Project Seerr v3 media into public fields. Never render raw request records."""

import re

from flask_babel import gettext as _

from app.services import seerr


def _records(value):
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value if isinstance(value, str) else ""


def _number(value):
    return value if type(value) is int and value >= 0 else 0


def _waiting(info, uhd):
    rows = _records(info.get("downloadStatus4k" if uhd else "downloadStatus"))
    for row in rows:
        remaining = row.get("sizeLeft")
        if (
            _text(row.get("status")).lower() == "downloading"
            and type(remaining) in (int, float)
            and remaining > 0
        ):
            return _("Downloading in 4K") if uhd else _("Downloading")
    if any(_text(row.get("status")).lower() == "queued" for row in rows):
        return _("4K download queued") if uhd else _("Download queued")
    return _("Awaiting 4K availability") if uhd else _("Awaiting availability")


def _availability(info):
    """Seerr keeps two independent statuses even after an in-place upgrade."""
    standard = _number(info.get("status"))
    uhd = _number(info.get("status4k"))
    if standard == uhd == 5:
        return _("Available in HD & 4K")
    if 5 in (standard, uhd):
        return _("Available in 4K") if uhd == 5 else _("Available")
    if 4 in (standard, uhd):
        return _("Partly available in 4K") if uhd == 4 else _("Partly available")
    if 3 in (standard, uhd):
        return _waiting(info, uhd == 3)
    if 2 in (standard, uhd):
        return _("4K pending approval") if uhd == 2 else _("Pending approval")
    if 6 in (standard, uhd):
        return _("Unavailable")
    return None


def _present(info, statuses):
    return any(_number(info.get(key)) in statuses for key in ("status", "status4k"))


def _image(path, width):
    if re.fullmatch(r"/[a-zA-Z0-9_-]+\.(?:jpg|png|webp)", _text(path)):
        return f"https://image.tmdb.org/t/p/w{width}{path}"
    return None


def _card(data, kind):
    rating = data.get("voteAverage")
    date = _text(data.get("releaseDate") or data.get("firstAirDate"))
    info = _object(data.get("mediaInfo"))
    return {
        "kind": kind,
        "id": _number(data.get("id")),
        "title": _text(data.get("title") or data.get("name")),
        "poster": _image(data.get("posterPath"), 342),
        "rating": f"{rating:.1f}"
        if isinstance(rating, (int, float)) and 0 < rating <= 10
        else None,
        "year": date[:4] if date[:4].isdigit() else "",
        "status": _availability(info),
        "available": _present(info, (5,)),
        "playable": _present(info, (4, 5)),
    }


def browse(client, feed, query, page):
    params = {"page": page}
    if query:
        params["query"] = query
    elif feed != "trending":
        params["sortBy"] = "popularity.desc"
    result = client.get("/search" if query else f"/discover/{feed}", params=params)
    if not isinstance(result.get("results"), list):
        raise seerr.SeerrError(_("We couldn't load the catalog. Please try again."))
    items = []
    for row in _records(result["results"]):
        kind = row.get("mediaType")
        if kind not in ("movie", "tv") or row.get("adult"):
            continue
        item = _card(row, kind)
        if item["id"] and item["title"]:
            items.append(item)
    return items, _number(result.get("totalPages"))


def quotas(client):
    data = client.get(f"/user/{client.user_id}/quota")
    limits = {}
    for kind in ("movie", "tv"):
        row = _object(data.get(kind))
        if not isinstance(row.get("restricted"), bool):
            raise seerr.SeerrError(
                _("We couldn't check your request allowance. Please try again.")
            )
        limits[kind] = {
            "remaining": _number(row.get("remaining")) if row.get("limit") else None,
            "days": _number(row.get("days")),
            "restricted": row["restricted"],
        }
    return limits


def _seasons(data, info):
    states = {
        row.get("seasonNumber"): _availability(row)
        for row in _records(info.get("seasons"))
        if _number(row.get("seasonNumber"))
    }
    for existing in _records(info.get("requests")):
        if existing.get("status") not in (1, 2):
            continue
        for row in _records(existing.get("seasons")):
            number = _number(row.get("seasonNumber"))
            if not states.get(number):
                states[number] = (
                    _("Requested in 4K") if existing.get("is4k") else _("Requested")
                )
    return [
        {"number": n, "status": states.get(n)}
        for row in _records(data.get("seasons"))
        if (n := _number(row.get("seasonNumber"))) and row.get("episodeCount") != 0
    ]


def _trailer(data):
    for video in _records(data.get("relatedVideos")):
        key = _text(video.get("key"))
        if (
            video.get("site") == "YouTube"
            and video.get("type") == "Trailer"
            and re.fullmatch("[a-zA-Z0-9_-]{11}", key)
        ):
            return f"https://www.youtube.com/watch?v={key}"
    return None


def detail(client, kind, tmdb):
    data = client.get(f"/{kind}/{tmdb}")
    item = _card(data, kind)
    if not item["title"] or item["id"] != tmdb or data.get("adult"):
        raise seerr.SeerrError(_("This title is unavailable."))
    info = _object(data.get("mediaInfo"))
    # Seerr v3 REQUEST or the media-specific REQUEST_MOVIE / REQUEST_TV bit.
    permissions = _number(client.profile.get("permissions"))
    permitted = permissions & (32 | (262144 if kind == "movie" else 524288))
    seasons = _seasons(data, info) if kind == "tv" else []
    if kind == "tv" and not item["available"]:
        covered = {
            row["seasonNumber"]
            for row in _records(info.get("seasons"))
            if _number(row.get("seasonNumber")) and _present(row, (5,))
        }
        if seasons and all(s["number"] in covered for s in seasons):
            item.update(status=_("Available"), available=True, playable=True)
        elif not item["playable"] and any(
            _present(row, (4, 5)) for row in _records(info.get("seasons"))
        ):
            item.update(status=_("Partly available"), playable=True)
    if kind == "movie" and not item["status"]:
        for req in _records(info.get("requests")):
            if req.get("status") in (1, 2):
                item["status"] = (
                    _("Requested in 4K") if req.get("is4k") else _("Requested")
                )
                break
    item.update(
        plex_key=info.get("ratingKey4k")
        if info.get("status4k") == 5
        else info.get("ratingKey"),
        overview=_text(data.get("overview")),
        genres=[_text(g.get("name")) for g in _records(data.get("genres"))],
        backdrop=_image(data.get("backdropPath"), 1280),
        trailer=_trailer(data),
        seasons=seasons,
        permitted=bool(permitted),
        requestable=(
            not item["status"]
            and all(info.get(k) in (None, 1, 7) for k in ("status", "status4k"))
            if kind == "movie"
            else not item["available"]
            and not _present(info, (6,))
            and any(not s["status"] for s in seasons)
        ),
    )
    return item


def submit(client, item, limits, selected):
    kind = item["kind"]
    if not item["permitted"] or not item["requestable"]:
        raise seerr.SeerrError(_("This title cannot be requested."))
    quota = limits[kind]
    payload = {"mediaType": kind, "mediaId": item["id"], "is4k": False}
    count = 1
    if kind == "tv":
        allowed = {str(s["number"]) for s in item["seasons"] if not s["status"]}
        if not selected or not set(selected) <= allowed:
            raise seerr.SeerrError(
                _("Choose at least one season that can be requested.")
            )
        payload["seasons"] = sorted({int(n) for n in selected})
        count = len(payload["seasons"])
    if quota["restricted"] or (
        quota["remaining"] is not None and count > quota["remaining"]
    ):
        raise seerr.SeerrError(_("This would exceed your remaining request allowance."))
    # Never forward arbitrary form values (identity, destination, quota bypass, etc.).
    result = client.post("/request", payload)
    if not _number(result.get("id")):
        raise seerr.SeerrError(
            _("Check My requests before trying again. We couldn't confirm the result.")
        )


def history(client, page):
    size = 10
    data = client.get(
        "/request",
        params={"take": size, "skip": (page - 1) * size, "requestedBy": client.user_id},
    )
    if not isinstance(data.get("results"), list):
        raise seerr.SeerrError(_("We couldn't load your requests. Please try again."))
    states = {
        1: _("Pending approval"),
        2: _("Approved"),
        3: _("Declined"),
        4: _("Failed"),
        5: _("Completed"),
    }
    rows = []
    for row in _records(data["results"]):
        if _object(row.get("requestedBy")).get("id") != client.user_id:
            continue
        media = _object(row.get("media"))
        kind = row.get("type")
        tmdb = _number(media.get("tmdbId"))
        if not tmdb or kind not in ("movie", "tv"):
            continue
        status = _number(row.get("status"))
        rows.append(
            {
                "id": tmdb,
                "kind": kind,
                "title": _text(media.get("title") or media.get("name")),
                "seasons": sorted(
                    n
                    for s in _records(row.get("seasons"))
                    if (n := _number(s.get("seasonNumber")))
                ),
                "date": _text(row.get("createdAt"))[:10],
                "status": states.get(status, _("Unknown")),
                "availability": _availability(media)
                if _present(media, (3, 4, 5))
                else None,
                "uhd": bool(row.get("is4k")),
            }
        )
    return rows, _number(_object(data.get("pageInfo")).get("pages"))
