import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from build_native import (
    SUPPORTED_PLATFORMS,
    capture_runtime_notices,
    cargo_library,
    load_pins,
    platform_arch,
    platform_family,
    platform_library,
    platform_record,
    platform_tag_components,
    platform_targets,
    validate_platform_pins,
)

ROOT = Path(__file__).resolve().parents[1]


def load_script(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = load_script("ci_under_test", "scripts/ci.py")
wheel_tags = load_script("wheel_tags_under_test", "scripts/wheel_tags.py")

EXPECTED_TARGETS = {
    "manylinux_2_17_x86_64.manylinux2014_x86_64": ["x86_64-unknown-linux-gnu"],
    "manylinux_2_17_i686.manylinux2014_i686": ["i686-unknown-linux-gnu"],
    "manylinux_2_17_aarch64.manylinux2014_aarch64": ["aarch64-unknown-linux-gnu"],
    "manylinux_2_17_armv7l.manylinux2014_armv7l": ["armv7-unknown-linux-gnueabihf"],
    "manylinux_2_17_ppc64le.manylinux2014_ppc64le": ["powerpc64le-unknown-linux-gnu"],
    "manylinux_2_17_s390x.manylinux2014_s390x": ["s390x-unknown-linux-gnu"],
    "musllinux_1_2_x86_64": ["x86_64-unknown-linux-musl"],
    "musllinux_1_2_i686": ["i686-unknown-linux-musl"],
    "musllinux_1_2_aarch64": ["aarch64-unknown-linux-musl"],
    "musllinux_1_2_armv7l": ["armv7-unknown-linux-musleabihf"],
    "macosx_11_0_universal2": ["x86_64-apple-darwin", "aarch64-apple-darwin"],
    "win_amd64": ["x86_64-pc-windows-msvc"],
    "win32": ["i686-pc-windows-msvc"],
    "win_arm64": ["aarch64-pc-windows-msvc"],
}


class NoticeCaptureTests(unittest.TestCase):
    def test_exact_notice_bytes_and_explicit_missing_text(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            licensed = root / "licensed"
            bare = root / "bare"
            licensed.mkdir()
            bare.mkdir()
            text = b"Actual upstream notice bytes\n"
            (licensed / "LICENSE-MIT").write_bytes(text)
            metadata = {"packages": [
                {"name": "licensed", "version": "1", "manifest_path": str(licensed / "Cargo.toml"),
                 "license": "MIT", "license_file": None},
                {"name": "bare", "version": "2", "manifest_path": str(bare / "Cargo.toml"),
                 "license": "BSD-2-Clause", "license_file": None},
            ]}
            destination = root / "output"
            destination.mkdir()
            capture_runtime_notices(metadata, destination)
            notices = destination / "runtime-licenses"
            records = json.loads((notices / "manifest.json").read_text(encoding="utf-8"))["packages"]
            self.assertEqual(len(records[0]["files"]), 1)
            name, expected = next(iter(records[0]["files"].items()))
            self.assertEqual((notices / name).read_bytes(), text)
            self.assertEqual(expected, hashlib.sha256(text).hexdigest())
            self.assertFalse(records[0]["missing_upstream_text"])
            self.assertTrue(records[1]["missing_upstream_text"])
            self.assertEqual(records[1]["files"], {})

    def test_missing_declared_notice_or_source_refuses(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            metadata = {"packages": [{"name": "broken", "version": "1",
                         "manifest_path": str(root / "Cargo.toml"),
                         "license_file": "MISSING"}]}
            with self.assertRaisesRegex(RuntimeError, "Missing declared license"):
                capture_runtime_notices(metadata, root)
            metadata["packages"][0]["manifest_path"] = str(root / "missing/Cargo.toml")
            with self.assertRaisesRegex(RuntimeError, "Missing resolved notice source"):
                capture_runtime_notices(metadata, root)

    def test_repository_license_covers_nested_native_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            native = root / "native"
            native.mkdir()
            (root / "LICENSE.md").write_bytes(b"Actual repository license\n")
            metadata = {"packages": [{"name": "native", "version": "1",
                         "manifest_path": str(native / "Cargo.toml"), "license": None}]}
            destination = root / "output"
            destination.mkdir()
            capture_runtime_notices(metadata, destination, (root,))
            notices = destination / "runtime-licenses"
            entry = json.loads((notices / "manifest.json").read_text(encoding="utf-8"))["packages"][0]
            self.assertFalse(entry["missing_upstream_text"])
            self.assertTrue(any(name.endswith("/repository-LICENSE.md") for name in entry["files"]))


class PlatformPinTests(unittest.TestCase):
    def test_pins_cover_the_fourteen_platform_matrix(self):
        pins = load_pins(ROOT)
        records = validate_platform_pins(pins)
        self.assertEqual(len(SUPPORTED_PLATFORMS), 14)
        self.assertEqual(set(records), set(SUPPORTED_PLATFORMS))
        for platform_tag, targets in EXPECTED_TARGETS.items():
            record = platform_record(pins, platform_tag)
            self.assertEqual(platform_targets(record), targets, platform_tag)
            library = record["library"]
            self.assertEqual(platform_library(record, 3), library.replace("{version}", "3"), platform_tag)
            self.assertEqual(platform_library(record, 4), library.replace("{version}", "4"), platform_tag)
            suffix = ".dll" if platform_tag.startswith("win") else ".so"
            self.assertTrue(platform_library(record, 3).endswith(suffix), platform_tag)

    def test_linux_platforms_pin_their_containers_and_policies(self):
        pins = load_pins(ROOT)
        images = {
            "manylinux_2_17_x86_64.manylinux2014_x86_64": ("quay.io/pypa/manylinux2014_x86_64:2026.12.19-1", "linux/amd64"),
            "manylinux_2_17_i686.manylinux2014_i686": ("quay.io/pypa/manylinux2014_i686:2026.12.19-1", "linux/386"),
            "manylinux_2_17_aarch64.manylinux2014_aarch64": ("quay.io/pypa/manylinux2014_aarch64:2026.12.19-1", "linux/arm64"),
            "manylinux_2_17_armv7l.manylinux2014_armv7l": ("ghcr.io/rust-cross/manylinux2014-cross:armv7", "linux/amd64"),
            "manylinux_2_17_ppc64le.manylinux2014_ppc64le": ("ghcr.io/rust-cross/manylinux2014-cross:ppc64le", "linux/amd64"),
            "manylinux_2_17_s390x.manylinux2014_s390x": ("ghcr.io/rust-cross/manylinux2014-cross:s390x", "linux/amd64"),
            "musllinux_1_2_x86_64": ("quay.io/pypa/musllinux_1_2_x86_64:2026.12.19-1", "linux/amd64"),
            "musllinux_1_2_i686": ("ghcr.io/rust-cross/musllinux_1_2-cross:i686", "linux/amd64"),
            "musllinux_1_2_aarch64": ("quay.io/pypa/musllinux_1_2_aarch64:2026.12.19-1", "linux/arm64"),
            "musllinux_1_2_armv7l": ("ghcr.io/rust-cross/musllinux_1_2-cross:armv7l", "linux/amd64"),
        }
        for platform_tag, (image, docker_platform) in images.items():
            record = platform_record(pins, platform_tag)
            self.assertEqual(record["build"]["image"], image, platform_tag)
            self.assertEqual(record["build"]["platform"], docker_platform, platform_tag)
            self.assertEqual(record["policy"], "musllinux_1_2" if platform_tag.startswith("musl") else "manylinux_2_17")
            if "rust-cross/" in image:
                self.assertFalse(record["build"].get("python"), platform_tag)
                self.assertFalse(record["build"].get("qemu", False), platform_tag)
            else:
                self.assertTrue(record["build"].get("python"), platform_tag)
            self.assertFalse(record["build"].get("qemu", False), platform_tag)
        for platform_tag in ("musllinux_1_2_x86_64", "musllinux_1_2_aarch64"):
            build = platform_record(pins, platform_tag)["build"]
            self.assertEqual(build["rust"], "rustup")
            self.assertTrue(build["host_build"])
            self.assertEqual(build["rustflags"], ["-C target-feature=-crt-static"])
        for platform_tag in ("musllinux_1_2_i686", "musllinux_1_2_armv7l"):
            build = platform_record(pins, platform_tag)["build"]
            self.assertEqual(build["rust"], "rustup")
            self.assertFalse(build.get("host_build", False))
            self.assertEqual(build["rustflags"], ["-C target-feature=-crt-static"])
            self.assertIn("rust-cross/musllinux_1_2-cross", build["image"])
        for platform_tag, target in EXPECTED_TARGETS.items():
            if platform_tag.startswith("manylinux"):
                build = platform_record(pins, platform_tag)["build"]
                self.assertEqual(build["rust"], "rustup", platform_tag)
                self.assertFalse(build.get("host_build", False), platform_tag)
                self.assertTrue(target[0].startswith(("x86_64", "i686", "aarch64", "armv7", "powerpc64le", "s390x")))

    def test_smoke_cells_cover_qemu_and_host_platforms(self):
        pins = load_pins(ROOT)
        qemu = {
            "manylinux_2_17_armv7l.manylinux2014_armv7l",
            "manylinux_2_17_ppc64le.manylinux2014_ppc64le",
            "manylinux_2_17_s390x.manylinux2014_s390x",
            "musllinux_1_2_armv7l",
        }
        for platform_tag in SUPPORTED_PLATFORMS:
            smoke = platform_record(pins, platform_tag)["smoke"]
            if platform_tag.startswith(("manylinux", "musllinux")):
                self.assertTrue(smoke["image"].startswith(("quay.io/pypa/", "ghcr.io/rust-cross/")), platform_tag)
                self.assertTrue(smoke["python"], platform_tag)
                self.assertEqual(smoke["qemu"], platform_tag in qemu, platform_tag)
            else:
                self.assertNotIn("image", smoke, platform_tag)
        self.assertEqual(platform_record(pins, "macosx_11_0_universal2")["smoke"], {"runner": "macos-15"})
        self.assertEqual(platform_record(pins, "win32")["smoke"]["python_arch"], "x86")
        self.assertEqual(platform_record(pins, "win_arm64")["build"]["runner"], "windows-11-arm")
        self.assertEqual(platform_record(pins, "win_arm64")["smoke"]["python_arch"], "arm64")

    def test_inconsistent_platform_pins_are_refused(self):
        pins = load_pins(ROOT)
        mutations = {
            "missing platform": lambda p: p["platforms"].pop("win32"),
            "unknown platform": lambda p: p["platforms"].update(
                {"linux_x86_64": copy.deepcopy(p["platforms"]["manylinux_2_17_x86_64.manylinux2014_x86_64"])}),
            "raw linux tag": lambda p: p["platforms"].update(
                {"linux_x86_64": p["platforms"].pop("manylinux_2_17_x86_64.manylinux2014_x86_64")}),
            "wrong target arch": lambda p: p["platforms"]["win32"].update({"targets": ["x86_64-pc-windows-msvc"]}),
            "duplicate target": lambda p: p["platforms"]["musllinux_1_2_x86_64"].update(
                {"targets": ["x86_64-unknown-linux-gnu"]}),
            "wrong library extension": lambda p: p["platforms"]["win_amd64"].update(
                {"library": "mml_native_v{version}.so"}),
            "library without version": lambda p: p["platforms"]["win_amd64"].update({"library": "mml_native.dll"}),
            "duplicate dist": lambda p: p["platforms"]["win32"].update(
                {"dist": p["platforms"]["win_amd64"]["dist"]}),
            "policy mismatch": lambda p: p["platforms"]["musllinux_1_2_x86_64"].update({"policy": "manylinux_2_17"}),
            "macos single slice": lambda p: p["platforms"]["macosx_11_0_universal2"].update(
                {"targets": ["aarch64-apple-darwin"]}),
            "linux without container": lambda p: p["platforms"]["manylinux_2_17_x86_64.manylinux2014_x86_64"]["build"].pop("image"),
            "manylinux host build": lambda p: p["platforms"]["manylinux_2_17_x86_64.manylinux2014_x86_64"]["build"].update(
                {"host_build": True}),
            "musl rustup without dynamic crt": lambda p: p["platforms"]["musllinux_1_2_x86_64"]["build"].pop("rustflags"),
            "musl cross without dynamic crt": lambda p: p["platforms"]["musllinux_1_2_i686"]["build"].pop("rustflags"),
            "alpine rust is not used": lambda p: p["platforms"]["musllinux_1_2_i686"]["build"].update(
                {"rust": "alpine"}),
            "cross image with python": lambda p: p["platforms"]["manylinux_2_17_ppc64le.manylinux2014_ppc64le"]["build"].update(
                {"python": "cp312-cp312"}),
            "windows with container": lambda p: p["platforms"]["win_amd64"]["build"].update(
                {"image": "quay.io/pypa/manylinux2014_x86_64:2026.12.19-1"}),
            "wrong smoke python arch": lambda p: p["platforms"]["win32"]["smoke"].update({"python_arch": "x64"}),
            "missing smoke runner": lambda p: p["platforms"]["musllinux_1_2_i686"]["smoke"].pop("runner"),
            "duplicate slice target": lambda p: p["platforms"]["macosx_11_0_universal2"].update(
                {"targets": ["x86_64-apple-darwin", "x86_64-apple-darwin"]}),
        }
        for label, mutate in mutations.items():
            with self.subTest(label):
                mutated = copy.deepcopy(pins)
                mutate(mutated)
                with self.assertRaises(RuntimeError):
                    validate_platform_pins(mutated)

    def test_platform_helpers(self):
        self.assertEqual(platform_tag_components("manylinux_2_17_x86_64.manylinux2014_x86_64"),
                         frozenset({"manylinux_2_17_x86_64", "manylinux2014_x86_64"}))
        with self.assertRaises(RuntimeError):
            platform_tag_components("manylinux_2_17_x86_64.")
        self.assertEqual(platform_arch("manylinux_2_17_x86_64.manylinux2014_x86_64"), "x86_64")
        self.assertEqual(platform_arch("musllinux_1_2_armv7l"), "armv7l")
        self.assertEqual(platform_arch("win32"), "i686")
        self.assertEqual(platform_arch("macosx_11_0_universal2"), "universal2")
        self.assertEqual(platform_family("manylinux_2_17_s390x.manylinux2014_s390x"), "linux")
        self.assertEqual(platform_family("macosx_11_0_universal2"), "macosx")
        self.assertEqual(platform_family("win_arm64"), "win")
        self.assertEqual(cargo_library("x86_64-pc-windows-msvc"), "mml_native.dll")
        self.assertEqual(cargo_library("aarch64-apple-darwin"), "libmml_native.dylib")
        self.assertEqual(cargo_library("armv7-unknown-linux-gnueabihf"), "libmml_native.so")
        with self.assertRaises(RuntimeError):
            platform_library({"library": "libmml_native.so"}, 3)

    def test_policy_compatibility(self):
        cases = [
            ("manylinux_2_17_x86_64", "manylinux_2_17", "x86_64", True),
            ("manylinux_2_5_x86_64", "manylinux_2_17", "x86_64", True),
            ("manylinux_2_28_x86_64", "manylinux_2_17", "x86_64", False),
            ("manylinux_2_17_aarch64", "manylinux_2_17", "x86_64", False),
            ("manylinux_2_17_armv7l", "manylinux_2_17", "armv7l", True),
            ("musllinux_1_2_i686", "musllinux_1_2", "i686", True),
            ("musllinux_1_1_i686", "musllinux_1_2", "i686", True),
            ("musllinux_1_3_i686", "musllinux_1_2", "i686", False),
            ("manylinux_2_17_x86_64", "musllinux_1_2", "x86_64", False),
            ("linux_x86_64", "manylinux_2_17", "x86_64", False),
            ("", "manylinux_2_17", "x86_64", False),
        ]
        for measured, policy, arch, expected in cases:
            with self.subTest(measured=measured, policy=policy):
                self.assertEqual(wheel_tags.policy_satisfies(measured, policy, arch), expected)


class PlatformMatrixTests(unittest.TestCase):
    def test_build_and_installed_matrices_mirror_the_pins(self):
        pins = load_pins(ROOT)
        build = ci.build_matrix()
        installed = ci.installed_matrix()
        self.assertEqual(len(build["include"]), 14)
        self.assertEqual(len(installed["include"]), 14)
        self.assertEqual({entry["platform_tag"] for entry in build["include"]}, set(SUPPORTED_PLATFORMS))
        self.assertEqual({entry["platform_tag"] for entry in installed["include"]}, set(SUPPORTED_PLATFORMS))
        self.assertEqual(len({entry["dist"] for entry in build["include"]}), 14)
        build_by_tag = {entry["platform_tag"]: entry for entry in build["include"]}
        installed_by_tag = {entry["platform_tag"]: entry for entry in installed["include"]}
        for platform_tag in SUPPORTED_PLATFORMS:
            record = platform_record(pins, platform_tag)
            cell = build_by_tag[platform_tag]
            self.assertEqual(cell["dist"], record["dist"])
            self.assertEqual(cell["runner"], record["build"]["runner"])
            self.assertEqual(cell["image"], record["build"].get("image") or "")
            self.assertEqual(cell["docker_platform"], record["build"].get("platform") or "")
            self.assertEqual(cell["python"], record["build"].get("python") or "")
            self.assertEqual(cell["qemu"], bool(record["build"].get("qemu", False)))
            smoke = installed_by_tag[platform_tag]
            self.assertEqual(smoke["runner"], record["smoke"]["runner"])
            self.assertEqual(smoke["image"], record["smoke"].get("image") or "")
            self.assertEqual(smoke["docker_platform"], record["smoke"].get("platform") or "")
            self.assertEqual(smoke["python"], record["smoke"].get("python") or "")
            self.assertEqual(smoke["qemu"], bool(record["smoke"].get("qemu", False)))
            self.assertEqual(smoke["python_arch"], record["smoke"].get("python_arch") or "")
        ppc = build_by_tag["manylinux_2_17_ppc64le.manylinux2014_ppc64le"]
        self.assertEqual(ppc["image"], "ghcr.io/rust-cross/manylinux2014-cross:ppc64le")
        self.assertEqual(ppc["python"], "")
        self.assertTrue(installed_by_tag["manylinux_2_17_ppc64le.manylinux2014_ppc64le"]["qemu"])
        self.assertEqual(installed_by_tag["manylinux_2_17_ppc64le.manylinux2014_ppc64le"]["docker_platform"], "linux/ppc64le")
        musl_i686 = build_by_tag["musllinux_1_2_i686"]
        self.assertEqual(musl_i686["image"], "ghcr.io/rust-cross/musllinux_1_2-cross:i686")
        self.assertEqual(musl_i686["python"], "")
        self.assertFalse(musl_i686["qemu"])
        musl_armv7 = build_by_tag["musllinux_1_2_armv7l"]
        self.assertEqual(musl_armv7["image"], "ghcr.io/rust-cross/musllinux_1_2-cross:armv7l")
        self.assertFalse(musl_armv7["qemu"])
        self.assertTrue(installed_by_tag["musllinux_1_2_armv7l"]["qemu"])
        self.assertEqual(installed_by_tag["musllinux_1_2_armv7l"]["docker_platform"], "linux/arm/v7")
        manylinux_armv7 = build_by_tag["manylinux_2_17_armv7l.manylinux2014_armv7l"]
        self.assertEqual(manylinux_armv7["image"], "ghcr.io/rust-cross/manylinux2014-cross:armv7")
        self.assertEqual(manylinux_armv7["python"], "")
        self.assertTrue(installed_by_tag["manylinux_2_17_armv7l.manylinux2014_armv7l"]["qemu"])
        macos = build_by_tag["macosx_11_0_universal2"]
        self.assertEqual(macos["image"], "")
        self.assertEqual(macos["rust_targets"], "x86_64-apple-darwin aarch64-apple-darwin")
        self.assertEqual(installed_by_tag["win32"]["python_arch"], "x86")
        self.assertEqual(installed_by_tag["win_arm64"]["python_arch"], "arm64")

    def test_matrix_output_is_github_output(self):
        lines = ci.matrix_output()
        self.assertEqual(set(lines), {"build", "installed"})
        for value in lines.values():
            self.assertNotIn("\n", value)
            parsed = json.loads(value)
            self.assertEqual(len(parsed["include"]), 14)
            for entry in parsed["include"]:
                self.assertTrue(all(isinstance(key, str) for key in entry))
                self.assertIsInstance(entry["qemu"], bool)
                self.assertTrue(entry["platform_tag"])
                self.assertTrue(entry["dist"])
                self.assertTrue(entry["runner"])
                self.assertIsInstance(entry["image"], str)


if __name__ == "__main__":
    unittest.main()
