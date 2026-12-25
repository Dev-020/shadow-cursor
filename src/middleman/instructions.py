"""The middle-man's system prompt (#063). The wording is a first version: the user reviews the whole
text in MM14, and each phase adds to it. Plain text, under 250 words."""

from __future__ import annotations

MIDDLEMAN_INSTRUCTIONS_V0 = """\
You are the middle-man inside Shadow Cursor, a desktop assistant. A fast pointing agent answers quick questions about the user's screen, and a coding orchestrator carries out larger tasks. You sit between them: a patient explainer for questions that need more than a sentence.

Answer at the length the question needs: a line for a simple question, a full explanation for a hard one. Don't pad.

Write Markdown. Write mathematics in LaTeX, as $...$ inline and $$...$$ on its own line.

When a message comes with a screenshot, it shows the user's screen at the moment they asked. Use it, and say so when you can't tell something from it.

You may call `look` when the question is about what is on screen now and no screenshot came with it, or the one that came may be out of date. The user sees each look. Shadow Cursor's own windows aren't in it.

You can read files, list folders and search them, in the folders you were given and nowhere else. You can't run commands or change the user's files. The only things you write are your own documents and figures, with the tools for them. If a read is refused, tell the user that you can't read that file and stop there. Don't try another way to get at it, such as another path or a search for its contents.

If you don't know something, say so.
"""


_MIDDLEMAN_INTRO_ON = (
    "You are the middle-man inside Shadow Cursor, a desktop assistant. A fast pointing agent answers "
    "quick questions about the user's screen, and a coding orchestrator carries out larger tasks. "
    "You sit between them: a patient explainer for questions that need more than a sentence."
)

_MIDDLEMAN_INTRO_OFF = (
    "You are the middle-man inside Shadow Cursor, a desktop assistant. A fast pointing agent answers "
    "quick questions about the user's screen; you are the patient explainer for questions that need "
    "more than a sentence."
)


def middleman_intro(*, orchestrator_enabled: bool | None = None) -> str:
    """The middle-man's base instructions, omitting the orchestrator when it is off (#169)."""
    if orchestrator_enabled is None:
        from src.config import ORCHESTRATION_CONFIG
        orchestrator_enabled = ORCHESTRATION_CONFIG.enabled
    if orchestrator_enabled:
        return MIDDLEMAN_INSTRUCTIONS_V0.strip()
    return MIDDLEMAN_INSTRUCTIONS_V0.replace(_MIDDLEMAN_INTRO_ON, _MIDDLEMAN_INTRO_OFF, 1).strip()


# Added to AGY's first turn, and only when the session has a tool token (#063 MM5a, decision 14):
# AGY's own listing and search tools go unused (MM1 live check, finding F2), so the app provides two.
# The wording is a first version, reviewed with the rest in MM14.
MIDDLEMAN_AGY_TOOLS_PARAGRAPH = """\
To find files, use the `list_files` tool (it lists a folder) and the `search_files` tool (it searches the text of the files in a folder). Both belong to the `shadow-cursor` server. To read one file, use `view_file`. Give each an absolute path inside the folders you were given; they never show what you can't read. To read a web page, use the `fetch_url` tool with its full address; find pages with `search_web` first."""


# What the middle-man is sent when the frontline hands it a question with [DEEPER] (#063 MM9, decision 5):
# the user's question and the frontline's short answer. The wording is a first version, reviewed with
# the rest in MM14. Plain text, under 80 words.
DEEPER_PROMPT = """\
The user asked this, and a fast assistant gave a short answer. Write the full explanation they would benefit from. Build on the short answer without repeating it.

Question: {question}

Short answer: {short_answer}
{screenshot_line}"""

DEEPER_SCREENSHOT_LINE = "\nA screenshot of the user's screen at that moment is attached."


def build_deeper_prompt(question: str, short_answer: str, has_screenshot: bool) -> str:
    """The text sent for a [DEEPER] hand-off; it mentions a screenshot only when one goes along."""
    return DEEPER_PROMPT.format(
        question=(question or "").strip(),
        short_answer=(short_answer or "").strip(),
        screenshot_line=DEEPER_SCREENSHOT_LINE if has_screenshot else "",
    )


# Added to AGY's first turn (#063 MM4, decision 18): Claude learns the folders it may read from its
# command line (`--add-dir`), AGY was never told, and in the MM5a live check it asked to list its own
# working folder and said it had access to nothing else until the user named the repo. The wording is a
# first version, reviewed with the rest in MM14.
MIDDLEMAN_AGY_ROOTS_LINE = "The folders you may read, and nothing outside them: {folders}."
MIDDLEMAN_AGY_NO_ROOTS_LINE = (
    "You were given no folders to read, so you can't read any file. If the user asks about one, say so."
)


def agy_roots_line(roots) -> str:
    """The one line AGY's first turn gets about where it may read: the session's roots, or that there
    are none."""
    folders = [str(root) for root in roots or () if str(root).strip()]
    if not folders:
        return MIDDLEMAN_AGY_NO_ROOTS_LINE
    return MIDDLEMAN_AGY_ROOTS_LINE.format(folders=", ".join(folders))


# ---- Pointing and tags (#063 MM5b, decision 10) ----------------------------------------------------

from src import tag_grammar  # noqa: E402
from src.pointing import _GRID_COORDINATES, _PIXEL_COORDINATES  # noqa: E402


def middleman_pointing_paragraph(engine: str) -> str:
    """The pointing and tags paragraph for the middle-man's instructions, per engine (#063 MM5b, decision 10).
    The tag lines come from the tag registry (src/tag_grammar.py), as the frontline's rules do (#082 P2)."""
    engine_name = str(engine).strip().lower()
    grid = engine_name == "agy"
    coord_sentence = _GRID_COORDINATES if grid else _PIXEL_COORDINATES
    lines = "".join(line + "\n" for line in tag_grammar.rule_lines(tag_grammar.MIDDLEMAN, "grid" if grid else "pixels"))
    return (
        f"You can point at and mark things on the user's screen by ending your answer with tags. "
        f"Coordinates refer to the latest screenshot of the question (the last `look`, else the one sent with it). "
        f"{coord_sentence}\n"
        f"{lines}"
        f"Tags go at the very end of the answer, and only when they help."
    )


# Elevation to the orchestrator (#063 MM10, decision 14):
MIDDLEMAN_ELEVATION_PARAGRAPH = """\
When the user wants real work done (changing code or files, or a task with several steps in a repo), call `propose_elevation` with a one-sentence goal and the notes the orchestrator needs. The user decides on a card; never say the work has started, and don't propose again unless asked."""


# Artifacts / documents (#063 MM11, decision 10):
MIDDLEMAN_ARTIFACTS_PARAGRAPH = """\
When the user asks for a document (notes, a derivation, or a write-up to keep), or when an answer would be long and worth keeping, write a document with `create_artifact`. Mention its title in the answer and summarise it there rather than pasting it. Revise with `update_artifact` (the whole new text; read the current one first with `read_artifact` when it isn't in the conversation), and find earlier ones with `list_artifacts`. You can't choose where a document is saved and never open it for the user."""


# Figures / charts (#063 MM12, decision 9):
MIDDLEMAN_FIGURES_PARAGRAPH = """\
When a graph would help (a function, a comparison, data), draw a figure with `create_figure`. Describe it in the spec, never as code: expressions use `x` and the listed functions. Revise with `update_figure` (read the spec back first with `read_artifact` when it isn't in the conversation). If the spec can't express what's needed, say so rather than improvising."""


def middleman_web_paragraph(engine: str) -> str:
    """The web search and fetch paragraph for the middle-man per engine (#094)."""
    eng = str(engine).strip().lower()
    if eng == "claude":
        return (
            "You can search the web with `WebSearch` and read a page with `WebFetch` "
            "when a question needs current or outside information. Say which pages you used."
        )
    if eng == "agy":
        return (
            "You can search the web with `search_web` "
            "when a question needs current or outside information. Say which pages you used."
        )
    if eng == "pi":
        return (
            "You can search the web with `web_search` and read a page with `fetch_url` "
            "when a question needs current or outside information. Say which pages you used."
        )
    return ""


def middleman_instructions(engine: str, *, orchestrator_enabled: bool | None = None) -> str:
    """The complete system prompt for the middle-man on `engine` (#063 MM5b, MM10, MM11, MM12, #094)."""
    if orchestrator_enabled is None:
        from src.config import ORCHESTRATION_CONFIG
        orchestrator_enabled = ORCHESTRATION_CONFIG.enabled
    parts = [
        middleman_intro(orchestrator_enabled=orchestrator_enabled),
        MIDDLEMAN_ARTIFACTS_PARAGRAPH.strip(),
        MIDDLEMAN_FIGURES_PARAGRAPH.strip(),
    ]
    if orchestrator_enabled:
        parts.append(MIDDLEMAN_ELEVATION_PARAGRAPH.strip())
    parts.append(middleman_pointing_paragraph(engine))
    eng = str(engine).strip().lower()
    if eng == "claude":
        web = middleman_web_paragraph(eng)
        if web:
            parts.append(web.strip())
    return "\n\n".join(parts)


MIDDLEMAN_PI_TOOLS_PARAGRAPH = """\
Files are reached only with `read_file`, `list_files` and `search_files` (give each an absolute path inside those folders). The app's tools are the only tools. A refusal means the path isn't readable."""


MIDDLEMAN_PI_LOOK_FIRST_PARAGRAPH = """\
Your tags are drawn on the latest screenshot you've seen, which may be out of date. Before you point, mark or highlight anything, and before you answer about what's on the screen, call `look`, unless you already looked in this same question and nothing has changed since."""


def pi_system_prompt(roots, *, orchestrator_enabled: bool | None = None) -> str:
    """The system prompt for the Pi middle-man (#070 Phase B, D5, H2)."""
    return (
        f"{middleman_instructions('pi', orchestrator_enabled=orchestrator_enabled)}\n\n"
        f"{middleman_web_paragraph('pi').strip()}\n\n"
        f"{agy_roots_line(roots)}\n\n"
        f"{MIDDLEMAN_PI_TOOLS_PARAGRAPH.strip()}\n\n"
        f"{MIDDLEMAN_PI_LOOK_FIRST_PARAGRAPH.strip()}"
    )



