"""Read-only SQLite URI for local paths, including Windows extended drives."""
from pathlib import Path
import os
from urllib.parse import quote
from .local_paths import io_path


def readonly_uri(path):
    if os.name == 'nt':
        # Encode the extended Windows path as a URI *path*, not an authority.
        # Dropping its prefix can make SQLite fail beyond MAX_PATH even though
        # ordinary sqlite3.connect(extended_path) wrote the same file correctly.
        return 'file:' + quote(str(io_path(path)), safe=':') + '?mode=ro'
    return Path(path).resolve().as_uri() + '?mode=ro'
