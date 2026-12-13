"""Read-only guides from platform wizard steps explicitly published to members."""

import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from flask import current_app, url_for
from flask_babel import gettext as _
from markupsafe import Markup

from app.models import WizardStep
from app.services import hub
from app.services.wizard_templates import render_wizard_template
from app.services.wizard_widgets import render_step_markdown

_FORMATTING = frozenset(
    [
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "strong",
        "b",
        "i",
        "em",
        "code",
        "pre",
        "blockquote",
        "ul",
        "ol",
        "li",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
    ]
)
_OMIT = {
    "script",
    "style",
    "form",
    "button",
    "textarea",
    "select",
    "iframe",
    "object",
    "svg",
    "template",
}


def _destination(value):
    if value in ("/account", "/account/"):
        return url_for("portal.index")
    base, _, fragment = value.partition("#")
    if not hub.public_url(base) or not re.fullmatch(r"[\w!./-]*", fragment):
        return None
    if re.search(
        r"/(?:j|join|invite|reset)(?:/|$)", unquote(urlsplit(base).path), re.I
    ):
        return None
    return value


class _Reference(HTMLParser):
    """Rebuild only text, formatting, and safe links. Never copy raw attributes."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.stack = []
        self.omitted = []
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if tag in _OMIT:
            self.omitted.append(tag)
        if self.omitted:
            return
        if tag in ("br", "hr"):
            self.parts.append(f"<{tag}>")
        elif tag in _FORMATTING:
            self.parts.append(f"<{tag}>")
            self.stack.append(tag)
        elif tag == "a" and "a" not in self.stack:
            href = _destination(dict(attrs).get("href") or "")
            if href:
                self.parts.append(
                    f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">'
                )
                self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.omitted:
            if tag == self.omitted[-1]:
                self.omitted.pop()
        elif self.stack and self.stack[-1] == tag:
            self.parts.append(f"</{self.stack.pop()}>")

    def handle_data(self, data):
        if not self.omitted:
            self.parts.append(escape(data))
            if data.strip():
                self.has_text = True

    def result(self):
        self.close()
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")
        # Only generated tags, validated hrefs and escaped text reach this point.
        return Markup("".join(self.parts)) if self.has_text else None  # noqa: S704


def guides_for(account, public_url) -> list[tuple[str, Markup]]:
    """The caller supplies an approved account and its member-facing URL only."""
    platform = account.server.server_type
    address = hub.public_url(public_url) or ""
    values = {
        "external_url": address,
        "server_url": address,
        "server_name": account.server.name,
        "server_type": platform,
    }
    steps = WizardStep.query.filter(
        WizardStep.server_type == platform,
        WizardStep.visibility.in_(("both", "portal")),
    ).order_by(WizardStep.category.desc(), WizardStep.position)
    guides = []
    for step in steps:
        try:
            title = render_wizard_template(step.title or "", values).strip()
            parser = _Reference()
            parser.feed(
                render_step_markdown(step.markdown, values, platform, guide=True)
            )
            if body := parser.result():
                guides.append((title or _("Setup guide"), body))
        except Exception:
            # A malformed custom guide must not prevent access to account recovery.
            current_app.logger.warning("Could not render member guide %s", step.id)
    return guides
