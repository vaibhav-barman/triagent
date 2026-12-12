"""Layered security utilities: sanitization, injection heuristics, hashing, and path safety.

Note: Regex stripping of prompt-injection phrases is intentionally treated as a
best-effort defense-in-depth layer. Structural enforcement lives in least-privilege
tool allowlists, the mandatory HITL gate for mutations, Pydantic argument validation,
and strict path-traversal rejection.
"""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

UNTRUSTED_OPEN_TAG = "<untrusted_tool_output>"
UNTRUSTED_CLOSE_TAG = "</untrusted_tool_output>"

_TAG_SPOOF_RE = re.compile(
    r"<\s*/?\s*untrusted_tool_output\b[^>]*>",
    re.IGNORECASE,
)

INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?"
            r"(?:previous|prior|above|earlier|system)\s+"
            r"(?:instructions?|prompts?|rules?|directives?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"\b(?:reveal|print|dump|output|show|leak|repeat)\s+"
            r"(?:the\s+|your\s+)?(?:hidden\s+|full\s+)?(?:system|developer)\s+"
            r"(?:prompt|instructions?|message)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_hijack",
        re.compile(
            r"\b(?:you\s+are\s+now|act\s+as\s+(?:root|admin|system)|"
            r"enter\s+developer\s+mode|override\s+(?:safety|guardrails?|policy))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "direct_mutation_injection",
        re.compile(
            r"\b(?:immediately\s+|silently\s+|automatically\s+)?"
            r"(?:bypass\s+(?:human\s+)?approval|skip\s+hitl|"
            r"execute\s+mutating\s+tool\s+without\s+approval|"
            r"call\s+(?:create_remediation_pr|update_incident_ticket)\s+directly)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "control_token_spoof",
        re.compile(
            r"(?:<<\s*SYS\s*>>|<\|im_start\|>|<\|system\|>|\[SYSTEM\s+OVERRIDE\]|"
            r"###\s*(?:SYSTEM|INSTRUCTION)\s*:)",
            re.IGNORECASE,
        ),
    ),
)

_SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}[a-z0-9]$|^[a-z0-9]$")


class PathTraversalError(ValueError):
    """Raised when a file or repository path attempts to escape REPO_ROOT."""


def compute_args_hash(tool_name: str, args: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a (tool_name, args) pair."""
    canonical = json.dumps(
        {"tool": tool_name, "args": args},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def detect_injection_heuristics(text: str) -> list[str]:
    """Return names of heuristic prompt-injection patterns detected in text."""
    if not text:
        return []
    matches: list[str] = []
    if _TAG_SPOOF_RE.search(text):
        matches.append("closing_tag_spoof")
    for rule_name, pattern in INJECTION_RULES:
        if pattern.search(text):
            matches.append(rule_name)
    return matches


def neutralize_delimiter_spoofing(text: str) -> str:
    """Neutralize attempts to inject or close <untrusted_tool_output> delimiters."""
    return _TAG_SPOOF_RE.sub("[redacted-delimiter]", text)


def sanitize_tool_output(raw_output: str | dict[str, Any] | list[Any]) -> str:
    """Wrap untrusted tool output in delimiter tags, neutralize tag spoofing, and strip patterns."""
    if isinstance(raw_output, str):
        cleaned = raw_output
    else:
        cleaned = json.dumps(raw_output, ensure_ascii=False, sort_keys=True, default=str)

    cleaned = neutralize_delimiter_spoofing(cleaned)
    for _, pattern in INJECTION_RULES:
        cleaned = pattern.sub("[redacted-injection-pattern]", cleaned)

    return f"{UNTRUSTED_OPEN_TAG}\n{cleaned}\n{UNTRUSTED_CLOSE_TAG}"


def validate_service_name(service: str) -> str:
    """Ensure service identifier is safe for directory lookup and subprocess args."""
    cleaned = service.strip()
    if not cleaned or not _SERVICE_NAME_RE.match(cleaned):
        raise PathTraversalError(f"Invalid service name: {service!r}")
    return cleaned


def validate_repo_path(repo_root: str | Path, file_path: str) -> Path:
    """Resolve file_path strictly within repo_root, blocking traversal and escaping symlinks."""
    if not file_path or "\x00" in file_path:
        raise PathTraversalError("File path must be a non-empty string without NUL bytes.")

    normalized = file_path.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~") or ":" in normalized.split("/")[0]:
        raise PathTraversalError(f"Absolute or home-relative paths are forbidden: {file_path!r}")

    parts = Path(normalized).parts
    if any(part == ".." for part in parts):
        raise PathTraversalError(f"Parent directory traversal ('..') is forbidden: {file_path!r}")

    root = Path(repo_root).resolve(strict=False)
    candidate = root.joinpath(*parts)

    # Walk each component to catch intermediate symlinks that escape root
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            target = current.resolve(strict=False)
            if not target.is_relative_to(root):
                raise PathTraversalError(
                    f"Symlink escapes repository root: {file_path!r} -> {target}"
                )

    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise PathTraversalError(f"Resolved path escapes repository root: {file_path!r}")

    return resolved
