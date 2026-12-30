"""On-disk ``.emlx`` access - headers, body, and locator.

This layer reads message headers from disk so we can extract
``List-Unsubscribe`` / ``List-ID`` / ``Precedence`` - fields Apple Mail
does NOT surface through the Envelope Index. Reads are typically ~3 ms
per file.
"""

from .locator import EmlxNotFoundError, locate_emlx
from .parser import EmlxParseError, ParsedEmlx, parse_emlx_headers
from .unsubscribe import UnsubscribeInfo, extract_unsubscribe_info

__all__ = [
    "EmlxNotFoundError",
    "EmlxParseError",
    "ParsedEmlx",
    "UnsubscribeInfo",
    "extract_unsubscribe_info",
    "locate_emlx",
    "parse_emlx_headers",
]
