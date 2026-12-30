"""Content-addressed raw feeds. Store exact bytes before transforming them."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Snapshot:
    game_pk: int
    sha256: str
    relative_path: str
    size_bytes: int
    observed_at: datetime
    source: str


class SnapshotStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    @staticmethod
    def _write(path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temporary file in the same directory, then publish atomically.
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            # Identical digest => identical content; never overwrite a different payload.
            try:
                os.link(tmp, path)
            except FileExistsError:
                if path.read_bytes() != payload:
                    raise RuntimeError(f"Raw snapshot collision/corruption: {path.name}")
        finally:
            Path(tmp).unlink(missing_ok=True)

    def put(self, game_pk: int, payload: bytes, *, source: str,
            observed_at: datetime | None = None) -> Snapshot:
        if not isinstance(game_pk, int) or isinstance(game_pk, bool) or game_pk < 1:
            raise ValueError("game_pk must be a positive integer")
        instant = observed_at or utc_now()
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("Observation timestamp must be timezone-aware")
        instant = instant.astimezone(timezone.utc)
        digest = hashlib.sha256(payload).hexdigest()
        relative = Path("game") / str(game_pk) / f"{digest}.json"
        self._write(self.root / relative, payload)
        snapshot = Snapshot(game_pk, digest, relative.as_posix(), len(payload), instant, source)
        # Preserve a small observation manifest even if the database load later fails.
        manifest = self.root / "observations" / str(game_pk) / (
            f"{instant.strftime('%Y%m%dT%H%M%S%fZ')}-{digest}.json"
        )
        self._write(manifest, json.dumps({
            "game_pk": game_pk, "sha256": digest,
            "relative_path": snapshot.relative_path, "size_bytes": len(payload),
            "observed_at_utc": instant.isoformat(), "source": source,
        }, sort_keys=True).encode("utf-8"))
        return snapshot
