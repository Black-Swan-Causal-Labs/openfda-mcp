"""openFDA MCP server — FDA drug and device regulatory metadata as MCP tools.

Built as the resolution layer for a real-world-evidence roster: given an FDA
application number or product name, resolve it to authoritative regulatory
metadata (sponsor, approval date, center, and for devices the risk class and
medical specialty).
"""
from .http import (
    OpenFDAError,
    OpenFDARequestError,
    OpenFDATransientError,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "OpenFDAError",
    "OpenFDARequestError",
    "OpenFDATransientError",
]
