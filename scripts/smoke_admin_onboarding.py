"""Exercise real HTTP/CSRF/session setup only in a disposable CI container."""

import json
import os
import secrets
import sqlite3
from html.parser import HTMLParser
from urllib.parse import urlsplit

import requests


class CsrfInput(HTMLParser):
    token = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "csrf_token":
            self.token = attrs.get("value")


def main():
    if os.getenv("WIZARR_IMAGE_SMOKE") != "true":
        raise RuntimeError("This check is only for the disposable CI image container.")
    with sqlite3.connect("/data/database/database.db") as conn:
        if conn.execute("SELECT COUNT(*) FROM admin_account").fetchone()[0]:
            raise RuntimeError("Refusing to run on an existing administrator database.")
        # Make the optional update check deterministic, including in offline CI.
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                "cached_manifest",
                json.dumps({"latest_version": "2026.12.0", "sponsors": []}),
            ),
        )

    with requests.Session() as browser:
        page = browser.get("http://127.0.0.1:5690/setup/", timeout=15)
        page.raise_for_status()
        form = CsrfInput()
        form.feed(page.text)
        if not form.token:
            raise RuntimeError("The setup form did not provide a CSRF token.")
        password = "SmokeA1!" + secrets.token_urlsafe(32)
        response = browser.post(
            "http://127.0.0.1:5690/setup/",
            data={
                "csrf_token": form.token,
                "username": "smokeadmin",
                "password": password,
                "confirm": password,
            },
            timeout=15,
        )
        response.raise_for_status()
        if urlsplit(response.url).path != "/admin":
            raise RuntimeError("Account creation did not reach the admin dashboard.")
        browser.get("http://127.0.0.1:5690/admin", timeout=15).raise_for_status()
    print("Admin signup, CSRF, authenticated redirect and dashboard refresh passed.")


if __name__ == "__main__":
    main()
