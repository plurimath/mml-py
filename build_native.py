"""Verify the engine pins and record the native provenance and runtime notices.

`mml._native` is the PyO3 extension compiled by maturin from the mml-rs engine
pinned in native/Cargo.toml and native/Cargo.lock. This module checks that the
manifest and the lock agree with the public pins in ci/native-source.json,
captures the license notices of the resolved Cargo dependency set into
src/mml/runtime-licenses/, and writes src/mml/provenance.json.

The outputs are committed with the pin so a plain `maturin build` ships them;
`--check` resolves the dependency set again and refuses when the committed
files differ.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

PACKAGE = Path(__file__).resolve().parent
DISTRIBUTION = "plurimath-mml"
EXTENSION = "mml._native"
ENGINE = "mml-rs"
FRAMEWORK = "lutaml-rs"


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    return sha256_bytes(Path(path).read_bytes())


def capture_runtime_notices(metadata, destination, source_roots=()):
    """Retain actual resolved-source notices separately from the model-source notices."""
    notices = destination / "runtime-licenses"
    records = []
    for package in metadata["packages"]:
        source = Path(package["manifest_path"]).parent
        if not source.is_dir():
            raise RuntimeError(f"Missing resolved notice source for {package['name']}")
        candidates = {p for p in source.iterdir()
                      if p.is_file() and p.name.upper().startswith(("LICENSE", "COPYING", "NOTICE"))}
        for root in source_roots:
            if source.resolve() == root.resolve() or root.resolve() in source.resolve().parents:
                candidates.update(p for p in root.iterdir() if p.is_file() and
                                  p.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        if (package.get("source") or "").startswith("git+"):
            root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"],
                                                cwd=source, text=True, encoding="utf-8").strip())
            candidates.update(p for p in root.iterdir() if p.is_file() and
                              p.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        if package.get("license_file"):
            candidates.add(source / package["license_file"])
        copied = {}
        # The cargo id of a path dependency embeds its checkout location; the
        # name, version and source identify the package identically everywhere.
        identity = package["name"] + "@" + package["version"] + " " + (package.get("source") or "path")
        directory = package["name"] + "-" + package["version"] + "-" + hashlib.sha256(identity.encode()).hexdigest()[:12]
        for original in sorted(candidates):
            if not original.is_file():
                raise RuntimeError(f"Missing declared license file for {package['name']}")
            name = original.name if original.parent.resolve() == source.resolve() else "repository-" + original.name
            target = notices / directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, target)
            copied[target.relative_to(notices).as_posix()] = sha256_file(target)
        records.append({"name": package["name"], "version": package["version"],
                        "cargo_id": identity, "source": package.get("source"),
                        "license": package.get("license"), "files": copied,
                        "missing_upstream_text": not copied})
    notices.mkdir(parents=True, exist_ok=True)
    (notices / "manifest.json").write_text(json.dumps({
        "inventory_scope": "resolved Cargo metadata source set, including build dependencies",
        "packages": records,
    }, indent=2) + "\n", encoding="utf-8", newline="\n")


def load_pins(root=None):
    package = Path(root) if root else PACKAGE
    return json.loads((package / "ci" / "native-source.json").read_bytes())["native"]


def manifest_dependency(text, name):
    """The fields of a `name = { ... }` dependency line in native/Cargo.toml."""
    match = re.search(r"^" + re.escape(name) + r"\s*=\s*\{([^}]*)\}", text, re.MULTILINE)
    if not match:
        raise RuntimeError(f"native/Cargo.toml declares no {name} dependency")
    body = match.group(1)
    fields = {}
    for key in ("git", "version", "rev"):
        found = re.search(key + r'\s*=\s*"([^"]*)"', body)
        if found:
            fields[key] = found.group(1)
    features = re.search(r"features\s*=\s*\[([^\]]*)\]", body)
    fields["features"] = re.findall(r'"([^"]*)"', features.group(1)) if features else []
    return fields


def lock_packages(text):
    packages = []
    for block in re.split(r"(?m)^\[\[package\]\]\s*$", text)[1:]:
        entry = {}
        for key in ("name", "version", "source"):
            found = re.search(r'^' + key + r'\s*=\s*"([^"]*)"', block, re.MULTILINE)
            if found:
                entry[key] = found.group(1)
        packages.append(entry)
    return packages


def verify_pins(root=None):
    """Check that native/Cargo.toml and native/Cargo.lock match the public pins."""
    package = Path(root) if root else PACKAGE
    pins = load_pins(package)
    manifest = (package / "native" / "Cargo.toml").read_text(encoding="utf-8")
    engine = manifest_dependency(manifest, ENGINE)
    if not engine.get("git", "").rstrip("/").endswith(pins["repository"]):
        raise RuntimeError("native/Cargo.toml mml-rs dependency differs from the pinned repository")
    if engine.get("rev") != pins["revision"]:
        raise RuntimeError("native/Cargo.toml mml-rs revision differs from the source pin")
    for feature in ("python-extension", "v3", "v4"):
        if feature not in engine["features"]:
            raise RuntimeError(f"native/Cargo.toml mml-rs dependency must enable {feature}")
    pyo3 = manifest_dependency(manifest, "pyo3")
    if not pyo3.get("version", "").startswith("0.29"):
        raise RuntimeError("native/Cargo.toml must pin pyo3 0.29")
    for feature in ("extension-module", "abi3-py310"):
        if feature not in pyo3["features"]:
            raise RuntimeError(f"native/Cargo.toml pyo3 dependency must enable {feature}")
    framework_pin = pins["framework"]
    lock_path = package / pins["lockfile"]
    lock = lock_path.read_bytes()
    if sha256_bytes(lock) != pins["cargo_lock_sha256"]:
        raise RuntimeError("native/Cargo.lock differs from the admitted pin")
    packages = lock_packages(lock.decode("utf-8"))
    locked = {}
    for name in (ENGINE, FRAMEWORK):
        matches = [entry for entry in packages if entry.get("name") == name]
        if len(matches) != 1:
            raise RuntimeError(f"native/Cargo.lock must lock one {name} package")
        locked[name] = matches[0]
    engine_source = locked[ENGINE].get("source") or ""
    if not engine_source.startswith("git+") or not engine_source.endswith("#" + pins["revision"]):
        raise RuntimeError("native/Cargo.lock mml-rs source differs from the pinned revision")
    framework_source = locked[FRAMEWORK].get("source") or ""
    if (not framework_source.startswith("git+")
            or not framework_source.endswith("#" + framework_pin["revision"])
            or framework_pin["repository"] not in framework_source):
        raise RuntimeError("native/Cargo.lock lutaml-rs source differs from the pinned framework")
    return pins


def cargo_metadata(manifest_path, environment=None):
    environment = environment if environment is not None else dict(os.environ)
    # Fetch every locked dependency (all targets) so the notice inventory sees
    # the complete resolved source set on any host.
    subprocess.run(["cargo", "fetch", "--locked", "--manifest-path", str(manifest_path)],
                   env=environment, check=True)
    output = subprocess.check_output([
        "cargo", "metadata", "--locked", "--format-version", "1",
        "--manifest-path", str(manifest_path),
    ], env=environment)
    return output, json.loads(output)


def verify_metadata(metadata, pins):
    """The resolved graph's engine and framework packages are the pinned revisions."""
    resolved = {}
    for name in (ENGINE, FRAMEWORK):
        matches = [package for package in metadata["packages"] if package["name"] == name]
        if len(matches) != 1:
            raise RuntimeError(f"Cargo resolved {len(matches)} {name} packages")
        resolved[name] = matches[0]
    engine = resolved[ENGINE]
    if not (engine.get("source") or "").endswith("#" + pins["revision"]):
        raise RuntimeError("Resolved mml-rs differs from the pinned revision")
    framework = resolved[FRAMEWORK]
    if not (framework.get("source") or "").endswith("#" + pins["framework"]["revision"]):
        raise RuntimeError("Resolved lutaml-rs differs from the pinned framework revision")
    return Path(engine["manifest_path"]).parent, Path(framework["manifest_path"]).parent


def dependency_digest(metadata):
    lines = sorted(f"{package['name']} {package['version']} {package.get('source') or 'path'}"
                   for package in metadata["packages"])
    return sha256_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def build_provenance(metadata, pins, engine_root):
    return {
        "format": "mml-native-python/2",
        "distribution": DISTRIBUTION,
        "extension": EXTENSION,
        "snapshot_profile": "mml-typed-model-snapshot-v1",
        "scalar_encoding": "portable-exact-json-v1",
        "presence": "absent omitted; null and present empty values retained",
        "ordered_content": "lml-ordered-content-v1",
        "engine_source": {
            "repository": "https://github.com/" + pins["repository"],
            "revision": pins["revision"],
        },
        "framework": {
            "repository": "https://github.com/" + pins["framework"]["repository"],
            "revision": pins["framework"]["revision"],
        },
        "cargo_lock_sha256": pins["cargo_lock_sha256"],
        "dependencies_sha256": dependency_digest(metadata),
        "runtime_notices": "runtime-licenses/manifest.json",
        "model_manifest": json.loads((Path(engine_root) / "model" / "manifest.json").read_text(encoding="utf-8")),
    }


def generate(metadata, pins, engine_root, package_root=PACKAGE):
    """Render the notices and provenance into a fresh staging directory."""
    staging = Path(tempfile.mkdtemp(prefix="mml-provenance-"))
    capture_runtime_notices(metadata, staging, (Path(package_root).resolve(), Path(engine_root).resolve()))
    provenance = build_provenance(metadata, pins, engine_root)
    (staging / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n",
                                              encoding="utf-8", newline="\n")
    return staging


def files_under(directory):
    return {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in sorted(Path(directory).rglob("*")) if path.is_file()}


def install(staging, destination):
    destination = Path(destination)
    runtime = destination / "runtime-licenses"
    if runtime.exists():
        shutil.rmtree(runtime)
    shutil.copytree(Path(staging) / "runtime-licenses", runtime)
    shutil.copy2(Path(staging) / "provenance.json", destination / "provenance.json")


def check(staging, destination):
    destination = Path(destination)
    expected = files_under(staging)
    committed = {}
    for relative in expected:
        target = destination / relative
        if not target.is_file():
            raise RuntimeError(f"Committed provenance is missing {relative}; run build_native.py")
        committed[relative] = target.read_bytes()
    extra = [path.relative_to(destination).as_posix()
             for path in sorted((destination / "runtime-licenses").rglob("*"))
             if path.is_file()]
    unexpected = sorted(set(extra) - set(expected))
    if unexpected:
        raise RuntimeError(f"Committed runtime notices list files no longer resolved: {unexpected}")
    for relative, data in expected.items():
        if committed[relative] != data:
            raise RuntimeError(f"Committed provenance differs from the resolved set: {relative}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest-path", type=Path, default=PACKAGE / "native" / "Cargo.toml")
    parser.add_argument("--destination", type=Path, default=PACKAGE / "src" / "mml")
    parser.add_argument("--check", action="store_true",
                        help="refuse when the committed provenance and notices differ")
    arguments = parser.parse_args()
    pins = verify_pins()
    _, metadata = cargo_metadata(arguments.manifest_path)
    engine_root, _ = verify_metadata(metadata, pins)
    staging = generate(metadata, pins, engine_root)
    try:
        if arguments.check:
            check(staging, arguments.destination)
        else:
            install(staging, arguments.destination)
    finally:
        shutil.rmtree(staging)


if __name__ == "__main__":
    main()
