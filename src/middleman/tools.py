"""The middle-man's tool catalogue (#063 MM5a step 1; brief decisions 5 to 7). Pure data.

Standard library only: `src/mcp_server.py` imports this module when it runs as a script with
`SC_AGENT_ROLE=middleman` to list a session's tools, and it must not pull in the read rules, the
ledger, the scheduler or Qt. It is also deliberately **not** `src/orchestration/tool_specs.py`: the
middle-man has its own small catalogue, its own validator (a copy that checks the same schema
keywords) and its own routes, so it can't reach an orchestration tool by construction, and an
orchestration agent can't reach one of these (plan §2 "The session's base").

A `ToolSpec` has a `name`, a one-line `description`, the JSON `input_schema` of its arguments, the
`engines` whose sessions get the tool and a `timeout_sec`. Every tool in the catalogue is read-only,
so none takes a `request_id`; a body that carries one is accepted and its id ignored by the bridge
(decision 7), because replay matters only for a tool that changes something.

The catalogue in this phase (decision 1):

- `list_files` and `search_files`, for AGY only (plan decision 25).
- `look`, for both Claude and AGY (#063 MM5b): takes a screenshot of the monitor under the mouse.
  With it, Claude gets a token, an MCP config and an allow rule.
- A session with no known engine is offered no tool (fail closed), as for the orchestration tools
  that are for some engines only.

The schemas use only the keywords `validate_args` understands: `type`, `properties`, `required`,
`additionalProperties`, `items`, `enum`, `minLength`/`maxLength`, `minItems`/`maxItems`,
`minimum`/`maximum`. The numeric bounds here are the ones `src/middleman/files.py` enforces again
on its own (a test keeps the two in step).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# The MCP server and the bridge name the server this way; Claude's allow rules are
# `mcp__<server>__<tool>`, AGY's grants `mcp(<server>/<tool>)`.
MCP_SERVER_NAME = "shadow-cursor"

# The spec's budget for one call: the file tools stop their own walk at 20 s, and the bridge waits
# `timeout_sec` plus a few seconds. AGY ends an MCP call at 180 s.
TOOL_TIMEOUT_SEC = 30

PATH_MAX_CHARS = 1_000
MAX_FILE_BYTES = 1_048_576


class InvalidArguments(ValueError):
    """The arguments don't match the tool's schema. `field` names the first that fails (the
    argument's name; empty for the object as a whole); the message says why."""

    def __init__(self, message: str, field: str = ""):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any] = field(hash=False)
    engines: tuple[str, ...] = ()
    timeout_sec: int = TOOL_TIMEOUT_SEC
    needs_orchestrator: bool = False

    def serves(self, engine: str | None, *, orchestrator_enabled: bool | None = None) -> bool:
        """The tool is offered to a session on `engine`. Never offered when the engine isn't known
        (fail closed). Tools that require the orchestrator are never offered while it is off (#169)."""
        if engine is None or engine not in self.engines:
            return False
        if self.needs_orchestrator:
            if orchestrator_enabled is None:
                from src.config import ORCHESTRATION_CONFIG
                orchestrator_enabled = ORCHESTRATION_CONFIG.enabled
            if not orchestrator_enabled:
                return False
        return True

    def mcp_entry(self) -> dict[str, Any]:
        """The MCP `tools/list` entry: name, description and `inputSchema`."""
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema}


def _spec(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: tuple[str, ...],
    *,
    engines: tuple[str, ...],
    timeout_sec: int = TOOL_TIMEOUT_SEC,
    needs_orchestrator: bool = False,
) -> ToolSpec:
    schema = {"type": "object", "properties": dict(properties), "required": list(required), "additionalProperties": False}
    return ToolSpec(
        name=name,
        description=description,
        input_schema=schema,
        engines=tuple(engines),
        timeout_sec=timeout_sec,
        needs_orchestrator=needs_orchestrator,
    )


_FOLDER = {
    "type": "string",
    "minLength": 1,
    "maxLength": PATH_MAX_CHARS,
    "description": "The folder's absolute path (a drive letter, such as C:\\work\\repo\\src). It must be inside "
                   "a folder you may read.",
}

_FILE = {
    "type": "string",
    "minLength": 1,
    "maxLength": PATH_MAX_CHARS,
    "description": "The file's absolute path (a drive letter, such as C:\\work\\repo\\src\\app.py). It must be inside "
                   "a folder you may read.",
}

TOOL_SPECS: tuple[ToolSpec, ...] = (
    _spec(
        "list_files",
        "Lists the files and folders in a folder you may read, down to a depth you choose, sorted, at most 500 "
        "entries. It never shows secrets, ignored files or links, and says only that something was left out "
        "(\"hidden\"). Reads nothing and changes nothing; use view_file to read one file.",
        {
            "folder": _FOLDER,
            "depth": {
                "type": "integer", "minimum": 1, "maximum": 5,
                "description": "How many levels down to list (1 is the folder's own entries; default 1).",
            },
        },
        ("folder",),
        engines=("agy", "pi"),
    ),
    _spec(
        "search_files",
        "Searches the text files in a folder you may read for a literal string (not a regular expression) and "
        "returns each matching line with its file and line number. It skips secrets, ignored files, links, "
        "binary files and files over 1 MB. Reads nothing else and changes nothing.",
        {
            "folder": _FOLDER,
            "text": {
                "type": "string", "minLength": 1, "maxLength": 200,
                "description": "The text to look for, exactly as written (1 to 200 characters). Characters such as "
                               "* . ( [ mean themselves.",
            },
            "name": {
                "type": "string", "minLength": 1, "maxLength": 200,
                "description": "Optional. Only search files whose name matches this pattern: * is any run of "
                               "characters and ? is one character (for example *.py).",
            },
            "case_sensitive": {
                "type": "boolean",
                "description": "Match the text's upper and lower case exactly (default false).",
            },
            "max_results": {
                "type": "integer", "minimum": 1, "maximum": 200,
                "description": "The most matching lines to return (default 50).",
            },
        },
        ("folder", "text"),
        engines=("agy", "pi"),
    ),
    _spec(
        "fetch_url",
        "Reads a public web page (http or https) and returns its title, text and links. Use search_web to find pages; use this to read one.",
        {
            "url": {
                "type": "string", "minLength": 1, "maxLength": 2_000,
                "description": "The full http or https URL of the page to read (1 to 2,000 characters).",
            },
            "max_chars": {
                "type": "integer", "minimum": 1_000, "maximum": 100_000,
                "description": "Optional. The most characters of page text to return (1,000 to 100,000; default 20,000).",
            },
        },
        ("url",),
        engines=("agy", "pi"),
        timeout_sec=45,
    ),
    _spec(
        "web_search",
        "Searches the web and returns the top results, each with its title, address and a short extract. Use fetch_url to read one.",
        {
            "query": {
                "type": "string", "minLength": 1, "maxLength": 500,
                "description": "What to search for (1 to 500 characters).",
            },
            "max_results": {
                "type": "integer", "minimum": 1, "maximum": 10,
                "description": "Optional. The most results to return (1 to 10; default 5).",
            },
        },
        ("query",),
        engines=("pi",),
        timeout_sec=45,
    ),
    _spec(
        "read_file",
        "Reads the text of a file in a folder you may read, at most 1 MB. It never reads secrets, ignored files, "
        "links, or binary files. Reads nothing else and changes nothing.",
        {
            "path": _FILE,
            "max_bytes": {
                "type": "integer", "minimum": 1, "maximum": MAX_FILE_BYTES,
                "description": "Optional. The most bytes to read (1 to 1,048,576; default 1,048,576).",
            },
        },
        ("path",),
        engines=("pi",),
    ),
    _spec(
        "look",
        "Takes a screenshot of the monitor under the user's mouse. Shadow Cursor's own windows are not in it, "
        "and the user sees each look.",
        {},
        (),
        engines=("claude", "agy", "pi"),
        timeout_sec=15,
    ),
    _spec(
        "propose_elevation",
        "Proposes handing the task to Shadow Cursor's orchestrator to carry out multi-step coding work. "
        "Shows a card to the user, who decides whether to approve or decline it. Nothing starts until "
        "the user approves. Never say the work has started; say what you proposed and that it waits for their approval.",
        {
            "goal": {
                "type": "string",
                "minLength": 1,
                "maxLength": 300,
                "description": "One sentence describing the goal for the orchestrator (1 to 300 characters).",
            },
            "notes": {
                "type": "string",
                "maxLength": 4_000,
                "description": "Optional notes for the orchestrator explaining context, files, or requirements (up to 4,000 characters).",
            },
            "artifacts": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 5,
                "description": "Optional list of up to 5 artifact IDs to attach to the elevation.",
            },
        },
        ("goal",),
        engines=("claude", "agy", "pi"),
        timeout_sec=15,
        needs_orchestrator=True,
    ),
    _spec(
        "create_artifact",
        "Creates a Markdown document saved in Shadow Cursor's folder and shown to the user as a row "
        "they can open or save. You cannot choose where the file is saved.",
        {
            "title": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": "The title of the document (1 to 120 characters).",
            },
            "content": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200_000,
                "description": "The Markdown content of the document (1 to 200,000 characters).",
            },
        },
        ("title", "content"),
        engines=("claude", "agy", "pi"),
    ),
    _spec(
        "update_artifact",
        "Adds a new version to an existing document. Saved in Shadow Cursor's folder and shown to the user as a row "
        "they can open or save. You cannot choose where the file is saved.",
        {
            "artifact_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "The ID of the document to revise (1 to 100 characters).",
            },
            "content": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200_000,
                "description": "The full new Markdown content of the document (1 to 200,000 characters).",
            },
        },
        ("artifact_id", "content"),
        engines=("claude", "agy", "pi"),
    ),
    _spec(
        "list_artifacts",
        "Lists documents created in Shadow Cursor, newest first, showing id, title, latest version, date, and first line.",
        {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": "The most documents to return (1 to 50; default 20).",
            },
        },
        (),
        engines=("claude", "agy", "pi"),
    ),
    _spec(
        "read_artifact",
        "Reads an artifact by ID and optional version: for a document, returns its Markdown content; "
        "for a figure, returns its spec and the rendered PNG image (or its path to open with view_file).",
        {
            "artifact_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "The ID of the artifact to read (1 to 100 characters).",
            },
            "version": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": "Optional version to read (1 to 50; default is latest).",
            },
        },
        ("artifact_id",),
        engines=("claude", "agy", "pi"),
    ),
    _spec(
        "create_figure",
        "Creates a figure (graph, plot, chart) described as a declarative JSON spec. "
        "The app checks the spec and draws it as an artifact. "
        "The spec may hold: x limits/label/log, y limits/label/log, functions (expr in x), "
        "series (points, line/scatter), bars (categories, groups), shade (under/between), "
        "marked points, annotations, title, legend, grid.",
        {
            "title": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": "The title of the figure (1 to 120 characters).",
            },
            "spec": {
                "type": "object",
                "maxJsonChars": 200_000,
                "description": "The figure specification object (max 200,000 characters as JSON).",
            },
        },
        ("title", "spec"),
        engines=("claude", "agy", "pi"),
    ),
    _spec(
        "update_figure",
        "Adds a new version to an existing figure with an updated specification. "
        "The app checks the spec and redraws it as an artifact. You cannot choose where the file is saved.",
        {
            "artifact_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "The ID of the figure to revise (1 to 100 characters).",
            },
            "spec": {
                "type": "object",
                "maxJsonChars": 200_000,
                "description": "The new figure specification object (max 200,000 characters as JSON).",
            },
        },
        ("artifact_id", "spec"),
        engines=("claude", "agy", "pi"),
    ),
)

SPECS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


def get_spec(name: str) -> ToolSpec | None:
    return SPECS_BY_NAME.get(name) if isinstance(name, str) else None


def tools_for(engine: str | None) -> list[ToolSpec]:
    """The specs a middle-man session on `engine` gets, in catalogue order. None for an engine with
    no tool (Claude, in this phase) and for an unknown engine."""
    return [spec for spec in TOOL_SPECS if spec.serves(engine)]


def tool_names(engine: str | None) -> tuple[str, ...]:
    """The tool names a session on `engine` gets: its AGY grants, its Claude allow rules, its
    instructions and the bridge's check all come from this."""
    return tuple(spec.name for spec in tools_for(engine))


def mcp_tool_list(engine: str | None) -> list[dict[str, Any]]:
    """MCP `tools/list` entries for `engine` (the MCP server lists these; the bridge enforces)."""
    return [spec.mcp_entry() for spec in tools_for(engine)]


# ---- argument validation (by hand: no new dependency) -----------------------------------------


def _type_ok(value, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _check(value, schema: dict, path: str) -> None:
    expected = schema.get("type")
    if expected is not None and not _type_ok(value, expected):
        raise InvalidArguments(f"{path or 'the arguments'} must be of type {expected}", field=path)
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidArguments(f"{path} must be one of {schema['enum']}", field=path)
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise InvalidArguments(f"{path} must be at least {schema['minLength']} character(s) long", field=path)
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise InvalidArguments(
                f"{path} is {len(value):,} characters long; the limit is {schema['maxLength']:,}", field=path,
            )
    if expected in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidArguments(f"{path} must be at least {schema['minimum']}", field=path)
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidArguments(f"{path} must be at most {schema['maximum']}", field=path)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise InvalidArguments(f"{path} needs at least {schema['minItems']} item(s)", field=path)
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise InvalidArguments(f"{path} has {len(value)} items; the limit is {schema['maxItems']}", field=path)
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                _check(item, items, f"{path}[{index}]")
    if isinstance(value, dict) and (expected == "object" or "properties" in schema):
        if "maxJsonChars" in schema:
            import json
            try:
                encoded = json.dumps(value)
            except (TypeError, ValueError):
                raise InvalidArguments(f"{path} must be JSON serializable", field=path)
            if len(encoded) > schema["maxJsonChars"]:
                raise InvalidArguments(
                    f"{path} is {len(encoded):,} characters long as JSON; the limit is {schema['maxJsonChars']:,}",
                    field=path,
                )
        properties = schema.get("properties") or {}
        for name in schema.get("required") or ():
            if name not in value:
                raise InvalidArguments(f"{_join(path, name)} is required", field=_join(path, name))
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in properties:
                    raise InvalidArguments(f"{_join(path, name)} is not an argument of this tool", field=_join(path, name))
        for name, sub in properties.items():
            if name in value:
                _check(value[name], sub, _join(path, name))


def validate_args(spec: ToolSpec, args) -> dict:
    """Checks `args` against `spec.input_schema`; returns a copy. Raises `InvalidArguments` naming
    the first field that fails. `None` counts as no arguments."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise InvalidArguments("the arguments must be a JSON object", field="args")
    _check(args, spec.input_schema, "")
    return dict(args)
