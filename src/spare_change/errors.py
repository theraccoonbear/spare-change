"""Base error for the agent harness interfaces (quota sources, agent runners)."""

from __future__ import annotations


class HarnessError(Exception):
    """A quota source or an agent runner failed. The dispatcher reports it as
    an error tick and carries on."""
