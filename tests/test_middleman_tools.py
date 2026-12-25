"""
#063 MM5a step 1: `src/middleman/tools.py`, the middle-man's own tool catalogue and argument
validator (brief decisions 5 to 7): the catalogue per engine (AGY gets `list_files` and
`search_files`, Claude and an unknown engine get none), the MCP listing, the schemas, the validator on
type, required, length, range and unknown arguments, and the import check (standard library only,
because `src/mcp_server.py` imports it when it runs as a script).
Run: python -m pytest tests/test_middleman_tools.py
"""

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.usefixtures("orchestrator_on")

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from src.middleman import files, tools
from src.middleman.tools import InvalidArguments, get_spec, mcp_tool_list, tool_names, tools_for, validate_args


# ---- the catalogue per engine ------------------------------------------------------------------------


def test_agy_gets_the_tools_in_catalogue_order():
    assert [spec.name for spec in tools_for("agy")] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert tool_names("agy") == (
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    )
    assert "fetch_url" in tool_names("agy")
    assert "fetch_url" not in tool_names("claude")
    assert "fetch_url" in tool_names("pi")
    assert "web_search" not in tool_names("agy") and "web_search" not in tool_names("claude")
    assert "web_search" in tool_names("pi")


def test_pi_gets_the_tools_in_catalogue_order():
    assert [spec.name for spec in tools_for("pi")] == [
        "list_files", "search_files", "fetch_url", "web_search", "read_file", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert tool_names("pi") == (
        "list_files", "search_files", "fetch_url", "web_search", "read_file", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    )


def test_claude_gets_tools_in_catalogue_order():
    assert [spec.name for spec in tools_for("claude")] == [
        "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert tool_names("claude") == (
        "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    )
    assert [entry["name"] for entry in mcp_tool_list("claude")] == [
        "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]


@pytest.mark.parametrize("engine", [None, "", "gemini", "AGY", "Claude", 5])
def test_an_unknown_or_missing_engine_is_offered_no_tool(engine):
    assert tools_for(engine) == []
    assert mcp_tool_list(engine) == []


def test_every_tool_in_the_catalogue_is_read_only():
    assert tools.TOOL_SPECS
    for spec in tools.TOOL_SPECS:
        if spec.name in ("list_files", "search_files"):
            assert spec.engines == ("agy", "pi"), spec.name
            assert spec.serves("agy") and spec.serves("pi") and not spec.serves("claude") and not spec.serves(None)
        elif spec.name == "fetch_url":
            assert spec.engines == ("agy", "pi"), spec.name
            assert spec.serves("agy") and spec.serves("pi") and not spec.serves("claude") and not spec.serves(None)
        elif spec.name == "web_search":
            assert spec.engines == ("pi",), spec.name
            assert spec.serves("pi") and not spec.serves("agy") and not spec.serves("claude") and not spec.serves(None)
        elif spec.name == "read_file":
            assert spec.engines == ("pi",), spec.name
            assert spec.serves("pi") and not spec.serves("agy") and not spec.serves("claude") and not spec.serves(None)
        elif spec.name in ("look", "propose_elevation", "create_artifact", "update_artifact", "list_artifacts", "read_artifact", "create_figure", "update_figure"):
            assert spec.engines == ("claude", "agy", "pi"), spec.name
            assert spec.serves("agy") and spec.serves("claude") and spec.serves("pi") and not spec.serves(None)
        assert "request_id" not in spec.input_schema["properties"], spec.name  # nothing here changes anything


def test_get_spec_finds_a_tool_by_name_and_nothing_else():
    assert get_spec("list_files").name == "list_files"
    assert get_spec("search_files").name == "search_files"
    assert get_spec("fetch_url").name == "fetch_url"
    assert get_spec("look").name == "look"
    assert get_spec("propose_elevation").name == "propose_elevation"
    assert get_spec("create_artifact").name == "create_artifact"
    assert get_spec("update_artifact").name == "update_artifact"
    assert get_spec("list_artifacts").name == "list_artifacts"
    assert get_spec("read_artifact").name == "read_artifact"
    assert get_spec("create_figure").name == "create_figure"
    assert get_spec("update_figure").name == "update_figure"
    for name in ("plan_add", "run_command", "", None, 3):
        assert get_spec(name) is None


def test_no_orchestration_tool_is_in_the_catalogue():
    from src.orchestration import tool_specs

    assert not {spec.name for spec in tools.TOOL_SPECS} & {spec.name for spec in tool_specs.TOOL_SPECS}


def test_the_mcp_listing_is_name_description_and_input_schema():
    listing = mcp_tool_list("agy")
    assert [entry["name"] for entry in listing] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    pi_listing = mcp_tool_list("pi")
    assert [entry["name"] for entry in pi_listing] == [
        "list_files", "search_files", "fetch_url", "web_search", "read_file", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    for entry in listing:
        assert set(entry) == {"name", "description", "inputSchema"}
        assert entry["description"].strip()
        assert entry["inputSchema"]["type"] == "object"
        assert entry["inputSchema"]["additionalProperties"] is False


def test_the_server_name_is_the_one_the_engines_grants_use():
    assert tools.MCP_SERVER_NAME == "shadow-cursor"


def test_the_specs_budgets():
    assert {spec.timeout_sec for spec in tools.TOOL_SPECS} == {15, 30, 45}
    assert get_spec("look").timeout_sec == 15
    assert get_spec("list_files").timeout_sec == 30
    assert get_spec("search_files").timeout_sec == 30
    assert get_spec("fetch_url").timeout_sec == 45


def test_fetch_url_spec_matches_decision_3():
    spec = get_spec("fetch_url")
    assert spec is not None
    assert spec.description == (
        "Reads a public web page (http or https) and returns its title, text and links. "
        "Use search_web to find pages; use this to read one."
    )
    assert spec.engines == ("agy", "pi")
    assert spec.timeout_sec == 45
    assert spec.input_schema["required"] == ["url"]
    assert set(spec.input_schema["properties"]) == {"url", "max_chars"}
    assert validate_args(spec, {"url": "https://example.com"}) == {"url": "https://example.com"}
    assert validate_args(spec, {"url": "https://example.com", "max_chars": 5000}) == {
        "url": "https://example.com",
        "max_chars": 5000,
    }
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {})
    assert info.value.field == "url"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"url": ""})
    assert info.value.field == "url"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"url": "h" * 2001})
    assert info.value.field == "url"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"url": "https://example.com", "max_chars": 999})
    assert info.value.field == "max_chars"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"url": "https://example.com", "max_chars": 100_001})
    assert info.value.field == "max_chars"


def test_look_spec_matches_decision_1():
    look = get_spec("look")
    assert look is not None
    assert look.description == (
        "Takes a screenshot of the monitor under the user's mouse. Shadow Cursor's own windows are not in it, "
        "and the user sees each look."
    )
    assert look.input_schema == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    assert look.engines == ("claude", "agy", "pi")
    assert look.timeout_sec == 15
    assert validate_args(look, {}) == {}
    assert validate_args(look, None) == {}
    with pytest.raises(InvalidArguments) as info:
        validate_args(look, {"extra": 1})
    assert info.value.field == "extra"


def test_propose_elevation_spec():
    spec = get_spec("propose_elevation")
    assert spec is not None
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.timeout_sec == 15
    assert spec.input_schema["required"] == ["goal"]
    assert "goal" in spec.input_schema["properties"]
    assert "notes" in spec.input_schema["properties"]
    assert validate_args(spec, {"goal": "Fix bug"}) == {"goal": "Fix bug"}
    assert validate_args(spec, {"goal": "Fix bug", "notes": "Details"}) == {"goal": "Fix bug", "notes": "Details"}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {})
    assert info.value.field == "goal"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"goal": "x" * 301})
    assert info.value.field == "goal"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"goal": "Fix bug", "notes": "x" * 4001})
    assert info.value.field == "notes"


def test_create_artifact_spec():
    spec = get_spec("create_artifact")
    assert spec is not None
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.input_schema["required"] == ["title", "content"]
    assert validate_args(spec, {"title": "Doc", "content": "# Text"}) == {"title": "Doc", "content": "# Text"}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"content": "# Text"})
    assert info.value.field == "title"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"title": "Doc"})
    assert info.value.field == "content"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"title": "x" * 121, "content": "# Text"})
    assert info.value.field == "title"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"title": "Doc", "content": "x" * 200_001})
    assert info.value.field == "content"


def test_update_artifact_spec():
    spec = get_spec("update_artifact")
    assert spec is not None
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.input_schema["required"] == ["artifact_id", "content"]
    assert validate_args(spec, {"artifact_id": "art-1", "content": "# New"}) == {"artifact_id": "art-1", "content": "# New"}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"content": "# New"})
    assert info.value.field == "artifact_id"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "art-1"})
    assert info.value.field == "content"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "x" * 101, "content": "# New"})
    assert info.value.field == "artifact_id"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "art-1", "content": "x" * 200_001})
    assert info.value.field == "content"


def test_list_artifacts_spec():
    spec = get_spec("list_artifacts")
    assert spec is not None
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.input_schema["required"] == []
    assert validate_args(spec, {}) == {}
    assert validate_args(spec, {"limit": 10}) == {"limit": 10}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"limit": 0})
    assert info.value.field == "limit"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"limit": 51})
    assert info.value.field == "limit"


def test_read_artifact_spec():
    spec = get_spec("read_artifact")
    assert spec is not None
    assert "figure" in spec.description.lower()
    assert "png" in spec.description.lower()
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.input_schema["required"] == ["artifact_id"]
    assert validate_args(spec, {"artifact_id": "art-1"}) == {"artifact_id": "art-1"}
    assert validate_args(spec, {"artifact_id": "art-1", "version": 2}) == {"artifact_id": "art-1", "version": 2}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {})
    assert info.value.field == "artifact_id"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "art-1", "version": 0})
    assert info.value.field == "version"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "art-1", "version": 51})
    assert info.value.field == "version"


def test_create_figure_spec():
    spec = get_spec("create_figure")
    assert spec is not None
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.input_schema["required"] == ["title", "spec"]
    assert validate_args(spec, {"title": "Fig", "spec": {"x": 1}}) == {"title": "Fig", "spec": {"x": 1}}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"spec": {}})
    assert info.value.field == "title"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"title": "Fig"})
    assert info.value.field == "spec"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"title": "Fig", "spec": "not an object"})
    assert info.value.field == "spec"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"title": "x" * 121, "spec": {}})
    assert info.value.field == "title"


def test_update_figure_spec():
    spec = get_spec("update_figure")
    assert spec is not None
    assert spec.engines == ("claude", "agy", "pi")
    assert spec.input_schema["required"] == ["artifact_id", "spec"]
    assert validate_args(spec, {"artifact_id": "fig-1", "spec": {"x": 1}}) == {"artifact_id": "fig-1", "spec": {"x": 1}}
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"spec": {}})
    assert info.value.field == "artifact_id"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "fig-1"})
    assert info.value.field == "spec"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "fig-1", "spec": "not an object"})
    assert info.value.field == "spec"
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, {"artifact_id": "x" * 101, "spec": {}})
    assert info.value.field == "artifact_id"



def test_the_schemas_match_the_limits_the_file_tools_enforce():
    """The numbers appear in the schema (for the model and the bridge) and in files.py (which checks again);
    a test keeps the two in step."""
    listing = get_spec("list_files").input_schema
    assert listing["properties"]["depth"]["minimum"] == 1
    assert listing["properties"]["depth"]["maximum"] == files.LIST_MAX_DEPTH
    assert listing["required"] == ["folder"]
    search = get_spec("search_files").input_schema
    assert search["properties"]["max_results"]["maximum"] == files.SEARCH_MAX_RESULTS
    assert search["properties"]["text"]["maxLength"] == files.SEARCH_TEXT_MAX_CHARS
    assert search["properties"]["name"]["maxLength"] == files.NAME_PATTERN_MAX_CHARS
    assert search["required"] == ["folder", "text"]
    assert set(search["properties"]) == {"folder", "text", "name", "case_sensitive", "max_results"}
    read = get_spec("read_file").input_schema
    assert read["properties"]["path"]["maxLength"] == tools.PATH_MAX_CHARS
    assert read["properties"]["max_bytes"]["maximum"] == files.MAX_FILE_BYTES
    assert read["required"] == ["path"]
    assert set(read["properties"]) == {"path", "max_bytes"}


# ---- the validator -----------------------------------------------------------------------------------


LIST = get_spec("list_files")
SEARCH = get_spec("search_files")


def test_valid_arguments_come_back_as_a_copy():
    args = {"folder": "C:\\work\\repo", "depth": 2}
    checked = validate_args(LIST, args)
    assert checked == args and checked is not args
    full = {"folder": "C:\\w\\r", "text": "x", "name": "*.py", "case_sensitive": True, "max_results": 200}
    assert validate_args(SEARCH, full) == full


def test_none_is_no_arguments_and_then_the_required_ones_are_missing():
    with pytest.raises(InvalidArguments) as info:
        validate_args(LIST, None)
    assert info.value.field == "folder"


@pytest.mark.parametrize("bad", ["a string", ["folder"], 5, True])
def test_arguments_that_are_not_an_object_are_refused(bad):
    with pytest.raises(InvalidArguments) as info:
        validate_args(LIST, bad)
    assert info.value.field == "args"


@pytest.mark.parametrize("spec,args,field", [
    (LIST, {}, "folder"),                                          # required
    (SEARCH, {"folder": "C:\\a\\b"}, "text"),                      # required
    (LIST, {"folder": 5}, "folder"),                               # type
    (LIST, {"folder": None}, "folder"),
    (LIST, {"folder": ""}, "folder"),                              # minLength
    (LIST, {"folder": "C" * 1001}, "folder"),                      # maxLength
    (LIST, {"folder": "C:\\a\\b", "depth": "2"}, "depth"),         # type
    (LIST, {"folder": "C:\\a\\b", "depth": 2.5}, "depth"),
    (LIST, {"folder": "C:\\a\\b", "depth": True}, "depth"),        # a bool is not an integer
    (LIST, {"folder": "C:\\a\\b", "depth": 0}, "depth"),           # minimum
    (LIST, {"folder": "C:\\a\\b", "depth": 6}, "depth"),           # maximum
    (SEARCH, {"folder": "C:\\a\\b", "text": ""}, "text"),
    (SEARCH, {"folder": "C:\\a\\b", "text": "x" * 201}, "text"),
    (SEARCH, {"folder": "C:\\a\\b", "text": "x", "name": ""}, "name"),
    (SEARCH, {"folder": "C:\\a\\b", "text": "x", "case_sensitive": "yes"}, "case_sensitive"),
    (SEARCH, {"folder": "C:\\a\\b", "text": "x", "case_sensitive": 1}, "case_sensitive"),
    (SEARCH, {"folder": "C:\\a\\b", "text": "x", "max_results": 0}, "max_results"),
    (SEARCH, {"folder": "C:\\a\\b", "text": "x", "max_results": 201}, "max_results"),
    (LIST, {"folder": "C:\\a\\b", "recursive": True}, "recursive"),  # unknown argument
    (LIST, {"folder": "C:\\a\\b", "request_id": "r-1"}, "request_id"),  # no tool here takes one
])
def test_the_validator_names_the_first_argument_that_fails(spec, args, field):
    with pytest.raises(InvalidArguments) as info:
        validate_args(spec, args)
    assert info.value.field == field
    assert str(info.value)


def test_the_limits_themselves_are_allowed():
    assert validate_args(LIST, {"folder": "C:\\a\\b", "depth": 1})["depth"] == 1
    assert validate_args(LIST, {"folder": "C:\\a\\b", "depth": 5})["depth"] == 5
    assert validate_args(SEARCH, {"folder": "C" * 1000, "text": "x" * 200, "max_results": 1})["max_results"] == 1


def test_the_validator_follows_array_item_and_enum_keywords_too():
    spec = tools.ToolSpec(
        name="probe", description="d", engines=("agy",),
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["kind"],
            "properties": {
                "kind": {"type": "string", "enum": ["a", "b"]},
                "tags": {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "string", "minLength": 1}},
            },
        },
    )
    assert validate_args(spec, {"kind": "a", "tags": ["x"]}) == {"kind": "a", "tags": ["x"]}
    for args, field in [({"kind": "c"}, "kind"), ({"kind": "a", "tags": []}, "tags"),
                        ({"kind": "a", "tags": ["x", "y", "z"]}, "tags"), ({"kind": "a", "tags": [""]}, "tags[0]"),
                        ({"kind": "a", "tags": [1]}, "tags[0]")]:
        with pytest.raises(InvalidArguments) as info:
            validate_args(spec, args)
        assert info.value.field == field


# ---- the import check --------------------------------------------------------------------------------


@pytest.mark.medium
def test_tools_imports_nothing_outside_the_standard_library():
    """`src/mcp_server.py` imports it when it runs as a script: it mustn't pull in the read rules, the
    ledger, the scheduler, Qt or any package that isn't the standard library's."""
    code = "; ".join([
        "import sys",
        "before = set(sys.modules)",  # what site packages loaded at start-up isn't this module's doing
        "import src.middleman.tools",
        "new = set(sys.modules) - before",
        "ours = sorted(m for m in new if m == 'src' or m.startswith('src.'))",
        "outside = sorted({m.split('.')[0] for m in new} - set(sys.stdlib_module_names) - {'src'})",
        "print(ours, outside)",
    ])
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['src', 'src.middleman', 'src.middleman.tools'] []"


def test_web_search_spec_is_pi_only():
    spec = get_spec("web_search")
    assert spec is not None
    assert spec.description == (
        "Searches the web and returns the top results, each with its title, address and a short extract. "
        "Use fetch_url to read one."
    )
    assert spec.engines == ("pi",)
    assert spec.timeout_sec == 45
    assert spec.input_schema["required"] == ["query"]
    assert set(spec.input_schema["properties"]) == {"query", "max_results"}
    names = [s.name for s in tools.TOOL_SPECS]
    assert names.index("web_search") == names.index("fetch_url") + 1
    assert validate_args(spec, {"query": "x", "max_results": 10}) == {"query": "x", "max_results": 10}
    for bad in ({}, {"query": ""}, {"query": "q" * 501}, {"query": "x", "max_results": 0}, {"query": "x", "max_results": 11}):
        with pytest.raises(InvalidArguments):
            validate_args(spec, bad)
