# Copyright 2026 Dorsal Hub LTD
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import datetime
import functools
import hashlib
import pathlib
import re
import struct
import sys
import types
from typing import TYPE_CHECKING, Any, Callable, cast

if TYPE_CHECKING:
    from pydantic import BaseModel

_DATE_TYPES = (datetime.date, datetime.time, datetime.datetime, datetime.timedelta)
_PATH_TYPES = (pathlib.PurePosixPath, pathlib.PureWindowsPath, pathlib.PosixPath, pathlib.WindowsPath)
_CONTAINER_TYPES = (list, tuple, dict, set, frozenset)
_TYPE_QUALNAME = type.__dict__["__qualname__"]
_TYPE_MODULE = type.__dict__["__module__"]
_TYPE_DICT = type.__dict__["__dict__"]
_MODULE_DICT = vars(types.ModuleType)["__dict__"]


class UnfingerprintableValue(Exception):
    """A value whose content can't be told apart from another's by its fingerprint."""

    def __init__(self, reason: str, where: str = "") -> None:
        self.reason = reason
        self.where = where
        super().__init__(f"{where or 'the value'}: {reason}")

    def inside(self, segment: str) -> "UnfingerprintableValue":
        """Return the same error with `segment` put in front of its location."""
        return UnfingerprintableValue(self.reason, segment + self.where)


def fingerprint(value: Any) -> str:
    """
    Return a SHA-256 hex digest of `value` that differs for any two values a model could tell apart.

    Plain data, compiled patterns, pathlib paths, dates and times, and functions and classes reachable by their
    module and qualified name are accepted. Raises `UnfingerprintableValue` for anything else.
    """
    return hashlib.sha256(_Walk().token(value)).hexdigest()


@functools.lru_cache(maxsize=1)
def _config_models() -> tuple[type, ...]:
    from dorsal.file.configs.model_runner import (
        FileExtensionDependencyConfig,
        FilenameDependencyConfig,
        FileSizeDependencyConfig,
        MediaTypeDependencyConfig,
        ModelRunnerPipelineStep,
    )

    return (
        ModelRunnerPipelineStep,
        MediaTypeDependencyConfig,
        FileExtensionDependencyConfig,
        FileSizeDependencyConfig,
        FilenameDependencyConfig,
    )


@functools.lru_cache(maxsize=1)
def _import_path_type() -> type:
    from dorsal.common.validators import CallableImportPath

    return CallableImportPath


def _sized(tag: bytes, payload: bytes) -> bytes:
    return tag + len(payload).to_bytes(8, "big") + payload


def _text(value: str) -> bytes:
    return _sized(b"s", value.encode("utf-8", "surrogatepass"))


def _digest(tag: bytes, tokens: list[bytes]) -> bytes:
    return tag + hashlib.sha256(b"".join(tokens)).digest()


def _type_name(kind: type) -> str:
    module = _TYPE_MODULE.__get__(kind, type)
    qualname = _TYPE_QUALNAME.__get__(kind, type)
    if type(module) is not str or type(qualname) is not str:
        return "an unnamed type"
    return f"{module}.{qualname}"


def _key_segment(key: Any) -> str:
    kind = type(key)
    if kind is str and len(key) <= 40 and key.isidentifier():
        return f"[{key!r}]"
    if kind is int and key.bit_length() <= 64:
        return f"[{key}]"
    return f"[<{_type_name(kind)} key>]"


def _static_member(owner: Any, name: str) -> Any:
    kind = type(owner)
    if kind is types.ModuleType:
        namespace = _MODULE_DICT.__get__(owner, kind)
    elif issubclass(kind, type):
        namespace = _TYPE_DICT.__get__(owner, type)
    else:
        return None
    if type(namespace) is not dict and type(namespace) is not types.MappingProxyType:
        return None
    return namespace.get(name)


def _named(value: Any, kind: type) -> bytes:
    if kind is types.BuiltinFunctionType:
        owner = value.__self__
        if owner is not None and type(owner) is not types.ModuleType:
            raise UnfingerprintableValue("a method bound to an object")
        module, qualname = value.__module__, value.__name__
    elif kind is types.FunctionType:
        module, qualname = value.__module__, value.__qualname__
    else:
        module, qualname = _TYPE_MODULE.__get__(value, type), _TYPE_QUALNAME.__get__(value, type)
    if type(module) is not str or type(qualname) is not str:
        raise UnfingerprintableValue("a function or class with no module")
    if module == "__main__":
        raise UnfingerprintableValue(f"a function or class defined in __main__ ({qualname})")
    target: Any = sys.modules.get(module)
    for part in qualname.split("."):
        target = _static_member(target, part)
    if target is not value:
        raise UnfingerprintableValue(f"a function or class not reachable by its name ({module}.{qualname})")
    return b"n" + _text(module) + _text(qualname)


_Handler = Callable[["_Walk", Any], bytes]


@functools.lru_cache(maxsize=1)
def _handlers() -> dict[int, _Handler]:
    handlers: dict[type, _Handler] = {
        type(None): lambda walk, value: b"N",
        bool: lambda walk, value: b"T" if value else b"F",
        int: lambda walk, value: _sized(b"i", format(value, "x").encode("ascii")),
        float: lambda walk, value: b"f" + struct.pack(">d", value),
        str: lambda walk, value: _text(value),
        bytes: lambda walk, value: _sized(b"y", value),
        bytearray: lambda walk, value: _sized(b"Y", bytes(value)),
        re.Pattern: _Walk._pattern,
        _import_path_type(): _Walk._import_path,
        types.FunctionType: _Walk._function,
        types.BuiltinFunctionType: _Walk._function,
    }
    handlers.update((kind, _Walk._date) for kind in _DATE_TYPES)
    handlers.update((kind, _Walk._path) for kind in _PATH_TYPES)
    handlers.update((kind, _Walk._boxed) for kind in (*_CONTAINER_TYPES, *_config_models()))
    return {id(kind): handler for kind, handler in handlers.items()}


class _Walk:
    def __init__(self) -> None:
        self.open: set[int] = set()
        self.done: dict[int, bytes] = {}

    def token(self, value: Any) -> bytes:
        kind = type(value)
        handler = _handlers().get(id(kind))
        if handler is not None:
            return handler(self, value)
        if issubclass(kind, type):
            return _named(value, kind)
        raise UnfingerprintableValue(f"a value of type {_type_name(kind)}")

    def _date(self, value: Any) -> bytes:
        kind = type(value)
        tzinfo = value.tzinfo if kind is datetime.time or kind is datetime.datetime else None
        if tzinfo is not None and type(tzinfo) is not datetime.timezone:
            raise UnfingerprintableValue(f"a time zone of type {_type_name(type(tzinfo))}")
        return _sized(b"t", repr(value).encode("utf-8", "surrogatepass"))

    def _pattern(self, value: Any) -> bytes:
        return b"r" + self.token(value.pattern) + self.token(value.flags)

    def _path(self, value: Any) -> bytes:
        return b"p" + _text(type(value).__name__) + _text(str(value))

    def _import_path(self, value: Any) -> bytes:
        return b"c" + self.token(value.module) + self.token(value.name)

    def _function(self, value: Any) -> bytes:
        return _named(value, type(value))

    def _boxed(self, value: Any) -> bytes:
        return self._container(value, type(value))

    def _container(self, value: Any, kind: type) -> bytes:
        key = id(value)
        if key in self.done:
            return self.done[key]
        if key in self.open:
            raise UnfingerprintableValue("a value that contains itself")
        self.open.add(key)
        try:
            token = self._contents(value, kind)
        finally:
            self.open.discard(key)
        self.done[key] = token
        return token

    def _contents(self, value: Any, kind: type) -> bytes:
        if kind is list or kind is tuple:
            tokens = []
            for index, item in enumerate(value):
                try:
                    tokens.append(self.token(item))
                except UnfingerprintableValue as err:
                    raise err.inside(f"[{index}]") from None
            return _digest(b"l" if kind is list else b"u", tokens)
        if kind is dict:
            entries = []
            for key, item in value.items():
                try:
                    entries.append(self.token(key) + self.token(item))
                except UnfingerprintableValue as err:
                    raise err.inside(_key_segment(key)) from None
            return _digest(b"d", sorted(entries))
        if kind is set or kind is frozenset:
            try:
                members = sorted(self.token(item) for item in value)
            except UnfingerprintableValue as err:
                raise err.inside("{…}") from None
            return _digest(b"e" if kind is set else b"z", members)
        heading, names = _model_layout(kind)
        fields = [heading]
        for name, encoded in names:
            try:
                fields.append(encoded + self.token(getattr(value, name)))
            except UnfingerprintableValue as err:
                raise err.inside(f".{name}") from None
        return _digest(b"m", fields)


@functools.lru_cache(maxsize=None)
def _model_layout(kind: type) -> tuple[bytes, tuple[tuple[str, bytes], ...]]:
    names = sorted(cast("type[BaseModel]", kind).model_fields)
    return _text(kind.__qualname__), tuple((name, _text(name)) for name in names)
