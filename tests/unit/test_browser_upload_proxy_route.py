"""The public proxy streams only the bounded browser image-upload route.

A static read of the shipped nginx configuration; it needs no browser, so it
runs with the fast suite rather than the real-browser partition.
"""

from pathlib import Path


def test_nginx_streams_only_the_bounded_image_upload_route() -> None:
    nginx = (Path(__file__).resolve().parents[2] / "nginx/veetbot.conf").read_text()
    browser = nginx.split("live/browser.veetbot.com/fullchain.pem;", 1)[1].split("\nserver {", 1)[0]
    upload = browser.split("location = /v1/browser-sessions:upload {", 1)[1].split("\n    }", 1)[0]
    assert "client_max_body_size 64k;" in browser
    for setting in (
        "client_max_body_size 7m;",
        "proxy_request_buffering off;",
        "proxy_buffering off;",
        "access_log off;",
        "proxy_pass http://127.0.0.1:8081;",
    ):
        assert setting in upload
