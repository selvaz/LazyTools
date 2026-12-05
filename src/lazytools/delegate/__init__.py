"""Unified delegation facade for pipeline runs and code-bridge jobs.

The public API lives in its own package because it coordinates two peer
subsystems without making either subsystem depend on the other.
"""

from .facade import Handle, delegate

__all__ = ["Handle", "delegate"]
