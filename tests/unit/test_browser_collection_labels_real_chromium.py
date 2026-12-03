"""Collection labels are whole informational metadata, never prefixes of row content."""

import json

import pytest
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from agent_core.tools.browser_observe import BrowserObserveTool, ShadowBrowserObserveTool
from tests.contract.support import tool_context
from tests.unit.test_browser_extraction import extraction_arguments
from tests.unit.test_browser_extraction_real_chromium import Provider
from tests.unit.test_browser_runtime_real_chromium import browsing, html


@pytest.mark.parametrize("shadow", [False, True])
@pytest.mark.parametrize(
    "case,expected",
    [
        ("caption", "Activity report"),
        ("direct", "Activity report"),
        ("references", "Activity report"),
        ("precedence", "Activity report"),
        ("missing", ""),
        ("hidden", ""),
        ("editable", ""),
        ("many_ids", ""),
        ("long_ids", ""),
        ("long_direct", ""),
        ("long_reference", ""),
        ("unicode", "😀" * 128),
        ("unicode_clipped", ""),
        ("reference_scan", ""),
        ("ancestors", ""),
        ("unnamed", ""),
        ("hidden_caption", ""),
        ("caption_scan", ""),
        ("duplicate_caption", ""),
        ("child_scan", ""),
        ("empty_direct", ""),
    ],
)
async def test_extraction_retains_only_a_complete_collection_label(
    shadow: bool, case: str, expected: str
) -> None:
    attrs = ""
    labels = ""
    caption = "<caption>Activity report</caption>"
    setup = ""
    if case in {"direct", "empty_direct", "long_direct", "unicode", "unicode_clipped"}:
        value = {
            "direct": "  Activity   report  ",
            "empty_direct": "   ",
            "long_direct": "L" * 257,
            "unicode": "😀" * 128,
            "unicode_clipped": "😀" * 129,
        }[case]
        attrs = f' aria-label="{value}"'
    elif case in {
        "references",
        "precedence",
        "missing",
        "hidden",
        "editable",
        "many_ids",
        "long_ids",
        "long_reference",
        "reference_scan",
        "ancestors",
    }:
        ids = "first second"
        labels = '<span id="first">Activity</span><span id="second">report</span>'
        if case == "missing":
            ids += " absent"
        elif case == "hidden":
            labels = (
                '<span id="first">Activity</span>'
                '<div hidden><span id="second">HIDDEN_CANARY</span></div>'
            )
        elif case == "editable":
            labels = (
                '<span id="first">Activity</span>'
                '<div contenteditable><span id="second">EDITABLE_CANARY</span></div>'
            )
        elif case == "many_ids":
            ids = " ".join(["first"] * 9)
        elif case == "long_ids":
            ids = "first" + " " * 1024
        elif case == "long_reference":
            labels = '<span id="first">' + "R" * 257 + '</span><span id="second">report</span>'
        elif case == "reference_scan":
            labels = (
                '<span id="first">'
                + "<span></span>" * 256
                + 'Activity</span><span id="second">report</span>'
            )
        elif case == "ancestors":
            labels = (
                "<div>" * 256
                + '<span id="first">Activity</span>'
                + "</div>" * 256
                + '<span id="second">report</span>'
            )
        attrs = f' aria-labelledby="{ids}" aria-label="Fallback must not win"'
    elif case == "unnamed":
        caption = ""
    elif case == "hidden_caption":
        caption = "<caption hidden>HIDDEN_CANARY</caption>"
    elif case == "caption_scan":
        caption = "<caption>" + "<span></span>" * 256 + "Activity report</caption>"
    elif case == "duplicate_caption":
        setup = "source.appendChild(source.querySelector('caption').cloneNode(true));"
    elif case == "child_scan":
        setup = "for (let i = 0; i < 256; i++) source.prepend(document.createComment(''));"
    content = labels + f"<table{attrs}>" + caption + "<tr><td>Row value</td></tr></table>"

    async def home(request: Request) -> Response:
        del request
        return html(
            '<span id="first">Wrong document label</span><div id="host"></div>'
            if shadow
            else '<div id="host"></div>',
            script="const host = document.querySelector('#host'); const root = "
            + ("host.attachShadow({mode:'open'});" if shadow else "host;")
            + "root.innerHTML = "
            + json.dumps(content)
            + ";"
            + "const source = root.querySelector('table');"
            + setup,
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        tool = ShadowBrowserObserveTool if shadow else BrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision), tool_context()
        )
        assert result.ok and result.structured is not None
        extracted = result.structured["extraction"]
        assert extracted["source_name"] == expected
        assert extracted["rows"][0]["cells"][0]["value"] == "Row value"
        assert extracted["revision"] == result.structured["revision"] != before.revision
        assert "CANARY" not in str(extracted)
        assert "Wrong document label" not in extracted["source_name"]


@pytest.mark.parametrize(
    "kind,tag,role",
    [
        ("list", "ul", "list"),
        ("form", "form", "form"),
        ("list", "div", "list"),
        ("form", "div", "form"),
        ("table", "div", "table"),
        ("table", "div", "grid"),
    ],
)
@pytest.mark.parametrize("aria", [False, True])
async def test_list_and_form_labels_do_not_repeat_their_contents(
    kind: str, tag: str, role: str, aria: bool
) -> None:
    row = (
        "<li>Row value</li>"
        if kind == "list"
        else '<label>Row value<input value="VALUE_CANARY"></label>'
    )
    if tag == "div" and kind == "list":
        row = '<div role="listitem">Row value</div>'
    elif kind == "table":
        row = '<div role="row"><span role="cell">Row value</span></div>'
    attrs = f' role="{role}"' if tag == "div" else ""
    attrs += ' aria-label="Named collection"' if aria else ""

    async def home(request: Request) -> Response:
        del request
        return html(f"<{tag}{attrs}>{row}</{tag}>")

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        result = await ShadowBrowserObserveTool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision, kind=kind), tool_context()
        )
        assert result.ok and result.structured is not None
        extracted = result.structured["extraction"]
        assert extracted["source_name"] == ("Named collection" if aria else "")
        assert extracted["rows"][0]["cells"][0]["value"] == "Row value"
        assert "VALUE_CANARY" not in str(extracted)


@pytest.mark.parametrize("shadow_scope", [False, True])
@pytest.mark.parametrize("nested", [False, True])
async def test_collection_label_never_reads_text_in_an_excluded_slot(
    shadow_scope: bool, nested: bool
) -> None:
    async def home(request: Request) -> Response:
        del request
        label = (
            '<span id="label">Activity '
            '<x-label><span slot="secret">SLOT_CANARY</span></x-label></span>'
            if nested
            else '<x-label><span id="label" slot="secret">SLOT_CANARY</span></x-label>'
        )
        return html(
            label + '<table aria-labelledby="label"><tr><td>Row value</td></tr></table>',
            script="document.querySelector('x-label').attachShadow({mode:'open'}).innerHTML = "
            + json.dumps('<slot name="secret" style="opacity:0"></slot>'),
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        tool = ShadowBrowserObserveTool if shadow_scope else BrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision), tool_context()
        )
        assert result.ok and result.structured is not None
        extracted = result.structured["extraction"]
        assert extracted["source_name"] == ("Activity" if nested else "")
        assert "SLOT_CANARY" not in str(extracted)
        assert extracted["rows"][0]["cells"][0]["value"] == "Row value"


@pytest.mark.parametrize("shadow_scope", [False, True])
@pytest.mark.parametrize("closed", [False, True])
async def test_label_text_keeps_the_pinned_shadow_scope(shadow_scope: bool, closed: bool) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            '<x-label id="label"></x-label>'
            '<table aria-labelledby="label"><tr><td>Row value</td></tr></table>',
            script="document.querySelector('x-label').attachShadow({mode:"
            + json.dumps("closed" if closed else "open")
            + "}).innerHTML = '<span>Component label</span>';",
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        tool = ShadowBrowserObserveTool if shadow_scope else BrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision), tool_context()
        )
        assert result.ok and result.structured is not None
        assert result.structured["extraction"]["source_name"] == (
            "Component label" if shadow_scope and not closed else ""
        )


@pytest.mark.parametrize("shadow_scope", [False, True])
async def test_a_collection_in_an_excluded_slot_supplies_no_label(shadow_scope: bool) -> None:
    async def home(request: Request) -> Response:
        del request
        return html(
            '<x-host><table slot="secret" aria-label="SOURCE_CANARY">'
            "<tr><td>Row value</td></tr></table></x-host>",
            script="document.querySelector('x-host').attachShadow({mode:'open'}).innerHTML = "
            + json.dumps('<slot name="secret" style="opacity:0"></slot>'),
        )

    async with browsing([Route("/", home)]) as (site, runtime):
        before = await runtime.navigate(site.url("/"))
        tool = ShadowBrowserObserveTool if shadow_scope else BrowserObserveTool
        result = await tool(Provider(runtime, site.origin)).execute(
            extraction_arguments(before.revision), tool_context()
        )
        assert result.ok and result.structured is not None
        assert result.structured["extraction"]["source_name"] == ""
        assert "SOURCE_CANARY" not in str(result.structured["extraction"])
