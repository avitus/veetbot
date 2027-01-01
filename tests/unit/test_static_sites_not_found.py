"""A missing page on either static site is answered by that site's own 404 document.

Both generators write `404.html` at the root of their output (the Next.js
export and MkDocs), so Nginx can serve it for a missing file with the status
unchanged. Without the directive a visitor gets Nginx's bare default page.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def server_block(host: str) -> str:
    nginx = (ROOT / "nginx" / "veetbot.conf").read_text(encoding="utf-8")
    # The TLS block is the only one that names the host alone on its line.
    _, found, rest = nginx.partition(f"    listen [::]:443 ssl http2;\n    server_name {host};\n")
    assert found, host
    return rest.split("\nserver {", 1)[0]


@pytest.mark.parametrize(
    ("host", "root"),
    [
        ("www.veetbot.com", "/opt/veetbot/shared/website/current"),
        ("docs.veetbot.com", "/opt/veetbot/shared/docs/current"),
    ],
)
def test_static_site_answers_a_missing_file_with_its_own_page(host: str, root: str) -> None:
    block = server_block(host)

    assert f"    root {root};\n" in block
    # At server level, so every location of the site inherits it, and without
    # `=200`, so the response keeps its 404 status.
    assert block.count("\n    error_page 404 /404.html;\n") == 1
    assert "error_page 404 =" not in block
    # The missing-file answer is still a 404 from try_files, never a fallback page.
    assert "=404;" in block


def test_proxied_hosts_keep_the_application_own_error_bodies() -> None:
    """The API and browser hosts return typed JSON errors; Nginx must not replace them."""
    nginx = (ROOT / "nginx" / "veetbot.conf").read_text(encoding="utf-8")

    assert nginx.count("error_page") == 2
    for host in ("api.veetbot.com", "browser.veetbot.com"):
        block = server_block(host)
        assert "proxy_pass" in block
        assert "error_page" not in block
        assert "proxy_intercept_errors" not in block
