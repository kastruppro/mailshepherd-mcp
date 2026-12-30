"""Read-only access layer for the Apple Mail Envelope Index."""

from . import queries
from .envelope import EnvelopeSchemaError, connect, probe_schema

__all__ = ["connect", "probe_schema", "EnvelopeSchemaError", "queries"]
