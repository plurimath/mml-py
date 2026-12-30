"""The installed wheel's bundled native libraries, provenance and platform tags agree."""

import hashlib
from importlib.metadata import distribution
import json
from pathlib import Path
import platform
import re
import sys
import sysconfig
import unittest

import mml

# The 14 release platform tags pinned in ci/native-source.json. The installed
# test runs from the wheel's own test folder, so the fleet list is restated
# here rather than read from the repository pin file.
FLEET_PLATFORMS = {
    "manylinux_2_17_x86_64.manylinux2014_x86_64",
    "manylinux_2_17_i686.manylinux2014_i686",
    "manylinux_2_17_aarch64.manylinux2014_aarch64",
    "manylinux_2_17_armv7l.manylinux2014_armv7l",
    "manylinux_2_17_ppc64le.manylinux2014_ppc64le",
    "manylinux_2_17_s390x.manylinux2014_s390x",
    "musllinux_1_2_x86_64",
    "musllinux_1_2_i686",
    "musllinux_1_2_aarch64",
    "musllinux_1_2_armv7l",
    "macosx_11_0_universal2",
    "win_amd64",
    "win32",
    "win_arm64",
}


def host_platform():
    return sysconfig.get_platform().replace("-", "_").replace(".", "_")


def host_family():
    return {"linux": "linux", "darwin": "macosx", "win32": "win"}[sys.platform]


def platform_family(tag):
    if tag.startswith(("manylinux", "musllinux", "linux_")):
        return "linux"
    if tag.startswith("macosx_"):
        return "macosx"
    if tag.startswith("win"):
        return "win"
    return tag.split("_", 1)[0]


def host_uses_musl():
    return bool(list(Path("/lib").glob("libc.musl-*.so.1"))) or bool(list(Path("/lib").glob("ld-musl-*.so*")))


class InstalledPlatform(unittest.TestCase):
    def test_bundled_native_matches_installed_wheel_platform(self):
        self.assertEqual(mml.runtime_info(3)["version"], 3)
        native = Path(mml.__file__).parent / "_native"
        provenance = json.loads((native / "provenance.json").read_bytes())
        for version in ("3", "4"):
            entry = provenance["libraries"][version]
            target = native / entry["file"]
            self.assertTrue(target.is_file(), target)
            self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), entry["sha256"])
        tags = [line.split(":", 1)[1].strip()
                for line in distribution("mml").read_text("WHEEL").splitlines()
                if line.startswith("Tag:")]
        platforms = set()
        for tag in tags:
            parts = tag.rsplit("-", 2)
            self.assertEqual((len(parts), parts[0], parts[1]), (3, "py3", "none"), tag)
            platforms.update(parts[2].split("."))
        self.assertFalse([value for value in platforms if value.startswith("linux_")], tags)
        expected = provenance["platform_tag"]
        if expected in FLEET_PLATFORMS:
            self.assertEqual(set(expected.split(".")), platforms)
            self.assert_release_platform(expected, tags)
        else:
            # Host CI build: the wheel was not pinned to a release platform.
            self.assertEqual(platform_family(expected), host_family())
            host = host_platform()
            if host.startswith("linux_"):
                arch = re.escape(host[len("linux_"):])
                policy = re.compile(r"(?:manylinux_\d+_\d+|musllinux_\d+_\d+)_" + arch)
                self.assertTrue(platforms and all(policy.fullmatch(value) for value in platforms), tags)
                self.assertEqual(all(value.startswith("musllinux_") for value in platforms), host_uses_musl(), tags)
            elif host.startswith("macosx_"):
                # setup.py derives the macOS deployment target from the bundled
                # Mach-O libraries, so the platform string need not equal the
                # interpreter's sysconfig platform; the arch must still match.
                self.assertTrue(platforms and all(value.startswith("macosx_") for value in platforms), tags)
                machine = platform.machine()
                for value in platforms:
                    self.assertTrue(value.endswith(("_" + machine, "_universal2")), tags)
            else:
                self.assertEqual(platforms, {host})
        self.assert_runtime_notices(native, provenance)

    def assert_release_platform(self, expected, tags):
        family = platform_family(expected)
        self.assertEqual(family, host_family())
        if family == "linux":
            if expected.startswith("musllinux_1_2_"):
                arch = expected[len("musllinux_1_2_"):]
            else:
                components = expected.split(".")
                self.assertEqual(len(components), 2, expected)
                self.assertTrue(components[1].startswith("manylinux2014_"), expected)
                arch = components[1][len("manylinux2014_"):]
                self.assertTrue(components[0].endswith("_" + arch), expected)
            self.assertEqual(arch, host_platform().split("_", 1)[1])
            self.assertEqual(expected.startswith("musllinux_"), host_uses_musl(), tags)
        elif family == "macosx":
            self.assertEqual(expected, "macosx_11_0_universal2")
            self.assertIn(platform.machine(), ("arm64", "x86_64"))
        else:
            self.assertEqual(host_platform(), expected)

    def assert_runtime_notices(self, native, provenance):
        manifest_path = native / provenance["runtime_notices"]
        self.assertTrue(manifest_path.is_file(), manifest_path)
        manifest = json.loads(manifest_path.read_bytes())
        self.assertTrue(manifest["packages"])
        for package in manifest["packages"]:
            for name, expected in package["files"].items():
                target = native / "runtime-licenses" / name
                self.assertTrue(target.is_file(), target)
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), expected)


if __name__ == "__main__":
    unittest.main()
