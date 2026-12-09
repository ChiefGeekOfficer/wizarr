"""Copy the actual invitation from its modal, including the HTTP fallback."""

import threading

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from tests.test_emby_connect import setup_connect  # noqa: F401


@pytest.fixture
def invite_page(page, app, admin_user, setup_connect):  # noqa: F811
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}"
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.goto(f"{url}/login")
    page.fill("#username", "testadmin")
    page.fill("#password", "TestPass123")
    page.click("#password-login")
    page.wait_for_url(lambda url: "/login" not in url)
    inv, _fake = setup_connect
    page.evaluate(
        """serverId => htmx.ajax('POST', '/invite', {
            target: 'body', swap: 'beforeend',
            values: {server_ids: serverId, expires: 'never'}
        })""",
        inv.servers[0].id,
    )
    expect(page.locator("#invite-dialog")).to_be_visible()
    yield page
    server.shutdown()
    worker.join(timeout=5)


@pytest.mark.parametrize("clipboard_mode", ["missing", "rejected", "modern"])
def test_copy_invitation_inside_modal(invite_page, clipboard_mode):
    page = invite_page
    link = page.locator("#link").input_value()
    page.evaluate(
        """mode => {
            window.realClipboard = navigator.clipboard;
            if (mode !== 'modern') Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: mode === 'missing' ? undefined : {
                    writeText: () => Promise.reject(new Error('denied'))
                }
            });
        }""",
        clipboard_mode,
    )
    # Reading the actual clipboard catches execCommand returning true but
    # copying nothing because its textarea was outside the modal (inert).
    page.get_by_role("button", name="Copy", exact=True).click()
    expect(page.locator("#successfully_copied")).to_be_visible()
    assert page.evaluate("() => window.realClipboard.readText()") == link
    expect(page.get_by_role("button", name="Copy", exact=True)).to_be_focused()


def test_failed_copy_provides_manual_link_without_success(invite_page):
    page = invite_page
    link = page.locator("#link").input_value()
    page.evaluate(
        """() => {
            Object.defineProperty(navigator, 'clipboard', {value: undefined});
            document.execCommand = () => false;
        }"""
    )
    messages = []

    def dismiss(dialog):
        messages.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", dismiss)
    page.get_by_role("button", name="Copy", exact=True).click()
    expect(page.locator("#successfully_copied")).to_be_hidden()
    assert len(messages) == 1 and link in messages[0]
