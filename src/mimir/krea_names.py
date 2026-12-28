"""Where the Krea worker puts a picture.

The worker makes the folders on the PC, and Mímir names them on the page
before anything is drawn. Both must come to the same name, so the rule is here
and nowhere else. Nothing but the standard library: the worker starts anew for
each "Open folder" click.
"""

from __future__ import annotations

import re

RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$")


def safe(name: str) -> str:
    """A name that is one plain folder or file name, whatever was asked for."""
    s = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:60] or "x"
    return s + "_" if RESERVED.match(s) else s


def folder_name(project: str, batch: str) -> str:
    return f"{safe(project)}/{safe(batch)}"


def file_name(name: str, short_id: str, number: int) -> str:
    return f"{safe(name)}_{short_id}_{number:02d}.png"
