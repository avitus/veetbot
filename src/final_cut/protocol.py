"""Closed, revalidated request vocabulary at both ends of the private socket."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from final_cut.plan import Change, Handle, Shot, Strict

EDITING_PROTOCOL = 1


class Capabilities(Strict):
    operation: Literal["capabilities"]


class ListAnalyzers(Strict):
    operation: Literal["list_analyzers"]


class AnalyzeRange(Strict):
    operation: Literal["analyze_range"]
    grant: Handle
    task: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*[.][a-z][a-z0-9_]*$", max_length=100)]
    shot: Shot


class Select(Strict):
    operation: Literal["select"]


class Inventory(Strict):
    operation: Literal["inventory"]


class Excerpt(Strict):
    operation: Literal["excerpt"]
    grant: Handle
    shot: Shot
    analyze: bool = True
    background: bool = False


Evidence = Annotated[list[Handle], Field(min_length=1, max_length=64)]


class Recommend(Strict):
    operation: Literal["recommend"]
    grant: Handle
    evidence: Evidence
    seconds: Annotated[int, Field(ge=1, le=600)]
    brief: Annotated[str, Field(max_length=1200)] = ""


class HighlightReel(Strict):
    catalog_only: bool = False
    operation: Literal["highlight_reel"]
    receipt_id: Handle | None = None
    grant: Handle | None = None
    seconds: Annotated[int, Field(ge=1, le=600)]
    brief: Annotated[str, Field(max_length=1200)] = ""


class ReviewExcerpts(Strict):
    operation: Literal["review_excerpts"]
    grant: Handle
    shots: Annotated[list[Shot], Field(min_length=1, max_length=128)]


class JobStatus(Strict):
    operation: Literal["job_status"]
    grant: Handle
    job: Handle


class RetryPublication(Strict):
    operation: Literal["retry_publication"]
    grant: Handle
    job: Handle


class Cut(Strict):
    operation: Literal["cut"]
    background: bool = False
    grant: Handle
    shots: Annotated[list[Shot], Field(min_length=1, max_length=64)]


class Revision(Strict):
    operation: Literal["revise"]
    background: bool = False
    grant: Handle
    version: Handle
    changes: Annotated[list[Change], Field(min_length=1, max_length=64)]


class Handoff(Strict):
    operation: Literal["deliver", "reconcile"]
    grant: Handle
    version: Handle


Request = Annotated[
    Capabilities
    | ListAnalyzers
    | AnalyzeRange
    | Select
    | Inventory
    | Excerpt
    | Recommend
    | Cut
    | Revision
    | Handoff
    | ReviewExcerpts
    | HighlightReel
    | JobStatus
    | RetryPublication,
    Field(discriminator="operation"),
]
REQUEST = TypeAdapter[Request](Request)
