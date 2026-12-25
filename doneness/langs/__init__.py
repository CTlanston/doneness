"""Language support, looked up by file extension."""

from __future__ import annotations

from doneness.langs.base import LanguageSupport
from doneness.langs.generic import GenericSupport
from doneness.langs.python import PythonSupport

_GENERIC = GenericSupport()
_DEEP: tuple[LanguageSupport, ...] = (PythonSupport(),)


def for_path(path: str) -> LanguageSupport:
    """The support for a file: a deep one when its extension is registered, else the generic one."""
    name = path.rsplit("/", 1)[-1]
    extension = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return next((support for support in _DEEP if extension in support.extensions), _GENERIC)
