"""The installed wheel is the PyO3 extension: distribution metadata, abi3 tags,
bundled provenance and notices, and no ctypes runtime."""

import hashlib
import importlib.machinery
import json
from importlib.metadata import distribution, metadata
from pathlib import Path
import platform
import re
import subprocess
import sys
import sysconfig
import unittest

import mml

DISTRIBUTION = "plurimath-mml"
POLICY = re.compile(r"(?:manylinux_\d+_\d+|manylinux2014|musllinux_\d+_\d+)_(\w+)")
CTYPES_LIBRARY = re.compile(r"(^|/)(lib)?mml_native_v\d+\.(so|dll|dylib)$")


def host_family():
    return {"linux": "linux", "darwin": "macosx", "win32": "win"}[sys.platform]


def host_uses_musl():
    return bool(list(Path("/lib").glob("libc.musl-*.so.1"))) or bool(list(Path("/lib").glob("ld-musl-*.so*")))


def host_platform():
    return sysconfig.get_platform().replace("-", "_").replace(".", "_")


def package_dir():
    return Path(mml.__file__).resolve().parent


class InstalledWheel(unittest.TestCase):
    def test_distribution_metadata_and_import(self):
        dist = distribution(DISTRIBUTION)
        self.assertEqual(dist.metadata["Name"], DISTRIBUTION)
        self.assertEqual(metadata(DISTRIBUTION)["Name"], DISTRIBUTION)
        self.assertTrue(dist.version)
        self.assertEqual(mml.__name__, "mml")

    def test_extension_module_is_compiled_and_used(self):
        from mml import _native
        self.assertEqual(_native.__name__, "mml._native")
        self.assertIsInstance(_native.__spec__.loader, importlib.machinery.ExtensionFileLoader)
        path = Path(_native.__file__)
        self.assertTrue(path.is_file(), path)
        self.assertEqual(path.parent.resolve(), package_dir())

    def test_wheel_is_abi3_for_the_host_platform(self):
        tags = [line.split(":", 1)[1].strip()
                for line in distribution(DISTRIBUTION).read_text("WHEEL").splitlines()
                if line.startswith("Tag:")]
        self.assertTrue(tags)
        platforms = set()
        for tag in tags:
            parts = tag.split("-")
            self.assertEqual(len(parts), 3, tag)
            self.assertEqual((parts[0], parts[1]), ("cp310", "abi3"), tag)
            platforms.update(parts[2].split("."))
        self.assertNotIn("any", platforms)
        self.assertFalse([value for value in platforms if value.startswith("linux_")], tags)
        family = host_family()
        for value in platforms:
            if family == "linux":
                match = POLICY.fullmatch(value)
                self.assertIsNotNone(match, tags)
                self.assertEqual(match.group(1), host_platform().split("_", 1)[1], tags)
                self.assertEqual(value.startswith("musllinux_"), host_uses_musl(), tags)
            elif family == "macosx":
                self.assertTrue(value.startswith("macosx_"), tags)
                self.assertTrue(value.endswith(("_" + platform.machine(), "_universal2")), tags)
            else:
                self.assertEqual(platforms, {host_platform()}, tags)

    def test_wheel_ships_no_ctypes_libraries_and_no_ctypes_code(self):
        native = package_dir()
        for path in sorted(native.rglob("*")):
            if path.is_file() and CTYPES_LIBRARY.search(path.relative_to(native).as_posix()):
                self.fail(f"ctypes native library in wheel: {path}")
        for path in sorted(native.rglob("*.py")):
            self.assertNotIn("ctypes", path.read_text(encoding="utf-8"), path)
        check = (
            "import sys\n"
            "before = set(sys.modules)\n"
            "import mml\n"
            "added = set(sys.modules) - before\n"
            "loaded = sorted(m for m in added if m == 'ctypes' or m.startswith('ctypes.'))\n"
            "assert not loaded, loaded\n")
        subprocess.run([sys.executable, "-c", check], check=True, capture_output=True, text=True)

    def test_provenance_and_notices(self):
        native = package_dir()
        provenance = json.loads((native / "provenance.json").read_bytes())
        self.assertEqual(provenance["format"], "mml-native-python/2")
        self.assertEqual(provenance["distribution"], DISTRIBUTION)
        self.assertEqual(provenance["extension"], "mml._native")
        for version in (3, 4):
            self.assertEqual(mml.runtime_info(version)["model_manifest"],
                             provenance["model_manifest"])
            self.assertIn(str(version), provenance["model_manifest"]["versions"])
        runtime = json.loads((native / "runtime-licenses" / "manifest.json").read_bytes())
        self.assertTrue(runtime["packages"])
        names = {package["name"] for package in runtime["packages"]}
        for required in ("mml-rs", "lutaml-rs", "pyo3"):
            self.assertIn(required, names)
        for package in runtime["packages"]:
            for name, expected in package["files"].items():
                target = native / "runtime-licenses" / name
                self.assertTrue(target.is_file(), target)
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), expected)
        model_notices = json.loads((native / "licenses" / "manifest.json").read_bytes())
        self.assertTrue(model_notices)
        for entry in model_notices:
            for name, expected in entry["notices"].items():
                target = native / "licenses" / name
                self.assertTrue(target.is_file(), target)
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), expected)


if __name__ == "__main__":
    unittest.main()
