"""Owner-saved allocation targets. They are only input for a proposal and never create orders."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config.paths import get_runtime_root
from src.projects.files import locked

FILENAME = "rebalance_targets.json"


class TargetsChanged(ValueError):
    """Another session saved or cleared the targets first."""


class RebalanceTargetStore:
    """One saved set of target weights, replaced as a whole.

    ``revision`` grows with every write, including a clear, so a device showing
    old targets cannot silently replace newer ones.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_runtime_root() / "portfolio" / FILENAME

    def load(self) -> dict[str, Any]:
        """Return ``revision`` and the saved weights, or no weights when nothing is saved.

        Raises:
            ValueError: The file exists but cannot be trusted; it is left untouched.
        """
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"revision": 0, "updated_at": None, "target_weights": {}, "symbols": {}}
        except (OSError, ValueError) as exc:
            raise ValueError("Saved allocation targets are unreadable.") from exc
        if (not isinstance(data, dict) or type(data.get("revision")) is not int
                or not isinstance(data.get("target_weights"), dict) or not isinstance(data.get("symbols"), dict)
                or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in data["target_weights"].values())):
            raise ValueError("Saved allocation targets are unreadable.")
        return {key: data.get(key) for key in ("revision", "updated_at", "target_weights", "symbols")}

    def replace(self, target_weights: dict[str, float], symbols: dict[str, str], *, revision: int) -> dict[str, Any]:
        """Write validated weights; an empty mapping clears them.

        Args:
            target_weights: Fractions already checked against a snapshot.
            symbols: Readable names, kept for holdings that are sold later.
            revision: The revision the caller last read.

        Raises:
            TargetsChanged: A newer revision is stored.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with locked(self.path.with_suffix(".json.lock")):
            stored = self.load()["revision"]
            if stored != revision:
                raise TargetsChanged("Saved targets changed in another session. Reload before saving.")
            data = {"revision": stored + 1, "updated_at": datetime.now(timezone.utc).isoformat(),
                    "target_weights": target_weights, "symbols": symbols}
            descriptor, temporary = tempfile.mkstemp(prefix=".targets-", suffix=".json", dir=self.path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return data
