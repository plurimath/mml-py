"""MathML v3 and v4 models owned by the mml-rs PyO3 extension engine."""

from . import _native

__all__ = ["parse", "NativeModel", "NativeError", "runtime_info"]

NativeModel = _native.NativeModel
NativeError = _native.NativeError


def _version(version):
    if type(version) is not int or version not in (3, 4):
        raise ValueError("MathML version must be 3 or 4")
    return version


def runtime_info(version=3):
    """Return the native runtime's source-model manifest and JSON profile."""
    return _native.runtime_info(_version(version))


def parse(xml, *, version=3, model="Math"):
    """Parse a Math or Mi XML root into an owned generated native model."""
    version = _version(version)
    if model not in ("Math", "Mi"):
        raise ValueError("Root model must be Math or Mi")
    if isinstance(xml, str):
        xml = xml.encode("utf-8")
    if not isinstance(xml, bytes):
        raise TypeError("XML must be str or bytes")
    return _native.parse(xml, version, 0 if model == "Math" else 1)
