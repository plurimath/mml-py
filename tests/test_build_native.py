"""Pins, provenance, notices and the PyO3 packaging contract of mml-py."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import build_native

ROOT = Path(__file__).resolve().parents[1]


def load_script(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wheel_tags = load_script("wheel_tags_under_test", "scripts/wheel_tags.py")
ci = load_script("ci_under_test", "scripts/ci.py")

CONFIG = json.loads((ROOT / "ci" / "native-source.json").read_bytes())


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
            build_native.capture_runtime_notices(metadata, destination)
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
                build_native.capture_runtime_notices(metadata, root)
            metadata["packages"][0]["manifest_path"] = str(root / "missing/Cargo.toml")
            with self.assertRaisesRegex(RuntimeError, "Missing resolved notice source"):
                build_native.capture_runtime_notices(metadata, root)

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
            build_native.capture_runtime_notices(metadata, destination, (root,))
            notices = destination / "runtime-licenses"
            entry = json.loads((notices / "manifest.json").read_text(encoding="utf-8"))["packages"][0]
            self.assertFalse(entry["missing_upstream_text"])
            self.assertTrue(any(name.endswith("/repository-LICENSE.md") for name in entry["files"]))

    def test_path_dependency_identity_is_checkout_independent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first = root / "one"
            second = root / "two"
            first.mkdir()
            second.mkdir()
            (first / "LICENSE.md").write_bytes(b"same license\n")
            (second / "LICENSE.md").write_bytes(b"same license\n")
            metadata = {"packages": [
                {"name": "native", "version": "1", "manifest_path": str(first / "Cargo.toml"),
                 "id": "path+file:///checkout/one#native@1"},
                {"name": "native", "version": "1", "manifest_path": str(second / "Cargo.toml"),
                 "id": "path+file:///other/checkout/two#native@1"},
            ]}
            for index, source in enumerate((first, second)):
                destination = root / f"out-{index}"
                destination.mkdir()
                build_native.capture_runtime_notices(
                    {"packages": [metadata["packages"][index]]}, destination)
            left = sorted(path.relative_to(root / "out-0").as_posix()
                          for path in (root / "out-0").rglob("*") if path.is_file())
            right = sorted(path.relative_to(root / "out-1").as_posix()
                           for path in (root / "out-1").rglob("*") if path.is_file())
            self.assertEqual(left, right)


class PinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "ci").mkdir()
        (self.root / "native").mkdir()
        shutil.copy2(ROOT / "ci/native-source.json", self.root / "ci/native-source.json")
        shutil.copy2(ROOT / "native/Cargo.toml", self.root / "native/Cargo.toml")
        shutil.copy2(ROOT / "native/Cargo.lock", self.root / "native/Cargo.lock")

    def tearDown(self):
        self.tmp.cleanup()

    def assert_refuses(self, mutate):
        saved = {path: path.read_bytes() for path in (
            self.root / "ci/native-source.json", self.root / "native/Cargo.toml",
            self.root / "native/Cargo.lock")}
        try:
            mutate()
            with self.assertRaises(RuntimeError):
                build_native.verify_pins(self.root)
        finally:
            for path, data in saved.items():
                path.write_bytes(data)

    def change_pins(self, change):
        path = self.root / "ci/native-source.json"
        data = json.loads(path.read_bytes())
        change(data)
        path.write_text(json.dumps(data, indent=2) + "\n")

    def edit(self, relative, change):
        path = self.root / relative
        path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")

    def test_repository_pins_point_at_mml_py_and_the_engine(self):
        pins = build_native.verify_pins(ROOT)
        self.assertEqual(CONFIG["planned_repository"], "plurimath/mml-py")
        self.assertEqual(CONFIG["distribution"], "plurimath-mml")
        self.assertEqual(CONFIG["package"], "mml")
        self.assertEqual(pins["kind"], "pyo3-extension")
        self.assertEqual(pins["repository"], "plurimath/mml-rs")
        self.assertRegex(pins["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(pins["framework"]["repository"], "lutaml/lutaml-rs")
        self.assertRegex(pins["framework"]["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(pins["manifest"], "native/Cargo.toml")
        self.assertEqual(pins["lockfile"], "native/Cargo.lock")

    def test_inconsistent_pins_are_refused(self):
        pins = build_native.load_pins(ROOT)
        mutations = {
            "manifest revision": lambda: self.edit(
                "native/Cargo.toml", lambda text: text.replace(
                    f'rev = "{pins["revision"]}"', 'rev = "' + "0" * 40 + '"')),
            "manifest repository": lambda: self.edit(
                "native/Cargo.toml", lambda text: text.replace(
                    "github.com/plurimath/mml-rs", "github.com/someone/mml-rs")),
            "manifest without python-extension": lambda: self.edit(
                "native/Cargo.toml", lambda text: text.replace('"python-extension", ', "")),
            "manifest without abi3": lambda: self.edit(
                "native/Cargo.toml", lambda text: text.replace(', "abi3-py310"', "")),
            "manifest wrong pyo3 version": lambda: self.edit(
                "native/Cargo.toml", lambda text: text.replace('pyo3 = { version = "0.29"',
                                                               'pyo3 = { version = "0.28"')),
            "lock digest pin": lambda: self.change_pins(
                lambda data: data["native"].update({"cargo_lock_sha256": "0" * 64})),
            "revision pin vs lock": lambda: (
                self.change_pins(lambda data: data["native"].update({"revision": "0" * 40})),
                self.edit("native/Cargo.toml", lambda text: text.replace(
                    f'rev = "{pins["revision"]}"', 'rev = "' + "0" * 40 + '"'))),
            "framework pin vs lock": lambda: self.change_pins(
                lambda data: data["native"]["framework"].update({"revision": "0" * 40})),
        }
        for label, mutate in mutations.items():
            with self.subTest(label):
                self.assert_refuses(mutate)

    def test_lock_package_sources_are_checked(self):
        pins = build_native.load_pins(ROOT)
        lock = (self.root / "native/Cargo.lock").read_text(encoding="utf-8")
        packages = {entry["name"]: entry for entry in build_native.lock_packages(lock)}
        self.assertTrue(packages["mml-rs"]["source"].startswith("git+"))
        self.assertTrue(packages["mml-rs"]["source"].endswith("#" + pins["revision"]))
        self.assertTrue(packages["lutaml-rs"]["source"].endswith("#" + pins["framework"]["revision"]))

        def rewrite(name, source):
            def mutate():
                text = (self.root / "native/Cargo.lock").read_text(encoding="utf-8")
                updated = text.replace(packages[name]["source"], source)
                (self.root / "native/Cargo.lock").write_text(updated, encoding="utf-8")
                self.change_pins(lambda data: data["native"].update({
                    "cargo_lock_sha256": hashlib.sha256(updated.encode()).hexdigest()}))
            return mutate
        self.assert_refuses(rewrite("mml-rs", packages["mml-rs"]["source"].rsplit("#", 1)[0] + "#" + "1" * 40))
        self.assert_refuses(rewrite("lutaml-rs", packages["lutaml-rs"]["source"].rsplit("#", 1)[0] + "#" + "1" * 40))


class PackagingTests(unittest.TestCase):
    def test_pyproject_is_the_maturin_build(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('requires = ["maturin>=1.7,<2"]', text)
        self.assertIn('build-backend = "maturin"', text)
        self.assertIn('name = "plurimath-mml"', text)
        self.assertIn('manifest-path = "native/Cargo.toml"', text)
        self.assertIn('module-name = "mml._native"', text)
        self.assertIn('python-source = "src"', text)
        self.assertIn('python-packages = ["mml"]', text)

    def test_no_ctypes_in_the_python_package(self):
        for path in sorted((ROOT / "src").rglob("*.py")):
            self.assertNotIn("ctypes", path.read_text(encoding="utf-8"), path)

    def test_setup_py_no_longer_defines_a_setuptools_native_build(self):
        text = (ROOT / "setup.py").read_text(encoding="utf-8")
        for stale in ("NativeDistribution", "NativeWheel", "package_data", "setup(", "ctypes"):
            self.assertNotIn(stale, text)

    def test_ctypes_library_pattern(self):
        for name in ("mml/_native/libmml_native_v3.so", "mml/libmml_native_v4.so",
                     "mml/mml_native_v3.dll", "mml/_native/libmml_native_v3.dylib"):
            self.assertIsNotNone(wheel_tags.CTYPES_LIBRARY.search(name), name)
        for name in ("mml/_native.abi3.so", "mml/__init__.py", "mml/licenses/manifest.json"):
            self.assertIsNone(wheel_tags.CTYPES_LIBRARY.search(name), name)


class ProvenanceTests(unittest.TestCase):
    def test_committed_provenance_matches_the_pins(self):
        pins = build_native.verify_pins(ROOT)
        provenance = json.loads((ROOT / "src/mml/provenance.json").read_bytes())
        self.assertEqual(provenance["format"], "mml-native-python/2")
        self.assertEqual(provenance["distribution"], "plurimath-mml")
        self.assertEqual(provenance["extension"], "mml._native")
        self.assertEqual(provenance["engine_source"]["repository"], "https://github.com/plurimath/mml-rs")
        self.assertEqual(provenance["engine_source"]["revision"], pins["revision"])
        self.assertEqual(provenance["framework"]["repository"], "https://github.com/lutaml/lutaml-rs")
        self.assertEqual(provenance["framework"]["revision"], pins["framework"]["revision"])
        self.assertEqual(provenance["cargo_lock_sha256"], pins["cargo_lock_sha256"])
        self.assertEqual(provenance["runtime_notices"], "runtime-licenses/manifest.json")
        self.assertEqual(provenance["model_manifest"]["versions"]["3"]["models"], 194)
        self.assertEqual(provenance["model_manifest"]["versions"]["4"]["models"], 195)

    def test_committed_runtime_notices_are_hashed_and_complete(self):
        notices = ROOT / "src/mml/runtime-licenses"
        manifest = json.loads((notices / "manifest.json").read_bytes())
        packages = {package["name"]: package for package in manifest["packages"]}
        for required in ("mml-rs", "lutaml-rs", "pyo3", "mml-native-python"):
            self.assertIn(required, packages)
        listed = set()
        for package in manifest["packages"]:
            for name, expected in package["files"].items():
                target = notices / name
                self.assertTrue(target.is_file(), target)
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), expected)
                listed.add(name)
        on_disk = {path.relative_to(notices).as_posix() for path in notices.rglob("*") if path.is_file()}
        self.assertEqual(on_disk, listed | {"manifest.json"})

    def test_committed_model_notices_are_hashed(self):
        notices = ROOT / "src/mml/licenses"
        manifest = json.loads((notices / "manifest.json").read_bytes())
        self.assertTrue(manifest)
        for entry in manifest:
            for name, expected in entry["notices"].items():
                target = notices / name
                self.assertTrue(target.is_file(), target)
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), expected)


if __name__ == "__main__":
    unittest.main()
