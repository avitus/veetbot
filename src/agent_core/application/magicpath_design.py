"""Bound an explicit MagicPath instruction to discovery and a new personal draft."""

import re
from typing import Any

from agent_core.domain.agents import Principal
from agent_core.domain.events import EventEnvelope, NewEvent
from agent_core.domain.magicpath_request_grants import MAGICPATH_OWNER_TOOLS, PROJECT_LOOKUPS
from agent_core.domain.ordinary_message import message_needs_review
from agent_core.domain.policies import AuthorizationTurn, ProposedAction
from agent_core.domain.tools import ToolInvocation, ToolInvocationStatus
from agent_core.ports.persistence import RepositoryUnitOfWork

_PREFIX = "mcp.magicpath."
_DRAFT_SOURCES = MAGICPATH_OWNER_TOOLS | {"cockpit.read", "sandbox.run_code"}
_DESIGN = r"design|redesign|draw|create|make|build|mock up|sketch|prototype"
_LOOKUP = r"find|search|list|look up|inspect|view|show"
_DIRECT = re.compile(
    r"(?:^|[.!]\s+)(?:(?:can|could|would|will) you |i want you to )?(?:please )?"
    rf"(?:use magicpath (?:to |for )?(?P<verb>{_DESIGN}|{_LOOKUP})\b"
    rf"|(?:{_LOOKUP}) (?:me )?(?:my |the )?magicpath\b"
    rf"|(?P<leading>{_DESIGN}|{_LOOKUP})\b[^.!?]{{0,200}}?"
    r"\b(?:in|with|using|on) magicpath\b)",
    re.I,
)
_RESTRICTED = re.compile(
    r"\b(?:no|not|never|without|unless|if|until|later|only|before|instead|avoid|"
    r"wait|stop|cancel|hold|example|quote|said|says|hypothetically)\b|n['\u2019]t\b|[`“”\"]",
    re.I,
)


def _numeric(value: object) -> bool:
    return (
        isinstance(value, str) and 0 < len(value) <= 128 and value.isascii() and value.isdecimal()
    )


def _terms(value: object, instruction: str) -> bool:
    """A short search phrase from the owner's message, including singular forms."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[\w][\w .-]{0,99}", value) is not None
        and not message_needs_review(value)
        and re.search(rf"(?<!\w){re.escape(value)}s?(?!\w)", instruction, re.I) is not None
    )


def _read(method: str, args: dict[str, Any], instruction: str) -> bool:
    for key in ("projectId", "afterId", "createdBy", "componentId", "revisionId", "imageId"):
        if key in args and not _numeric(args[key]):
            return False
    if "limit" in args and (type(args["limit"]) is not int or not 1 <= args["limit"] <= 500):
        return False
    if "personal" in args and type(args["personal"]) is not bool:
        return False
    if method == "list_projects":
        offset = args.get("offset", 0)
        return (
            args.keys() <= {"limit", "offset", "personal"} and type(offset) is int and offset >= 0
        )
    if method == "search_components":
        return args.keys() <= {"query", "personal", "limit", "projectId", "afterId"} and _terms(
            args.get("query"), instruction
        )
    if method == "list_components":
        return (
            "projectId" in args
            and args.keys()
            <= {"projectId", "limit", "afterId", "createdBy", "sortBy", "order", "name"}
            and args.get("sortBy", "name") in ("name", "createdAt")
            and args.get("order", "asc") in ("asc", "desc")
            and ("name" not in args or _terms(args["name"], instruction))
        )
    if method == "get_canvas_context":
        return (
            "projectId" in args
            and args.keys() <= {"projectId", "limit", "view"}
            and args.get("view", "flat") in ("flat", "tree")
        )
    if method in ("get_project", "list_project_images"):
        return args.keys() == {"projectId"}
    if method in ("get_component_code_context", "view_component"):
        return "componentId" in args and args.keys() <= {"componentId", "revisionId"}
    if method == "view_canvas_image":
        return args.keys() == {"imageId"}
    return method == "get_selection" and not args


def _result(call: ToolInvocation) -> Any:
    data = call.structured_result or {}
    return data.get("result", data)


def _rows(call: ToolInvocation, collection: str) -> list[dict[str, Any]]:
    data = _result(call)
    if isinstance(data, dict):
        data = data.get(collection)
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _requested_ids(text: str, kind: str) -> set[str]:
    return set(re.findall(rf"\b{kind}(?:\s*id)?[\s:#=/]+([0-9]+)\b", text, re.I))


_MODIFIERS = ("me", "my|our|a|the|this|that", "current|selected|active|open", "magicpath")
_INTRO = "".join(rf"(?:(?:{words}) )?" for words in _MODIFIERS)


def _generic_reference(subject: str) -> bool:
    return (
        re.fullmatch(
            _INTRO + r"(?:project(?:(?:['\u2019]s)? canvas)?|canvas|selection)(?: please)?",
            subject,
        )
        is not None
    )


_PROJECT_ID = r"project(?:\s*id)?[\s:#=/]+([0-9]+)"
_OBJECT_ID = r"(?:component|image|revision) [0-9]+"


def _readings(phrase: str, endings: tuple[str, ...] = ()) -> tuple[set[str], set[str]]:
    """Keep literal names alongside grammatical readings."""
    names = {phrase}
    for words in _MODIFIERS:
        names |= {re.sub(rf"^(?:{words}) ", "", name) for name in names}
    targets = {match[1] for name in names if (match := re.fullmatch(_PROJECT_ID, name))}
    names |= {name.removeprefix("project ") for name in names if not name.endswith(" project")}
    names |= {name.removesuffix(" project") for name in names}
    names |= {name + ending for name in names for ending in endings}
    return names, targets


def _matches(phrase: str, rows: list[dict[str, Any]], endings: tuple[str, ...] = ()) -> set[str]:
    names, targets = _readings(phrase, endings)
    return targets | {row["id"] for row in rows if row["name"].strip().casefold() in names}


def _conflicting_evidence(
    calls: list[ToolInvocation], names: set[str], catalog: list[dict[str, Any]] | None
) -> bool:
    """Every observed literal must still resolve to its original project."""
    confirmed = {
        (row["id"], row["name"].strip().casefold())
        for row in catalog or []
        if row["name"].strip().casefold() in names
    }
    matched_ids = {project for project, _ in confirmed}
    for call in calls:
        if call.tool_name in PROJECT_LOOKUPS:
            rows = _rows(call, "projects")
        elif call.tool_name == _PREFIX + "get_project":
            rows = [_result(call)]
        else:
            continue
        for row in rows:
            name = row.get("name") if isinstance(row, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            literal = name.strip().casefold()
            project = row.get("id")
            relevant = literal in names or (isinstance(project, str) and project in matched_ids)
            if relevant and (not _numeric(project) or (project, literal) not in confirmed):
                return True
    return False


def _complete_projects(calls: list[ToolInvocation]) -> list[dict[str, Any]] | None:
    """An inconclusive listing cannot rule out a competing literal name."""
    projects = [call for call in calls if call.tool_name == _PREFIX + "list_projects"]
    if not projects:
        return None
    listing = max(projects, key=lambda item: (item.step_number, item.updated_at))
    args = listing.normalized_arguments or {}
    data = listing.structured_result or {}
    result = _result(listing)
    pages = (data, result) if isinstance(result, dict) else (data,)
    rows = _rows(listing, "projects")
    limit = args.get("limit")
    complete = any(
        page.get("hasMore") is False
        or (type(page.get("total")) is int and page["total"] == len(rows))
        for page in pages
    )
    if (
        listing.truncated
        or not _read("list_projects", args, "")
        or args.get("offset", 0) != 0
        or "personal" in args
        or not complete
        or (limit is not None and len(rows) > limit)
        or any(
            page.get("hasMore", False) is not False
            or page.get("nextCursor") is not None
            or page.get("nextOffset") is not None
            or page.get("total", len(rows)) != len(rows)
            for page in pages
        )
    ):
        return None
    if any(
        not _numeric(row.get("id"))
        or not isinstance(row.get("name"), str)
        or not row["name"].strip()
        for row in rows
    ):
        return None
    return rows


_ROLE = r"(?:project|canvas) (?:members|collaborators|contributors|editors|owners|users)"
_AUDIENCE = (
    r"(?:(?:the|my|our|all|other|new|current|existing|invited|external|guest|team|project|"
    r"canvas) )*"
    r"(?:members|collaborators|contributors|editors|owners|users|guests|viewers|commenters|admins|"
    r"administrators|designers|teammates|everyone|anyone|the team)"
)


def _describes_canvas(text: str) -> bool:
    """Distinguish what to inspect from a destination such as 'project Apollo'."""
    # An explicit possessive ends the unnamed reference before the detail.
    # An additional project reference still needs independent resolution.
    possessive = re.fullmatch(_INTRO + r"(?:project|canvas)['\u2019]s (.+)", text)
    if possessive:
        return not re.search(
            r"\b(?:projects?|canvases|canvas|named|called|id|in|from|to|for|on)\b", possessive[1]
        )
    # A detail phrase has a known head and qualifiers. Arbitrary lowercase
    # words after "my project" can be a literal name, e.g. "apollo dashboard".
    if re.fullmatch(
        r"(?:(?:me|when|which|who|what|how|the|my|our|last|recently) )*"
        + _ROLE
        + r"(?: (?:last|recently|have|had|edited|updated|changed|viewed|opened|modified))*",
        text,
    ):
        return True
    modifiers = (
        r"(?:(?:recent|latest|new|last|all|previous|current|pending|full|complete|entire) )*"
    )
    return (
        re.fullmatch(
            _INTRO
            + modifiers
            + r"(?:project|canvas)(?:['\u2019]s)? "
            + modifiers
            + r"(?:(?:activity|revision|version|change|edit|update|design|component|image|event|"
            r"sharing|access|visibility|security|privacy|export|collaboration|member) )?"
            r"(?:details|changes|updates|edits|activity|history|contents|information|"
            r"timeline|log|feed|progress|versions|revisions|assets|comments|layers|"
            r"overview|summary|status|components|images|settings|metadata|layout|design|"
            r"permissions|options|access|visibility|members|collaborators|owner)",
            text,
        )
        is not None
    )


def _generic_subject(
    subject: str, location: re.Match[str] | None, context: str, *, basic_canvas: bool
) -> bool:
    if location:
        left, relation, right = location.groups()
        if (
            basic_canvas
            and relation in {"for", "of"}
            and _describes_canvas(left)
            and re.fullmatch(_AUDIENCE, right)
        ):
            return True
        if _generic_reference(right):
            # The older ID-only canvas permission covers questions about an
            # unnamed project regardless of the requested details.
            if basic_canvas and (
                not re.search(r"\b(?:project|canvas)\b", left)
                or _describes_canvas(left)
                or re.fullmatch(
                    r"(?:me )?(?:when|which|who|what|how|why|where) (?:the |my |our )?"
                    + _ROLE
                    + r" (?!.*\b(?:project|canvas|named|called|id)\b)[a-z ]+",
                    left,
                )
            ):
                return True
            return (
                _generic_reference(left)
                or re.fullmatch(
                    _INTRO
                    + r"(?:details|contents|information|overview|summary|status|components|images)",
                    left,
                )
                is not None
            )
        # The owner can restate the PR panel's subject in full. Initials
        # alone would also accept unrelated names like "Product Roadmap".
        return (
            relation == "for"
            and right == "pull requests"
            and re.fullmatch(r"(?:it|this|that) with an? [\w -]+ layout", left) is not None
            and re.search(r"\b(?:pr|pull request) (?:panel|screen|page|widget)\b", context)
            is not None
        )
    return (
        _generic_reference(subject)
        or (basic_canvas and _describes_canvas(subject))
        or subject in {"design", "the design", "projects", "my projects", "it", "this", "that"}
        or re.fullmatch(_OBJECT_ID, subject) is not None
    )


def _split_endings(subject: str) -> tuple[str, tuple[str, ...]]:
    """Keep the literal separator and endings as well as the unpunctuated name."""
    endings: set[str] = set()
    service = r"\b(?:in|with|using|on) magicpath$"
    polite = r"\bplease$"
    for pattern in (polite, service, polite):
        if ending := re.search(pattern, subject):
            prefix = subject[: ending.start()]
            subject = prefix.rstrip(" ,;:.!?\u2013\u2014-")
            separator = prefix[len(subject) :]
            variants = {separator + ending[0], " " + ending[0]}
            endings |= {part + tail for part in variants for tail in endings | {""}}
            # In "Ship It!, please" the exclamation point can end the name.
            endings.update(separator[:i] for i in range(1, len(separator.rstrip()) + 1))
    return subject, tuple(endings)


_DAY = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_TIME_UNIT = r"(?:minute|hour|day|weekday|weekend|week|month|quarter|year)s?"
_COUNT = r"(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|few|several|couple of)"
_PERIOD = re.compile(
    r" (?:since |on |during |over |in |within |throughout )?(?:the )?"
    r"(?:recently|lately|so far|just now|earlier|tonight|"
    rf"(?:today|yesterday|(?:(?:last|this) )?{_DAY})"
    r"(?: (?:morning|afternoon|evening|night))?|"
    rf"(?:this|last|past|previous|current)(?: {_COUNT})? "
    rf"(?:{_TIME_UNIT}|morning|afternoon|evening|night)|"
    rf"{_COUNT} {_TIME_UNIT} ago)$"
)
_LOCATION = re.compile(r"(.+?) (in|from|of|for|about|on) (.+)")
_PASSIVE_ACTIVITY = re.compile(
    r"((?:me )?(?:(?:when|where|why|how|how often|how many times|how recently|how long ago) )?"
    r"(?:(?:was|is|has|had) )?(?:my|our|this|that|the) (?:current |active |selected )?"
    r"(?:magicpath )?(?:project|canvas))"
    r" (?:was |is |has |had )?(?:ever |recently )?(?:been )?"
    r"(?:(?:last|first|recently|ever|originally) )?"
    r"(?:updated|created|modified|changed|edited|opened|accessed|viewed|saved|published|"
    r"shared|exported|renamed|revised|archived|restored|deleted|duplicated|moved|closed)"
)
_ACTOR = re.compile(
    r" by (?!.*\b(?:projects?|canvas|named|called|id|in|on|of|to|for|from|with|using|at|into)\b)"
    r"[^\W\d_][\w'\u2019-]*(?: [^\W\d_][\w'\u2019-]*){0,7}$"
)


def _passive_readings(subject: str) -> list[str]:
    """Preserve each possible name boundary in an activity question."""
    if not re.search(r"\b(?:when|where|why|how|was|is|has|had)\b", subject):
        return []
    readings = [subject]
    # The time can precede or follow the actor. Only consume an actor
    # after establishing an unnamed subject and a passive activity.
    if actor := _ACTOR.search(subject):
        readings.append(subject[: actor.start()])
        if period := _PERIOD.search(readings[-1]):
            readings.append(readings[-1][: period.start()])
    activity = _PASSIVE_ACTIVITY.fullmatch(readings[-1])
    if not activity:
        return []
    readings.append(activity[1])
    return readings


def _punctuated(endings: tuple[str, ...], punctuation: str) -> tuple[str, ...]:
    return endings + tuple(
        ending + punctuation[:i]
        for ending in ("", *endings)
        for i in range(1, len(punctuation) + 1)
    )


def _destinations(
    subject: str, calls: list[ToolInvocation], context: str, *, basic_canvas: bool
) -> set[str] | None:
    """None permits discovery. An empty set means the target could not be established."""
    # Keep the possible boundary between name punctuation and sentence
    # punctuation. Unusually long runs of punctuation require approval.
    if re.search(r"[^\w\s]{17}", subject):
        return set()
    stem = subject.rstrip(".!?")
    punctuation = subject[len(stem) :]
    subject, endings = _split_endings(stem)
    original, original_endings = subject, endings
    alternatives: set[str] = set()
    if basic_canvas and (period := _PERIOD.search(subject)):
        # Time qualifies activity. Without a detail or question, "my
        # project Yesterday" can still be a name. Retain both readings
        # when comparing with actual catalog evidence.
        earlier = subject[: period.start()]
        if not _generic_reference(earlier) and re.search(
            r"\b(?:who|when|what|which|how|activity|history|timeline|changes?|updates?|"
            r"edits?|revisions?|versions?|comments?|access|edited|viewed|updated|"
            r"modified|changed|opened|shared|accessed|was|is|has|had)\b",
            earlier,
        ):
            alternatives.add(subject)
            subject = earlier
            endings += tuple(period[0] + tail for tail in ("", *endings))
    # Only questions with an auxiliary or interrogative qualify. A
    # bare "my project Last Updated" remains a possible named target.
    passive = _passive_readings(subject) if basic_canvas else []
    for shortened in passive[1:]:
        alternatives.add(subject)
        suffix = subject[len(shortened) :]
        subject = shortened
        endings += tuple(suffix + tail for tail in ("", *endings))
    location = _LOCATION.fullmatch(subject)
    # Parse the entire original destination independently. A time phrase
    # can follow "in" directly, or be the whole name after "my project".
    time_location = _LOCATION.fullmatch(original) if original != subject else None
    removed_location = time_location is not None and location is None
    detail = None
    if basic_canvas:
        # A question can end directly in an unnamed reference ("who edited
        # my project"). Leave any following name in the destination.
        detail = re.fullmatch(r"(.+)( )((?:my|our|this|that|the) .+)", subject)
        if detail and _generic_reference(detail[3]):
            location = location or detail
        else:
            detail = None
    generic = bool(passive) or _generic_subject(
        subject, location, context, basic_canvas=basic_canvas
    )
    if detail and detail is not location:
        generic |= _generic_subject(subject, detail, context, basic_canvas=True)
    qualified = bool(endings)
    endings = _punctuated(endings, punctuation)
    rows = _complete_projects(calls)
    names, _ = _readings(subject, endings)
    literals = alternatives.copy()
    for phrase in alternatives:
        if full_location := _LOCATION.fullmatch(phrase):
            literals.add(full_location[3])
        if detail:
            literals.add(phrase[detail.start(3) :])
    if literals:
        original_endings = _punctuated(original_endings, punctuation)
        for literal in literals:
            names.update(_readings(literal, original_endings)[0])
    for reading in (location, detail):
        if reading:
            names.update(_readings(reading[1])[0])
            names.update(_readings(reading[3], endings)[0])
    if _conflicting_evidence(calls, names, rows):
        return set()
    if rows is None:
        if generic and (basic_canvas or not qualified):
            return None
        # Only ID-only instructions can rule out a competing name without a listing.
        direct = re.fullmatch(rf"(?:{_OBJECT_ID}(?: and {_OBJECT_ID})* in )?{_PROJECT_ID}", subject)
        return {direct[1]} if direct and not qualified else set()

    targets = _matches(subject, rows, endings)
    for literal in literals:
        targets.update(_matches(literal, rows, original_endings))
    # A matching prefix alone cannot supply a missing destination.
    if (
        removed_location
        and targets
        and time_location
        and not (
            _matches(time_location[3], rows, original_endings)
            or _matches(original, rows, original_endings)
        )
    ):
        return set()
    if location:
        # A name preceding the preposition can veto a conflicting destination,
        # but cannot substitute for a missing one.
        prefix = _matches(location[1], rows)
        if (
            not targets
            and not prefix
            and location[1].endswith(" project")
            and not _generic_reference(location[1])
        ):
            return set()
        targets.update(_matches(location[3], rows, endings))
        if detail and detail is not location:
            prefix.update(_matches(detail[1], rows))
            targets.update(_matches(detail[3], rows, endings))
        if prefix and prefix != targets:
            return set()
    if generic and not targets:
        return None
    return targets if len(targets) == 1 else set()


def _project_scope(
    text: str, calls: list[ToolInvocation], bound: EventEnvelope | None, *, basic_canvas: bool
) -> set[str] | None:
    text = text.casefold()
    verb = re.search(rf"\b(?:{_DESIGN}|{_LOOKUP}|open)\s+(.+)$", text)
    targets = _destinations(
        verb[1] if verb else text,
        calls,
        text[: verb.start(1)] if verb else "",
        basic_canvas=basic_canvas,
    )
    if bound is None:
        return targets
    binding = {bound.payload["project_id"]}
    return binding if targets is None else targets & binding


def _read_in_scope(
    method: str,
    args: dict[str, Any],
    calls: list[ToolInvocation],
    scope: set[str] | None,
    text: str,
) -> bool:
    if method == "list_projects":
        return True
    if "projectId" in args:
        if scope is not None:
            return args["projectId"] in scope
        if method == "get_canvas_context" and args.keys() == {"projectId"}:
            return True
        return any(
            row.get("id") == args["projectId"]
            for call in calls
            if call.tool_name in PROJECT_LOOKUPS
            for row in _rows(call, "projects")
        )
    if method in {"get_selection", "search_components"}:
        return scope is None

    image = method == "view_canvas_image"
    key = "imageId" if image else "componentId"
    for kind in ("image",) if image else ("component", "revision"):
        requested = _requested_ids(text, kind)
        if requested and requested != {args.get(kind + "Id")}:
            return False
    sources = (
        {_PREFIX + "list_project_images"}
        if image
        else {
            _PREFIX + "list_components",
            _PREFIX + "search_components",
        }
    )
    for call in calls:
        if call.tool_name not in sources:
            continue
        project = (call.normalized_arguments or {}).get("projectId")
        if scope is not None and (not _numeric(project) or project not in scope):
            continue
        for row in _rows(call, "images" if image else "components"):
            origin = row.get("projectId", project)
            if not _numeric(origin) or (project is not None and project != origin):
                continue
            if row.get(key, row.get("id")) != args[key]:
                continue
            if "revisionId" not in args or args["revisionId"] == row.get("revisionId"):
                return True
    return False


def _private_project(calls: list[ToolInvocation], project: str) -> bool:
    for call in sorted(calls, key=lambda item: (item.step_number, item.updated_at), reverse=True):
        if call.tool_name == _PREFIX + "get_project":
            rows = [_result(call)]
        elif call.tool_name == _PREFIX + "list_projects":
            rows = _rows(call, "projects")
        else:
            continue
        matching = [row for row in rows if isinstance(row, dict) and row.get("id") == project]
        if matching:
            return not call.truncated and all(
                row.get("ownerType") == "personal"
                and row.get("isSharingEnabled") is False
                and row.get("allowPublicListing") is False
                and row.get("isLibrary") is False
                for row in matching
            )
    return False


def _safe_content(value: object) -> bool:
    if isinstance(value, str):
        return not message_needs_review(value)
    if isinstance(value, dict):
        return all(_safe_content(k) and _safe_content(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_safe_content(v) for v in value)
    return isinstance(value, int | float)


def _new_shape(shape: object) -> bool:
    return (
        isinstance(shape, dict)
        and {"type", "x", "y"} <= shape.keys()
        and shape.keys()
        <= {"type", "x", "y", "w", "h", "end", "geo", "name", "text", "style", "parentShapeId"}
        and shape["type"] in ("geo", "text", "note", "arrow", "line", "frame")
        and isinstance(shape.get("style", {}), dict)
        and shape.get("style", {}).keys()
        <= {"color", "fill", "dash", "size", "font", "align", "verticalAlign", "textAlign"}
        and isinstance(shape.get("end", {}), dict)
        and shape.get("end", {}).keys() <= {"x", "y"}
        and _safe_content(shape)
    )


def _new_component(args: dict[str, Any]) -> bool:
    return (
        "projectId" in args
        and args.keys()
        <= {"projectId", "name", "width", "height", "idempotencyKey", "applyAttachedDesignSystem"}
        and _safe_content({k: v for k, v in args.items() if k != "projectId"})
    )


def _inline_files(args: dict[str, Any]) -> bool:
    files = args.get("files")
    return (
        args.keys() <= {"codeSessionId", "width", "height", "files", "waitForSeconds"}
        and isinstance(files, list)
        and 1 <= len(files) <= 30
        and all(
            isinstance(file, dict)
            and file.keys() == {"path", "content"}
            and isinstance(file["path"], str)
            and re.fullmatch(
                r"src/(?:App\.tsx|index\.css|components/generated/(?:[\w-]+/)*[\w-]+\.(?:tsx?|css))",
                file["path"],
            )
            and isinstance(file["content"], str)
            and not message_needs_review(file["content"])
            for file in files
        )
    )


async def requested_design_step(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    action: ProposedAction,
    source: EventEnvelope,
    instruction: str,
    turn: AuthorizationTurn,
    *,
    canvas_read: bool = False,
) -> str | None:
    """Return a covered step under session admission, with its project bound once."""
    text = " ".join(instruction.split())
    match = _DIRECT.search(text)
    if not canvas_read and (not match or _RESTRICTED.search(text) or message_needs_review(text)):
        return None
    method = action.name.removeprefix(_PREFIX)
    args = action.arguments
    history = await uow.invocations.list_for_run(action.run_id, principal)
    calls = [
        call
        for call in history
        if call.status is ToolInvocationStatus.SUCCEEDED
        and call.server_id == "magicpath"
        and call.tool_version == action.version
        and call.created_at >= source.created_at
        and call.step_number < action.step_number
    ]
    binding = f"magicpath-draft:{action.run_id}:{source.sequence}"
    bound = await uow.events.get_by_derivation(binding, principal)
    scope = _project_scope(text, calls, bound, basic_canvas=canvas_read)
    if _read(method, args, text):
        # An explicit search phrase authorizes discovery alone. It cannot supply
        # a project argument or override a draft binding.
        if (
            method == "search_components"
            and bound is None
            and "projectId" not in args
            and not any(call.tool_name in PROJECT_LOOKUPS for call in calls)
            and not re.search(r"\b(?:project|in|from|of)\b", args["query"], re.I)
            and re.fullmatch(
                r"(?:please )?use magicpath to (?:find|search(?: for)?) "
                rf"{re.escape(args['query'])}[.!?]?",
                text,
                re.I,
            )
        ):
            return "canvas_read"
        return "canvas_read" if _read_in_scope(method, args, calls, scope, text) else None
    if not match or canvas_read:
        return None
    verb = (match["verb"] or match["leading"] or "").lower()
    if not re.fullmatch(_DESIGN, verb):
        return None
    if verb in {"create", "make", "build"} and not re.search(
        r"\b(?:design|draft|mockup|screen|page|component|prototype|widget|shape|layout|dashboard|ui)\b",
        text,
        re.I,
    ):
        return None
    if (
        turn.earlier_turn_untrusted
        or turn.conversation_has_user_attachments
        or turn.conversation_compacted
        or not (turn.tool_names <= _DRAFT_SOURCES)
    ):
        return None
    if any(call.tool_name not in _DRAFT_SOURCES for call in history):
        return None
    if method == "get_component_build_status":
        if (
            args.keys() == {"jobId"}
            and args["jobId"]
            and any(
                call.tool_name == _PREFIX + "submit_component_code"
                and isinstance(_result(call), dict)
                and _result(call).get("jobId") == args["jobId"]
                for call in calls
            )
        ):
            return "canvas_read"
        return None
    if method == "submit_component_code":
        if (
            not bound
            or scope != {bound.payload["project_id"]}
            or not _private_project(calls, bound.payload["project_id"])
            or not args.get("codeSessionId")
            or not _inline_files(args)
        ):
            return None
        if any(
            call.tool_name == _PREFIX + "start_component_code_session"
            and _new_component(call.normalized_arguments or {})
            and (call.normalized_arguments or {}).get("projectId") == bound.payload["project_id"]
            and isinstance(_result(call), dict)
            and _result(call).get("codeSessionId") == args["codeSessionId"]
            and _result(call).get("projectId", bound.payload["project_id"])
            == bound.payload["project_id"]
            for call in calls
        ):
            return "magicpath_draft"
        return None
    project = args.get("projectId")
    if (
        not isinstance(project, str)
        or not _numeric(project)
        or (scope is not None and project not in scope)
        or not _private_project(calls, project)
    ):
        return None
    if method == "create_canvas_shapes":
        if not (
            args.keys() == {"projectId", "shapes"}
            and isinstance(args["shapes"], list)
            and 1 <= len(args["shapes"]) <= 50
            and all(_new_shape(shape) for shape in args["shapes"])
        ):
            return None
    elif method != "start_component_code_session" or not _new_component(args):
        return None
    if bound is None:
        bound = await uow.events.append(
            NewEvent(
                session_id=action.session_id,
                run_id=action.run_id,
                actor_type="application",
                event_type="magicpath.draft.project_bound",
                derivation_key=binding,
                payload={"project_id": project},
            )
        )
    return "magicpath_draft" if bound.payload.get("project_id") == project else None
