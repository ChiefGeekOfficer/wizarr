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


def _availability(status):
    return {
        2: _("Pending"),
        3: _("Processing"),
        4: _("Partly available"),
        5: _("Available"),
        6: _("Unavailable"),
    }.get(_number(status))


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
        "status": _availability(info.get("status")),
        "available": info.get("status") == 5,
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
        row.get("seasonNumber"): _availability(row.get("status"))
        for row in _records(info.get("seasons"))
        if _number(row.get("seasonNumber"))
    }
    for existing in _records(info.get("requests")):
        if existing.get("is4k") or existing.get("status") in (3, 5):
            continue
        for row in _records(existing.get("seasons")):
            number = _number(row.get("seasonNumber"))
            if not states.get(number):
                states[number] = _("Requested")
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
    status = info.get("status")
    seasons = _seasons(data, info) if kind == "tv" else []
    item.update(
        overview=_text(data.get("overview")),
        genres=[_text(g.get("name")) for g in _records(data.get("genres"))],
        backdrop=_image(data.get("backdropPath"), 1280),
        trailer=_trailer(data),
        seasons=seasons,
        permitted=bool(permitted),
        requestable=(
            status in (None, 1, 7)
            if kind == "movie"
            else status not in (5, 6) and any(not s["status"] for s in seasons)
        ),
    )
    return item


def submit(client, item, limits, selected):
    kind = item["kind"]
    quota = limits[kind]
    if not item["permitted"] or not item["requestable"]:
        raise seerr.SeerrError(_("This title cannot be requested."))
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
        1: _("Pending"),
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
        available = media.get("status4k" if row.get("is4k") else "status")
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
                "availability": _availability(available)
                if available in (3, 4, 5)
                else None,
                "uhd": bool(row.get("is4k")),
            }
        )
    return rows, _number(_object(data.get("pageInfo")).get("pages"))
