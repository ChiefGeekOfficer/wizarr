"""Manage the Hub without changing connection or media server credentials."""

import json

from flask import make_response, redirect, render_template, request, url_for
from flask_babel import gettext as _

from app.extensions import db
from app.models import MediaServer, Settings
from app.services import audit, hub, seerr
from app.services.branding import member_name


def settings():
    servers = (
        MediaServer.query.filter(MediaServer.server_type.in_(hub.PLATFORMS))
        .options(db.selectinload(MediaServer.connections))
        .order_by(MediaServer.name, MediaServer.id)
        .all()
    )
    stored = hub.config()
    centralized = seerr.enabled()
    services = [
        (server, list(hub.destinations(server, overrides=stored.get("links", {}))))
        for server in servers
    ]
    name = stored.get("name", "")
    resources = hub.resources()
    error = None
    if request.method == "POST":
        form = request.form
        name = form.get("hub_name", "").strip()
        links = {}
        if len(name) > 80 or (name and not name.isprintable()):
            error = _("Use a single line of up to 80 characters for the Hub name.")
        for _server, items in services:
            for item in items:
                key = item["key"]
                if centralized and item is not items[0]:
                    previous = stored.get("links", {}).get(key)
                    if previous:
                        links[key] = previous
                    continue
                url = form.get("url_" + key, "").strip()
                hidden = form.get("hide_" + key) == "yes"
                item.update(url=url, hidden=hidden)
                if url and not hub.public_url(url):
                    error = _(
                        "Enter a public HTTPS address for %(name)s without credentials, a query or a fragment.",
                        name=item["name"],
                    )
                if url or hidden:
                    links[key] = {"url": url, "hidden": hidden}
        resources = []
        for label, value in zip(
            form.getlist("resource_name"), form.getlist("resource_url"), strict=False
        ):
            label, value = label.strip(), value.strip()
            if not label and not value:
                continue
            if (
                not label
                or not label.isprintable()
                or len(label) > 80
                or not hub.public_url(value)
            ):
                error = _(
                    "Each resource needs a name and a public HTTPS address without credentials, a query or a fragment."
                )
            resources.append({"name": label, "url": value})
        if not error:
            row = Settings.query.filter_by(key=hub.KEY).first() or Settings(key=hub.KEY)
            row.value = json.dumps(
                {"name": name, "links": links, "resources": resources}
            )
            db.session.add(row)
            audit.record("Administration", "Hub settings updated", staged=True)
            db.session.commit()
            return redirect(url_for("admin.hub_settings", saved=1), 303)
    response = make_response(
        render_template(
            "admin/hub_settings.html",
            services=services,
            centralized=centralized,
            resources=resources,
            name=name,
            default_name=f"{member_name()} Hub",
            error=error,
            saved=request.method == "GET" and request.args.get("saved") == "1",
        ),
        400 if error else 200,
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Settings-Panel"] = "1"
    return response
