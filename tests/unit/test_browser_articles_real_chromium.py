"""Article evidence comes from bounded visible DOM reads, never site API data."""

import pytest
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from agent_core.domain.browser_extraction import BrowserExtractionField, BrowserExtractionRequest
from agent_core.tools.browser_observe import ArticleBrowserObserveTool
from tests.contract.support import tool_context
from tests.unit.test_browser_extraction_real_chromium import Provider
from tests.unit.test_browser_runtime_real_chromium import browsing, html


async def test_article_extraction_pairs_visible_excerpt_with_its_timestamp_link() -> None:
    async def home(request: Request) -> Response:
        del request
        return html("""<main><h1>Your Home Timeline</h1>
          <article><p>Tool testing is becoming a priority for agent teams.</p>
          <a href="/researcher/status/123"><time>2h</time></a></article>
          <article hidden>HIDDEN_CANARY</article>
          <article><input value="SECRET_CANARY"><p>Model serving costs are falling.</p>
          <a href="/engineer/status/456"><time>1h</time></a></article></main>""")

    async with browsing([Route("/home", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/home"))
        result = await ArticleBrowserObserveTool(Provider(runtime, site.origin)).execute(
            {
                "extract": {
                    "expected_revision": first.revision,
                    "kind": "articles",
                    "fields": [
                        {"name": "excerpt", "column": 0, "type": "string"},
                        {"name": "url", "column": 1, "type": "string"},
                    ],
                    "row_limit": 3,
                }
            },
            tool_context(),
        )
        assert result.ok, "visible article extraction is unavailable"
        assert result.structured is not None
        rows = result.structured["extraction"]["rows"]
        assert len(rows) == 2
        assert rows[0]["cells"][1]["value"] == site.url("/researcher/status/123")
        assert "Tool testing" in rows[0]["cells"][0]["value"]
        assert "CANARY" not in str(result.structured["extraction"])


async def test_article_timestamp_is_link_evidence_but_not_an_excerpt() -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            '<main><article><a href="/author/status/1"><time>1m</time></a></article>'
            '<article><a href="/author/status/2"><span><time><b>2m</b></time></span></a>'
            '<p>Meet at <time>noon</time> by the <a href="/park">park</a></p></article>'
            '<article><a href="/author/status/3"><time>'
            + "X" * 256
            + "</time></a>Body still fits</article></main>"
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[
                    BrowserExtractionField(name="excerpt", column=0, type="string"),
                    BrowserExtractionField(name="url", column=1, type="string"),
                ],
                row_limit=3,
            )
        )
        assert observed.extraction is not None
        empty, prose, long_time = observed.extraction.rows
        assert empty.cells[0].status == "missing" and not empty.schema_valid
        assert empty.cells[1].value == site.url("/author/status/1")
        assert prose.cells[0].value == "Meet at noon by the park"
        assert prose.cells[1].value == site.url("/author/status/2")
        assert long_time.cells[0].value == "Body still fits"
        assert long_time.cells[1].value == site.url("/author/status/3")


@pytest.mark.parametrize(
    "content",
    [
        '<a href="https://elsewhere.test/author/status/1"><time>1h</time></a>',
        '<a href="https://reader@site.test/author/status/1"><time>1h</time></a>',
        '<a href="/author/status/1?secret=CANARY"><time>1h</time></a>',
        '<a href="/author/status/1#CANARY"><time>1h</time></a>',
        '<a href="/author/status/1?"><time>1h</time></a>',
        '<a href="/author/status/1#"><time>1h</time></a>',
        '<a href=""><time>1h</time></a>',
        '<base href="https://elsewhere.test/"><a href="/author/status/1"><time>1h</time></a>',
        '<a href="/author/status/1"><time>1h</time></a>'
        '<a href="https://elsewhere.test/other/status/2"><time>2h</time></a>',
        '<a href="javascript:alert(1)"><time>1h</time></a>',
        '<a href="/author/status/1" hidden><time>1h</time></a>',
        '<div contenteditable><a href="/author/status/1"><time>1h</time></a></div>',
        '<a href="/author/status/1"><time>1h</time></a>'
        '<a href="/other/status/2"><time>2h</time></a>',
    ],
)
async def test_article_links_must_be_visible_unique_and_on_the_current_origin(content: str) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(f"<main><article><p>Visible excerpt</p>{content}</article></main>")

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[
                    BrowserExtractionField(name="excerpt", column=0, type="string"),
                    BrowserExtractionField(name="url", column=1, type="string"),
                ],
                row_limit=3,
            )
        )
        assert observed.extraction is not None
        assert len(observed.extraction.rows) == 1
        assert observed.extraction.rows[0].cells[1].status == "missing"
        assert not observed.extraction.rows[0].schema_valid


@pytest.mark.parametrize(
    "base,first_link,second_link",
    [
        ("/author/", "status/123", "/author/status/123"),
        (
            "https://elsewhere.test/",
            "https://site.test/author/status/123",
            "//site.test/author/status/123",
        ),
    ],
)
async def test_article_timestamps_resolve_against_the_document_base_before_deduplication(
    base: str, first_link: str, second_link: str
) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            f'<base href="{base}"><main><article>Visible excerpt'
            f'<a href="{first_link}"><time>1h</time></a>'
            f'<a href="{second_link}"><time>1h</time></a></article></main>'
        )

    async with browsing([Route("/home", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/home"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[BrowserExtractionField(name="url", column=1, type="string")],
            )
        )
        assert observed.extraction is not None
        assert observed.extraction.rows[0].cells[0].value == site.url("/author/status/123")


async def test_articles_exclude_offscreen_and_nested_posts_and_label_clipped_excerpts() -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            "<main><article><p>" + "Long visible discussion. " * 20 + "</p>"
            '<a href="/author/status/1"><time>1h</time></a>'
            '<article>NESTED_CANARY<a href="/quoted/status/2"><time>2h</time></a></article>'
            '</article><div style="height:2000px"></div>'
            '<article>OFFSCREEN_CANARY<a href="/below/status/3"><time>3h</time></a>'
            "</article></main>"
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[
                    BrowserExtractionField(name="excerpt", column=0, type="string"),
                    BrowserExtractionField(name="url", column=1, type="string"),
                ],
                row_limit=3,
            )
        )
        extracted = observed.extraction
        assert extracted is not None and extracted.scope == "main_document_viewport_articles"
        assert len(extracted.rows) == 1
        assert extracted.rows[0].cells[0].status == "truncated"
        assert len(extracted.rows[0].cells[0].text) <= 256
        assert extracted.rows[0].cells[1].value == site.url("/author/status/1")
        assert "CANARY" not in str([row.model_dump() for row in extracted.rows])


@pytest.mark.parametrize(
    "wrapper",
    [
        '<div style="height:0;overflow:hidden">{post}</div>',
        '<div style="width:40px;overflow-x:clip">'
        '<div style="margin-left:60px;width:200px">{post}</div></div>',
        '<div style="height:30px;overflow:auto"><div style="height:40px"></div>{post}</div>',
        '<article style="height:0">{post}</article>',
        "<x-mask>{post}</x-mask>",
    ],
)
async def test_clipped_or_nested_articles_do_not_consume_the_visible_row_limit(
    wrapper: str,
) -> None:
    async def home(request: Request) -> Response:
        del request
        post = '<article>HIDDEN_CANARY<a href="/hidden/status/1"><time>1h</time></a></article>'
        return html(
            "<main>"
            + wrapper.format(post=post)
            + '<div style="height:12px;overflow:hidden"><div role="article">Partly visible'
            '<a href="/visible/status/2"><time>2h</time></a></div></div></main>',
            script="const host = document.querySelector('x-mask');"
            "if (host) host.attachShadow({mode:'open'}).innerHTML = "
            "'<div style=\"height:0;overflow:hidden\"><slot></slot></div>';",
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[
                    BrowserExtractionField(name="excerpt", column=0, type="string"),
                    BrowserExtractionField(name="url", column=1, type="string"),
                ],
                row_limit=1,
            )
        )
        result = observed.extraction
        assert result is not None and len(result.rows) == 1
        assert result.rows[0].cells[1].value == site.url("/visible/status/2")
        assert "HIDDEN_CANARY" not in result.model_dump_json()
        assert result.omitted_rows == 0 and not result.row_scan_limit_reached


@pytest.mark.parametrize("scale", ["1", "0.5", "1.5"])
async def test_article_visibility_tracks_scrolling_outside_the_main_region(scale: str) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            '<div id="pane" style="height:80px;overflow:auto;border:8px solid;'
            f'transform-origin:top left;transform:scale({scale})">'
            '<main><article style="height:80px">First</article>'
            '<article style="height:80px">Second</article></main></div>'
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        await runtime.navigate(site.url("/"))
        for offset, expected in [(0, ["First"]), (40, ["First", "Second"]), (80, ["Second"])]:
            await (
                runtime._current_page()
                .locator("#pane")
                .evaluate("(node, offset) => node.scrollTop = offset", offset)
            )
            first = await runtime.observe()
            observed = await runtime.extract(
                BrowserExtractionRequest(
                    expected_revision=first.revision,
                    kind="articles",
                    fields=[BrowserExtractionField(name="excerpt", column=0, type="string")],
                )
            )
            result = observed.extraction
            assert result is not None
            assert [row.cells[0].text for row in result.rows] == expected


async def test_article_with_no_budget_to_check_its_clipping_ancestors_is_omitted() -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            '<main style="min-height:10px">'
            + "<!--padding-->" * 4094
            + '<div style="height:0;overflow:hidden"><article>UNCHECKED</article></div></main>'
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[BrowserExtractionField(name="excerpt", column=0, type="string")],
            )
        )
        result = observed.extraction
        assert result is not None and not result.rows
        assert result.row_nodes == 4096 and result.row_scan_limit_reached


async def test_incomplete_article_link_scan_cannot_claim_a_unique_permalink() -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            "<main><article>Visible excerpt"
            '<a href="/author/status/1"><time>1h</time></a>'
            + "<span></span>" * 260
            + '<a href="/other/status/2"><time>2h</time></a></article></main>'
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[
                    BrowserExtractionField(name="url", column=1, type="string"),
                ],
                row_limit=3,
            )
        )
        assert observed.extraction is not None
        assert observed.extraction.rows[0].cells[0].status == "missing"


@pytest.mark.parametrize(
    "mode",
    [
        "delayed",
        "unlinked",
        "changing_time",
        "unlinked_age",
        "lost_link_age",
        "timestamps_only",
        "late_body",
        "lost",
        "lost_stale",
        "foreign_base",
        "clipped",
    ],
)
async def test_real_personal_feed_workflow_reads_scrolls_and_finishes_without_writes(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from starlette.applications import Starlette

    from agent_core.domain.browser import (
        BrowserAction,
        BrowserDispatchConstraint,
        BrowserObservation,
        BrowserProviderError,
    )
    from agent_core.domain.runs import RunStatus
    from tests.real_browser_support import (
        RealBrowserRuntime,
        local_https_site,
        require_real_browser,
    )
    from tests.unit.test_browser_composition import PROFILE_ID
    from tests.unit.test_browser_feed_workflow import (
        INTENT,
        FeedProvider,
        capture_feed_reports,
        feed_app,
    )

    require_real_browser()
    captured = capture_feed_reports(monkeypatch)
    effects: list[bool] = []
    posts = "".join(
        f'<article style="height:260px"><p>Post {i}: '
        + (
            "Agent teams are improving tool reliability."
            if i % 2
            else "Inference serving costs are falling."
        )
        + f'</p><a href="/author/status/{100 + i}"><time>{i + 1}h</time></a>'
        "<button onclick=\"fetch('/effect', {method:'POST'})\">Like</button></article>"
        for i in range(16)
    )

    if mode == "clipped":
        hidden = "".join(
            f'<article>CLIPPED_CANARY<a href="/hidden/status/{900 + i}">'
            "<time>1h</time></a></article>"
            for i in range(3)
        )
        posts = f'<div style="height:0;overflow:hidden">{hidden}</div>' + posts
    loaded_posts = posts
    if mode in {"timestamps_only", "late_body"}:
        posts = "".join(
            f'<article style="height:260px"><a href="/author/status/{100 + i}">'
            f"<time>{i + 1}h</time></a></article>"
            for i in range(16)
        )
    if mode in {"unlinked", "changing_time", "unlinked_age", "lost_link_age"}:
        link = '<a href="/author/status/123"><time>1m</time></a>'
        if mode == "unlinked":
            link = ""
        if mode == "unlinked_age":
            link = '<a href="/other"><time>1m</time></a>'
        posts = f'<article style="height:5000px">A tall post{link}</article>'

    async def home(request: Request) -> Response:
        del request
        base = '<base href="https://elsewhere.test/">' if mode == "foreign_base" else ""
        return html(
            base + '<button aria-label="Account menu" style="position:fixed;bottom:5px">'
            "Fixture Owner @fixture</button><aside>SIDEBAR_CANARY</aside>"
            "<main><h1>Your Home Timeline</h1>"
            '<div id="posts">Loading</div></main>',
            script='setTimeout(()=>document.getElementById("posts").innerHTML='
            + json.dumps(posts)
            + (",1500);" if mode == "delayed" else ",0);"),
        )

    async def effect(request: Request) -> Response:
        del request
        effects.append(True)
        return Response("ok")

    async with local_https_site(
        Starlette(
            routes=[
                Route("/home", home),
                Route("/effect", effect, methods=["POST"]),
            ]
        ),
        host="x.com",
    ) as site:
        runtime = RealBrowserRuntime()
        await runtime.start(site.proxy_url, (site.origin,))

        class Provider(FeedProvider):
            reads_after_scroll = 0

            async def navigate(self, url: str) -> BrowserObservation:
                self.navigations.append(url)
                return await runtime.navigate(url)

            async def observe(self) -> BrowserObservation:
                if self.actions:
                    self.reads_after_scroll += 1
                if mode == "late_body" and self.reads == 1:
                    await (
                        runtime._current_page()
                        .locator("#posts")
                        .evaluate("(node, posts) => node.innerHTML = posts", loaded_posts)
                    )
                return await runtime.observe()

            async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
                self.reads += 1
                if mode == "lost_stale" and self.actions:
                    await runtime.observe()  # Retire the requested revision before extraction.
                if mode == "lost_link_age" and self.actions:
                    await (
                        runtime._current_page()
                        .locator("article a")
                        .evaluate("node => node.removeAttribute('href')")
                    )
                if mode in {"changing_time", "unlinked_age", "lost_link_age"} and self.actions:
                    await (
                        runtime._current_page()
                        .locator("time")
                        .evaluate("(node, age) => node.textContent = age", f"{self.reads}m")
                    )
                return await runtime.extract(request)

            async def act(
                self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
            ) -> BrowserObservation:
                self.actions.append(action)
                observed = await runtime.act(action, constraint=constraint)
                if mode in {"lost", "lost_stale"}:
                    raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)
                return observed

        provider = Provider()
        try:
            async with feed_app(provider, real_clock=True) as app:
                session = await app.services.sessions.create(
                    app.principal, "general", {}, browser_profile_id=PROFILE_ID
                )
                run_id = await app.runs.submit(INTENT, session.id)
                result = await app.runs.get(run_id)
                async with app.uow_factory() as uow:
                    checkpoint = await uow.checkpoints.latest(run_id)
                assert result.status is RunStatus.COMPLETED
                assert checkpoint is not None
                state = checkpoint.working_state["browser_workflow"]
                if mode in {"delayed", "clipped", "late_body"}:
                    assert state["status"] == "verified", state.get("feed")
                    assert len(state["feed"]["post_ids"]) >= 6
                    assert 1 <= len(provider.actions) <= 3
                    if mode == "late_body":
                        assert state["feed"]["retries"] == 1
                        assert "Inference serving costs" in captured[0].model_dump_json()
                    if mode == "clipped":
                        assert state["feed"]["post_ids"][:3] == ["100", "101", "102"]
                        assert "CLIPPED_CANARY" not in captured[0].model_dump_json()
                elif mode in {"lost", "lost_stale"}:
                    assert provider.reads_after_scroll == 1
                    assert provider.reads == 2
                    assert len(provider.actions) == 1
                    assert state["status"] == "uncertain_scroll"
                    assert len(state["feed"]["post_ids"]) == (6 if mode == "lost" else 3)
                    assert state["feed"]["retries"] == 0
                elif mode == "foreign_base":
                    assert state["status"] == "insufficient_evidence"
                    assert state["feed"]["post_ids"] == []
                    assert state["feed"]["evidence_call_ids"] == []
                    assert 1 <= len(provider.actions) <= 3
                elif mode == "timestamps_only":
                    assert state["status"] == "insufficient_evidence"
                    assert state["feed"]["post_ids"] == []
                    assert state["feed"]["evidence_call_ids"] == []
                    assert not provider.actions
                    assert state["feed"]["retries"] == 6
                else:
                    assert state["status"] == "insufficient_evidence"
                    assert state["feed"]["post_ids"] == (
                        ["123"] if mode in {"changing_time", "lost_link_age"} else []
                    )
                    assert provider.reads == 2
                    assert len(provider.actions) == 1
                    assert state["feed"]["retries"] == 0
                    assert state["feed"]["windows"] == 2
                assert not await app.approvals.list_pending(run_id=run_id)
                assert effects == []
                assert len(captured) == 1
                report = captured[0].model_dump_json()
                assert "SIDEBAR_CANARY" in checkpoint.model_dump_json()
                assert "SIDEBAR_CANARY" not in report
                if mode == "foreign_base":
                    assert "Inference serving costs" not in report
                for post_id in state["feed"]["post_ids"]:
                    assert f"/status/{post_id}" in report
        finally:
            await runtime.close()


@pytest.mark.parametrize(
    "css",
    [
        "html {overflow-y:scroll}",
        "body {height:40px;overflow:auto}",
        "div {height:0;overflow:clip;overflow-clip-margin:40px}",
        "div {width:0;overflow:clip;overflow-clip-margin:40px}",
        "div {height:0;overflow:hidden} article {position:absolute;top:0}",
        "div {height:0;overflow:hidden} article {position:fixed;top:0}",
    ],
)
async def test_article_retains_visible_area_after_document_scroll(css: str) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            "<style>body {margin:0} main {height:100vh;position:relative} "
            "article {height:20px;width:100px} " + css + "</style>"
            '<section style="height:200vh"></section>'
            "<main><div><article>Visible</article></div></main>",
            script="window.scrollTo(0, innerHeight * 2)",
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        assert await runtime._current_page().evaluate(
            "document.elementFromPoint(5, 5).matches('article')"
        )
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[BrowserExtractionField(name="excerpt", column=0, type="string")],
            )
        )
        assert observed.extraction is not None
        assert [row.cells[0].text for row in observed.extraction.rows] == ["Visible"]


@pytest.mark.parametrize("horizontal", [True, False])
@pytest.mark.parametrize("outer", [True, False])
async def test_reflected_pane_clips_at_the_transformed_padding_edge(
    horizontal: bool, outer: bool
) -> None:
    async def home(request: Request) -> Response:
        del request
        reflection = "scaleX(-1)" if horizontal else "scaleY(-1)"
        border = "left" if horizontal else "top"
        offset = "margin-left" if horizontal else "margin-top"
        return html(
            f'<main style="width:120px;transform:{reflection if outer else "none"}">'
            f'<div style="width:80px;height:80px;overflow:hidden;border-{border}:24px solid;'
            f'transform:{"none" if outer else reflection}">'
            f'<article style="width:20px;height:20px;{offset}:60px">Yes</article></div></main>'
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[BrowserExtractionField(name="excerpt", column=0, type="string")],
            )
        )
        assert observed.extraction is not None
        assert [row.cells[0].text for row in observed.extraction.rows] == ["Yes"]


@pytest.mark.parametrize("display", ["contents", "inline"])
@pytest.mark.parametrize("reflection", ["transform:scaleY(-1)", "scale:1 -1"])
async def test_boxless_transform_cannot_reflect_an_article_clip(
    display: str, reflection: str
) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            f'<main><div style="display:{display};{reflection}">'
            '<div style="height:80px;overflow:hidden;border-top:24px solid">'
            '<article style="height:20px;margin-top:60px">Yes</article></div></div></main>'
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[BrowserExtractionField(name="excerpt", column=0, type="string")],
            )
        )
        assert observed.extraction is not None
        assert [row.cells[0].text for row in observed.extraction.rows] == ["Yes"]


async def test_inline_svg_reflection_preserves_a_visible_article() -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            '<main><svg width="150" height="104" style="overflow:visible">'
            '<g transform="translate(0 104) scale(1 -1)">'
            '<foreignObject width="150" height="104">'
            '<div style="height:80px;overflow:hidden;border-top:24px solid">'
            '<article style="height:20px;margin-top:60px">Yes</article>'
            "</div></foreignObject></g></svg></main>"
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        first = await runtime.navigate(site.url("/"))
        assert await runtime._current_page().evaluate(
            """() => {
                const rect = document.querySelector('article').getBoundingClientRect();
                return document.elementFromPoint(rect.left + 5, rect.top + 5).matches('article');
            }"""
        )
        observed = await runtime.extract(
            BrowserExtractionRequest(
                expected_revision=first.revision,
                kind="articles",
                fields=[BrowserExtractionField(name="excerpt", column=0, type="string")],
            )
        )
        assert observed.extraction is not None
        assert [row.cells[0].text for row in observed.extraction.rows] == ["Yes"]
