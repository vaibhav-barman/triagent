"""Standalone MCP stdio server for incident ticket inspection and validated mutating ops."""

import os
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import psycopg
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator

from app.core.config import get_settings

mcp = FastMCP("incident-ops")

_TICKET_ID_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,39}$")
_SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}[a-z0-9]$")
_BRANCH_RE = re.compile(r"^[a-z0-9][a-z0-9/_-]{2,62}[a-z0-9]$")


class TicketStatus(StrEnum):
    """Allowed incident ticket lifecycle statuses."""

    OPEN = "open"
    INVESTIGATING = "investigating"
    MITIGATED = "mitigated"
    RESOLVED = "resolved"
    CLOSED = "closed"


class UpdateIncidentTicketArgs(BaseModel):
    """Validated arguments for update_incident_ticket."""

    ticket_id: str = Field(..., min_length=2, max_length=40)
    status: TicketStatus
    root_cause_summary: str = Field(..., min_length=5, max_length=4000)

    @field_validator("ticket_id")
    @classmethod
    def _validate_ticket_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _TICKET_ID_RE.match(cleaned):
            raise ValueError(f"Invalid ticket_id format: {value!r}")
        return cleaned

    @field_validator("root_cause_summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 5:
            raise ValueError("root_cause_summary must be at least 5 non-whitespace characters.")
        return cleaned


class CreateRemediationPrArgs(BaseModel):
    """Validated arguments for create_remediation_pr (draft DB record)."""

    service: str = Field(..., min_length=2, max_length=64)
    branch_name: str = Field(..., min_length=4, max_length=64)
    patch_description: str = Field(..., min_length=10, max_length=4000)

    @field_validator("service")
    @classmethod
    def _validate_service(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SERVICE_RE.match(cleaned):
            raise ValueError(f"Invalid service identifier: {value!r}")
        return cleaned

    @field_validator("branch_name")
    @classmethod
    def _validate_branch_name(cls, value: str) -> str:
        cleaned = value.strip()
        if ".." in cleaned or "//" in cleaned or not _BRANCH_RE.match(cleaned):
            raise ValueError(
                f"Invalid branch_name {value!r}: must match {_BRANCH_RE.pattern} "
                "and must not contain '..' or '//'."
            )
        return cleaned

    @field_validator("patch_description")
    @classmethod
    def _validate_patch_description(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 10:
            raise ValueError("patch_description must be at least 10 non-whitespace characters.")
        return cleaned


def _get_database_url() -> str:
    return os.environ.get("DATABASE_URL", get_settings().database_url).strip()


def _sqlite_path_from_url(database_url: str) -> Path:
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError(f"Expected sqlite:/// URL, got {database_url!r}")
    return Path(database_url[len(prefix) :])


def _is_postgres_url(database_url: str) -> bool:
    return database_url.startswith("postgresql://") or database_url.startswith("postgres://")


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in row.items():
        if isinstance(val, datetime):
            out[key] = val.isoformat()
        else:
            out[key] = val
    return out


class IncidentOpsRepository:
    """Explicit PostgreSQL or SQLite persistence layer for tickets and draft remediation PRs."""

    def __init__(self, database_url: str | None = None) -> None:
        self._explicit_url = database_url

    @property
    def database_url(self) -> str:
        return self._explicit_url or _get_database_url()

    def get_ticket(self, ticket_id: str) -> dict[str, Any]:
        cleaned_id = ticket_id.strip()
        if not _TICKET_ID_RE.match(cleaned_id):
            raise ValueError(f"Invalid ticket_id format: {ticket_id!r}")

        url = self.database_url
        if _is_postgres_url(url):
            with psycopg.connect(url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM tickets WHERE ticket_id = %s", (cleaned_id,))
                    row = cur.fetchone()
            if row is None:
                raise ValueError(f"Ticket not found: {cleaned_id}")
            return _serialize_row(dict(row))

        if url.startswith("sqlite:///"):
            db_path = _sqlite_path_from_url(url)
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (cleaned_id,),
                ).fetchone()
            if row is None:
                raise ValueError(f"Ticket not found: {cleaned_id}")
            return dict(row)

        raise ValueError(f"Unsupported DATABASE_URL scheme: {url!r}")

    def update_ticket(self, args: UpdateIncidentTicketArgs) -> dict[str, Any]:
        url = self.database_url
        now_iso = datetime.now(UTC).isoformat()

        if _is_postgres_url(url):
            with psycopg.connect(url, row_factory=dict_row, autocommit=False) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE tickets
                        SET status = %s, root_cause_summary = %s, updated_at = NOW()
                        WHERE ticket_id = %s
                        RETURNING *
                        """,
                        (args.status.value, args.root_cause_summary, args.ticket_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        raise ValueError(f"Ticket not found: {args.ticket_id}")
                conn.commit()
            return _serialize_row(dict(row))

        if url.startswith("sqlite:///"):
            db_path = _sqlite_path_from_url(url)
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(
                    """
                    UPDATE tickets
                    SET status = ?, root_cause_summary = ?, updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (args.status.value, args.root_cause_summary, now_iso, args.ticket_id),
                )
                if cur.rowcount == 0:
                    conn.rollback()
                    raise ValueError(f"Ticket not found: {args.ticket_id}")
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (args.ticket_id,),
                ).fetchone()
            return dict(row)

        raise ValueError(f"Unsupported DATABASE_URL scheme: {url!r}")

    def create_draft_pr(self, args: CreateRemediationPrArgs) -> dict[str, Any]:
        url = self.database_url
        pr_id = f"PR-{uuid.uuid4().hex[:8].upper()}"
        now_iso = datetime.now(UTC).isoformat()

        if _is_postgres_url(url):
            with psycopg.connect(url, row_factory=dict_row, autocommit=False) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO remediation_prs (
                            pr_id, service, branch_name, patch_description, status
                        ) VALUES (%s, %s, %s, %s, 'draft')
                        RETURNING *
                        """,
                        (pr_id, args.service, args.branch_name, args.patch_description),
                    )
                    row = cur.fetchone()
                conn.commit()
            return _serialize_row(dict(row))

        if url.startswith("sqlite:///"):
            db_path = _sqlite_path_from_url(url)
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute(
                    """
                    INSERT INTO remediation_prs (
                        pr_id, service, branch_name, patch_description, status, created_at
                    ) VALUES (?, ?, ?, ?, 'draft', ?)
                    """,
                    (pr_id, args.service, args.branch_name, args.patch_description, now_iso),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM remediation_prs WHERE pr_id = ?",
                    (pr_id,),
                ).fetchone()
            return dict(row)

        raise ValueError(f"Unsupported DATABASE_URL scheme: {url!r}")


_repo = IncidentOpsRepository()


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get Incident Ticket",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def get_incident_ticket(ticket_id: str) -> dict[str, Any]:
    """Retrieve a single incident ticket by ID (read-only)."""
    return _repo.get_ticket(ticket_id)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Update Incident Ticket",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def update_incident_ticket(
    ticket_id: str,
    status: str,
    root_cause_summary: str,
) -> dict[str, Any]:
    """Update an existing incident ticket status and root cause summary (mutating)."""
    validated = UpdateIncidentTicketArgs(
        ticket_id=ticket_id,
        status=TicketStatus(status),
        root_cause_summary=root_cause_summary,
    )
    return _repo.update_ticket(validated)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Create Remediation PR Draft",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def create_remediation_pr(
    service: str,
    branch_name: str,
    patch_description: str,
) -> dict[str, Any]:
    """Create a draft remediation PR record in the database (mutating; does not call GitHub)."""
    validated = CreateRemediationPrArgs(
        service=service,
        branch_name=branch_name,
        patch_description=patch_description,
    )
    return _repo.create_draft_pr(validated)


if __name__ == "__main__":
    mcp.run(transport="stdio")
