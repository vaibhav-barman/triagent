"""Standalone MCP stdio server for read-only repository and stacktrace inspection."""

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from app.core.config import get_settings
from app.core.security import PathTraversalError, validate_repo_path, validate_service_name

mcp = FastMCP("repo-inspector")

MAX_READ_LINES = 200
MAX_COMMITS_LIMIT = 50

_PY_FRAME_RE = re.compile(
    r'^\s*File\s+"(?P<file>[^"]+)",\s+line\s+(?P<line>\d+)(?:,\s+in\s+(?P<func>.+))?$'
)
_PY_EXC_RE = re.compile(
    r"^(?P<exc>[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt)?)(?::\s*(?P<msg>.*))?$"
)

_JAVA_HEADER_RE = re.compile(
    r"^(?:Caused by:\s+)?(?P<exc>[A-Za-z0-9_.$]+(?:Exception|Error|Throwable))(?::\s*(?P<msg>.*))?$"
)
_JAVA_FRAME_RE = re.compile(
    r"^\s*at\s+(?P<symbol>[A-Za-z0-9_.$<>]+)\((?P<file>[^:()]+):(?P<line>\d+)\)\s*$"
)


def _get_repo_root() -> Path:
    env_root = os.environ.get("REPO_ROOT")
    if env_root:
        return Path(env_root).resolve(strict=False)
    return get_settings().repo_root_path


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get Recent Commits",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def get_recent_commits(service: str, limit: int = 5) -> list[dict[str, str]]:
    """Return recent git commits for a service fixture repo using safe subprocess args."""
    safe_service = validate_service_name(service)
    if limit < 1 or limit > MAX_COMMITS_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_COMMITS_LIMIT}, got {limit}.")

    repo_root = _get_repo_root()
    repo_dir = validate_repo_path(repo_root, safe_service)
    if not (repo_dir / ".git").exists():
        raise FileNotFoundError(f"Git repository not found for service {safe_service!r}")

    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "log",
            f"-n{limit}",
            "--pretty=format:%H%x1f%an%x1f%aI%x1f%s",
        ],
        capture_output=True,
        text=True,
        check=True,
        shell=False,
        timeout=15,
    )

    commits: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f", 3)
        if len(parts) == 4:
            commits.append(
                {
                    "sha": parts[0],
                    "author": parts[1],
                    "date": parts[2],
                    "message": parts[3],
                }
            )
    return commits


@mcp.tool(
    annotations=ToolAnnotations(
        title="Read Code File",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def read_code_file(file_path: str, start_line: int = 1, end_line: int = 200) -> dict[str, Any]:
    """Read up to 200 lines from a repository file under REPO_ROOT with strict path validation."""
    if start_line < 1:
        raise ValueError("start_line must be >= 1.")
    if end_line < start_line:
        raise ValueError("end_line must be >= start_line.")

    repo_root = _get_repo_root()
    resolved = validate_repo_path(repo_root, file_path)
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"Code file not found: {file_path!r}")

    # Re-verify resolved target is inside repo_root (belt-and-suspenders against TOCTOU symlinks)
    if not resolved.resolve(strict=True).is_relative_to(repo_root.resolve(strict=False)):
        raise PathTraversalError(f"Path escapes REPO_ROOT: {file_path!r}")

    all_lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
    total_lines = len(all_lines)

    requested_span = end_line - start_line + 1
    capped = requested_span > MAX_READ_LINES
    effective_end = min(end_line, start_line + MAX_READ_LINES - 1, total_lines)

    if start_line > total_lines:
        numbered = ""
        actual_end = start_line - 1
    else:
        selected = all_lines[start_line - 1 : effective_end]
        numbered = "\n".join(
            f"{line_no}: {line_text}"
            for line_no, line_text in enumerate(selected, start=start_line)
        )
        actual_end = effective_end

    return {
        "file_path": file_path,
        "start_line": start_line,
        "end_line": actual_end,
        "total_lines": total_lines,
        "truncated": capped,
        "content": numbered,
    }


def _parse_python_stacktrace(lines: list[str]) -> dict[str, Any] | None:
    frames: list[dict[str, Any]] = []
    for line in lines:
        match = _PY_FRAME_RE.match(line)
        if match:
            frames.append(
                {
                    "file": match.group("file").strip(),
                    "line": int(match.group("line")),
                    "function": (match.group("func") or "").strip(),
                }
            )

    if not frames:
        return None

    exception_type = "UnknownException"
    message = ""
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("File ") or stripped.startswith("Traceback "):
            continue
        exc_match = _PY_EXC_RE.match(stripped)
        if exc_match and (
            "Error" in exc_match.group("exc")
            or "Exception" in exc_match.group("exc")
            or ":" in stripped
        ):
            exception_type = exc_match.group("exc").strip()
            message = (exc_match.group("msg") or "").strip()
            break

    root_frame = frames[-1]
    return {
        "language": "python",
        "exception_type": exception_type,
        "message": message,
        "failing_file": root_frame["file"],
        "failing_line": root_frame["line"],
        "root_frame": root_frame,
        "frames": frames,
    }


def _parse_java_stacktrace(lines: list[str]) -> dict[str, Any] | None:
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        frame_match = _JAVA_FRAME_RE.match(line)
        if frame_match:
            if current is None:
                current = {"exception_type": "UnknownException", "message": "", "frames": []}
                sections.append(current)
            current["frames"].append(
                {
                    "file": frame_match.group("file").strip(),
                    "line": int(frame_match.group("line")),
                    "function": frame_match.group("symbol").strip(),
                }
            )
            continue

        header_match = _JAVA_HEADER_RE.match(stripped)
        if header_match:
            current = {
                "exception_type": header_match.group("exc").strip(),
                "message": (header_match.group("msg") or "").strip(),
                "frames": [],
            }
            sections.append(current)

    all_frames = [frame for sec in sections for frame in sec["frames"]]
    if not all_frames:
        return None

    # Use the deepest Caused by section that has frames as the root cause; fallback to first section
    root_section = next((sec for sec in reversed(sections) if sec["frames"]), sections[0])
    root_frame = root_section["frames"][0]
    top_section = sections[0]

    return {
        "language": "java",
        "exception_type": top_section["exception_type"],
        "root_cause_exception": root_section["exception_type"],
        "message": root_section["message"] or top_section["message"],
        "failing_file": root_frame["file"],
        "failing_line": root_frame["line"],
        "root_frame": root_frame,
        "frames": all_frames,
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Parse Stacktrace",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def parse_stacktrace(stacktrace: str) -> dict[str, Any]:
    """Parse Python or Java stacktraces into exception type, failing file/line, and root frame."""
    if not stacktrace or not stacktrace.strip():
        raise ValueError("stacktrace must be non-empty.")

    lines = stacktrace.strip().splitlines()
    py_result = _parse_python_stacktrace(lines)
    if py_result is not None:
        return py_result

    java_result = _parse_java_stacktrace(lines)
    if java_result is not None:
        return java_result

    return {
        "language": "unknown",
        "exception_type": "UnknownException",
        "message": lines[0].strip(),
        "failing_file": None,
        "failing_line": None,
        "root_frame": None,
        "frames": [],
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
