"""Every module that drives a real Chromium is in the required browser partition.

``test_browser_host_guard`` catches a module that launches a browser engine
itself. Most real-browser modules go through the shared harness in
``tests/real_browser_support.py`` instead, directly or through a helper that
another test module defines. Outside the partition such a module skips wherever
Chromium is missing and is never required by delivery, so these checks cover
the harness route and the registry's own names (ADR-0236).
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.browser_partition import BROWSER_MODULES

TESTS = Path(__file__).resolve().parents[1]
HARNESS_MODULE = "tests.real_browser_support"
# What starts a real Chromium or serves a page to one.
HARNESS = frozenset({"require_real_browser", "RealBrowserRuntime", "local_https_site"})
# Fast-suite modules that also define page helpers the partition's modules
# import. Their own cases must stay off the harness.
HELPER_HOSTS = frozenset({"test_browser_playwright.py"})


def _body_names(node: ast.AST) -> set[str]:
    """Names a definition's body reads, leaving out its signature's annotations."""
    body = getattr(node, "body", [])
    return {
        name.id for statement in body for name in ast.walk(statement) if isinstance(name, ast.Name)
    }


def driving_helpers(source: str) -> frozenset[str]:
    """Top-level definitions of ``source`` that reach the harness, transitively."""
    definitions = {
        node.name: _body_names(node)
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }
    driving: set[str] = set()
    reached = set(HARNESS)
    while True:
        found = {name for name, names in definitions.items() if names & reached} - driving
        if not found:
            return frozenset(driving)
        driving |= found
        reached |= found


def harness_imports(source: str, registered: frozenset[str], hosts: dict[str, str]) -> set[str]:
    """What ``source`` borrows that only a real-browser module may borrow."""
    borrowed: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "real_browser_support"
            and node.attr in HARNESS
        ):
            borrowed.add(f"{HARNESS_MODULE}.{node.attr}")
        if not isinstance(node, ast.ImportFrom) or node.module is None:
            continue
        names = {alias.name for alias in node.names}
        module = f"{node.module.rsplit('.', 1)[-1]}.py"
        if node.module == HARNESS_MODULE:
            taken = names & HARNESS
        elif node.module.startswith("tests.") and module in registered:
            taken = names
        elif node.module.startswith("tests.") and module in hosts:
            taken = names & driving_helpers(hosts[module])
        else:
            taken = set()
        borrowed |= {f"{node.module}.{name}" for name in taken}
    return borrowed


def _test_modules() -> dict[Path, str]:
    return {path: path.read_text(encoding="utf-8") for path in sorted(TESTS.rglob("test_*.py"))}


def test_every_registered_browser_module_is_one_test_file() -> None:
    """Routing goes by file name, so a stale or shared name routes the wrong cases."""
    by_name: dict[str, list[Path]] = {}
    for path in _test_modules():
        by_name.setdefault(path.name, []).append(path)

    for name in sorted(BROWSER_MODULES):
        assert len(by_name.get(name, [])) == 1, f"{name} must name exactly one test module"
        assert "def test_" in by_name[name][0].read_text(encoding="utf-8"), (
            f"{name} holds no test case"
        )


def test_a_module_on_the_real_browser_harness_is_registered() -> None:
    modules = _test_modules()
    hosts = {path.name: source for path, source in modules.items() if path.name in HELPER_HOSTS}
    assert set(hosts) == HELPER_HOSTS

    for path, source in modules.items():
        if path.name in BROWSER_MODULES or path.name in HELPER_HOSTS:
            continue
        borrowed = harness_imports(source, BROWSER_MODULES, hosts)
        assert not borrowed, (
            f"{path.relative_to(TESTS.parent)} drives a real browser through "
            f"{sorted(borrowed)} but is not in tests/browser_partition.py"
        )


def test_a_helper_host_runs_no_real_browser_case_itself() -> None:
    """Its cases are in the fast suite, where a missing Chromium would skip them."""
    for path, source in _test_modules().items():
        if path.name not in HELPER_HOSTS:
            continue
        assert path.name not in BROWSER_MODULES
        reaching = HARNESS | driving_helpers(source)
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
                "test_"
            ):
                assert not _body_names(node) & reaching, (
                    f"{path.name}::{node.name} drives a real browser outside the partition"
                )


HOST = """
from tests.real_browser_support import RealBrowserRuntime, require_real_browser

def page_name(runtime: RealBrowserRuntime) -> str:
    return "lesson"

async def lesson_pages():
    require_real_browser()
    return RealBrowserRuntime()

async def opened_lesson():
    return await lesson_pages()
"""


def test_only_helpers_that_reach_the_harness_count_as_driving() -> None:
    assert driving_helpers(HOST) == {"lesson_pages", "opened_lesson"}


def test_each_way_of_borrowing_the_harness_is_seen() -> None:
    registered = frozenset({"test_pages_real_chromium.py"})
    hosts = {"test_pages.py": HOST}

    def borrowed(source: str) -> set[str]:
        return harness_imports(source, registered, hosts)

    assert borrowed("from tests.real_browser_support import local_https_site\n") == {
        "tests.real_browser_support.local_https_site"
    }
    assert borrowed(
        "from tests import real_browser_support\nreal_browser_support.RealBrowserRuntime()\n"
    ) == {"tests.real_browser_support.RealBrowserRuntime"}
    assert borrowed("from tests.unit.test_pages_real_chromium import opened\n") == {
        "tests.unit.test_pages_real_chromium.opened"
    }
    assert borrowed("from tests.unit.test_pages import opened_lesson, page_name\n") == {
        "tests.unit.test_pages.opened_lesson"
    }
    # The socket-guard relay hook and a host's plain helpers start no browser.
    assert not borrowed(
        "from tests.real_browser_support import allow_local_browser_relay\n"
        "from tests.unit.test_pages import page_name\n"
    )
