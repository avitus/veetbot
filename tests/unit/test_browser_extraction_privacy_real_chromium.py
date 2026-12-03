"""Pinned extraction scopes retain composed privacy without reading more content."""

import json

import pytest
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from agent_core.tools.browser_observe import ArticleBrowserObserveTool, ShadowBrowserObserveTool
from tests.contract.support import tool_context
from tests.unit.test_browser_extraction import extraction_arguments
from tests.unit.test_browser_extraction_real_chromium import Provider
from tests.unit.test_browser_runtime_real_chromium import browsing, html


@pytest.mark.parametrize("shadow_scope", [False, True])
@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize(
    "location",
    [
        "collection",
        "row",
        "cell",
        "text",
        "control",
        "reference",
        "native",
        "label_text",
        "article_text",
        "permalink",
    ],
)
async def test_extraction_privacy_is_independent_of_text_scope(
    shadow_scope: bool, excluded: bool, location: str
) -> None:
    private = "Private evidence"
    kind = "list"
    expected: list[str | None] = ["Visible"] if excluded else [private, "Visible"]
    markup = {
        "collection": f"<x-mask><ul><li>{private}</li></ul></x-mask><ul><li>Visible</li></ul>",
        "row": f"<ul><x-mask><li>{private}</li></x-mask><li>Visible</li></ul>",
        "cell": '<div role="table"><div role="row"><x-mask><div role="cell">'
        + private
        + '</div></x-mask><div role="cell">Visible</div></div></div>',
        "text": f"<ul><li>Visible <x-mask><span>{private}</span></x-mask></li></ul>",
        "control": f'<form><x-mask><input aria-label="{private}"></x-mask>'
        '<input aria-label="Visible"></form>',
        "reference": f'<x-mask><label id="label">{private}</label></x-mask>'
        '<form><input aria-labelledby="label"></form>',
        "native": f'<x-mask><label for="control">{private}</label></x-mask>'
        '<form><input id="control"></form>',
        "label_text": '<label for="control">Visible <x-mask><span>'
        + private
        + '</span></x-mask></label><form><input id="control"></form>',
        "article_text": f"<main><article>Visible <x-mask><span>{private}</span>"
        "</x-mask></article></main>",
        "permalink": '<main><article>Visible <x-mask><a href="/private">'
        "<time>Private evidence</time></a></x-mask></article></main>",
    }[location]
    if location in {"collection", "cell"}:
        expected = ["Visible" if excluded else private]
    if location == "cell":
        kind = "table"
    if location in {"control", "reference", "native", "label_text"}:
        kind = "form"
    if location in {"reference", "native"}:
        expected = [None] if excluded else [private]
    if location in {"article_text", "permalink"}:
        kind = "articles"
    if location in {"text", "label_text", "article_text"}:
        expected = ["Visible" if excluded else "Visible " + private]

    async def home(request: Request) -> Response:
        del request
        rule = ' style="opacity:0"' if excluded else ""
        return html(
            markup,
            script="document.querySelector('x-mask').attachShadow({mode:'open'}).innerHTML = "
            + json.dumps(f"<div{rule}><slot></slot></div>"),
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        arguments = extraction_arguments(before.revision, kind=kind)
        if location == "permalink":
            arguments["extract"]["fields"][0]["column"] = 1
            expected = [None] if excluded else [site.url("/private")]
        tool = ShadowBrowserObserveTool if shadow_scope else ArticleBrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(arguments, tool_context())
        assert result.ok and result.structured is not None
        data = result.structured["extraction"]
        assert [row["cells"][0]["value"] for row in data["rows"]] == expected
        if excluded:
            assert private not in str(data)
            assert "/private" not in str(data)
        assert data["revision"] == result.structured["revision"] != before.revision
        assert data["version"] == (2 if shadow_scope and kind != "articles" else 1)


@pytest.mark.parametrize("shadow_scope", [False, True])
@pytest.mark.parametrize("role", ["textbox", "combobox", "searchbox", "spinbutton"])
async def test_form_editors_never_supply_descendant_rows(shadow_scope: bool, role: str) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            f'<form><div role="{role}" aria-label="Editor">'
            '<input aria-label="VALUE_CANARY"></div><input aria-label="Visible"></form>'
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        tool = ShadowBrowserObserveTool if shadow_scope else ArticleBrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision, kind="form"), tool_context()
        )
        assert result.ok and result.structured is not None
        data = result.structured["extraction"]
        expected = (
            ["Editor", "Visible"]
            if shadow_scope or role in {"textbox", "combobox"}
            else ["Visible"]
        )
        assert [row["cells"][0]["value"] for row in data["rows"]] == expected
        assert "CANARY" not in str(data)


@pytest.mark.parametrize(
    "rule",
    ["hidden", 'aria-hidden="true"', 'style="opacity:0"', "contenteditable", 'role="textbox"'],
)
async def test_pinned_collection_discovery_retains_every_privacy_exclusion(rule: str) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            "<x-mask><ul><li>PRIVATE_CANARY</li></ul></x-mask><ul><li>Visible</li></ul>",
            script="document.querySelector('x-mask').attachShadow({mode:'open'}).innerHTML = "
            + json.dumps(f"<div {rule}><slot></slot></div>"),
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        result = await ArticleBrowserObserveTool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision, kind="list"), tool_context()
        )
        assert result.ok and result.structured is not None
        data = result.structured["extraction"]
        assert [row["cells"][0]["value"] for row in data["rows"]] == ["Visible"]
        assert "CANARY" not in str(data)


@pytest.mark.parametrize("shadow_scope", [False, True])
@pytest.mark.parametrize("kind", ["list", "table", "articles"])
async def test_composed_privacy_checks_share_the_existing_cell_and_link_bounds(
    shadow_scope: bool, kind: str
) -> None:
    markup = {
        "list": "<ul><li><x-mask><span>UNREACHED_CANARY</span></x-mask></li></ul>",
        "table": '<div role="table"><div role="row"><x-mask><div role="cell">'
        "UNREACHED_CANARY</div></x-mask></div></div>",
        "articles": '<main><article>Visible<x-mask><a href="/unchecked">'
        "<time>Timestamp</time></a></x-mask></article></main>",
    }[kind]

    async def home(request: Request) -> Response:
        del request
        return html(
            markup,
            script="const root = document.querySelector('x-mask').attachShadow({mode:'open'});"
            "let parent = root; for (let i = 0; i < 300; i++) {"
            "const div = document.createElement('div'); parent.append(div); parent = div; }"
            "parent.append(document.createElement('slot'));",
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        arguments = extraction_arguments(before.revision, kind=kind)
        if kind == "articles":
            arguments["extract"]["fields"][0]["column"] = 1
        tool = ShadowBrowserObserveTool if shadow_scope else ArticleBrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(arguments, tool_context())
        assert result.ok and result.structured is not None
        data = result.structured["extraction"]
        cell = data["rows"][0]["cells"][0]
        assert cell["value"] is None
        assert cell["status"] == ("missing" if kind == "articles" else "truncated")
        assert "CANARY" not in str(data) and "/unchecked" not in str(data)
        if kind == "table":
            assert data["row_scan_limit_reached"] is True
