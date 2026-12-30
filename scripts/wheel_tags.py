#!/usr/bin/env python3
"""Tag the vendored-native wheel for its platform, then check every wheel.

The package is pure Python apart from the ctypes-loaded native libraries
(mml/_native/*.so or *.dll) built from the pinned Rust source, so setuptools
tags the wheel `py3-none-<host platform>`. Release wheels must carry one of the
14 explicit platform tags pinned in ci/native-source.json (native.platforms):

  Linux glibc  manylinux_2_17_<arch>.manylinux2014_<arch>
  Linux musl   musllinux_1_2_<arch>
  macOS        macosx_11_0_universal2
  Windows      win_amd64 / win32 / win_arm64

For a Linux release wheel, `auditwheel show` measures the highest glibc policy
the bundled library needs. The measured policy must be the same
family/architecture as, and no newer than, the pinned policy (manylinux_2_17);
the wheel is then retagged with exactly the pinned platform tag (never
linux_*). The native bytes and the checksums recorded for them do not change.
The provenance inside the wheel is verified against the pins first.

musllinux wheels are checked with `auditwheel repair --plat musllinux_1_2_<arch>
--only-plat --patcher none`, excluding the runtime libraries a musl Rust cdylib
links (the libgcc_s unwinder and, for some linkers, `libc.so`): auditwheel's
musllinux policy whitelists only musl's libc soname and libz, and the fleet's
musl wheels rely on the target system's runtime libraries. The patcher is
`none`, so any other external dependency fails the build instead of being
silently grafted, and the wheel bytes stay identical to the verified
provenance.

Without --platform-tag (the host CI build) a Linux wheel is retagged with the
measured policy, exactly as before; non-Linux wheels keep the host tag and must
match the provenance's platform family.

After that, every wheel goes through `twine check`, and its file name and WHEEL
tags are printed and saved to .ci-evidence/wheel-tags.json.

Usage: python scripts/wheel_tags.py DIST_DIR [--platform-tag TAG]
"""
import argparse
import hashlib
import json
import re
import shutil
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
POLICY = re.compile(r"(?P<family>manylinux|musllinux)_(?P<major>\d+)_(?P<minor>\d+)_(?P<arch>\w+)")
POLICY_PREFIX = re.compile(r"(?P<family>manylinux|musllinux)_(?P<major>\d+)_(?P<minor>\d+)")
HOST_FAMILY = {"linux": "linux", "macosx": "darwin", "win": "win32"}
# musl Rust cdylibs link the libgcc_s unwinder, and linkers that do not record
# musl's soname name its libc `libc.so`; the target system provides both.
MUSLLINUX_EXCLUSIONS = ("libgcc_s.so.1", "libc.so")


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
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(f"exit {result.returncode}: {' '.join(command)}")
    return result.stdout


def platform_tag(wheel):
    """The wheel file name's platform field (dot-compressed for multi-tag platforms)."""
    return wheel.name[:-len(".whl")].split("-")[-1]


def wheel_tags(wheel):
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist()
                    if n.count("/") == 1 and n.endswith(".dist-info/WHEEL"))
        lines = archive.read(name).decode("utf-8").splitlines()
    return [line.split(":", 1)[1].strip() for line in lines if line.startswith("Tag:")]


def wheel_platforms(wheel):
    platforms = set()
    for tag in wheel_tags(wheel):
        parts = tag.rsplit("-", 2)
        if len(parts) != 3 or parts[0] != "py3" or parts[1] != "none":
            raise SystemExit(f"{wheel.name}: unexpected wheel tag {tag!r}")
        platforms.update(parts[2].split("."))
    return platforms


def policy_satisfies(measured, policy, arch):
    """True when the measured auditwheel policy is the pinned family/arch, no newer."""
    measured_match = POLICY.fullmatch(measured or "")
    policy_match = POLICY_PREFIX.fullmatch(policy or "")
    if not measured_match or not policy_match:
        return False
    if measured_match["family"] != policy_match["family"] or measured_match["arch"] != arch:
        return False
    measured_version = (int(measured_match["major"]), int(measured_match["minor"]))
    policy_version = (int(policy_match["major"]), int(policy_match["minor"]))
    return measured_version <= policy_version


def verify_wheel_provenance(wheel, platform_tag=None):
    """Every wheel must carry the pinned source's native provenance and exact library bytes."""
    pins = build_native.load_pins(ROOT)
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        if "mml/_native/provenance.json" not in names:
            raise SystemExit(f"{wheel.name}: no native provenance in the wheel")
        provenance = json.loads(archive.read("mml/_native/provenance.json"))
        if provenance.get("native_source", {}).get("commit") != pins["revision"]:
            raise SystemExit(f"{wheel.name}: provenance source commit differs from the pin")
        if provenance.get("framework_identity", {}).get("commit") != pins["framework"]["revision"]:
            raise SystemExit(f"{wheel.name}: provenance framework commit differs from the pin")
        if provenance.get("cargo_lock_sha256") != pins["cargo_lock_sha256"]:
            raise SystemExit(f"{wheel.name}: provenance Cargo.lock differs from the pin")
        for version in ("3", "4"):
            entry = provenance.get("libraries", {}).get(version, {})
            member = "mml/_native/" + str(entry.get("file", ""))
            if member not in names:
                raise SystemExit(f"{wheel.name}: provenance library {entry.get('file')!r} is missing from the wheel")
            if hashlib.sha256(archive.read(member)).hexdigest() != entry.get("sha256"):
                raise SystemExit(f"{wheel.name}: library {entry.get('file')!r} differs from provenance")
        if platform_tag is not None:
            if provenance.get("platform_tag") != platform_tag:
                raise SystemExit(f"{wheel.name}: wheel provenance platform {provenance.get('platform_tag')!r} "
                                 f"differs from pinned {platform_tag!r}")
            record = build_native.platform_record(pins, platform_tag)
            expected = {build_native.platform_library(record, version) for version in (3, 4)}
            got = {provenance["libraries"][version]["file"] for version in ("3", "4")}
            if got != expected:
                raise SystemExit(f"{wheel.name}: libraries {sorted(got)} differ from pinned {sorted(expected)}")
        return provenance


def measure_policy(python, wheel):
    report = json.loads(output([python, "-m", "auditwheel", "show", "--json", wheel]))
    return report.get("overall_tag") or ""


def retag(python, wheel, target):
    """Replace the wheel's platform tag with `target` and verify the resulting WHEEL tags."""
    before = {path.name for path in wheel.parent.glob("*.whl")}
    output([python, "-m", "wheel", "tags", "--remove", "--platform-tag", target, wheel])
    after = [path for path in wheel.parent.glob("*.whl") if path.name not in before]
    if len(after) > 1:
        raise SystemExit(f"{wheel.name}: retag produced several wheels: {[path.name for path in after]}")
    result = after[0] if after else wheel
    if not result.is_file():
        raise SystemExit(f"{wheel.name}: retag removed the wheel")
    verify_platform(result, target)
    return result


def verify_platform(wheel, target):
    """The wheel's WHEEL tags and file name carry exactly `target`'s platform tags."""
    components = build_native.platform_tag_components(target)
    if any(component.startswith("linux_") for component in components):
        raise SystemExit(f"{wheel.name}: raw linux_* platform tag {target!r} is not publishable")
    got = wheel_platforms(wheel)
    if got != components:
        raise SystemExit(f"{wheel.name}: WHEEL platform tags {sorted(got)} differ from {sorted(components)}")
    if {component for component in platform_tag(wheel).split(".")} != components:
        raise SystemExit(f"{wheel.name}: file name platform {platform_tag(wheel)!r} differs from {target!r}")


def musllinux_wheel(python, wheel, platform_tag, policy):
    """Check and tag a musllinux wheel with auditwheel repair and its `none` patcher.

    auditwheel verifies the wheel is musl-linked for the pinned architecture and
    updates the tags to `musllinux_1_2_<arch>`; the excluded runtime libraries
    (libgcc_s, libc.so) are the target system's, and `--patcher none` refuses to
    alter the wheel bytes if anything else would have to be grafted.
    """
    target = f"{policy}_{build_native.platform_arch(platform_tag)}"
    wheelhouse = Path(tempfile.mkdtemp(prefix="auditwheel-repair-"))
    command = [python, "-m", "auditwheel", "repair", "--plat", target,
               "--only-plat", "--patcher", "none", "-w", wheelhouse]
    for soname in MUSLLINUX_EXCLUSIONS:
        command += ["--exclude", soname]
    command.append(wheel)
    output(command)
    produced = sorted(wheelhouse.glob("*.whl"))
    if len(produced) != 1:
        raise SystemExit(f"{wheel.name}: auditwheel repair produced {[path.name for path in produced]}")
    result = wheel.parent / produced[0].name
    shutil.move(str(produced[0]), str(result))
    if result != wheel and wheel.exists():
        wheel.unlink()
    verify_platform(result, platform_tag)
    verify_wheel_provenance(result, platform_tag)
    print(f"{wheel.name}: auditwheel platform {target}; tagged {platform_tag}")
    return result, target


def pinned_wheel(python, wheel, platform_tag):
    family = build_native.platform_family(platform_tag)
    if sys.platform != HOST_FAMILY[family]:
        raise SystemExit(f"{wheel.name}: {platform_tag} wheel cannot be tagged on {sys.platform}")
    verify_wheel_provenance(wheel, platform_tag)
    record = build_native.platform_record(build_native.load_pins(ROOT), platform_tag)
    policy = record.get("policy")
    measured = None
    if policy == "musllinux_1_2":
        return musllinux_wheel(python, wheel, platform_tag, policy)
    if policy is not None:
        arch = build_native.platform_arch(platform_tag)
        measured = measure_policy(python, wheel)
        if not policy_satisfies(measured, policy, arch):
            sys.stderr.write(json.dumps({"measured": measured, "policy": policy, "arch": arch}, indent=2) + "\n")
            raise SystemExit(f"{wheel.name}: measured library policy {measured!r} is not within {policy} for {arch}")
    result = retag(python, wheel, platform_tag)
    if measured is not None:
        print(f"{wheel.name}: auditwheel policy {measured}; tagged {platform_tag}")
    else:
        print(f"{wheel.name}: tagged {platform_tag}")
    return result, measured


def host_wheel(python, wheel):
    provenance = verify_wheel_provenance(wheel)
    family = build_native.platform_family(platform_tag(wheel))
    if family == "linux":
        if not sys.platform.startswith("linux"):
            raise SystemExit(f"{wheel.name}: Linux wheel found on {sys.platform}")
        measured = measure_policy(python, wheel)
        if not POLICY.fullmatch(measured):
            sys.stderr.write(json.dumps({"measured": measured}, indent=2) + "\n")
            raise SystemExit(f"{wheel.name}: auditwheel found no manylinux/musllinux policy ({measured!r})")
        result = retag(python, wheel, measured)
        print(f"{wheel.name}: auditwheel policy {measured}")
        return result, measured
    built = provenance.get("platform_tag")
    if built and build_native.platform_family(built) != family:
        raise SystemExit(f"{wheel.name}: wheel family {family!r} differs from provenance platform {built!r}")
    if "any" in wheel_platforms(wheel):
        raise SystemExit(f"{wheel.name}: native wheel must not be tagged any")
    print(f"{wheel.name}: host platform {platform_tag(wheel)}")
    return wheel, None


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("dist", type=Path)
    cli.add_argument("--platform-tag", help="Pinned wheel platform (ci/native-source.json native.platforms)")
    arguments = cli.parse_args()
    dist = arguments.dist.resolve()
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        raise SystemExit(f"no wheels in {dist}")
    if arguments.platform_tag is not None:
        pins = build_native.load_pins(ROOT)
        build_native.validate_platform_pins(pins)
        build_native.platform_record(pins, arguments.platform_tag)
    python = tools_python()
    evidence = []
    for original in wheels:
        if arguments.platform_tag is not None:
            wheel, measured = pinned_wheel(python, original, arguments.platform_tag)
            entry = {"wheel": wheel.name, "platform_tag": arguments.platform_tag}
        else:
            wheel, measured = host_wheel(python, original)
            entry = {"wheel": wheel.name, "platform_tag": platform_tag(wheel)}
        entry["auditwheel_policy"] = measured
        entry["tags"] = wheel_tags(wheel)
        evidence.append(entry)
    final = sorted(dist.glob("*.whl"))
    left = [path.name for path in final if platform_tag(path).startswith("linux_")]
    if left:
        raise SystemExit(f"wheels still tagged linux_*: {left}")
    print(output([python, "-m", "twine", "check", *final]), end="")
    for entry in evidence:
        print(f"wheel {entry['wheel']}: Tag {', '.join(entry['tags'])}")
    folder = Path.cwd() / ".ci-evidence"
    folder.mkdir(exist_ok=True)
    (folder / "wheel-tags.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
