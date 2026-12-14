"""
Counters that have to survive a restart, because alerts fire on increases
"""

import fcntl
import json
import os
import tempfile
from typing import Any

from paperless_s3_archiver.config import Config


class State:
    """
    One entity's persistent counters

    Written atomically, so a job killed mid-write leaves the previous state
    rather than an unparseable file. A counter that resets to zero looks like a
    drop to Prometheus and hides whatever it was counting.

    Several jobs share the file and may overlap: the tap runs every few minutes,
    including while a long export runs. So a save does not write back the
    snapshot this run loaded. Under an exclusive lock it re-reads the file and
    applies only this run's own changes, the amounts it added to counters and
    the keys it set, and nothing another job wrote in the meantime is lost. The
    lock is held only for the save, so no job waits for another to finish.
    """

    def __init__(self, cfg: Config) -> None:
        self.path = cfg.state_dir / "state.json"
        self.lock_path = cfg.state_dir / "state.lock"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, Any] = self._read()
        self._added: dict[str, int] = {}
        self._set: dict[str, Any] = {}

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def bump(self, key: str, amount: int = 1) -> int:
        """
        Add to a counter

        Parameters
        ----------
        key
            The counter's name.
        amount
            How much to add.

        Returns
        -------
        :
            The new value.
        """
        self.data[key] = int(self.data.get(key, 0)) + amount
        self._added[key] = self._added.get(key, 0) + amount
        return self.data[key]

    def get(self, key: str, default: Any = 0) -> Any:
        """
        Read a counter

        Parameters
        ----------
        key
            The counter's name.
        default
            What to return when it has never been set.

        Returns
        -------
        :
            The stored value, or `default`.
        """
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """
        Overwrite a value

        Parameters
        ----------
        key
            The counter's name.
        value
            The value to store.
        """
        self.data[key] = value
        self._set[key] = value
        self._added.pop(key, None)

    def save(self) -> None:
        """Merge this run's changes into the file on disk, atomically and under a lock."""
        with self.lock_path.open("a") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX)
            try:
                merged = self._read()
                for key, amount in self._added.items():
                    merged[key] = int(merged.get(key, 0)) + amount
                merged.update(self._set)
                # A name of its own, so two writers can never share a half-written file.
                fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".state.", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                        tmp.write(json.dumps(merged, indent=2, sort_keys=True))
                    os.replace(tmp_name, self.path)
                except BaseException:
                    os.unlink(tmp_name)
                    raise
            finally:
                fcntl.lockf(lock, fcntl.LOCK_UN)
        self.data = merged
        self._added.clear()
        self._set.clear()
