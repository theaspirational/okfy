"""On Windows, pages that a test writes have the line ends that it wrote, as on POSIX, and a bundle copied from one too."""
import os
import pathlib

if os.name == "nt":
    _write = pathlib.Path.write_text
    pathlib.Path.write_text = lambda self, data, encoding="utf-8", errors=None, newline="\n": _write(
        self, data, encoding=encoding, errors=errors, newline=newline)
    _read = pathlib.Path.read_text
    pathlib.Path.read_text = lambda self, encoding="utf-8", errors=None, **more: _read(self, encoding=encoding, errors=errors, **more)
