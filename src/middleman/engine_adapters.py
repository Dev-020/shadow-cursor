"""
Engine adapters for Shadow Cursor's middle-man (#070 Phase B).
Modular adapters abstracting engine-specific command building, start checks,
payload generation, environment preparation, look formatting, and stream handling.
"""
from __future__ import annotations

import abc
import base64
import glob
import os
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

def log(msg: str) -> None:
    print(f"[Shadow Cursor] {msg}", flush=True)
from src.engine_profiles import (
    AGENT_MCP_SERVER_NAME,
    claude_middleman_mcp_config_path,
    claude_middleman_settings_path,
    pi_middleman_mcp_config_path,
    pi_middleman_system_prompt_path,
    prepare_middleman_agy_profile,
    prepare_middleman_claude_profile,
    prepare_middleman_pi_profile,
)
from src.middleman.instructions import (
    MIDDLEMAN_AGY_TOOLS_PARAGRAPH,
    MIDDLEMAN_INSTRUCTIONS_V0,
    agy_roots_line,
    middleman_instructions,
    middleman_intro,
    middleman_pointing_paragraph,
    middleman_web_paragraph,
    pi_system_prompt,
)
from src.pointing import build_claude_turn_content

if TYPE_CHECKING:
    from src.config import EngineConfig, MiddlemanConfig
    from src.middleman.session import MiddlemanSession

MIDDLEMAN_ENGINES: Tuple[str, ...] = ("claude", "agy", "pi")

# The only built-in tools the middle-man's Claude has: it reads and accesses the web, and nothing
# else (no shell, no edit, no write). `_start_check` refuses a start whose command line says anything different.
MIDDLEMAN_CLAUDE_TOOLS: Tuple[str, ...] = ("Read", "Glob", "Grep", "WebSearch", "WebFetch")

PI_MIDDLEMAN_TOOLS: str = f"mcp__{AGENT_MCP_SERVER_NAME.replace('-', '_')}__*"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def claude_context_tokens(usage: Any) -> Optional[int]:
    """The context size a Claude `result` reports: the last entry of `usage.iterations`, as
    input + cache creation + cache read + output tokens; without `iterations`, the same sum over
    `usage`. None when there is no usage or it sums to nothing."""
    if not isinstance(usage, dict):
        return None
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    source = usage
    iterations = usage.get("iterations")
    if isinstance(iterations, list) and iterations and isinstance(iterations[-1], dict):
        source = iterations[-1]
    total = sum(_int(source.get(key)) for key in keys)
    return total or None


def agy_context_tokens(usage: Any) -> Optional[int]:
    """The context size of one AGY model call (an `agent_response` step in state DONE): input +
    cache read + output tokens. None when there is no usage or it sums to nothing."""
    if not isinstance(usage, dict):
        return None
    total = sum(_int(usage.get(key)) for key in ("input_tokens", "cache_read_tokens", "output_tokens"))
    return total or None


def pi_context_tokens(usage: Any) -> Optional[int]:
    """The context size of a Pi RPC call from message_end usage:
    input + cacheRead + cacheWrite + output."""
    if not isinstance(usage, dict):
        return None
    keys = ("input", "cacheRead", "cacheWrite", "output")
    if any(k in usage for k in keys):
        return sum(_int(usage.get(k)) for k in keys)
    if isinstance(usage.get("contextUsage"), dict):
        cu = usage["contextUsage"]
        if isinstance(cu.get("tokens"), int) and cu["tokens"] > 0:
            return cu["tokens"]
    keys_snake = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    if any(k in usage for k in keys_snake):
        return sum(_int(usage.get(k)) for k in keys_snake)
    for k in ("totalTokens", "total_tokens", "tokens", "total"):
        val = usage.get(k)
        if isinstance(val, int) and val > 0:
            return val
    return None


class EngineAdapter(abc.ABC):
    """Abstract adapter defining engine-specific behavior for the middle-man."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """The engine name identifier (e.g. 'claude', 'agy', 'pi')."""

    @abc.abstractmethod
    def get_model(self, config: MiddlemanConfig) -> str:
        """Returns the configured model name for this engine."""

    @abc.abstractmethod
    def get_effort(self, config: MiddlemanConfig) -> Optional[str]:
        """Returns the reasoning effort tier, or None if not supported."""

    @abc.abstractmethod
    def capture_folder(self, engine_config: EngineConfig) -> str:
        """The workspace directory to save screenshot captures for this engine."""

    @abc.abstractmethod
    def format_look_result(self, capture: Any) -> Dict[str, Any]:
        """Formats the result dictionary returned by the `look` tool."""

    @abc.abstractmethod
    def build_command(self, session: MiddlemanSession) -> List[str]:
        """Builds the subprocess CLI command list for this session."""

    @abc.abstractmethod
    def start_check(self, session: MiddlemanSession) -> None:
        """Validates command-line flags and parameters before launch, raising on violation."""

    @abc.abstractmethod
    def prepare_environment(self, session: MiddlemanSession, mcp_params: Dict[str, Any]) -> Dict[str, str]:
        """Prepares profile folders / config files and returns environment variables."""

    @abc.abstractmethod
    def build_payload(self, session: MiddlemanSession, turn: Any) -> Dict[str, Any]:
        """Builds the JSON payload for a turn."""

    @abc.abstractmethod
    def handle_event(self, session: MiddlemanSession, proc: Any, data: Dict[str, Any]) -> None:
        """Handles a stream event from the resident process."""

    def format_figure_result(
        self,
        png_path: str,
        payload: Dict[str, Any],
        *,
        engine_config: Optional[EngineConfig] = None,
        session_tag: str = "",
    ) -> Dict[str, Any]:
        """Formats the result dictionary returned by `read_artifact` for a figure."""
        return dict(payload)

    def extract_context_tokens(self, usage: Any) -> Optional[int]:
        """Extracts context token count from engine usage data, if available."""
        return None

    def sees_images(self, engine_config: EngineConfig, middleman_config: MiddlemanConfig) -> bool:
        """Whether this engine and model can see images."""
        return True


def format_look_image_result(capture: Any) -> Dict[str, Any]:
    with open(capture.path, "rb") as f:
        b64_str = base64.b64encode(f.read()).decode("ascii")
    return {
        "image_base64": b64_str,
        "mime_type": "image/jpeg",
        "width": capture.image_width,
        "height": capture.image_height,
    }


def format_figure_image_result(png_path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    with open(png_path, "rb") as f:
        b64_str = base64.b64encode(f.read()).decode("ascii")
    result = dict(payload)
    result["image_base64"] = b64_str
    result["mime_type"] = "image/png"
    return result


def _safe_figure_tag(session_tag: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (session_tag or "").strip()).strip("_")
    return cleaned[:40] or "session"


def _copy_figure_to_capture_folder(png_path: str, folder: str, session_tag: str) -> str:
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, f"figure-{_safe_figure_tag(session_tag)}.png")
    target_norm = os.path.normcase(os.path.abspath(target))
    for existing in glob.glob(os.path.join(folder, "figure-*.png")):
        if os.path.normcase(os.path.abspath(existing)) != target_norm:
            try:
                os.unlink(existing)
            except OSError:
                pass
    fd, tmp_path = tempfile.mkstemp(prefix=".figure-", suffix=".png.tmp", dir=folder)
    os.close(fd)
    try:
        shutil.copyfile(png_path, tmp_path)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return target


class ClaudeMiddlemanAdapter(EngineAdapter):
    """Adapter for Claude Code middle-man sessions."""

    @property
    def name(self) -> str:
        return "claude"

    def get_model(self, config: MiddlemanConfig) -> str:
        return config.claude_model

    def get_effort(self, config: MiddlemanConfig) -> Optional[str]:
        return config.claude_effort

    def capture_folder(self, engine_config: EngineConfig) -> str:
        return engine_config.claude_workspace_dir

    def format_look_result(self, capture: Any) -> Dict[str, Any]:
        return format_look_image_result(capture)

    def format_figure_result(
        self,
        png_path: str,
        payload: Dict[str, Any],
        *,
        engine_config: Optional[EngineConfig] = None,
        session_tag: str = "",
    ) -> Dict[str, Any]:
        return format_figure_image_result(png_path, payload)

    def build_command(self, session: MiddlemanSession) -> List[str]:
        mcp = []
        if session.has_tools:
            mcp = ["--mcp-config", claude_middleman_mcp_config_path(session.config, session.instance)]
        return [
            *session._claude_base_command(),
            "--restricted",
            "--tools", ",".join(MIDDLEMAN_CLAUDE_TOOLS),
            "--settings", claude_middleman_settings_path(session.config, session.instance),
            "--permission-prompts", "none",
            "--strict-mcp-config",  # only the app's server below, never the user's
            *mcp,
            "--disable-slash-commands",
            "--no-session-persistence",
            "--include-partial-messages",
            "--system-prompt", middleman_instructions("claude"),
            *[part for root in session.access.roots for part in ("--add-dir", root)],
        ]

    def start_check(self, session: MiddlemanSession) -> None:
        command = session._command()
        values = [command[i + 1] for i, part in enumerate(command[:-1]) if part == "--tools"]
        if values != [",".join(MIDDLEMAN_CLAUDE_TOOLS)]:
            raise RuntimeError(
                f"its tools must be exactly {','.join(MIDDLEMAN_CLAUDE_TOOLS)}, but the command line has {values!r}")
        own = os.path.normcase(os.path.abspath(claude_middleman_mcp_config_path(session.config, session.instance)))
        flags = [i for i, part in enumerate(command) if part == "--mcp-config"]
        bad = (
            len(flags) > 1
            or any(isinstance(part, str) and part.startswith("--mcp-config=") for part in command)
            or any(
                i + 1 >= len(command)
                or os.path.normcase(os.path.abspath(command[i + 1])) != own
                or (i + 2 < len(command) and not str(command[i + 2]).startswith("--"))
                for i in flags
            )
        )
        if bad:
            raise RuntimeError("--mcp-config may appear once and must name this middle-man's own mcp.json, alone")

    def prepare_environment(self, session: MiddlemanSession, mcp_params: Dict[str, Any]) -> Dict[str, str]:
        return prepare_middleman_claude_profile(session.config, session.access, session.instance, **mcp_params)

    def build_payload(self, session: MiddlemanSession, turn: Any) -> Dict[str, Any]:
        context = turn.context
        capture = context.capture
        content: List[Dict[str, Any]] = []
        note = ""
        if capture is not None:
            try:
                content.append(build_claude_turn_content(context.prompt, capture)[0])
            except OSError as e:
                log(f"{session.name}: the screenshot couldn't be read: {e}")
                note = "[The screenshot couldn't be attached.]\n\n"
            else:
                note = f"Screenshot size: {capture.image_width}x{capture.image_height} pixels.\n\n"
        content.append({"type": "text", "text": note + context.prompt})
        return {"type": "user", "message": {"role": "user", "content": content}}

    def handle_event(self, session: MiddlemanSession, proc: Any, data: Dict[str, Any]) -> None:
        session._handle_claude_event(proc, data)

    def extract_context_tokens(self, usage: Any) -> Optional[int]:
        return claude_context_tokens(usage)


class AgyMiddlemanAdapter(EngineAdapter):
    """Adapter for AGY middle-man sessions."""

    @property
    def name(self) -> str:
        return "agy"

    def get_model(self, config: MiddlemanConfig) -> str:
        return config.agy_model

    def get_effort(self, config: MiddlemanConfig) -> Optional[str]:
        return None

    def capture_folder(self, engine_config: EngineConfig) -> str:
        return engine_config.workspace_dir

    def format_look_result(self, capture: Any) -> Dict[str, Any]:
        return {"path": capture.path}

    def format_figure_result(
        self,
        png_path: str,
        payload: Dict[str, Any],
        *,
        engine_config: Optional[EngineConfig] = None,
        session_tag: str = "",
    ) -> Dict[str, Any]:
        result = dict(payload)
        if engine_config is None:
            result["note"] = "No capture folder is configured for the rendered figure; only the spec is returned."
            return result
        folder = self.capture_folder(engine_config)
        target = _copy_figure_to_capture_folder(png_path, folder, session_tag)
        result["image_path"] = target
        result["note"] = f"Rendered figure saved. Open it with view_file: {target}"
        return result

    def build_command(self, session: MiddlemanSession) -> List[str]:
        return session._agy_command()

    def start_check(self, session: MiddlemanSession) -> None:
        pass

    def prepare_environment(self, session: MiddlemanSession, mcp_params: Dict[str, Any]) -> Dict[str, str]:
        return prepare_middleman_agy_profile(
            session.config, session.access, session.instance, **mcp_params
        )

    def build_payload(self, session: MiddlemanSession, turn: Any) -> Dict[str, Any]:
        context = turn.context
        capture = context.capture
        parts: List[str] = []
        if not getattr(session, "_instructions_sent", False):
            session._instructions_sent = True
            parts.append(middleman_intro())
            parts.append(middleman_pointing_paragraph("agy"))
            parts.append(agy_roots_line(session.access.roots))  # AGY isn't told its folders any other way
            web_para = middleman_web_paragraph("agy")
            if web_para:
                parts.append(web_para.strip())
            if session.has_tools:
                parts.append(MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip())
        if capture is not None:
            parts.append(f"Screenshot taken when the user asked: {capture.path}")
        parts.append(context.prompt)
        return {"event": "user", "message": {"role": "user", "content": "\n\n".join(parts)}}

    def handle_event(self, session: MiddlemanSession, proc: Any, data: Dict[str, Any]) -> None:
        session._handle_agy_event(proc, data)

    def extract_context_tokens(self, usage: Any) -> Optional[int]:
        return agy_context_tokens(usage)


class PiMiddlemanAdapter(EngineAdapter):
    """Adapter for Pi middle-man sessions (scaffold in Step B2, full in B3/B4)."""

    @property
    def name(self) -> str:
        return "pi"

    def get_model(self, config: MiddlemanConfig) -> str:
        return config.pi_model

    def get_effort(self, config: MiddlemanConfig) -> Optional[str]:
        return config.pi_thinking

    def capture_folder(self, engine_config: EngineConfig) -> str:
        return engine_config.workspace_dir

    def format_look_result(self, capture: Any) -> Dict[str, Any]:
        return format_look_image_result(capture)

    def format_figure_result(
        self,
        png_path: str,
        payload: Dict[str, Any],
        *,
        engine_config: Optional[EngineConfig] = None,
        session_tag: str = "",
    ) -> Dict[str, Any]:
        return format_figure_image_result(png_path, payload)

    def build_command(self, session: MiddlemanSession) -> List[str]:
        pi = shutil.which(session.config.pi_bin) or session.config.pi_bin
        thinking = session.middleman_config.pi_thinking
        prompt_path = pi_middleman_system_prompt_path(session.config, session.instance)
        return [
            pi,
            "--mode", "rpc",
            "--provider", "ollama",
            "--model", session.model,
            "--thinking", thinking,
            "-ne",
            "-e", "builtin:mcp",
            "--tools", PI_MIDDLEMAN_TOOLS,
            "--no-approve",
            "--no-context-files",
            "--no-skills",
            "--no-prompt-templates",
            "--no-session",
            "--offline",
            "--system-prompt", prompt_path,
        ]

    def start_check(self, session: MiddlemanSession) -> None:
        command = session._command()
        if not command:
            raise RuntimeError("command line is empty")
        launcher_count = getattr(session, "_launcher_tokens", 1)
        if not isinstance(launcher_count, int) or isinstance(launcher_count, bool) or launcher_count < 1:
            raise RuntimeError(f"invalid launcher token count: {launcher_count!r}")
        if len(command) < launcher_count:
            raise RuntimeError("command line is empty")
        tokens = list(command[launcher_count:])
        bare_flags = {
            "-ne",
            "--no-approve",
            "--no-context-files",
            "--no-skills",
            "--no-prompt-templates",
            "--no-session",
            "--offline",
        }
        paired_flags = {
            "--mode",
            "--provider",
            "--model",
            "--thinking",
            "-e",
            "--tools",
            "--system-prompt",
        }
        valid_thinking = {"off", "minimal", "low", "medium", "high", "xhigh", "max"}

        seen_flags: set = set()
        i = 0
        n = len(tokens)
        while i < n:
            tok = tokens[i]
            if tok in bare_flags:
                if tok in seen_flags:
                    raise RuntimeError(f"repeated flag: {tok}")
                seen_flags.add(tok)
                i += 1
            elif tok in paired_flags:
                if tok in seen_flags:
                    raise RuntimeError(f"repeated flag: {tok}")
                if i + 1 >= n:
                    raise RuntimeError(f"missing argument for flag: {tok}")
                val = tokens[i + 1]
                if tok == "--mode":
                    if val != "rpc":
                        raise RuntimeError(f"unexpected value for --mode: {val!r}")
                elif tok == "--provider":
                    if not val:
                        raise RuntimeError("empty value for --provider")
                elif tok == "--model":
                    if not val:
                        raise RuntimeError("empty value for --model")
                elif tok == "--thinking":
                    if val not in valid_thinking:
                        raise RuntimeError(f"unexpected value for --thinking: {val!r}")
                elif tok == "-e":
                    if val != "builtin:mcp":
                        raise RuntimeError(f"unexpected value for -e: {val!r}")
                elif tok == "--tools":
                    if val != PI_MIDDLEMAN_TOOLS:
                        raise RuntimeError(f"--tools must be {PI_MIDDLEMAN_TOOLS!r}, got {val!r}")
                elif tok == "--system-prompt":
                    expected_path = os.path.normcase(
                        os.path.abspath(pi_middleman_system_prompt_path(session.config, session.instance))
                    )
                    if not os.path.isabs(val) or os.path.normcase(os.path.abspath(val)) != expected_path:
                        raise RuntimeError(
                            f"--system-prompt must name this instance's system prompt file ({expected_path}), got {val!r}"
                        )
                seen_flags.add(tok)
                i += 2
            else:
                raise RuntimeError(f"unexpected command token: {tok!r}")

        missing = (bare_flags | paired_flags) - seen_flags
        if missing:
            raise RuntimeError(f"missing required flag(s): {', '.join(sorted(missing))}")



    def prepare_environment(self, session: MiddlemanSession, mcp_params: Dict[str, Any]) -> Dict[str, str]:
        prompt = pi_system_prompt(session.access.roots)
        return prepare_middleman_pi_profile(
            session.config, session.access, session.instance, model=session.model, system_prompt=prompt, **mcp_params
        )

    def sees_images(self, engine_config: EngineConfig, middleman_config: MiddlemanConfig) -> bool:
        return middleman_config.pi_model in engine_config.pi_vision_models

    def build_payload(self, session: MiddlemanSession, turn: Any) -> Dict[str, Any]:
        context = turn.context
        capture = context.capture
        note = ""
        images = None
        if capture is not None:
            if not self.sees_images(session.config, session.middleman_config):
                model_name = getattr(session, "model", session.middleman_config.pi_model)
                note = (
                    f"[No screenshot: the model in use ({model_name}) can't see images. "
                    "If the question needs the screen, say that you can't see it and suggest "
                    "switching the middle-man to a vision model. Don't guess what's on screen, "
                    "and don't use POINT, MARKER, HIGHLIGHT, NOTE, ARROW or PATH tags.]\n\n"
                )
            else:
                try:
                    with open(capture.path, "rb") as f:
                        b64_data = base64.standard_b64encode(f.read()).decode("ascii")
                    images = [{"type": "image", "data": b64_data, "mimeType": "image/jpeg"}]
                    note = f"Screenshot size: {capture.image_width}x{capture.image_height} pixels.\n\n"
                except OSError as e:
                    log(f"{session.name}: the screenshot couldn't be read: {e}")
                    note = "[The screenshot couldn't be attached.]\n\n"
                    images = None

        payload: Dict[str, Any] = {
            "type": "prompt",
            "message": note + context.prompt,
        }
        if images is not None:
            payload["images"] = images
        return payload

    def handle_event(self, session: MiddlemanSession, proc: Any, data: Dict[str, Any]) -> None:
        if hasattr(session, "_handle_pi_event"):
            session._handle_pi_event(proc, data)

    def extract_context_tokens(self, usage: Any) -> Optional[int]:
        return pi_context_tokens(usage)


_ADAPTERS: Dict[str, EngineAdapter] = {
    "claude": ClaudeMiddlemanAdapter(),
    "agy": AgyMiddlemanAdapter(),
    "pi": PiMiddlemanAdapter(),
}


def get_adapter(engine: str) -> EngineAdapter:
    """Returns the EngineAdapter for `engine`, raising ValueError on unknown engines."""
    key = str(engine).strip().lower()
    adapter = _ADAPTERS.get(key)
    if adapter is None:
        raise ValueError(f"unknown middle-man engine {engine!r}")
    return adapter
