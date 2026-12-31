"""Bounded process-owned reload records, independent of runtime storage leases."""

import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .storage import DatabaseOwnership

ReloadStatus = Literal[
    "pending",
    "running",
    "stale",
    "conflict",
    "cancelled",
    "rejected",
    "unsafe_shutdown",
    "cleanup_unsafe",
    "initialization_failed",
    "recovered",
    "succeeded",
    "unknown",
]
ReloadStage = Literal["accepted", "preflight", "retiring", "initializing", "recovering", "complete"]


class ReloadRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    requested: Literal["reload"] = "reload"
    generation: str | None = Field(pattern=r"^[0-9a-f]{32}$")
    result_generation: str | None = Field(pattern=r"^[0-9a-f]{32}$")
    process_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    status: ReloadStatus
    stage: ReloadStage
    diagnostics: list[Annotated[str, Field(max_length=512)]] = Field(max_length=32)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    owner_id: str | None = Field(default=None, exclude=True, max_length=255)

    def public_data(self) -> dict:
        return self.model_dump(mode="json")


class RuntimeOperationJournal:
    LIMIT = 64

    def __init__(self, config_dir: Path):
        directory = config_dir / ".storage"
        if directory.is_symlink():
            raise ValueError("Runtime operation storage must not be a symbolic link")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            directory.chmod(0o700)
        self.path = directory / "runtime-operations.db"
        self.ownership = DatabaseOwnership(self.path)
        self.ownership.acquire()
        self._closed = False
        try:
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            except FileExistsError:
                info = self.path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Runtime operation journal must be a regular private file")
            else:
                os.close(descriptor)
            if os.name != "nt":
                self.path.chmod(0o600)
            with closing(sqlite3.connect(self.path, timeout=1)) as connection, connection:
                connection.execute("CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, owner TEXT, updated TEXT NOT NULL, data TEXT NOT NULL)")
                for record in self._read(connection):
                    if record.status in {"pending", "running"}:
                        record.status = "unknown"
                        record.stage = "complete"
                        record.updated_at = datetime.now(timezone.utc)
                        record.diagnostics = [
                            *record.diagnostics[:31],
                            "The Python process was interrupted; the operation outcome is unknown and will not be replayed",
                        ]
                        self._write(connection, record)
        except BaseException:
            self.ownership.release()
            raise

    @staticmethod
    def _read(connection: sqlite3.Connection) -> list[ReloadRecord]:
        rows = connection.execute("SELECT owner,data FROM operations ORDER BY updated").fetchall()
        if len(rows) > RuntimeOperationJournal.LIMIT:
            raise ValueError("Runtime operation journal exceeds its bounded capacity")
        return [RuntimeOperationJournal._decode(owner, data) for owner, data in rows]

    @staticmethod
    def _decode(owner: str | None, data: str) -> ReloadRecord:
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise ValueError("Runtime operation records must be objects")
        return ReloadRecord.model_validate({**parsed, "owner_id": owner})

    @staticmethod
    def _write(connection: sqlite3.Connection, record: ReloadRecord) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO operations(id,owner,updated,data) VALUES(?,?,?,?)",
            (record.operation_id, record.owner_id, record.updated_at.isoformat(), record.model_dump_json()),
        )
        connection.execute(
            "DELETE FROM operations WHERE id NOT IN (SELECT id FROM operations ORDER BY (json_extract(data,'$.status') IN ('pending','running')) DESC, updated DESC LIMIT ?)",
            (RuntimeOperationJournal.LIMIT,),
        )

    def store(self, record: ReloadRecord) -> None:
        if self._closed:
            raise RuntimeError("The operation journal no longer has process ownership")
        with closing(sqlite3.connect(self.path, timeout=1)) as connection, connection:
            self._write(connection, record)

    def get(self, operation_id: str) -> ReloadRecord | None:
        with closing(sqlite3.connect(self.path, timeout=1)) as connection:
            row = connection.execute("SELECT owner,data FROM operations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            return None
        owner, data = row
        return self._decode(owner, data)

    def close(self) -> None:
        self._closed = True
        self.ownership.release()
