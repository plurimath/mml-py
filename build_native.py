"""Build the sibling generated Rust codec crate for this Python package."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig

# The 14 wheel platforms: 6 manylinux2014 (manylinux_2_17), 4 musllinux_1_2,
# macOS universal2 and 3 Windows targets. ci/native-source.json carries one
# record per platform_tag with its Rust target triples, expected library file
# name, policy and build/smoke containers; the workflow matrices are derived
# from that file.
SUPPORTED_PLATFORMS = (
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
)

WINDOWS_TARGETS = {
    "win_amd64": "x86_64-pc-windows-msvc",
    "win32": "i686-pc-windows-msvc",
    "win_arm64": "aarch64-pc-windows-msvc",
}

WINDOWS_PYTHON_ARCH = {"win_amd64": "x64", "win32": "x86", "win_arm64": "arm64"}

TRIPLE_ARCH = {
    "x86_64": "x86_64",
    "i686": "i686",
    "aarch64": "aarch64",
    "armv7": "armv7l",
    "powerpc64le": "ppc64le",
    "s390x": "s390x",
}

MACOS_UNIVERSAL_TARGETS = ["aarch64-apple-darwin", "x86_64-apple-darwin"]


def source_identity(source):
    return {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip(),
        "tree": subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=source, text=True).strip(),
    }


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
                                                cwd=source, text=True).strip())
            candidates.update(p for p in root.iterdir() if p.is_file() and
                              p.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        if package.get("license_file"):
            candidates.add(source / package["license_file"])
        copied = {}
        identity = package.get("id", package["name"] + "@" + package["version"])
        directory = package["name"] + "-" + package["version"] + "-" + hashlib.sha256(identity.encode()).hexdigest()[:12]
        for original in sorted(candidates):
            if not original.is_file():
                raise RuntimeError(f"Missing declared license file for {package['name']}")
            name = original.name if original.parent.resolve() == source.resolve() else "repository-" + original.name
            target = notices / directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, target)
            copied[target.relative_to(notices).as_posix()] = hashlib.sha256(target.read_bytes()).hexdigest()
        records.append({"name": package["name"], "version": package["version"],
                        "cargo_id": identity, "source": package.get("source"),
                        "license": package.get("license"), "files": copied,
                        "missing_upstream_text": not copied})
    notices.mkdir(exist_ok=True)
    (notices / "manifest.json").write_text(json.dumps({
        "inventory_scope": "resolved Cargo metadata source set, including build dependencies",
        "packages": records,
    }, indent=2) + "\n")


def normalized_platform():
    """The host Python's platform string as a wheel-style tag."""
    return sysconfig.get_platform().replace("-", "_").replace(".", "_")


def platform_family(tag):
    """The OS family a wheel platform tag belongs to."""
    if tag.startswith(("manylinux", "musllinux", "linux_")):
        return "linux"
    if tag.startswith("macosx_"):
        return "macosx"
    if tag.startswith("win"):
        return "win"
    return tag.split("_", 1)[0]


def platform_tag_components(platform_tag):
    """Split a compressed wheel platform tag (a.b) into its component tags."""
    if not isinstance(platform_tag, str) or not platform_tag:
        raise RuntimeError("A platform tag must be a non-empty string")
    components = platform_tag.split(".")
    if any(not component for component in components):
        raise RuntimeError(f"Malformed compressed platform tag: {platform_tag!r}")
    return frozenset(components)


def load_pins(root=None):
    package = Path(root) if root else Path(__file__).resolve().parent
    return json.loads((package / "ci" / "native-source.json").read_bytes())["native"]


def platform_records(pins):
    records = pins.get("platforms") if isinstance(pins, dict) else None
    if not isinstance(records, dict) or not records:
        raise RuntimeError("Native pins declare no wheel platforms")
    return records


def platform_record(pins, platform_tag):
    records = platform_records(pins)
    record = records.get(platform_tag)
    if not isinstance(record, dict):
        raise RuntimeError(f"Unknown native platform: {platform_tag}")
    return record


def platform_targets(record):
    targets = record.get("targets") if isinstance(record, dict) else None
    if (not isinstance(targets, list) or not targets
            or not all(isinstance(target, str) and target for target in targets)):
        raise RuntimeError("A native platform record must declare its target triples")
    if len(set(targets)) != len(targets):
        raise RuntimeError("A native platform record lists a target triple twice")
    return targets


def platform_library(record, version):
    """The packaged native library file name a platform's wheel must carry."""
    pattern = record.get("library") if isinstance(record, dict) else None
    if not isinstance(pattern, str) or pattern.count("{version}") != 1:
        raise RuntimeError("A native platform record must declare its expected library file name")
    name = pattern.replace("{version}", str(version))
    if not name or "/" in name or "\\" in name:
        raise RuntimeError(f"Invalid native platform library file name: {name!r}")
    return name


def _target_arch(target):
    prefix = target.split("-", 1)[0]
    if prefix not in TRIPLE_ARCH:
        raise RuntimeError(f"Unsupported native target triple: {target!r}")
    return TRIPLE_ARCH[prefix]


def platform_arch(platform_tag):
    """The wheel architecture a platform tag (or compressed tag) names."""
    if platform_tag in WINDOWS_TARGETS:
        return _target_arch(WINDOWS_TARGETS[platform_tag])
    if platform_tag == "macosx_11_0_universal2":
        return "universal2"
    arches = {_component_arch(component)
              for component in platform_tag_components(platform_tag)}
    if None in arches or len(arches) != 1:
        raise RuntimeError(f"Malformed platform tag: {platform_tag!r}")
    return arches.pop()


def _component_arch(component):
    if component.startswith("manylinux2014_"):
        return component[len("manylinux2014_"):] or None
    for prefix in ("musllinux_", "manylinux_"):
        if component.startswith(prefix):
            parts = component[len(prefix):].split("_", 2)
            if len(parts) == 3 and all(part.isdigit() for part in parts[:2]):
                return parts[2] or None
    return None


def _validate_container(platform_tag, descriptor, role):
    if not isinstance(descriptor, dict):
        raise RuntimeError(f"{platform_tag}: platform record has no {role} description")
    if not isinstance(descriptor.get("runner"), str) or not descriptor["runner"]:
        raise RuntimeError(f"{platform_tag}: {role} must name its runner")
    image = descriptor.get("image")
    if image is not None:
        if not isinstance(image, str) or not image:
            raise RuntimeError(f"{platform_tag}: {role} image must be a non-empty string")
        if not isinstance(descriptor.get("platform"), str) or not descriptor["platform"]:
            raise RuntimeError(f"{platform_tag}: {role} container must name its docker platform")
        if not isinstance(descriptor.get("qemu"), bool) and "qemu" in descriptor:
            raise RuntimeError(f"{platform_tag}: {role} qemu must be a boolean")
        python = descriptor.get("python")
        if role == "build" and "rust-cross/" in image:
            if python not in (None, ""):
                raise RuntimeError(f"{platform_tag}: rust-cross images use the host python3")
        elif not isinstance(python, str) or not python:
            raise RuntimeError(f"{platform_tag}: {role} container must name its /opt/python interpreter")
    for key in ("python_arch",):
        if descriptor.get(key) not in (None, "", "x64", "x86", "arm64"):
            raise RuntimeError(f"{platform_tag}: {role} has an invalid {key}")
    return image


def validate_platform_pins(pins):
    """Refuse any native platform pin that disagrees with the 14-platform matrix."""
    records = platform_records(pins)
    if set(records) != set(SUPPORTED_PLATFORMS):
        missing = sorted(set(SUPPORTED_PLATFORMS) - set(records))
        unknown = sorted(set(records) - set(SUPPORTED_PLATFORMS))
        raise RuntimeError("Native platform pins differ from the supported wheel matrix: "
                           f"missing={missing}, unknown={unknown}")
    seen_dist = set()
    seen_targets = set()
    for platform_tag in SUPPORTED_PLATFORMS:
        record = records[platform_tag]
        if not isinstance(record, dict):
            raise RuntimeError(f"{platform_tag}: platform record must be an object")
        dist = record.get("dist")
        if not isinstance(dist, str) or not dist:
            raise RuntimeError(f"{platform_tag}: platform record must name its dist")
        if dist in seen_dist:
            raise RuntimeError(f"{platform_tag}: duplicate dist name {dist!r}")
        seen_dist.add(dist)
        targets = platform_targets(record)
        for target in targets:
            if target in seen_targets:
                raise RuntimeError(f"{platform_tag}: duplicate target triple {target!r}")
            seen_targets.add(target)
        library = record.get("library")
        if not isinstance(library, str) or library.count("{version}") != 1:
            raise RuntimeError(f"{platform_tag}: expected library file name must contain {{version}}")
        for version in (3, 4):
            platform_library(record, version)
        policy = record.get("policy")
        if policy not in (None, "manylinux_2_17", "musllinux_1_2"):
            raise RuntimeError(f"{platform_tag}: unsupported Linux policy {policy!r}")
        build = record.get("build")
        image = _validate_container(platform_tag, build, "build")
        smoke = record.get("smoke")
        smoke_image = _validate_container(platform_tag, smoke, "smoke")
        if platform_tag in WINDOWS_TARGETS:
            if policy is not None:
                raise RuntimeError(f"{platform_tag}: Windows platforms carry no Linux policy")
            if targets != [WINDOWS_TARGETS[platform_tag]]:
                raise RuntimeError(f"{platform_tag}: targets must be [{WINDOWS_TARGETS[platform_tag]!r}]")
            if not all(platform_library(record, version).endswith(".dll") for version in (3, 4)):
                raise RuntimeError(f"{platform_tag}: Windows library must be a .dll")
            if image is not None or smoke_image is not None:
                raise RuntimeError(f"{platform_tag}: Windows builds run on the runner")
            if smoke.get("python_arch") != WINDOWS_PYTHON_ARCH[platform_tag]:
                raise RuntimeError(f"{platform_tag}: smoke Python architecture must be "
                                   f"{WINDOWS_PYTHON_ARCH[platform_tag]!r}")
            if build.get("rust") not in (None, "rustup"):
                raise RuntimeError(f"{platform_tag}: Windows builds use rustup")
            if build.get("host_build") or build.get("rustflags"):
                raise RuntimeError(f"{platform_tag}: Windows builds are targeted, not host builds")
        elif platform_tag == "macosx_11_0_universal2":
            if policy is not None:
                raise RuntimeError(f"{platform_tag}: macOS carries no Linux policy")
            if sorted(targets) != MACOS_UNIVERSAL_TARGETS:
                raise RuntimeError(f"{platform_tag}: universal2 builds must target both darwin triples")
            if not all(platform_library(record, version).endswith(".so") for version in (3, 4)):
                raise RuntimeError(f"{platform_tag}: macOS library must be the packaged .so name")
            if image is not None or smoke_image is not None:
                raise RuntimeError(f"{platform_tag}: macOS builds run on the runner")
            if smoke.get("python_arch") not in (None, ""):
                raise RuntimeError(f"{platform_tag}: macOS smoke uses the runner Python")
            if build.get("rust") not in (None, "rustup"):
                raise RuntimeError(f"{platform_tag}: macOS builds use rustup")
            if build.get("host_build") or build.get("rustflags"):
                raise RuntimeError(f"{platform_tag}: macOS universal2 builds are targeted")
        else:
            components = platform_tag_components(platform_tag)
            arches = {_component_arch(component) for component in components}
            if None in arches or len(arches) != 1:
                raise RuntimeError(f"{platform_tag}: malformed Linux platform tag")
            arch = arches.pop()
            if len(targets) != 1:
                raise RuntimeError(f"{platform_tag}: Linux platform builds one target triple")
            target = targets[0]
            if _target_arch(target) != arch:
                raise RuntimeError(f"{platform_tag}: target {target!r} does not match architecture {arch!r}")
            if image is None or smoke_image is None:
                raise RuntimeError(f"{platform_tag}: Linux builds and smoke run in pinned containers")
            if not all(platform_library(record, version).endswith(".so") for version in (3, 4)):
                raise RuntimeError(f"{platform_tag}: Linux library must be a .so")
            rust = build.get("rust")
            if rust not in ("rustup", "alpine"):
                raise RuntimeError(f"{platform_tag}: Linux builds must pin their Rust setup")
            host_build = bool(build.get("host_build", False))
            rustflags = build.get("rustflags") or []
            if not isinstance(rustflags, list) or not all(isinstance(flag, str) for flag in rustflags):
                raise RuntimeError(f"{platform_tag}: rustflags must be a list of strings")
            if policy == "manylinux_2_17":
                if components != frozenset({f"manylinux_2_17_{arch}", f"manylinux2014_{arch}"}):
                    raise RuntimeError(f"{platform_tag}: malformed manylinux2014 platform tag")
                if "-linux-gnu" not in target:
                    raise RuntimeError(f"{platform_tag}: manylinux2014 needs a GNU Linux target")
                if rust != "rustup" or host_build or rustflags:
                    raise RuntimeError(f"{platform_tag}: manylinux2014 builds use rustup --target")
            else:
                if components != frozenset({f"musllinux_1_2_{arch}"}):
                    raise RuntimeError(f"{platform_tag}: malformed musllinux_1_2 platform tag")
                if "-linux-musl" not in target:
                    raise RuntimeError(f"{platform_tag}: musllinux_1_2 needs a musl target")
                if not host_build:
                    raise RuntimeError(f"{platform_tag}: musllinux builds the container's arch directly")
                if rust == "alpine":
                    if rustflags:
                        raise RuntimeError(f"{platform_tag}: Alpine's rustc links musl dynamically already")
                elif "-C target-feature=-crt-static" not in rustflags:
                    raise RuntimeError(f"{platform_tag}: rustup musl builds need the dynamic CRT flag")
            if smoke.get("qemu") not in (None, True, False):
                raise RuntimeError(f"{platform_tag}: smoke qemu must be a boolean")
    return records


def cargo_library(triple=None):
    """The cdylib file name cargo emits for a target (or the host)."""
    if triple is None:
        if sys.platform == "win32":
            return "mml_native.dll"
        if sys.platform == "darwin":
            return "libmml_native.dylib"
        return "libmml_native.so"
    if triple.endswith("-pc-windows-msvc"):
        return "mml_native.dll"
    if triple.endswith("-apple-darwin"):
        return "libmml_native.dylib"
    return "libmml_native.so"


def host_library(version):
    return (f"mml_native_v{version}.dll" if sys.platform == "win32"
            else f"libmml_native_v{version}.so")


def rustc_host():
    output = subprocess.check_output(["rustc", "-vV"], text=True)
    for line in output.splitlines():
        if line.startswith("host: "):
            return line.split(": ", 1)[1].strip()
    raise RuntimeError("rustc -vV did not report a host triple")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--framework-source", type=Path, required=True)
    parser.add_argument("--rust-source", type=Path,
                        default=Path(__file__).resolve().parent.parent / "mml-rs")
    parser.add_argument("--target-dir", type=Path,
                        default=Path(__file__).resolve().parent / "build" / "native")
    parser.add_argument("--platform-tag",
                        help="Pinned wheel platform to build (default: the host platform)")
    arguments = parser.parse_args()
    package = Path(__file__).resolve().parent
    framework = arguments.framework_source.resolve()
    source = arguments.rust_source.resolve()
    target = arguments.target_dir.resolve()
    destination = package / "src" / "mml" / "_native"
    destination.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment["CARGO_PROFILE_DEV_DEBUG"] = "0"
    environment["CARGO_PROFILE_DEV_CODEGEN_UNITS"] = "64"
    environment["CARGO_INCREMENTAL"] = "0"
    environment["CARGO_BUILD_JOBS"] = os.environ.get("MML_CARGO_BUILD_JOBS", "1")
    if sys.platform == "win32":
        environment["CARGO_PROFILE_DEV_OPT_LEVEL"] = "1"
    pins = load_pins(package)
    validate_platform_pins(pins)
    if arguments.platform_tag:
        platform_tag = arguments.platform_tag
        record = platform_record(pins, platform_tag)
        targets = platform_targets(record)
        build = record["build"]
        host_build = bool(build.get("host_build", False))
        if host_build and len(targets) != 1:
            raise RuntimeError(f"{platform_tag}: host builds target one architecture")
        rustflags = build.get("rustflags") or []
        if rustflags:
            existing = environment.get("RUSTFLAGS")
            environment["RUSTFLAGS"] = " ".join(([existing] if existing else []) + rustflags)
        # The rust-cross images export CARGO_BUILD_TARGET; an explicit --target
        # (or a host build) must never be overridden by the container default.
        environment.pop("CARGO_BUILD_TARGET", None)
        expected = {version: platform_library(record, version) for version in (3, 4)}
    else:
        platform_tag = normalized_platform()
        record = None
        host_build = True
        targets = [rustc_host()]
        expected = {version: host_library(version) for version in (3, 4)}
    if source_identity(source)["commit"] != pins["revision"]:
        raise RuntimeError("Native checkout differs from the public source pin")
    if source_identity(framework)["commit"] != pins["framework"]["revision"]:
        raise RuntimeError("Framework checkout differs from the public source pin")
    lock = source / pins["lockfile"]
    if hashlib.sha256(lock.read_bytes()).hexdigest() != pins["cargo_lock_sha256"]:
        raise RuntimeError("Native workspace Cargo.lock differs from its admitted bytes")
    libraries = {}
    for version in (3, 4):
        slices = []
        if host_build:
            subprocess.run([
                "cargo", "build", "--locked", "--manifest-path", str(source / "native" / "Cargo.toml"),
                "--target-dir", str(target), "--no-default-features",
                "--features", f"v{version}",
            ], env=environment, check=True)
            slices.append(target / "debug" / cargo_library(targets[0] if record else None))
        else:
            for triple in targets:
                subprocess.run([
                    "cargo", "build", "--locked", "--manifest-path", str(source / "native" / "Cargo.toml"),
                    "--target-dir", str(target), "--no-default-features",
                    "--features", f"v{version}", "--target", triple,
                ], env=environment, check=True)
                slices.append(target / triple / "debug" / cargo_library(triple))
        library = destination / expected[version]
        if len(slices) == 1:
            shutil.copy2(slices[0], library)
        else:
            if sys.platform != "darwin" or record is None:
                raise RuntimeError(f"{platform_tag}: merging {len(slices)} slices needs lipo")
            subprocess.run(["lipo", "-create", *[str(slice) for slice in slices],
                            "-output", str(library)], check=True)
        libraries[str(version)] = {
            "file": library.name,
            "sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
        }
    metadata_bytes = subprocess.check_output([
        "cargo", "metadata", "--locked", "--format-version", "1", "--manifest-path",
        str(source / "native" / "Cargo.toml"), "--no-default-features", "--features", "v4",
    ], env=environment)
    evidence = package / ".ci-evidence"
    evidence.mkdir(exist_ok=True)
    (evidence / "native-cargo-metadata.json").write_bytes(metadata_bytes)
    metadata = json.loads(metadata_bytes)
    resolved_sdk = [p for p in metadata["packages"] if p["name"] == "lutaml-rs"]
    if len(resolved_sdk) != 1 or not (resolved_sdk[0].get("source") or "").endswith(
            "#" + pins["framework"]["revision"]):
        raise RuntimeError("Resolved SDK differs from the public framework pin")
    capture_runtime_notices(metadata, destination, (source, framework))
    if hashlib.sha256(lock.read_bytes()).hexdigest() != pins["cargo_lock_sha256"]:
        raise RuntimeError("Native build changed its admitted Cargo.lock")
    for checkout in (source, framework):
        subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=checkout, check=True)
    provenance = {
        "native_source": source_identity(source),
        "framework_identity": source_identity(framework),
        "cargo_lock_sha256": hashlib.sha256((source / "native" / "Cargo.lock").read_bytes()).hexdigest(),
        "cargo_metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
        "runtime_notices": "runtime-licenses/manifest.json",
        "format": "mml-native-python/1",
        "platform_tag": platform_tag,
        "targets": targets,
        "host_build": host_build,
        "model_manifest": json.loads((source / "model" / "manifest.json").read_text(encoding="utf-8")),
        "libraries": libraries,
        "framework_source": str(framework),
        "rust_source": str(source),
    }
    (destination / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n")


if __name__ == "__main__":
    main()
