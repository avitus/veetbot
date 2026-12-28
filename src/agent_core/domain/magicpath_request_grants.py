"""The bounded MagicPath design offer carried by a tool-name approval card."""

from datetime import datetime
from typing import Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

MagicPathToolName = Literal[
    "mcp.magicpath.get_active_projects",
    "mcp.magicpath.list_projects",
    "mcp.magicpath.get_canvas_context",
    "mcp.magicpath.create_canvas_shapes",
]
MAGICPATH_TOOLS: Final = frozenset(get_args(MagicPathToolName))
# Exact methods checked against the pinned catalog. This is deliberately
# separate from the four methods on the earlier request approval card.
MAGICPATH_OWNER_TOOLS: Final = MAGICPATH_TOOLS | {
    "mcp.magicpath.search_components",
    "mcp.magicpath.list_components",
    "mcp.magicpath.get_project",
    "mcp.magicpath.list_project_images",
    "mcp.magicpath.get_component_code_context",
    "mcp.magicpath.view_component",
    "mcp.magicpath.view_canvas_image",
    "mcp.magicpath.get_selection",
    "mcp.magicpath.start_component_code_session",
    "mcp.magicpath.submit_component_code",
    "mcp.magicpath.get_component_build_status",
}
PROJECT_LOOKUPS: Final = frozenset(
    {"mcp.magicpath.get_active_projects", "mcp.magicpath.list_projects"}
)
MAGICPATH_ENDPOINT: Final = "https://api.magicpath.ai/mcp"
MAGICPATH_GRANT_CREATED: Final = "magicpath.request_grant.created"


class MagicPathRequestGrantOffer(BaseModel):
    """The pinned catalog, login and optional project already named on the card."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: MagicPathToolName
    duration_seconds: Literal[7200] = 7200
    summary: str = Field(min_length=1, max_length=1024)
    catalog_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    signed_in_at: datetime
    project_id: str | None = Field(default=None, min_length=1, max_length=128)
