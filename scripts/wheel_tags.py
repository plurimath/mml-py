#!/usr/bin/env python3
"""Check the built abi3 wheel, tag Linux host wheels, and run twine check.

The package's Python code is a PyO3 extension: maturin compiles `mml._native`
from the pinned mml-rs engine, and the wheel carries that compiled extension
module. Release wheels (wheels.yml) are built and tagged by maturin-action in
the pinned manylinux/musllinux containers; host builds (ci.yml) are checked
here. Every wheel must:

* be named `plurimath_mml-*` with METADATA Name `plurimath-mml`;
* carry the abi3 interpreter tag `cp310-abi3` (one wheel per platform serves
  every Python >= 3.10);
* contain the compiled extension module `mml/_native.*` and never the old
  ctypes libraries (`libmml_native_v*.so`, `mml_native_v*.dll`);
* carry the committed provenance (`mml/provenance.json`), the model-source
  notices (`mml/licenses/`) and the resolved-build notices
  (`mml/runtime-licenses/`).

A Linux wheel that cargo tagged `linux_*` is retagged with the glibc policy
`auditwheel show` measures (never `linux_*`). After that every wheel goes
through `twine check`, and its file name and WHEEL tags are printed and saved
to .ci-evidence/wheel-tags.json.

Usage: python scripts/wheel_tags.py DIST_DIR
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import build_native  # noqa: E402

TOOLS = ["auditwheel==6.8.2", "wheel==0.48.0"]
TWINE = "twine==7.0.0"
# `twine check` renders metadata only (readme-renderer/rich/packaging); it never
# imports the upload/keyring stack, whose cryptography dependency has no wheel
# for the cross-only architectures (e.g. musllinux_1_2_armv7l).
TWINE_CHECK_DEPS = ["requests", "rich", "readme-renderer", "packaging"]
POLICY = re.compile(r"(?:manylinux|musllinux)_\d+_\d+_\w+")
DISTRIBUTION = "plurimath-mml"
WHEEL_DISTRIBUTION = "plurimath_mml"
# The ctypes-loaded per-version libraries mml-py used to bundle. They never
# belong in the PyO3 wheel.
CTYPES_LIBRARY = re.compile(r"(^|/)(lib)?mml_native_v\d+\.(so|dll|dylib)$")


def tools_python():
    env = Path(tempfile.mkdtemp(prefix="wheel-tools-"))
    venv.EnvBuilder(with_pip=True, clear=True).create(env)
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    output([python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *TOOLS])
    output([python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-deps", TWINE])
    output([python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *TWINE_CHECK_DEPS])
    return python


def output(command):
    command = [str(part) for part in command]
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(f"exit {result.returncode}: {' '.join(command)}")
    return result.stdout


def filename_fields(wheel):
    return wheel.name[:-len(".whl")].split("-")


def platform_tag(wheel):
    return filename_fields(wheel)[-1]


def wheel_tags(wheel):
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist()
                    if n.count("/") == 1 and n.endswith(".dist-info/WHEEL"))
        lines = archive.read(name).decode("utf-8").splitlines()
    return [line.split(":", 1)[1].strip() for line in lines if line.startswith("Tag:")]


def verify_wheel(wheel):
    """The wheel is the distribution's abi3 PyO3 extension with its provenance."""
    fields = filename_fields(wheel)
    if len(fields) != 5:
        raise SystemExit(f"{wheel.name}: unexpected wheel file name")
    distribution, version, python, abi, _ = fields
    if distribution != WHEEL_DISTRIBUTION:
        raise SystemExit(f"{wheel.name}: distribution {distribution!r} is not {WHEEL_DISTRIBUTION!r}")
    if (python, abi) != ("cp310", "abi3"):
        raise SystemExit(f"{wheel.name}: expected the cp310-abi3 tags, found {python}-{abi}")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata_name = next(n for n in names
                             if n.count("/") == 1 and n.endswith(".dist-info/METADATA"))
        metadata = archive.read(metadata_name).decode("utf-8")
    declared = re.search(r"^Name:\s*(.+?)\s*$", metadata, re.MULTILINE)
    if not declared or declared.group(1) != DISTRIBUTION:
        raise SystemExit(f"{wheel.name}: METADATA Name is not {DISTRIBUTION!r}")
    if not any(name.startswith("mml/_native.") and name.endswith((".so", ".pyd"))
               for name in names):
        raise SystemExit(f"{wheel.name}: the mml._native extension module is missing")
    stale = sorted(name for name in names if CTYPES_LIBRARY.search(name))
    if stale:
        raise SystemExit(f"{wheel.name}: wheel still bundles ctypes libraries {stale}")
    for required in ("mml/provenance.json", "mml/licenses/manifest.json",
                     "mml/runtime-licenses/manifest.json"):
        if required not in names:
            raise SystemExit(f"{wheel.name}: missing {required}")
    tags = wheel_tags(wheel)
    if not tags:
        raise SystemExit(f"{wheel.name}: WHEEL carries no tags")
    for tag in tags:
        parts = tag.split("-")
        if len(parts) != 3 or parts[0] != "cp310" or parts[1] != "abi3":
            raise SystemExit(f"{wheel.name}: unexpected WHEEL tag {tag!r}")
        if parts[2] == "any":
            raise SystemExit(f"{wheel.name}: native extension wheel must not be tagged any")
    return tags


def retag_linux(python, wheel):
    report = json.loads(output([python, "-m", "auditwheel", "show", "--json", wheel]))
    tag = report.get("overall_tag") or ""
    if not POLICY.fullmatch(tag):
        sys.stderr.write(json.dumps(report, indent=2) + "\n")
        raise SystemExit(f"{wheel.name}: auditwheel found no manylinux/musllinux policy ({tag!r})")
    output([python, "-m", "wheel", "tags", "--remove", "--platform-tag", tag, wheel])
    print(f"{wheel.name}: auditwheel policy {tag}")
    return tag


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("dist", type=Path)
    arguments = cli.parse_args()
    dist = arguments.dist.resolve()
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        raise SystemExit(f"no wheels in {dist}")
    python = tools_python()
    evidence = []
    for wheel in wheels:
        verify_wheel(wheel)
        measured = None
        if platform_tag(wheel).startswith("linux_"):
            if not sys.platform.startswith("linux"):
                raise SystemExit(f"{wheel.name}: Linux wheel found on {sys.platform}")
            measured = retag_linux(python, wheel)
            verify_wheel(wheel)
        evidence.append({"wheel": wheel.name, "platform_tag": platform_tag(wheel),
                         "auditwheel_policy": measured, "tags": wheel_tags(wheel)})
    final = sorted(dist.glob("*.whl"))
    left = [path.name for path in final if platform_tag(path).startswith("linux_")]
    if left:
        raise SystemExit(f"wheels still tagged linux_*: {left}")
    if len(final) != len(wheels):
        raise SystemExit(f"wheel checks changed the wheel set: {[path.name for path in final]}")
    print(output([python, "-m", "twine", "check", *final]), end="")
    for entry in evidence:
        print(f"wheel {entry['wheel']}: Tag {', '.join(entry['tags'])}")
    folder = Path.cwd() / ".ci-evidence"
    folder.mkdir(exist_ok=True)
    (folder / "wheel-tags.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
