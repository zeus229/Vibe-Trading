"""Owner-saved allocation targets. They are only input for a proposal and never create orders."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config.paths import get_runtime_root
from src.portfolio.native_book import AllocationError
from src.projects.files import locked

FILENAME = "rebalance_targets.json"
EMPTY = {"revision": 0, "updated_at": None, "target_weights": {}, "symbols": {}}


def portfolio_key(snapshot: dict[str, Any]) -> str:
    """Identify the portfolio by the configured sources it combines, not by labels, holdings or currency."""
    sources = sorted({str(row.get("source_id") or "") for row in snapshot.get("accounts") or []})
    if not sources or "" in sources:
        raise AllocationError("identity", "This portfolio has no stable account identity, so targets cannot be saved.")
    return json.dumps(sources, ensure_ascii=False)


def _valid(entry: Any) -> bool:
    return (isinstance(entry, dict) and type(entry.get("revision")) is int and isinstance(entry.get("symbols"), dict)
            and isinstance(entry.get("target_weights"), dict)
            and all(type(value) in (int, float) and 0 <= value <= 1 for value in entry["target_weights"].values()))


class RebalanceTargetStore:
    """One set of target weights per portfolio, always replaced as a whole.

    Weights are kept exactly as the owner saved them: a holding that is bought or
    sold later never changes them. ``revision`` grows with every write, including
    a clear, so a device showing old targets cannot silently replace newer ones.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_runtime_root() / "portfolio" / FILENAME

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise AllocationError("unreadable", "Saved allocation targets are unreadable.") from exc
        portfolios = data.get("portfolios") if isinstance(data, dict) else None
        if not isinstance(portfolios, dict) or not all(map(_valid, portfolios.values())):
            raise AllocationError("unreadable", "Saved allocation targets are unreadable.")
        return portfolios

    def load(self, portfolio: str) -> dict[str, Any]:
        """Return the saved weights of one portfolio, empty when nothing is saved.

        Raises:
            AllocationError: The file exists but cannot be trusted; it is left untouched.
        """
        entry = self._read().get(portfolio, EMPTY)
        return {key: entry.get(key) for key in EMPTY}

    def replace(
        self, portfolio: str, target_weights: dict[str, float], symbols: dict[str, str], *, revision: int,
    ) -> dict[str, Any]:
        """Write validated weights for one portfolio; an empty mapping clears them.

        Args:
            portfolio: ``portfolio_key`` of the snapshot the owner is looking at.
            target_weights: Fractions already checked against that snapshot.
            symbols: Readable names, kept for holdings that are sold later.
            revision: The revision the caller last read.

        Raises:
            AllocationError: A newer revision is stored, or the file is unreadable.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with locked(self.path.with_suffix(".json.lock")):
            portfolios = self._read()
            stored = portfolios.get(portfolio, EMPTY)["revision"]
            if stored != revision:
                raise AllocationError("changed", "Saved targets changed in another session. Reload before saving.")
            entry = {"revision": stored + 1, "updated_at": datetime.now(timezone.utc).isoformat(),
                     "target_weights": target_weights, "symbols": symbols}
            data = {"version": 1, "portfolios": {**portfolios, portfolio: entry}}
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
        return entry
