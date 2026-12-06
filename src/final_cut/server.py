"""Operator-owned stdio MCP adapter to one locally or SSH-forwarded Unix socket."""

from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field, WithJsonSchema

from final_cut.connection import EditorConnectionError, exchange, queue_problem
from final_cut.plan import Change, Handle, Shot
from final_cut.protocol import (
    EDITING_PROTOCOL,
    AnalyzeRange,
    Capabilities,
    Cut,
    Evidence,
    Excerpt,
    Handoff,
    HighlightReel,
    Inventory,
    JobStatus,
    ListAnalyzers,
    Recommend,
    Request,
    ReviewExcerpts,
    Revision,
    Select,
)

# Veetbot rejects remote JSON references. Inline this closed, two-level schema
# when advertising the tools; Pydantic still validates the original types.
_shot_schema = Shot.model_json_schema()
_change_schema = Change.model_json_schema()
_change_schema.pop("$defs")
_change_schema["properties"]["shot"]["anyOf"][0] = _shot_schema
Shots = Annotated[
    list[Shot],
    WithJsonSchema({"type": "array", "items": _shot_schema, "minItems": 1, "maxItems": 64}),
]
ReviewShots = Annotated[
    list[Shot],
    WithJsonSchema({"type": "array", "items": _shot_schema, "minItems": 1, "maxItems": 128}),
]
Changes = Annotated[
    list[Change],
    WithJsonSchema({"type": "array", "items": _change_schema, "minItems": 1, "maxItems": 64}),
]


def error(
    message: str,
    *,
    uncertain: bool = False,
    request: Request | None = None,
    status: str | None = None,
) -> CallToolResult:
    text = message
    details = {"effect_status": "unknown" if uncertain else "not_applied"}
    if status:
        details["status"] = status
    if uncertain and isinstance(request, HighlightReel) and request.receipt_id:
        details.update(
            grant=request.grant or request.receipt_id,
            job=request.receipt_id,
            next_step="Read job_status with these handles before submitting again.",
        )
        text = f"{message} {json.dumps(details)}"
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=details,
        is_error=True,
    )


def create_server(endpoint: Path) -> MCPServer:
    server = MCPServer("final_cut")

    def call(request: Request) -> CallToolResult:
        deadline = time.monotonic() + 300
        try:
            if isinstance(request, (ListAnalyzers, AnalyzeRange)):
                problem = queue_problem(endpoint, None, deadline, require_analyzers=True)
            elif isinstance(request, (Excerpt, ReviewExcerpts, Cut, Revision, HighlightReel)):
                problem = queue_problem(
                    endpoint,
                    request.grant,
                    deadline,
                    require_reel=isinstance(request, (HighlightReel, Revision)),
                )
            else:
                problem = None
            if problem:
                return CallToolResult(
                    content=[TextContent(type="text", text=problem["next_step"])],
                    structured_content={"effect_status": "not_applied", **problem},
                    is_error=True,
                )
            result = exchange(endpoint, request, deadline)
            if (
                isinstance(request, Inventory)
                and "grant" in result
                and result.get("editing_protocol") != EDITING_PROTOCOL
            ):
                try:
                    problem = queue_problem(endpoint, result["grant"], deadline)
                except EditorConnectionError as exc:
                    problem = {"status": exc.status, "next_step": str(exc)}
                if problem:
                    # The owner needs the blocker before reading a large, captured clip list.
                    result = {**problem, **{k: v for k, v in result.items() if k not in problem}}
        except EditorConnectionError as exc:
            status = (
                exc.status
                if isinstance(
                    request,
                    (
                        AnalyzeRange,
                        Inventory,
                        Excerpt,
                        ReviewExcerpts,
                        Cut,
                        Revision,
                        JobStatus,
                        HighlightReel,
                    ),
                )
                else None
            )
            return error(str(exc), uncertain=exc.uncertain, request=request, status=status)
        if "error" in result:
            return error(
                str(result["error"]),
                uncertain=isinstance(request, (AnalyzeRange, Handoff, Inventory, HighlightReel)),
                request=request,
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result))], structured_content=result
        )

    @server.prompt()
    def editing() -> str:
        """Edit and revise a highlight reel on the owner's Final Cut Mac."""
        return (
            "For a highlight reel or automatic rough cut, use mcp.final_cut.highlight_reel "
            "once with seconds and the owner's brief. Pass the current grant to reuse a selection. "
            "For an explicitly new folder, omit grant so the same job opens the local picker. "
            "Otherwise call inventory first to find the current grant. If none exists, omit grant. "
            "The paired Mac catalogs footage, chooses a sequence and verifies its preview. "
            "Use mcp.final_cut.catalog_folder alone for a catalog-only request. A reel already "
            "includes the configured catalog job. Return the progress link. "
            "It requests Final Cut shake tags and measures camera motion and subject sharpness. "
            "Use the reported shortfall if the stable material runs short. "
            "After an uncertain reel reply, use its handles with job_status. If the receipt "
            "has expired or its grant changed, report the unknown outcome without resubmitting. "
            "Link progress_url immediately. No Done message or review follow-up is needed. "
            "Use list_analyzers and analyze_range for standalone measurements. "
            "Author analyzers with code.read, code.draft and code.test under src/task_library. "
            "For standalone scans, excerpt reviews or specified shots, call inventory first. "
            "Only in those workflows, use select_folder for a "
            "missing grant or a requested new folder. A typed path does not grant access. "
            "Invoke these methods with tool.call under the mcp.final_cut prefix: "
            "inventory(), select_folder(), review_excerpts(grant, shots), "
            "excerpt(grant, clip, first, end, analyze), job_status(grant, job), "
            "recommend(grant, evidence, seconds, brief), rough_cut(grant, shots), "
            "revise(grant, version, changes), deliver(grant, version), reconcile(grant, version). "
            "Each shot needs clip, first and end. Use IDs from inventory. "
            "If inventory reports a readiness blocker, report it before preparing shot lists. "
            "Report its next_step. Reviews run under the folder grant. Only an approval card "
            "means approval is pending. Report a job as queued only with a receipt. "
            "Excerpt candidate "
            "ranges from the motion_audio candidates once every source range has been analyzed. "
            "Use analyze=true. Retry failed ranges; report remaining clip/frame gaps. "
            "Queue nominated ranges together using review_excerpts. For every queued job, "
            "return its exact progress_url as a Markdown link in this chat and end the turn. "
            "On the next request, read job_status for evidence IDs, gaps or the verified preview. "
            "Compare action, delivery, pauses and repeated speech. "
            "For local-only footage use recommend with the excerpt evidence IDs. Never "
            "claim to have inspected unseen media. Use source-relative integer frames and "
            "exclusive ends. Preserve natural audio. Explain each shot using shot_reasons, "
            "its source range, "
            "editorial reason and measured evidence. Return the local playable preview link. "
            "Use revise on the named parent with only the requested shot edits. Deliver the "
            "approved version and link its movie and editable XML. Report movie verification "
            "and Final Cut import separately."
        )

    @server.tool()
    def list_analyzers() -> CallToolResult:
        """List the installed video task packages and their revisions on the editing Mac."""
        return call(ListAnalyzers(operation="list_analyzers"))

    @server.tool()
    def analyze_range(
        task: str, grant: Handle, clip: Handle, first: int, end: int
    ) -> CallToolResult:
        """Run a listed analyzer on up to 15 seconds. Return source-relative frame intervals."""
        return call(
            AnalyzeRange(
                operation="analyze_range",
                task=task,
                grant=grant,
                shot=Shot(clip=clip, first=first, end=end),
            )
        )

    @server.tool()
    def catalog_folder(grant: Handle | None = None) -> CallToolResult:
        """Catalog selected footage on the owner's paired server in the background.
        Omit grant to choose a new folder. Return the progress link."""
        capabilities = Capabilities(operation="capabilities")
        try:
            ready = exchange(endpoint, capabilities, time.monotonic() + 5)
        except EditorConnectionError as exc:
            return error(str(exc), status=exc.status)
        if ready.get("footage_catalog") is not True:
            return error("Configure the Mac worker's catalog host before cataloging footage.")
        return call(
            HighlightReel(
                operation="highlight_reel",
                catalog_only=True,
                seconds=1,
                grant=grant,
                receipt_id=uuid.uuid4().hex,
            )
        )

    @server.tool()
    def highlight_reel(
        seconds: Annotated[int, Field(ge=1, le=600)],
        brief: Annotated[str, Field(max_length=1200)] = "",
        grant: Handle | None = None,
    ) -> CallToolResult:
        """Make a verified private reel preview. Omit grant to choose a new folder on the Mac.
        One background job scans, reviews, ranks and renders. Link its progress_url in chat."""
        return call(
            HighlightReel(
                operation="highlight_reel",
                seconds=seconds,
                brief=brief,
                grant=grant,
                receipt_id=uuid.uuid4().hex,
            )
        )

    @server.tool()
    def select_folder() -> CallToolResult:
        """Open the local read-only folder picker. If awaiting_folder, wait for the owner's
        Done message, then call inventory."""
        return call(Select(operation="select"))

    @server.tool()
    def inventory() -> CallToolResult:
        """List clip IDs and timing. Resume whole-folder still, motion and audio analysis.
        Check coverage again until complete before choosing highlights.
        """
        return call(Inventory(operation="inventory"))

    @server.tool()
    def excerpt(
        grant: Handle, clip: Handle, first: int, end: int, analyze: bool = True
    ) -> CallToolResult:
        """Inspect up to 15 seconds from source-relative first through exclusive end frames.
        Return the queued progress link now. Read the completed evidence using job_status.
        """
        return call(
            Excerpt(
                operation="excerpt",
                grant=grant,
                shot=Shot(clip=clip, first=first, end=end),
                analyze=analyze,
                background=True,
            )
        )

    @server.tool()
    def review_excerpts(grant: Handle, shots: ReviewShots) -> CallToolResult:
        """Queue up to 128 ranges for local audiovisual review. Reply with the progress link."""
        return call(ReviewExcerpts(operation="review_excerpts", grant=grant, shots=shots))

    @server.tool()
    def job_status(grant: Handle, job: Handle) -> CallToolResult:
        """Read a local editing job's progress and completed results for this grant."""
        return call(JobStatus(operation="job_status", grant=grant, job=job))

    @server.tool()
    def recommend(
        grant: Handle, evidence: Evidence, seconds: int, brief: str = ""
    ) -> CallToolResult:
        """Rank analyzed excerpts on the Mac. Explain the returned reasons for each chosen range.
        Pass the owner's editorial brief. If more frames are needed, analyze additional ranges.
        """
        return call(
            Recommend(
                operation="recommend", grant=grant, evidence=evidence, seconds=seconds, brief=brief
            )
        )

    @server.tool()
    def rough_cut(grant: Handle, shots: Shots) -> CallToolResult:
        """Queue a preview and timeline. Return the progress link and end the turn."""
        return call(Cut(operation="cut", grant=grant, shots=shots, background=True))

    @server.tool()
    def revise(grant: Handle, version: Handle, changes: Changes) -> CallToolResult:
        """Queue the requested edits to the named parent. Return the progress link."""
        return call(
            Revision(
                operation="revise", grant=grant, version=version, changes=changes, background=True
            )
        )

    @server.tool()
    def deliver(grant: Handle, version: Handle) -> CallToolResult:
        """Deliver the approved movie and request Final Cut import once for this cut version."""
        return call(Handoff(operation="deliver", grant=grant, version=version))

    @server.tool()
    def reconcile(grant: Handle, version: Handle) -> CallToolResult:
        """Choose re-exported XML on the Mac to verify the project, online media and frame cuts."""
        return call(Handoff(operation="reconcile", grant=grant, version=version))

    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("socket", type=Path)
    parser.add_argument(
        "--check-worker",
        action="store_true",
        help="Check the current editing protocol without accessing footage.",
    )
    args = parser.parse_args()
    if args.check_worker:
        try:
            problem = queue_problem(args.socket, None, time.monotonic() + 5, require_reel=True)
        except EditorConnectionError as exc:
            parser.exit(1, f"{exc}\n")
        if problem:
            parser.exit(1, f"{problem['next_step']}\n")
        print(f"Editing protocol {EDITING_PROTOCOL} ready.")
    else:
        create_server(args.socket).run(transport="stdio")
