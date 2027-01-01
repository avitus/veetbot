"""Conversation-title and project-scope normalization."""

from agent_core.domain.sessions import conversation_title, project_scope


def test_conversation_title_collapses_whitespace_and_caps_length() -> None:
    title = conversation_title("  Restore\n\tthis   conversation " + "x" * 100)

    assert title is not None
    assert title.startswith("Restore this conversation ")
    assert len(title) == 64
    assert conversation_title(" \n\t ") is None


def test_project_scope_normalizes_padded_metadata() -> None:
    assert project_scope({"project_scope": "  project-a \n"}) == "project-a"
    assert project_scope({"project_scope": " \n\t "}) == "general"
