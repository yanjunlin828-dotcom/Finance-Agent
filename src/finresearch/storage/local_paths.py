"""Normalize local paths before Windows extended I/O; no global settings."""
import os
from pathlib import Path


def io_path(value):
    """Absolute I/O path. Callers still own all directory confinement checks."""
    path = Path(value).resolve()
    if os.name != 'nt':
        return path
    text = str(path)
    if text.startswith('\\\\?\\'):
        return path
    if text.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + text[2:])
    return Path('\\\\?\\' + text)


def comparison_path(value):
    """Resolve aliases for comparisons; never use the result for deep I/O."""
    text = str(io_path(value))
    if os.name == 'nt':
        if text.startswith('\\\\?\\UNC\\'):
            text = '\\\\' + text[8:]
        elif text.startswith('\\\\?\\'):
            text = text[4:]
    return Path(text)
