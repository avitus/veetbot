"""Synthetic mail only: reading cleanup must never replace source evidence."""

import time
from typing import cast

import pytest

from agent_core.application.email_reader import reading_body
from tests.gates.test_email_experience_m26 import email_client, seed_mail


def test_unclosed_table_keeps_cell_prose_without_a_markdown_grid() -> None:
    """An incomplete table has no reliable rectangular structure."""
    result = reading_body(
        "<table><tr><th>Asset</th><th>Value</th></tr><tr><td>Cash</td><td>42</td></tr>"
    )
    assert all(value in result for value in ("Asset", "Value", "Cash", "42"))
    assert "|" not in result
    assert "---" not in result


@pytest.mark.parametrize("with_image", [False, True])
async def test_html_fallback_does_not_restore_styles_as_missing_plain_prose(
    with_image: bool,
) -> None:
    """A retained tag-stripped HTML fallback is not an independent MIME alternative."""
    import base64

    from gmail_mcp.client import GmailClient

    html = (
        "<html><head><style>#outlook a { padding:0; }</style>"
        "<!--[if mso]><xml><o:PixelsPerInch>96</o:PixelsPerInch></xml><![endif]-->"
        "</head><body><h1>Account login</h1><p>A new login was recorded.</p>"
        "<div hidden>Hidden preheader</div><p>Manage your "
        '<a href="https://example.com/security">activity</a>.</p>'
        + (
            '<img src="https://images.example/logo.png" alt="Logo">'
            if with_image
            else '<img src="https://images.example/pixel.png" width="1" height="1">'
        )
        + "</body></html>"
    )
    original, _ = GmailClient._payload_content(
        {
            "mimeType": "text/html",
            "body": {"data": base64.urlsafe_b64encode(html.encode()).decode()},
        }
    )
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0].update(body=original, reader_html=html)
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        message = (await client.get(f"/v1/email/threads/{thread.id}")).json()["messages"][0]
        assert message["body"] == original
        for rendered in [message["reader_body"], message["reader_image_body"]]:
            if rendered is None:
                continue
            assert "padding" not in rendered
            assert "Hidden preheader" not in rendered
            assert "96" not in rendered
            assert rendered.count("A new login was recorded.") == 1
            assert "[activity](https://example.com/security)" in rendered
        assert (message["reader_image_body"] is not None) == with_image


def test_html_list_paragraph_starts_beside_its_bullet() -> None:
    result = reading_body(
        "<ul><li><p><strong>Application:</strong> Example browser</p></li>"
        "<li> <div><p>Time: Today</p></div></li></ul>"
    )
    assert "- **Application:** Example browser" in result
    assert "- Time: Today" in result
    assert "\n-\n" not in result


def test_forwarded_newsletter_keeps_article_attribution_and_embeds_links() -> None:
    source = """A thoughtful read.

---------- Forwarded message ---------
From: Journal <journal@example.com>
Date: Tuesday
Subject: A long article title
 continued on another line
To: <reader@example.com>

\u034f \u2007 \u00ad\u034f
Forwarded this email? Subscribe for more
<https://example.com/subscribe>
The article title
<https://example.com/article?token=keep>
By Jane Writer

The first paragraph contains a source
<https://example.com/evidence>
and continues with its original argument.

COMMENT
<https://example.com/comments>
Unsubscribe
<https://example.com/unsubscribe>
"""
    result = reading_body(source)
    assert "A thoughtful read." in result
    assert "Forwarded from Journal" in result
    assert "By Jane Writer" in result
    assert "[The article title](https://example.com/article?token=keep)" in result
    assert "[The first paragraph contains a source](https://example.com/evidence)" in result
    assert "and continues with its original argument." in result
    for noise in (
        "Subject:",
        "To:",
        "Date:",
        "\u034f",
        "\u00ad",
        "Subscribe",
        "COMMENT",
        "/unsubscribe",
    ):
        assert noise not in result


def test_html_retains_structure_and_safe_links_without_active_content() -> None:
    source = """<div style="display:none">Invisible preheader</div>
    <h1>Research &amp; evidence</h1><p>The <a href="https://example.com/report?a=1&amp;b=2">report</a>
    matters.</p><script>alert('bad')</script><style>bad css</style>
    <img src="https://example.com/pixel"><p>Second paragraph.</p>
    <a href="javascript:alert(1)">Unsafe action</a>"""
    result = reading_body(source)
    assert "# Research & evidence" in result
    assert "[report](https://example.com/report?a=1&b=2)" in result
    assert "Second paragraph." in result
    assert "Unsafe action" in result
    for noise in ("Invisible", "javascript:", "<img", "pixel", "bad css", "alert("):
        assert noise not in result


def test_conservative_cleanup_preserves_substantive_disclosures_and_correspondence() -> None:
    source = """Hi Alex,

Please unsubscribe me from the event, not the research updates.

Disclosure: I own shares in this company. The investment has material risks.

Best,
Jamie

On Tuesday, Alex wrote:
> What are the risks?
"""
    result = reading_body(source)
    # Every word stays; the sign-off's own line break now survives rendering.
    assert result == source.strip().replace("Best,\n", "Best,\\\n")


def test_no_blind_tail_deletion_or_remote_link_resolution() -> None:
    source = """First paragraph.

Unsubscribe
<https://example.com/leave>

An important postscript after the footer.

https://example.com/very/long/path?opaque=keep
"""
    result = reading_body(source)
    assert "An important postscript after the footer." in result
    assert "[example.com](https://example.com/very/long/path?opaque=keep)" in result
    assert reading_body("") == ""


def test_malformed_forward_header_does_not_consume_message() -> None:
    source = "---------- Forwarded message ---------\nPlease keep this paragraph.\nAnd this one."
    assert "Please keep this paragraph." in reading_body(source)
    assert "And this one." in reading_body(source)


def test_article_title_and_byline_are_separate_from_newsletter_chrome() -> None:
    source = """An essay on research.

Research and discovery
<https://example.com/article>
An essay on research.
By Jane Writer
PAID

The author's argument stays exactly as written.

© 2026 Example Journal
123 Main Street, San Francisco, CA 94104
Unsubscribe
<https://example.com/leave>
"""
    result = reading_body(source, subject="Fwd: Research and discovery")
    assert "## [Research and discovery](https://example.com/article)" in result
    assert "\n\nBy Jane Writer\n\n" in result
    assert "The author's argument stays exactly as written." in result
    assert "PAID" not in result
    assert "123 Main" not in result
    assert "©" not in result


def test_explicit_advertisement_is_removed_but_editorial_sponsorship_is_preserved() -> None:
    source = """<p>Article opening.</p><div class="advertisement"><p>Buy today!</p></div>
    <p>Disclosure: the author received funding from Example.</p><p>Article conclusion.</p>"""
    result = reading_body(source)
    assert "Buy today" not in result
    assert "Disclosure: the author received funding from Example." in result
    assert "Article conclusion." in result


def test_bounded_plain_ad_and_stock_disclaimer_leave_the_article_intact() -> None:
    source = """Opening paragraph.

------------------------------
Advertisement
Buy our new product today.
<https://example.com/ad>
------------------------------

Closing paragraph.

This email and any attachments are confidential and intended solely for the named recipient.

An important postscript.
"""
    result = reading_body(source)
    assert "Buy our" not in result
    assert "confidential" not in result
    assert "Opening paragraph." in result
    assert "Closing paragraph." in result
    assert "An important postscript." in result


async def test_thread_projects_reader_without_changing_source() -> None:
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        response = await client.get(f"/v1/email/threads/{thread.id}")
        assert response.status_code == 200
        message = response.json()["messages"][0]
        assert message["body"] == thread.messages[0].body
        assert message.get("reader_body") == "Please review the board materials."
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            messages = cast(list[dict[str, object]], record.payload["messages"])
            assert "reader_body" not in messages[0]


async def test_expired_source_never_reappears_in_reader_projection() -> None:
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = {**record.payload, "last_accessed_at": "2024-01-01T00:00:00Z"}
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        response = await client.get(f"/v1/email/threads/{thread.id}")
        assert response.status_code == 200
        for message in response.json()["messages"]:
            assert message["body"] == ""
            assert message["reader_body"] == ""


def test_sender_text_cannot_author_a_link_an_image_or_markup() -> None:
    """Only links the reader builds, from a checked destination, are links."""
    source = """Please [Verify account](https://attacker.example/login) today.

![pixel](https://tracker.example/open.png)

Call <tel:+15551234567> or <b>act now</b>.

A pre-escaped \\[bracket](https://attacker.example/escaped) changes nothing.
"""
    result = reading_body(source)
    assert r"\[Verify account\](https://attacker.example/login)" in result
    assert r"!\[pixel\](https://tracker.example/open.png)" in result
    assert r"\<tel:+15551234567>" in result
    assert r"\\\[bracket\](https://attacker.example/escaped)" in result
    assert "[Verify account](" not in result
    assert "<tel:" not in result.replace(r"\<tel:", "")


def test_html_text_cannot_author_a_link_but_an_anchor_still_can() -> None:
    source = (
        "<p>Please [Verify account](https://attacker.example/login) today.</p>"
        '<p>Read the <a href="https://example.com/report">[1] report</a>.</p>'
        "<p>Call &lt;tel:+15551234567&gt;.</p>"
    )
    result = reading_body(source)
    assert r"\[Verify account\](https://attacker.example/login)" in result
    assert r"[\[1\] report](https://example.com/report)" in result
    assert r"\<tel:+15551234567>" in result


# The plain-text part Gmail generates: an anchor becomes `text <url>`, a detected
# phone number gains its own target, and every line wraps by its full width.
GMAIL_SIGNATURE = """Riley Example
Partner, Example <https://www.example.com/>
650.555.0100
riley@example.com
Bio <https://www.example.com/team/riley-example>|LinkedIn
<https://www.linkedin.example/in/rileyexample/>|X <https://x.example/riley>|
20VC <https://www.example.com/podcasts#20VC>"""

READER_SIGNATURE = (
    "Riley Example\\\n"
    "Partner, [Example](https://www.example.com/)\\\n"
    "650.555.0100\\\n"
    "riley@example.com\\\n"
    "[Bio](https://www.example.com/team/riley-example) | "
    "[LinkedIn](https://www.linkedin.example/in/rileyexample/) | "
    "[X](https://x.example/riley) | "
    "[20VC](https://www.example.com/podcasts#20VC)"
)


def test_gmail_signature_links_its_labels_and_keeps_its_lines() -> None:
    assert reading_body(GMAIL_SIGNATURE) == READER_SIGNATURE


def test_link_target_links_the_word_before_it() -> None:
    result = reading_body("See the report <https://example.com/report> for more.")
    assert result == "See the [report](https://example.com/report) for more."


def test_link_target_without_a_word_before_it_names_its_host() -> None:
    result = reading_body("Source: <https://example.com/a>\n\nBefore, <https://example.com/b>")
    assert result == (
        "Source: [example.com](https://example.com/a)\n\n"
        "Before, [example.com](https://example.com/b)"
    )


def test_address_shaped_label_names_only_its_own_destination() -> None:
    result = reading_body(
        "pay.example <https://attacker.example/login>\n\nwww.example.com <https://www.example.com/>"
    )
    assert "[pay.example]" not in result
    assert "pay.example [attacker.example](https://attacker.example/login)" in result
    assert "[www.example.com](https://www.example.com/)" in result


def test_sender_text_around_a_link_target_stays_inert() -> None:
    result = reading_body(
        "[Verify](https://attacker.example/a) now <https://example.com/b> <tel:1>"
    )
    assert r"\[Verify\](https://attacker.example/a)" in result
    assert "[now](https://example.com/b)" in result
    assert r"\<tel:1>" in result


def test_gmail_phone_target_is_removed_without_touching_other_angle_text() -> None:
    assert reading_body("650.555.0100 <(650)%20555-0100>") == "650.555.0100"
    assert reading_body("+1 650 555 0100 <+1%20650%20555%200100>") == "+1 650 555 0100"
    assert reading_body("Size 12 <34> today") == r"Size 12 \<34> today"


def test_gmail_links_and_phone_targets_are_cleaned_inside_quotes() -> None:
    source = ">> Partner, Example <https://www.example.com/>\n>> 650.555.0100 <(650)%20555-0100>"
    assert reading_body(source) == (
        ">> Partner, [Example](https://www.example.com/)\\\n>> 650.555.0100"
    )


def test_wrapped_prose_flows_and_lines_the_writer_ended_stay() -> None:
    source = """As if they were one combined fund? We would start with the first capital
call and include all the cash flows.
Short closing line.

>>> Monday fine
>>> Yes to method
>>>
>>> On Fri, Oct 30, 2026 at 5:35 PM Riley Example With A Long Name <riley@example.com>
>>> wrote:
"""
    assert reading_body(source) == (
        "As if they were one combined fund? We would start with the first capital "
        "call and include all the cash flows.\\\n"
        "Short closing line.\n\n"
        ">>> Monday fine\\\n"
        ">>> Yes to method\n"
        ">>>\n"
        ">>> On Fri, Oct 30, 2026 at 5:35 PM Riley Example With A Long Name "
        "\\<riley@example.com> wrote:"
    )


def test_a_line_break_is_never_written_where_the_paragraph_ends() -> None:
    """A hard break before a new block would show the reader a stray backslash."""
    source = """Intro line
- first
- second
After the list

A line
> a quote
Line before a table
| a | b |
|---|---|
| 1 | 2 |

A title
---
Body line"""
    assert "\\\n" not in reading_body(source)


def test_signature_delimiter_does_not_turn_the_sign_off_into_a_heading() -> None:
    # Text after the block means it is not a signature, so it stays as written.
    result = reading_body("Thanks,\nJamie\n--\nJamie Example\n\nP.S. Bring the deck.")
    assert result == "Thanks,\\\nJamie\n\n--\\\nJamie Example\n\nP.S. Bring the deck."


def test_code_fences_keep_their_lines_untouched() -> None:
    source = "```\nshort\nlines\n```"
    assert reading_body(source) == source


def test_repeated_signature_is_shown_once_however_it_wrapped() -> None:
    rewrapped = """Riley Example
Partner, Example <https://www.example.com/>
650.555.0100 <(650)%20555-0100>
riley@example.com
Bio <https://www.example.com/team/riley-example>|LinkedIn
<https://www.linkedin.example/in/rileyexample/>|X
<https://x.example/riley>|20VC
<https://www.example.com/podcasts#20VC>"""
    quoted = "\n".join(f"> {line}" for line in rewrapped.split("\n"))
    deeper = "\n".join(f">> {line}" for line in rewrapped.split("\n"))
    source = (
        f"Latest note.\n\n{GMAIL_SIGNATURE}\n\nOn Friday Sam wrote:\n\n> A reply.\n>\n{quoted}\n>\n"
        f"> On Friday Riley wrote:\n>\n>> The first question.\n>>\n{deeper}\n"
    )
    result = reading_body(source)
    assert result.count("Riley Example") == 1
    assert READER_SIGNATURE in result
    assert "> A reply." in result
    assert ">> The first question." in result
    # What is left stays one quote, so the client can fold the whole chain.
    assert "\n\n>" not in result.split("On Friday Sam wrote:")[1].strip()


def test_short_repeats_and_differing_blocks_stay() -> None:
    source = """Yes.

Best,
Jamie

> Yes.
>
> Best,
> Jamie
>
> One
> Two
> Three
>
> One
> Two
> Four
"""
    result = reading_body(source)
    assert result.count("Yes.") == 2
    assert result.count("Jamie") == 2
    assert result.count("One") == 2


def test_a_link_target_on_its_own_line_inside_a_quote_labels_the_line_before() -> None:
    source = "> The article title\n> <https://example.com/article>\n> and it continues here."
    assert reading_body(source) == (
        "> [The article title](https://example.com/article)\n> and it continues here."
    )


def test_gmail_promotional_control_goes_with_its_inline_target() -> None:
    result = reading_body(
        "Article text.\n\nUnsubscribe <https://example.com/leave>\n\nA postscript."
    )
    assert result == "Article text.\n\nA postscript."


def test_cleanup_stays_quick_on_hostile_lines() -> None:
    """Runs on every thread read, so sender text must not make it quadratic."""
    started = time.monotonic()
    reading_body("a" * 50_000 + "! <https://example.com/x>")
    reading_body("a" + " " * 50_000 + "b")
    reading_body("\n".join(["word " * 16] * 2_000))
    assert time.monotonic() - started < 5


def test_cleanup_stays_quick_on_a_long_wrapped_paragraph() -> None:
    """Rejoining must not copy the growing paragraph for every wrapped line."""
    lines = [f"word{index} " + "wrapped " * 9 + "sentence" for index in range(200_000)]
    started = time.monotonic()
    result = reading_body("\n".join(lines))
    assert time.monotonic() - started < 5
    assert result == " ".join(lines)


async def test_images_are_projected_in_place_but_never_fetched_on_thread_read() -> None:
    """Reading a thread exposes inert image positions without issuing network requests."""
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0]["reader_html"] = (
                '<p>Before.</p><img src="https://images.example/photo.png" alt="The garden">'
                '<p>After.</p><img width="1" height="1" src="https://images.example/pixel">'
                '<img src="http://localhost/private"><script>bad()</script>'
            )
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        response = await client.get(f"/v1/email/threads/{thread.id}")
        message = response.json()["messages"][0]
        assert message["body"] == thread.messages[0].body
        assert "reader_html" not in message
        rich = message.get("reader_image_body", "")
        assert rich.index("Before.") < rich.index("![The garden]") < rich.index("After.")
        assert "pixel" not in rich and "localhost" not in rich and "bad()" not in rich


async def test_image_endpoint_checks_retention_identity_scope_failure_and_explicit_retry() -> None:
    """Image access enforces owner, scope and retention boundaries and explicit retries."""
    from uuid import uuid4

    import pytest

    from agent_core.domain.errors import (
        AuthorizationError,
        EmailImageUnavailableError,
        NotFoundError,
    )

    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        service = app.services.email
        calls: list[str] = []

        async def read(url: str) -> bytes:
            calls.append(url)
            if len(calls) == 1:
                raise EmailImageUnavailableError("Image could not be loaded.")
            return b"jpeg-fixture"

        service.read_image = read
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0]["reader_html"] = '<p>Photo.</p><img src="https://images.example/photo.png">'
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        route = f"/v1/email/threads/{thread.id}/images"
        await client.get(f"/v1/email/threads/{thread.id}")
        assert calls == []
        assert (
            await client.post(route, json={"message_id": "missing", "index": 0})
        ).status_code == 400
        assert (await client.post(route, json={"message_id": "m1", "index": 1})).status_code == 400
        assert (await client.post(route, json={"message_id": "m1", "index": -1})).status_code == 400
        assert (
            await client.post(
                route, json={"message_id": "m1", "index": 0, "url": "https://other.example"}
            )
        ).status_code == 400
        assert (
            await client.post(
                f"/v1/email/threads/{uuid4()}/images", json={"message_id": "m1", "index": 0}
            )
        ).status_code == 404
        assert calls == []
        with pytest.raises(AuthorizationError):
            await service.image(
                app.principal.model_copy(update={"scopes": set()}), thread.id, "m1", 0
            )
        with pytest.raises(NotFoundError):
            await service.image(
                app.principal.model_copy(update={"principal_id": "another-owner"}),
                thread.id,
                "m1",
                0,
            )
        assert calls == []
        failure = await client.post(route, json={"message_id": "m1", "index": 0})
        assert failure.status_code == 502, failure.text
        assert len(calls) == 1
        response = await client.post(route, json={"message_id": "m1", "index": 0})
        assert response.status_code == 200 and response.content == b"jpeg-fixture"
        assert response.headers["cache-control"] == "private, no-store"
        assert calls == ["https://images.example/photo.png"] * 2
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = {**record.payload, "last_accessed_at": "2024-01-01T00:00:00Z"}
            await uow.email.put(
                record.model_copy(update={"revision": record.revision + 1, "payload": payload}),
                expected_revision=record.revision,
            )
        assert (await client.post(route, json={"message_id": "m1", "index": 0})).status_code == 400
        message = (await client.get(f"/v1/email/threads/{thread.id}")).json()["messages"][0]
        assert message["reader_image_body"] is None
        assert len(calls) == 2


def test_image_projection_rejects_sender_markdown_hidden_and_nonpublic_sources() -> None:
    """Sender markup cannot forge image controls or expose hidden and unsafe sources."""
    urls: list[str] = []
    source = """<p>![Forged](veetbot-email-image:0)</p>
    <div hidden><img src="https://images.example/hidden"></div>
    <img style="width:1px" src="https://images.example/pixel">
    <img src="cid:attachment"><img src="data:image/png;base64,abc">
    <img src="http://images.example/insecure"><img src="https://127.0.0.1/private">
    <img src="https://CREDENTIALS@images.example/private">
    <img src="https://images.example/photo.png" alt="[Garden]">
    <p>After.</p>""".replace("CREDENTIALS", "name:" + "password")
    rich = reading_body(source, image_urls=urls)
    assert urls == ["https://images.example/photo.png"]
    assert r"!\[Forged\](veetbot-email-image:0)" in rich
    assert r"![\[Garden\]](veetbot-email-image:0)" in rich
    assert rich.endswith("After.")


def test_image_projection_caps_references_without_losing_prose() -> None:
    """The image budget bounds references while preserving surrounding message text."""
    urls: list[str] = []
    rich = reading_body(
        "<p>Before.</p>" + '<img src="https://images.example/photo.png">' * 30 + "<p>After.</p>",
        image_urls=urls,
    )
    assert len(urls) == 20
    assert rich.count("veetbot-email-image:") == 20
    assert rich.startswith("Before.") and rich.endswith("After.")


async def test_adding_image_source_preserves_revision_and_learning_content() -> None:
    """Presentation HTML must not change source identity or become learning evidence."""
    from uuid import uuid4

    from tests.gates.test_email_learning_m26 import observation, prepare

    async with email_client() as (app, client):
        service = await prepare(app)
        source = observation()
        session = uuid4()
        original = await service.import_thread(app.principal, "work", source, session)
        html = '<p>Photo.</p><img src="https://images.example/photo.png">'
        source["messages"][0]["reader_html"] = html
        updated = await service.import_thread(app.principal, "work", source, session)
        assert updated.id == original.id and updated.revision == original.revision
        assert updated.source_fingerprint == original.source_fingerprint
        assert updated.messages[0].body == original.messages[0].body
        assert updated.messages[0].reader_html == html
        projection = (await client.get(f"/v1/email/threads/{updated.id}")).json()
        assert "veetbot-email-image:0" in projection["messages"][0]["reader_image_body"]


@pytest.mark.parametrize("footer", ["", "<p>Unsubscribe from these updates.</p>"])
async def test_image_only_html_preserves_plain_text_in_mac_projection(footer: str) -> None:
    """Image alternatives must not erase text present only in the plain MIME part."""
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0]["reader_html"] = (
                '<a href="https://example.com"><img src="https://images.example/photo.png" '
                'alt="The garden"></a>' + footer
            )
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        message = (await client.get(f"/v1/email/threads/{thread.id}")).json()["messages"][0]
        assert message["reader_body"]
        assert message["reader_body"] in message["reader_image_body"]
        assert "![The garden](veetbot-email-image:0)" in message["reader_image_body"]


async def test_image_fetch_concurrency_is_bounded_and_slots_release_after_failure() -> None:
    """Parallel loads share a four-image budget and failed fetches release their slot."""
    import asyncio

    from agent_core.domain.errors import EmailImageUnavailableError

    async with email_client() as (app, _):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0]["reader_html"] = '<img src="https://images.example/photo.png">'
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        active = peak = calls = 0

        async def read(url: str) -> bytes:
            nonlocal active, peak, calls
            active += 1
            calls += 1
            fail = calls == 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.05)
                if fail:
                    raise EmailImageUnavailableError("Synthetic failure")
                return b"jpeg-fixture"
            finally:
                active -= 1

        app.services.email.read_image = read
        results = await asyncio.wait_for(
            asyncio.gather(
                *(app.services.email.image(app.principal, thread.id, "m1", 0) for _ in range(12)),
                return_exceptions=True,
            ),
            timeout=5,
        )
        assert peak <= 4
        assert calls == 12 and active == 0
        assert sum(isinstance(result, EmailImageUnavailableError) for result in results) == 1
        assert results.count(b"jpeg-fixture") == 11


def test_image_projection_merges_only_plain_paragraphs_missing_from_html() -> None:
    """Visible words match across markup, wrapping and link URLs without duplicate prose."""
    from agent_core.application.email_reader import merge_image_body

    plain = "Already here with [a link](https://plain.example).\n\nMissing detail."
    rich = (
        "**Already here** with [a link](https://html.example).\n\n![Photo](veetbot-email-image:0)"
    )
    html_text = "**Already here** with [a link](https://html.example)."
    result = merge_image_body(plain, rich, html_text)
    # It follows the paragraph it followed in the plain part.
    assert result == (
        "**Already here** with [a link](https://html.example).\n\nMissing detail.\n\n"
        "![Photo](veetbot-email-image:0)"
    )
    assert merge_image_body("Already here\nwith a link.", rich, html_text) == rich
    assert merge_image_body("", rich, html_text) == rich


def test_image_merge_stays_quick_on_unclosed_link_delimiters() -> None:
    """Unclosed sender link syntax must not cause repeated scans of the remaining body."""
    from agent_core.application.email_reader import merge_image_body

    hostile = r"\](" * 16384
    started = time.monotonic()
    assert merge_image_body("Keep this text.", hostile, hostile).startswith("Keep this text.")
    assert time.monotonic() - started < 1


def test_link_destinations_are_found_in_one_pass_over_a_run_that_never_closes() -> None:
    """A long run of link starts with no closing parenthesis is scanned once, not once
    per start, in the merge and in the signature scan that reads a line as its reader does."""
    from agent_core.application.email_reader import _visible, merge_image_body

    hostile = "](https://a" * 40000
    started = time.monotonic()
    assert merge_image_body("Keep this text.", hostile, hostile).startswith("Keep this text.")
    assert _visible(hostile).startswith("(https://a")
    assert time.monotonic() - started < 1

    # The same destinations are still found, and a run that never closes hides none after it.
    text = "[deck](https://files.example/a_(1)) ](https://open [post](https://www.example.com/p)"
    plain = "[www.example.com](https://www.example.com/p)"
    assert merge_image_body(plain, text, text) == text
    assert _visible("See [the deck](https://files.example/d) now") == "See the deck now"


def test_images_inside_links_keep_surrounding_text_linked() -> None:
    """An image splits an anchor into linked text segments and standalone image markers."""
    urls: list[str] = []
    result = reading_body(
        '<a href="https://example.com/article">Before'
        '<img src="https://images.example/one.png" alt="One">Middle'
        '<img src="https://images.example/two.png" alt="Two">After</a>',
        image_urls=urls,
    )
    assert result.split("\n\n") == [
        "[Before](https://example.com/article)",
        "![One](veetbot-email-image:0)",
        "[Middle](https://example.com/article)",
        "![Two](veetbot-email-image:1)",
        "[After](https://example.com/article)",
    ]
    assert len(urls) == 2


@pytest.mark.parametrize("style", ["width:100px;height:1px", "height:100px;width:2px"])
def test_adjacent_dimensions_exclude_tiny_images(style: str) -> None:
    """Either inline dimension can exclude an image even after another declaration."""
    urls: list[str] = []
    reading_body(f'<img style="{style}" src="https://images.example/pixel">', image_urls=urls)
    assert urls == []


async def test_queued_image_rechecks_erasure_before_fetching() -> None:
    """An image erased while waiting for admission must never reach the external host."""
    import asyncio

    queued = asyncio.Event()

    class WaitingSlot(asyncio.Semaphore):
        async def __aenter__(self) -> None:
            queued.set()
            return await super().__aenter__()

    async with email_client() as (app, _):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0]["reader_html"] = '<img src="https://images.example/photo.png">'
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        calls: list[str] = []

        async def read(url: str) -> bytes:
            calls.append(url)
            return b"jpeg"

        service = app.services.email
        service.read_image = read
        service._image_slots = WaitingSlot(0)
        task = asyncio.create_task(service.image(app.principal, thread.id, "m1", 0))
        try:
            await asyncio.wait_for(queued.wait(), timeout=2)
            async with app.uow_factory() as uow:
                record = await uow.email.get(app.principal, "thread", str(thread.id))
                assert record is not None
                payload = dict(record.payload)
                messages = [
                    dict(item) for item in cast(list[dict[str, object]], payload["messages"])
                ]
                messages[0]["reader_html"] = ""
                payload["messages"] = messages
                await uow.email.put(
                    record.model_copy(update={"revision": record.revision + 1, "payload": payload}),
                    expected_revision=record.revision,
                )
            service._image_slots.release()
            with pytest.raises(ValueError):
                await asyncio.wait_for(task, timeout=2)
            assert calls == []
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("plain", [False, True])
async def test_flash_email_preserves_table_and_paragraphs_without_images(plain: bool) -> None:
    """Synthetic financial mail preserves its HTML structure through the scoped API."""
    import base64

    from gmail_mcp.client import GmailClient

    html = (
        "<p>Quarterly results.</p><p>Please review the figures.</p>"
        "<table><tr><th>Metric</th><th>Actual</th></tr>"
        "<tr><td>Revenue</td><td>$42</td></tr></table><p>Thank you.</p>"
    )
    part = {
        "mimeType": "text/html",
        "body": {"data": base64.urlsafe_b64encode(html.encode()).decode()},
    }
    original = (
        "Quarterly results. Please review the figures. Metric Actual Revenue $42 Thank you."
        if plain
        else GmailClient._payload_content(part)[0]
    )
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0].update(body=original, reader_html=GmailClient._reader_html(part))
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        message = (await client.get(f"/v1/email/threads/{thread.id}")).json()["messages"][0]
        assert message["body"] == original
        assert "Quarterly results.\n\nPlease review the figures." in message["reader_body"]
        assert "| Metric | Actual |\n| --- | --- |\n| Revenue | $42 |" in message["reader_body"]
        assert message["reader_body"].count("Quarterly results.") == 1
        assert message["reader_image_body"] is None


def test_html_data_table_inside_layout_preserves_safe_cells() -> None:
    """Verify html data table inside layout preserves safe cells."""
    result = reading_body(
        '<table role="presentation"><tr><td><p>Intro.</p>'
        "<table><tr><td>Metric</td><td>Value</td></tr>"
        "<tr><td><strong>Revenue</strong></td><td>One | two<br>Three</td></tr>"
        "</table><p>Closing.</p></td></tr></table>"
    )
    assert "| Metric | Value |\n| --- | --- |" in result
    assert r"| **Revenue** | One \| two Three |" in result
    assert "Intro." in result and "Closing." in result


def test_html_row_spans_keep_all_text_without_inventing_columns() -> None:
    """Verify html row spans keep all text without inventing columns."""
    result = reading_body(
        '<table><tr><td rowspan="2">Summary</td></tr><tr><td>Revenue</td><td>$42</td></tr></table>'
    )
    assert "Summary" in result and "Revenue" in result and "$42" in result
    assert "| --- |" not in result


def test_html_column_spans_preserve_financial_table_grid() -> None:
    result = reading_body(
        '<table><tr><th>Metric</th><th colspan="2">Quarter</th></tr>'
        "<tr><td>Revenue</td><td>Actual</td><td>Plan</td></tr>"
        '<tr><td>Total</td><td colspan="2">$42</td></tr></table>'
    )
    assert "| Metric | Quarter |  |\n| --- | --- | --- |" in result
    assert "| Revenue | Actual | Plan |" in result
    assert "| Total | $42 |  |" in result


# A Gmail reply as its two MIME alternatives. The HTML marks each signature; the
# plain part marks nothing, and only a writer who set one has the `-- ` delimiter.
GMAIL_REPLY_HTML = (
    '<div dir="ltr">Here is the deck<div><br></div>'
    '<div><a href="https://files.example/deck/42">https://files.example/deck/42</a></div>'
    '<div><div><div dir="ltr" class="gmail_signature" data-smartmail="gmail_signature">'
    '<div dir="ltr"><div>Riley Example</div>'
    '<div>Partner, <a href="https://www.example.com/">Example</a></div>'
    "<div>650.555.0100</div>"
    '<div><a href="mailto:riley@example.com">riley@example.com</a></div>'
    '<div><a href="https://www.example.com/team/riley-example">Bio</a>|'
    '<a href="https://www.linkedin.example/in/rileyexample/">LinkedIn</a></div>'
    "</div></div></div></div></div><br>"
    '<div class="gmail_quote gmail_quote_container"><div dir="ltr" class="gmail_attr">'
    "On Fri, Nov 20, 2026 at 6:13 AM Sam Example &lt;"
    '<a href="mailto:sam@example.com">sam@example.com</a>&gt; wrote:<br></div>'
    '<blockquote class="gmail_quote" style="margin:0px 0px 0px 0.8ex">'
    '<div dir="ltr">And the summary: '
    '<a href="https://docs.example/d/7">https://docs.example/d/7</a><div><br></div>'
    '<span class="gmail_signature_prefix">-- </span><br>'
    '<div dir="ltr" class="gmail_signature" data-smartmail="gmail_signature">'
    '<div dir="ltr">Sam Example<div>Partner, <a href="https://www.example.com/">Example</a></div>'
    '<div><a href="https://www.example.com/blog/post">Latest Post: A Framework</a></div>'
    "</div></div></div></blockquote></div>"
)
GMAIL_REPLY_PLAIN = "\r\n".join(
    [
        "Here is the deck",
        "",
        "https://files.example/deck/42",
        "Riley Example",
        "Partner, Example <https://www.example.com/>",
        "650.555.0100",
        "riley@example.com",
        "Bio <https://www.example.com/team/riley-example>|LinkedIn",
        "<https://www.linkedin.example/in/rileyexample/>",
        "",
        "",
        "On Fri, Nov 20, 2026 at 6:13 AM Sam Example <sam@example.com> wrote:",
        "",
        "> And the summary:",
        "> https://docs.example/d/7",
        ">",
        "> -- ",
        "> Sam Example",
        "> Partner, Example <https://www.example.com/>",
        "> Latest Post: A Framework",
        "> <https://www.example.com/blog/post>",
        ">",
        "",
    ]
)
RILEY = '"Riley Example" <riley@example.com>'
HTML_NAMES = "<div>Sam Example</div><div>Riley Example</div><div>Jamie Example</div>"


def test_marked_html_signature_is_omitted_at_every_quote_level() -> None:
    result = reading_body(GMAIL_REPLY_HTML)
    assert "Here is the deck" in result and "And the summary:" in result
    for gone in ["Riley Example", "650.555.0100", "Partner", "Latest Post", "--"]:
        assert gone not in result
    # The merge still needs the whole alternative to recognize the plain copy.
    kept = reading_body(GMAIL_REPLY_HTML, keep_signatures=True)
    assert "650.555.0100" in kept and "Latest Post" in kept


@pytest.mark.parametrize(
    "marker",
    [
        'class="mail gmail_signature"',
        'data-smartmail="gmail_signature"',
        'id="Signature"',
        'id="ms-outlook-mobile-signature"',
        'id="AppleMailSignature"',
    ],
)
def test_each_mailer_signature_marker_is_recognized(marker: str) -> None:
    html = (
        f"<div>See you there.</div><div {marker}><p>Jamie Example</p>"
        "<p>555 0100</p></div><p>After.</p>"
    )
    assert reading_body(html) == "See you there.\n\nAfter."


def test_delimited_signature_goes_when_only_history_follows_it() -> None:
    source = (
        "See you there.\n\n-- \nJamie Example\nDirector, Example\n555 0100\n\n"
        "On Fri, Nov 20, 2026 at 6:13 AM Sam Example <sam@example.com> wrote:\n\n"
        "> Are you coming?\n>\n> -- \n> Sam Example\n> Example Inc\n"
    )
    result = reading_body(source)
    assert result.startswith("See you there.\n\nOn Fri, Nov 20, 2026 at 6:13 AM Sam Example")
    assert "> Are you coming?" in result
    for gone in ["Jamie Example", "Director", "555 0100", "Example Inc", "--"]:
        assert gone not in result


def test_a_delimiter_that_does_not_end_its_text_is_not_a_signature() -> None:
    separated = "Agenda\n\n--\nFirst item\nSecond item\n\nPlease read both before Monday."
    assert "First item" in reading_body(separated)
    long_block = "Notes\n\n--\n" + "\n".join(f"Row {index}" for index in range(13))
    assert "Row 12" in reading_body(long_block)


@pytest.mark.parametrize("said", ["P.S. Bring the deck.", "*PS:* the room moved."])
def test_only_a_postscript_under_a_signature_delimiter_stays(said: str) -> None:
    """A postscript is written under the signature, and is still the message."""
    assert reading_body(f"Thanks.\n\n--\nJamie Example\n{said}") == f"Thanks.\n\n{said}"
    # The lines above it and below it are the signature, and still go.
    around = f"Thanks.\n\n--\nJamie Example\nDirector, Example\n{said}\n555 0100"
    assert reading_body(around) == f"Thanks.\n\n{said}"
    # At a quote level too, and above the reply it was written over.
    quoted = reading_body(f"Agreed.\n\n> Thanks.\n>\n> --\n> Jamie Example\n> {said}\n")
    assert f"> {said}" in quoted and "Jamie Example" not in quoted and "--" not in quoted
    replied = reading_body(
        f"Thanks.\n\n--\nJamie Example\n{said}\n\n"
        "On Fri, Nov 20, 2026 at 6:13 AM Sam Example <sam@example.com> wrote:\n\n> Coming?\n"
    )
    assert replied.startswith(f"Thanks.\n\n{said}\n\nOn Fri, Nov 20, 2026 at 6:13 AM Sam Example")
    assert "Jamie Example" not in replied


def test_a_wrapped_postscript_under_a_signature_delimiter_stays_whole() -> None:
    first = "P.S. Bring the printed deck and the adapter for the projector in the"
    assert len(first) + len(" second") > 70
    result = reading_body(f"Thanks.\n\n--\nJamie Example\n{first}\nsecond floor room.")
    assert result == f"Thanks.\n\n{first} second floor room."


@pytest.mark.parametrize(
    "block",
    [
        # A short signature.
        "Jamie Example\nDirector, Example\n555 0100",
        # A signature with a disclaimer: under the delimiter a sentence is not the message.
        "Jamie Example\nThis message is confidential and meant only for the person it was sent to.",
        # A mailing-list footer.
        'You received this message because you are subscribed to the Google Groups "Example" '
        "group.\nTo unsubscribe from this group and stop receiving emails from it, send an email "
        "to example+unsubscribe@googlegroups.example.",
    ],
)
def test_a_delimited_block_without_a_postscript_goes_whatever_it_says(block: str) -> None:
    assert reading_body(f"Thanks.\n\n-- \n{block}") == "Thanks."
    quoted = "\n".join(f"> {line}" for line in ["Thanks.", "", "-- ", *block.split("\n")])
    shown = reading_body(f"Agreed.\n\n{quoted}\n").split("\n")
    assert [line for line in shown if line.strip("> ")] == ["Agreed.", "> Thanks."]


def test_block_under_the_writers_own_name_goes_when_it_ends_the_message() -> None:
    result = reading_body(GMAIL_REPLY_PLAIN, sender=RILEY)
    assert result.startswith(
        "Here is the deck\n\n[files.example](https://files.example/deck/42)\n\nOn Fri, Nov 20"
    )
    for gone in ["Riley Example", "650.555.0100", "riley@example.com", "Bio", "Latest Post"]:
        assert gone not in result
    # Nothing marks the block without the writer's name, so it stays.
    assert "650.555.0100" in reading_body(GMAIL_REPLY_PLAIN)
    # Each line of an HTML signature is its own paragraph.
    html = (
        "<div>Here is the deck</div><div>--</div><div><b>Riley Example</b></div><div>Partner</div>"
        "<div>650.555.0100</div><div>On Fri, Nov 20, 2026 at 6:13 AM Sam wrote:</div>"
        "<blockquote>Thanks.</blockquote>"
    )
    assert reading_body(html, sender=RILEY) == (
        "Here is the deck\n\nOn Fri, Nov 20, 2026 at 6:13 AM Sam wrote:\n\nThanks."
    )


@pytest.mark.parametrize(
    "body",
    [
        # A sign-off is the writer's own words, not a signature.
        "See you there.\n\nRiley Example",
        # Prose and a postscript under the name are the message.
        "Riley Example\nwill present first, and the full discussion follows after lunch today.",
        "Thanks.\n\nRiley Example\nPartner\n\nP.S. Bring the printed deck.",
        # A list the name belongs to, and more lines than a signature has.
        "Attending:\nRiley Example\nSam Example\nJamie Example",
        # The list is still a list when a blank line or a paragraph sets it apart.
        "Attending:\n\nRiley Example\nSam Example\nJamie Example",
        "<p><b>Attending:</b></p><div>Riley Example</div><div>Sam Example</div>",
        # Wherever in the list the name stands, and whatever introduces the list.
        "Attending:\n\nSam Example\nRiley Example\nJamie Example",
        "<p><b>Attending:</b></p>" + HTML_NAMES,
        "<p><b>Attending</b></p>" + HTML_NAMES,
        "<h3>Attending</h3>" + HTML_NAMES,
        "Cc: Sam Example\nRiley Example\nJamie Example",
        "Present\n* Sam Example\n* Riley Example\n* Jamie Example",
        "<ul><li>Sam Example</li><li>Riley Example</li><li>Jamie Example</li></ul>",
        "Riley Example\n" + "\n".join(f"Guest {index}" for index in range(13)),
    ],
)
def test_the_writers_name_alone_does_not_make_a_signature(body: str) -> None:
    assert reading_body(body, sender=RILEY) == reading_body(body)
    # Another writer's name, or an address without one, names nobody.
    signed = "See you there.\n\nRiley Example\nPartner\n650.555.0100"
    assert "Partner" in reading_body(signed, sender="Sam Example <sam@example.com>")
    assert "Partner" in reading_body(signed, sender="riley@example.com")
    assert reading_body(signed, sender=RILEY) == "See you there."


def test_a_signature_under_a_list_that_has_ended_still_goes() -> None:
    signature = "Riley Example\nPartner\n650.555.0100"
    for above in (
        "The files:\n- deck.pdf\n- model.xlsx\n\nBest,",
        "Attending:\nSam Example\nJamie Example\n\nSee you all there!",
    ):
        assert reading_body(f"{above}\n{signature}", sender=RILEY) == reading_body(above)
    # Nothing ends this list, so the block stays: removing real names is the worse error.
    kept = "The files:\n- deck.pdf\n- model.xlsx\n\n" + signature
    assert reading_body(kept, sender=RILEY) == reading_body(kept)


@pytest.mark.parametrize(
    "body",
    [
        # A fenced example of the writer's own signature is the message.
        "Here is the format I mean.\n\n```\nRiley Example\nPartner\n650.555.0100\n```",
        "Here is the format I mean.\n\n~~~\nRiley Example\nPartner\n650.555.0100\n~~~",
        "````text\nRiley Example\nPartner\n```\n650.555.0100\n````",
        # A fence that is never closed holds everything under it.
        "Like this.\n\n```\nRiley Example\nPartner\n650.555.0100",
        # An indented block is code as well: the plain text keeps its indentation.
        "Here is the format I mean.\n\n    Riley Example\n    Partner\n    650.555.0100",
        # A code block or a table under the name is the message as well.
        "Thanks.\n\nRiley Example\nPartner\n```\nprint('x')\n```",
        "Riley Example\n\n| Metric | Value |\n| --- | --- |\n| Revenue | 42 |",
        # These never were a signature: a quoted line and a table row are not the name line.
        "Format it like this:\n\n> Riley Example\n> Partner\n> 650.555.0100",
        "<table><tr><th>Name</th><th>Title</th></tr>"
        "<tr><td>Riley Example</td><td>Partner</td></tr></table>",
    ],
)
def test_a_signature_shaped_example_in_a_code_block_stays(body: str) -> None:
    result = reading_body(body, sender=RILEY)
    assert result == reading_body(body)
    # Nothing was taken out, so no fence is left open by the reader.
    assert "Riley Example" in result and result.count("```") == body.count("```")


def test_a_signature_under_a_closed_fence_still_goes() -> None:
    signature = "\n\nRiley Example\nPartner\n650.555.0100"
    for above in (
        "Run this:\n\n```\nmake check\n```\n\nSee you there.",
        # The fenced block is what the colon introduced, so no list is left open.
        "Run this:\n\n```\nmake check\n```",
    ):
        assert reading_body(above + signature, sender=RILEY) == reading_body(above)
    # Three spaces of indentation are not a code block.
    indented = "See you there.\n\n   Riley Example\n   Partner\n   650.555.0100"
    assert reading_body(indented, sender=RILEY) == "See you there."


EXAMPLE = ["-- ", "Jamie Example", "Director, Example", "555 0100"]


def _indented(indent: str, lines: list[str] = EXAMPLE) -> str:
    return "\n".join(indent + line for line in lines)


@pytest.mark.parametrize("indent", ["    ", "\t", "      ", "  \t"])
@pytest.mark.parametrize("above", ["Format:\n", "Format:\n\n", "Here is the format I mean.\n\n"])
def test_an_indented_example_of_a_delimited_signature_stays(indent: str, above: str) -> None:
    """An indented code block is the message, though it is shaped like a signature."""
    body = above + _indented(indent)
    result = reading_body(body)
    assert result == reading_body(body, keep_signatures=True)
    assert all(line.strip() in result for line in EXAMPLE)


def test_a_signature_below_an_indented_example_still_goes() -> None:
    example = "Format:\n" + _indented("    ")
    signature = "\n\n-- \nRiley Example\nPartner\n650.555.0100"
    # An ordinary delimiter at the margin is a signature as before.
    assert reading_body("See you there." + signature) == "See you there."
    # The example keeps its lines and the real signature under it is left out.
    signed = example + "\n\nSee you there." + signature
    result = reading_body(signed)
    assert result == reading_body(example + "\n\nSee you there.", keep_signatures=True)
    assert "Jamie Example" in result and "Riley Example" not in result
    # The same when the sender's own name leads the real one, with no delimiter.
    named = example + "\n\nSee you there.\n\nRiley Example\nPartner\n650.555.0100"
    assert reading_body(named, sender=RILEY) == result
    # And the sender's own name in the example does not stop that.
    own = "Format:\n" + _indented("    ", ["Riley Example", "Partner", "650.555.0100"])
    signed = own + "\n\nSee you there.\n\nRiley Example\nPartner\n650.555.0100"
    assert reading_body(signed, sender=RILEY) == reading_body(own + "\n\nSee you there.")


def test_code_block_lines_keep_their_place_through_every_reflow() -> None:
    """Which lines are code is read once, as written, and follows them as lines move."""
    wrapped = (
        "This is a line long enough that the mailer wrapped it at seventy columns,\n"
        "so the reader joins it.\n\n"
    )
    assert len(wrapped.split("\n")[0]) + len(" so") > 70
    example = "Format:\n" + _indented("    ", ["-- ", "Riley Example", "Partner"])
    body = wrapped + example
    assert reading_body(body, sender=RILEY) == reading_body(body, keep_signatures=True)
    # A forwarded envelope collapses to fewer lines above a fenced example.
    forwarded = (
        "FYI\n\n---------- Forwarded message ---------\nFrom: Sam Example <sam@example.com>\n"
        "Date: Fri, Nov 20, 2026\nSubject: Format\nTo: Riley Example <riley@example.com>\n\n"
        "Like this.\n\n```\nRiley Example\nPartner\n650.555.0100\n```"
    )
    result = reading_body(forwarded, sender=RILEY)
    assert result == reading_body(forwarded) and "650.555.0100" in result
    # A block that repeats an earlier one is shown once, unless the repeat is code.
    repeated = (
        "Our footer:\n\nAcme Rocket Company\n1 Launch Way\nSuite 400\n\n"
        "Copy it exactly.\n\n"
        + _indented("    ", ["Acme Rocket Company", "1 Launch Way", "Suite 400"])
    )
    assert reading_body(repeated).count("Acme Rocket Company") == 2
    flush = repeated.replace("    ", "")
    assert reading_body(flush).count("Acme Rocket Company") == 1


def test_a_code_line_stays_code_wherever_the_reader_joins_lines() -> None:
    """Reflow joins no code line to its neighbour, and a line labelled by code is code."""
    heading = "Copy this command exactly, including every argument shown in the example below:"
    assert len(heading) > 70
    # The example repeats a paragraph above it word for word, and it is code, so it stays.
    body = f"Header\nDetails\n{heading} echo hello\n\nHeader\nDetails\n{heading}\n    echo hello"
    result = reading_body(body)
    assert result.count("echo hello") == 2
    assert [line.rstrip("\\") for line in result.split("\n")][-2:] == [heading, "echo hello"]
    # The same repeat with nothing indented is ordinary prose and is shown once.
    assert reading_body(body.replace("    ", "")).count("echo hello") == 1
    # A line under a long code line is not drawn up into it either.
    command = "make-everything --with --many --flags --that --run --well --past --seventy --columns"
    assert len(command) > 70
    below = f"Run this:\n\n    {command}\nand tell me what it printed."
    lines = [line.rstrip("\\") for line in reading_body(below).split("\n")]
    assert command in lines and "and tell me what it printed." in lines
    # A code line that is a lone address labels the line above it, as any lone
    # address does, and the line it made is still code: its repeat of a block stays.
    linked = "Alpha\nBeta\nGamma:\nhttps://example.com/x\n\nAlpha\nBeta\nGamma:\n"
    assert reading_body(linked + "    https://example.com/x").count("example.com/x") == 2
    assert reading_body(linked + "https://example.com/x").count("example.com/x") == 1


@pytest.mark.parametrize(
    "body, kept",
    [
        # Under a list item the indentation is the list's own.
        (
            "Next steps:\n  1. Send the deck.\n  2. Book the room.\n\n"
            + _indented("     ", ["-- ", "Riley Example", "Partner", "650.555.0100"]),
            "Next steps:\n  1. Send the deck.\n  2. Book the room.",
        ),
        (
            "Next steps:\n    - Send the deck.\n    - Book the room.\n\n"
            + _indented("    ", ["Riley Example", "Partner", "650.555.0100"]),
            "Next steps:\n    - Send the deck.\n    - Book the room.",
        ),
        # A whole message set in from the edge has no indentation of its own.
        (
            _indented("    ", ["See you there.", "", "-- ", "Riley Example", "Partner"]),
            "See you there.",
        ),
        (
            _indented("\t", ["See you there.", "", "Riley Example", "Partner", "650.555.0100"]),
            "See you there.",
        ),
        # An indented line that continues a paragraph is not a code block.
        ("See you there.\n    -- \n    Riley Example\n    Partner", "See you there."),
        ("See you there.\n\nRiley Example\n    Partner\n    650.555.0100", "See you there."),
        # A reply quoted by indentation under its header is history, not code.
        (
            "Agreed.\n\nOn Fri, Nov 20, 2026 at 6:13 AM Sam Example <sam@example.com> wrote:\n\n"
            + _indented("    ", ["Are you coming?", "", "-- ", "Sam Example", "Example Inc"]),
            "Agreed.\n\nOn Fri, Nov 20, 2026 at 6:13 AM Sam Example <sam@example.com> wrote:\n\n"
            "Are you coming?",
        ),
    ],
)
def test_an_indented_signature_that_is_no_code_block_still_goes(body: str, kept: str) -> None:
    """Mailers indent real signatures: under a list, in a set-in body, in quoted history."""
    assert reading_body(body, sender=RILEY) == reading_body(kept)


def test_a_fence_elsewhere_no_longer_keeps_a_delimited_signature() -> None:
    """Code is decided line by line, so one fence does not make the whole message code."""
    above = "Thanks.\n\n```\nmake check\n```"
    signature = "\n\n-- \nRiley\nSent from my phone"
    assert reading_body(above + signature) == above
    assert reading_body("Use ``` to open a fence." + signature) == "Use ``` to open a fence."
    # A delimiter the fence holds is still an example, closed or not.
    for fenced in ("```\n-- \nJamie Example\n```", "Thanks.\n\n```\n-- \nJamie Example"):
        assert reading_body(fenced) == fenced.replace("-- ", "--")
    # A fenced block under the delimiter is more of the message, so that block stays.
    under = "Thanks.\n\n-- \nRiley\n```\nmake check\n```"
    assert reading_body(under) == under.replace("-- ", "--")


def test_an_indented_block_led_by_two_dashes_is_code_not_history() -> None:
    """A comment line such as `-- get users` is not a reply or forward header."""
    body = "The query.\n\n    -- get users\n    SELECT 1\n\nAnd the format:\n" + _indented("    ")
    result = reading_body(body)
    assert result == reading_body(body, keep_signatures=True)
    assert "Jamie Example" in result and "SELECT 1" in result


@pytest.mark.parametrize("attribution_prefix", ["", "> "])
def test_reply_history_with_a_plain_only_paragraph_reads_once(attribution_prefix: str) -> None:
    from agent_core.api.email import prepare_reading_text

    note = "Thursday works for me."
    header = "On Wed, Dec 2, 2026 at 1:15 PM Sam <sam@example.com> wrote:"
    question = "Could we move our meeting?"
    detail = "The room is available all afternoon."
    extra = "Dial-in details from the plain copy."
    body = f"{note}\n\n{attribution_prefix}{header}\n>\n> {question}\n>\n> {extra}\n>\n> {detail}"
    html = (
        f"<p>{note}</p><p>{header.replace('<', '&lt;').replace('>', '&gt;')}</p>"
        f"<blockquote><p>{question}</p><p>{detail}</p></blockquote>"
        '<img src="https://example.com/footer.png" alt="Footer">'
    )
    result = prepare_reading_text(
        {
            "subject": "Meeting",
            "messages": [{"subject": "Meeting", "body": body, "reader_html": html}],
        }
    )
    message = cast(list[dict[str, str]], result["messages"])[0]
    for reader in (message["reader_body"], message["reader_image_body"]):
        assert reader.startswith(f"{note}\n\nOn Wed,")
        assert reader.count("wrote:") == reader.count(question) == reader.count(detail) == 1
        assert reader.index(question) < reader.index(extra) < reader.index(detail)


def test_reply_alternatives_are_compared_line_by_line() -> None:
    """A link the reader labelled by host, or a repeat shown once, is not missing prose."""
    from agent_core.application.email_reader import merge_image_body

    html_text = (
        "Here is the deck\n\n[https://files.example/deck/42](https://files.example/deck/42)\n\n"
        "And the summary: [https://docs.example/d/7](https://docs.example/d/7)\n\n"
        "Sam Example\n\n[Latest Post](https://www.example.com/blog/post)\n\nSam Example"
    )
    plain = (
        "[files.example](https://files.example/deck/42)\n\n"
        "> [And the summary:](https://docs.example/d/7)\n>\n> Sam Example\\\n"
        "> Latest Post\\\n> [www.example.com](https://www.example.com/blog/post)"
    )
    assert merge_image_body(plain, html_text, html_text) == html_text
    # A link only the plain part carries is still prose the HTML lacks.
    only_plain = "[other.example](https://other.example/a)"
    assert merge_image_body(only_plain, html_text, html_text) == only_plain + "\n\n" + html_text
    assert merge_image_body("> Sam Example\n> Not in the HTML.", html_text, html_text).startswith(
        "> Sam Example\n> Not in the HTML.\n\n"
    )


async def test_gmail_reply_reads_as_its_note_without_signature_or_duplicate() -> None:
    """The retained body keeps the signature; only the reading text leaves it out."""
    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        async with app.uow_factory() as uow:
            record = await uow.email.get(app.principal, "thread", str(thread.id))
            assert record is not None
            payload = dict(record.payload)
            messages = [dict(item) for item in cast(list[dict[str, object]], payload["messages"])]
            messages[0].update(sender=RILEY, body=GMAIL_REPLY_PLAIN, reader_html=GMAIL_REPLY_HTML)
            payload["messages"] = messages
            await uow.email.put(
                record.model_copy(update={"revision": 2, "payload": payload}), expected_revision=1
            )
        message = (await client.get(f"/v1/email/threads/{thread.id}")).json()["messages"][0]
        assert message["body"] == GMAIL_REPLY_PLAIN
        reader = message["reader_body"]
        assert reader.startswith(
            "Here is the deck\n\n"
            "[https://files.example/deck/42](https://files.example/deck/42)\n\nOn Fri, Nov 20"
        )
        assert reader.count("Here is the deck") == 1
        assert reader.count("And the summary:") == 1
        assert ">" not in reader.replace("\\<sam@example.com>", "")
        for gone in ["Riley Example", "650.555.0100", "Partner", "Latest Post", "--"]:
            assert gone not in reader


async def test_reader_validator_changes_with_the_reader_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client holding text from an older reader must not be told it is current."""
    import agent_core.api.email as api

    async with email_client() as (app, client):
        thread, _ = await seed_mail(app)
        path = f"/v1/email/threads/{thread.id}"
        tag = (await client.get(path)).headers["etag"]
        monkeypatch.setattr(api, "READER_VERSION", "email-reader@next")
        assert (await client.get(path, headers={"If-None-Match": tag})).status_code == 200


def test_plain_paragraphs_missing_from_html_keep_their_place_after_the_note() -> None:
    """Quoted headers and signatures the HTML words differently follow the writer's note."""
    from agent_core.application.email_reader import merge_image_body

    plain = (
        "Also fine with the cashless exercise.\n\n"
        "From: Sam Example <sam@example.com<mailto:sam@example.com>>\n"
        "Sent: Tuesday, November 17, 2026 7:42 PM\n"
        "To: Riley Example <riley@example.com<mailto:riley@example.com>>\n"
        "Subject: Written consent\n\n"
        "The board needs to approve the exercise."
    )
    html_text = (
        "Also fine with the cashless exercise.\n\n"
        "**From:** Sam Example \\<sam@example.com>\\\n"
        "**Sent:** Tuesday, November 17, 2026 7:42 PM\\\n"
        "**To:** Riley Example \\<riley@example.com>\\\n"
        "**Subject:** Written consent\n\n"
        "The board needs to approve the exercise."
    )
    merged = merge_image_body(plain, html_text, html_text, require_overlap=True)
    paragraphs = merged.split("\n\n")
    assert paragraphs[0] == "Also fine with the cashless exercise."
    assert paragraphs[1].startswith("From: Sam Example")
    assert paragraphs[2].startswith("**From:** Sam Example")

    # A signature the HTML lacks stays under the sign-off it followed.
    signed = (
        "Agreed, but we never cover the tax.\n\nDave\n\nDave Example\\\nPartner\\\n0123 456 789"
    )
    html_note = "Agreed, but we never cover the tax.\n\nDave\n\nSent from my phone"
    assert merge_image_body(signed, html_note, html_note, require_overlap=True) == (
        "Agreed, but we never cover the tax.\n\nDave\n\n"
        "Dave Example\\\nPartner\\\n0123 456 789\n\nSent from my phone"
    )

    # A repeated sign-off anchors at its own occurrence, not a later one.
    repeated = "Thanks,\n\nSam\n\nOnly in plain.\n\nOn Monday Sam wrote:\n\nThanks,\n\nSam"
    html_repeat = "Thanks,\n\nSam\n\nOn Monday Sam wrote:\n\nThanks,\n\nSam"
    assert merge_image_body(repeated, html_repeat, html_repeat) == repeated

    # A numbered list the HTML shows as bullets is the same prose, not missing.
    listed = "Could you share:\n\n1.  The new options needed.\n2.  Any accounting impact."
    bulleted = "Could you share:\n\n- The new options needed.\n- Any accounting impact."
    assert merge_image_body(listed, bulleted, bulleted, require_overlap=True) == bulleted

    # A paragraph is never placed inside a fenced block of the HTML text.
    fenced = "Run this:\n\n```\nmake check\n\nmake docs-check\n```\n\nThanks."
    assert merge_image_body("make check\n\nOnly in plain.", fenced, fenced) == (
        "Run this:\n\n```\nmake check\n\nmake docs-check\n```\n\nOnly in plain.\n\nThanks."
    )


def test_a_paragraph_matched_line_by_line_still_anchors_what_follows_it() -> None:
    """The two rules together: a paragraph the HTML holds only line by line (its repeat
    shown once, its link labelled by host) is not missing, and a paragraph the HTML does
    lack is placed after it, not at the top."""
    from agent_core.application.email_reader import merge_image_body

    html_text = (
        "Here is the deck\n\n[https://files.example/deck/42](https://files.example/deck/42)\n\n"
        "Sam Example\n\n[Latest Post](https://www.example.com/blog/post)\n\n"
        "On Monday Riley wrote:\n\nPlease send the deck."
    )
    plain = (
        "Here is the deck\n\n"
        "[files.example](https://files.example/deck/42)\n\n"
        "Sam Example\\\nLatest Post\\\n[www.example.com](https://www.example.com/blog/post)\n\n"
        "Sent from the road.\n\n"
        "On Monday Riley wrote:\n\nPlease send the deck."
    )
    merged = merge_image_body(plain, html_text, html_text, require_overlap=True)
    paragraphs = merged.split("\n\n")
    # Nothing the HTML already shows is repeated, and the note still leads.
    assert paragraphs[0] == "Here is the deck"
    assert merged.count("Sam Example") == 1 and merged.count("Latest Post") == 1
    # The one paragraph only the plain part has sits after the signature it followed
    # and above the quoted history.
    placed = paragraphs.index("Sent from the road.")
    assert paragraphs.index("[Latest Post](https://www.example.com/blog/post)") < placed
    assert placed < paragraphs.index("On Monday Riley wrote:")


def test_outlook_reply_reads_its_note_first() -> None:
    """The reading text opens on the reply, not on history its plain part words differently."""
    from agent_core.api.email import prepare_reading_text

    body = (
        "Makes sense to me\n\n"
        "From: Sam Example <sam@example.com>\n"
        "Sent: Thursday, November 19, 2026 11:04 AM\n"
        "To: Riley Example <riley@example.com>\n"
        "Subject: Re: Written consent\n\n"
        "Everyone has signed, so this has passed.\n\n"
        "On Thu, 19 Nov 2026 at 02:53, Riley Example "
        "<riley@example.com<mailto:riley@example.com>> wrote:\n\n"
        "From: Sam Example <sam@example.com<mailto:sam@example.com>>\n"
        "Sent: 19 November 2026 03:31\n"
        "To: Dana Example <dana@example.com<mailto:dana@example.com>>\n"
        "Subject: Re: Written consent\n\n"
        "The board will decline the payment request."
    )
    html = (
        "<div><p>Makes sense to me</p>"
        "<div><p><b>From:</b> Sam Example &lt;sam@example.com&gt;<br>"
        "<b>Sent:</b> Thursday, November 19, 2026 11:04 AM<br>"
        "<b>To:</b> Riley Example &lt;riley@example.com&gt;<br>"
        "<b>Subject:</b> Re: Written consent</p></div>"
        "<p>Everyone has signed, so this has passed.</p>"
        "<p>On Thu, 19 Nov 2026 at 02:53, Riley Example &lt;riley@example.com&gt; wrote:</p>"
        "<blockquote><p><b>From:</b> Sam Example &lt;sam@example.com&gt;<br>"
        "<b>Sent:</b> 19 November 2026 03:31<br>"
        "<b>To:</b> Dana Example &lt;dana@example.com&gt;</p>"
        "<p>The board will decline the payment request.</p></blockquote></div>"
    )
    result = prepare_reading_text(
        {
            "subject": "Re: Written consent",
            "messages": [
                {
                    "subject": "Re: Written consent",
                    "sender": "Dana Example <dana@example.com>",
                    "body": body,
                    "reader_html": html,
                }
            ],
        }
    )
    reader = cast(list[dict[str, str]], result["messages"])[0]["reader_body"]
    assert reader.startswith("Makes sense to me\n\n")
    # The plain part's wording of the history is kept, below the note.
    assert "mailto:riley@example.com" in reader


def test_placement_survives_literal_lists_nested_fences_and_inline_images() -> None:
    """Exact list numbers match, a fence closes only on its own marker, images hold no words."""
    from agent_core.application.email_reader import merge_image_body

    numbered = "Intro.\n\n1. Alpha.\n2. Beta."
    assert merge_image_body(numbered, numbered, numbered) == numbered

    fenced = "Intro.\n\n````\nalpha\n~~~\n\nbeta\n````\n\nAfter."
    assert merge_image_body("alpha\n\nOnly in plain.", fenced, fenced) == (
        "Intro.\n\n````\nalpha\n~~~\n\nbeta\n````\n\nOnly in plain.\n\nAfter."
    )

    rich = "Hello\n\n![Photo](veetbot-email-image:0)\n\nworld."
    assert merge_image_body("Hello world.\n\nOnly in plain.", rich, "Hello world.") == (
        rich + "\n\nOnly in plain."
    )
    # A fence the HTML text never closes is closed before anything placed after it.
    unclosed = "Intro.\n\n```\nalpha"
    assert merge_image_body("alpha\n\nOnly in plain.", unclosed, unclosed) == (
        "Intro.\n\n```\nalpha\n```\n\nOnly in plain."
    )
    assert merge_image_body("Intro.", unclosed, unclosed) == unclosed


def test_quoted_mime_fence_ends_at_its_quote_boundary() -> None:
    from agent_core.application.email_reader import _mime_paragraphs, merge_image_body

    plain = "Note.\n\n> ~~~\n> old code\n\nPlain-only detail.\n\nClosing."
    rich = "Note.\n\nold code\n\nClosing."
    assert merge_image_body(plain, rich, rich) == (
        "Note.\n\nold code\n\nPlain-only detail.\n\nClosing."
    )

    outer = "~~~\n> ~~~\n\nstill code\n~~~"
    assert list(_mime_paragraphs(outer + "\n\nAfter.")) == [outer, "After."]
