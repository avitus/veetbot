"""Collect the same three cases that the release's offline incident replay runs."""

import runpy
from importlib.resources import as_file, files

from agent_core.adapters.persistence.mcp_cleanup_replay import FIXTURE_NAME

with as_file(files("agent_core.observability").joinpath(FIXTURE_NAME)) as specimen:
    test_ready_http_release = runpy.run_path(str(specimen))["test_ready_http_release"]
