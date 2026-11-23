"""Bounded command de-duplication, shared by the simulator and mirrored in firmware.

MQTT QoS 1 is *at least once*: a broker or a reconnecting device will happily
redeliver a command. Re-applying ``set_fan(on)`` is harmless, but re-applying a
toggle, a reboot or a metered action is not -- so every actor that executes
commands keeps a small window of seen ``command_id``s.

The window is a fixed-capacity FIFO rather than an unbounded set because the
real firmware has a few tens of kilobytes of RAM; ``firmware/shared``
implements the same ring buffer in C++.
"""

from __future__ import annotations

from collections import OrderedDict


class CommandDeduper:
    """Remember the last ``capacity`` command ids.

    >>> d = CommandDeduper(capacity=2)
    >>> d.seen("a")
    False
    >>> d.seen("a")
    True
    >>> d.seen("b"), d.seen("c")   # "a" is evicted
    (False, False)
    >>> d.seen("a")
    False
    """

    __slots__ = ("_capacity", "_ids")

    def __init__(self, capacity: int = 32) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._capacity = capacity
        self._ids: OrderedDict[str, None] = OrderedDict()

    def seen(self, command_id: str) -> bool:
        """Return True if ``command_id`` was already recorded; record it either way."""
        if command_id in self._ids:
            self._ids.move_to_end(command_id)
            return True
        self._ids[command_id] = None
        while len(self._ids) > self._capacity:
            self._ids.popitem(last=False)
        return False

    def __contains__(self, command_id: object) -> bool:
        return command_id in self._ids

    def __len__(self) -> int:
        return len(self._ids)

    def clear(self) -> None:
        self._ids.clear()
