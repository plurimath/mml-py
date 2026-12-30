"""Repository-native CI: pinned public native build, wheel, fresh install, installed tests.

Configuration lives in ci/native-source.json. Native sources are fetched from their
public GitHub repositories at the pinned revision. For local qualification before
those repositories exist, set CI_LOCAL_SOURCES to a JSON object mapping repository
names ("owner/name") to local clones that contain the pinned revision.

The 14-platform wheel matrix (ci/native-source.json native.platforms) is the single
source of truth for the per-platform target triples, expected library file names,
build/smoke containers and Linux policies; `ci.py matrix` turns it into the GitHub
Actions job matrices.
"""
from __future__ import annotations
import argparse, hashlib, importlib.util, json, os, shutil, subprocess, sys, tempfile, time, venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "ci/native-source.json").read_text(encoding="utf-8"))
PACKAGE = CONFIG["package"]
NATIVE = CONFIG.get("native")
EVIDENCE = ROOT / ".ci-evidence"
STAGING = ROOT / ".native"
SOURCES = ROOT / ".native-src"
LOCAL = json.loads(os.environ.get("CI_LOCAL_SOURCES", "{}"))
ALPINE_EDGE = "http://dl-cdn.alpinelinux.org/alpine/edge/main"


def _load_native_builder():
    spec = importlib.util.spec_from_file_location("mml_build_native", ROOT / "build_native.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native_builder = _load_native_builder()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(command, label, cwd=ROOT, env=None, timeout=3600):
    EVIDENCE.mkdir(exist_ok=True)
    start = time.monotonic()
    result = subprocess.run([str(c) for c in command], cwd=cwd, env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    (EVIDENCE / f"{label}.log").write_text(result.stdout, encoding="utf-8")
    (EVIDENCE / f"{label}.json").write_text(json.dumps({
        "command": [str(c) for c in command], "exit_code": result.returncode,
        "seconds": round(time.monotonic() - start, 3)}, indent=2) + "\n", encoding="utf-8")
    if result.returncode:
        print(result.stdout[-6000:])
        raise SystemExit(f"{label} exited {result.returncode}; full output in .ci-evidence")
    return result.stdout


def checkout(pin, name):
    """Clone repository@revision into .native-src/<name> (public URL, or a local override)."""
    repository, revision = pin["repository"], pin["revision"]
    target = SOURCES / name
    if (target / ".git").exists():
        current = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=target, text=True).strip()
        if current == revision:
            return target
        shutil.rmtree(target)
    target.mkdir(parents=True)
    origin = LOCAL.get(repository) or f"https://github.com/{repository}.git"
    run(["git", "init", "-q", target], f"clone-{name}-init")
    run(["git", "-C", target, "fetch", "-q", "--depth", "1", origin, revision], f"clone-{name}-fetch")
    run(["git", "-C", target, "checkout", "-q", "FETCH_HEAD"], f"clone-{name}-checkout")
    got = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=target, text=True).strip()
    if got != revision:
        raise SystemExit(f"{repository}: expected {revision}, fetched {got}")
    return target


def native_dir():
    return ROOT / "src" / PACKAGE / "_native"


def library_file(stem):
    if sys.platform == "win32":
        return f"{stem}.dll"
    return f"lib{stem}." + ("dylib" if sys.platform == "darwin" else "so")


def host_family():
    return {"linux": "linux", "darwin": "macosx", "win32": "win"}[sys.platform]


def verify_staging(platform_tag=None):
    """Refuse a staged native artifact that disagrees with the pins or the target platform."""
    receipt_path = STAGING / "receipt.json"
    provenance_path = STAGING / "_native" / "provenance.json"
    if not receipt_path.is_file() or not provenance_path.is_file():
        raise SystemExit("Missing .native build receipt or native provenance")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    if receipt.get("rust_revision") != NATIVE["revision"]:
        raise SystemExit("Native build receipt source revision differs from the pin")
    if NATIVE.get("framework") and receipt.get("framework_revision") != NATIVE["framework"]["revision"]:
        raise SystemExit("Native build receipt framework revision differs from the pin")
    if provenance.get("native_source", {}).get("commit") != NATIVE["revision"]:
        raise SystemExit("Native provenance source commit differs from the pinned source")
    if NATIVE.get("framework") and provenance.get("framework_identity", {}).get("commit") != NATIVE["framework"]["revision"]:
        raise SystemExit("Native provenance framework commit differs from the pinned framework")
    if provenance.get("cargo_lock_sha256") != NATIVE["cargo_lock_sha256"]:
        raise SystemExit("Native provenance Cargo.lock differs from the pinned lockfile")
    if receipt.get("platform_tag") != provenance.get("platform_tag"):
        raise SystemExit("Native build receipt and provenance name different platforms")
    built_platform = provenance.get("platform_tag")
    if platform_tag is not None:
        if built_platform != platform_tag:
            raise SystemExit(f"Native build platform {built_platform!r} differs from wheel platform {platform_tag!r}")
        record = native_builder.platform_record(native_builder.load_pins(ROOT), platform_tag)
        for version in (3, 4):
            expected = native_builder.platform_library(record, version)
            entry = provenance.get("libraries", {}).get(str(version), {})
            if entry.get("file") != expected:
                raise SystemExit(f"Native provenance library {entry.get('file')!r} differs from pinned {expected!r}")
    elif not built_platform or native_builder.platform_family(built_platform) != host_family():
        raise SystemExit(f"Native build platform {built_platform!r} is not this host's platform family")
    files = {p.relative_to(STAGING).as_posix(): digest(p) for p in sorted(STAGING.rglob("*"))
             if p.is_file() and p != receipt_path}
    if receipt.get("files") != files:
        raise SystemExit("Native build receipt file digests differ from the staged files")
    return receipt, provenance


def build_native(platform_tag=None):
    if STAGING.exists():
        shutil.rmtree(STAGING)
    STAGING.mkdir(parents=True)
    kind = NATIVE["kind"]
    provenance = {}
    if kind == "mml-dual":
        native_builder.validate_platform_pins(native_builder.load_pins(ROOT))
        rust = checkout(NATIVE, "rust")
        framework = checkout(NATIVE["framework"], "framework")
        command = [sys.executable, ROOT / "build_native.py", "--framework-source", framework,
                   "--rust-source", rust, "--target-dir", SOURCES / "target"]
        if platform_tag:
            command += ["--platform-tag", platform_tag]
        run(command, "build-native", timeout=10800)
        shutil.copytree(native_dir(), STAGING / "_native", dirs_exist_ok=True)
        provenance = json.loads((STAGING / "_native" / "provenance.json").read_text(encoding="utf-8"))
    elif kind == "prebuilt-library":
        rust = checkout(NATIVE, "rust")
        env = dict(os.environ, CARGO_TARGET_DIR=str(SOURCES / "target"))
        run(["cargo", "build", "--locked", "--release"], "cargo-build", cwd=rust, env=env)
        stem = NATIVE.get("library_stem") or Path(rust).name.replace("-", "_")
        candidates = list((SOURCES / "target" / "release").glob(library_file("*")))
        if not candidates:
            raise SystemExit("cargo produced no cdylib")
        for c in candidates:
            shutil.copy2(c, STAGING / c.name)
        (STAGING / "cargo-metadata.json").write_text(
            run(["cargo", "metadata", "--locked", "--format-version", "1"], "cargo-metadata", cwd=rust, env=env))
    elif kind == "cargo-build":
        pass  # the package's own wheel builder runs cargo itself
    else:
        raise SystemExit(f"unknown native kind {kind}")
    files = {p.relative_to(STAGING).as_posix(): digest(p)
             for p in sorted(STAGING.rglob("*")) if p.is_file()}
    receipt = {
        "platform_tag": provenance.get("platform_tag"),
        "targets": provenance.get("targets", []),
        "rust_revision": NATIVE["revision"],
        "files": files,
    }
    if NATIVE.get("framework"):
        receipt["framework_revision"] = NATIVE["framework"]["revision"]
    (STAGING / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")


def build_python():
    """Isolated build environment: Python 3.12+ runners ship without setuptools, and the
    package builders call pip with --no-build-isolation."""
    env_dir = ROOT / ".ci-build-venv"
    python = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.exists():
        venv.EnvBuilder(with_pip=True, clear=True).create(env_dir)
        run([python, "-m", "pip", "install", "--quiet", "setuptools>=61", "wheel"], "build-env")
    return python


def _build_wheel(dist, platform_tag=None):
    dist.mkdir(parents=True, exist_ok=True)
    py = build_python()
    if NATIVE is None:
        run([py, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", dist, ROOT], "wheel")
        return
    kind = NATIVE["kind"]
    if kind == "mml-dual":
        verify_staging(platform_tag)
        shutil.copytree(STAGING / "_native", native_dir(), dirs_exist_ok=True)
        run([py, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", dist, ROOT], "wheel")
    elif kind == "prebuilt-library":
        rust = checkout(NATIVE, "rust")
        library = next(p for p in STAGING.iterdir() if p.suffix in (".so", ".dll", ".dylib"))
        run([py, ROOT / "scripts/build-wheel.py", "--rust-source", rust, "--library", library,
             "--cargo-metadata", STAGING / "cargo-metadata.json", "--wheel-dir", dist], "wheel")
    elif kind == "cargo-build":
        rust = checkout(NATIVE, "rust")
        run([py, ROOT / "scripts/build-wheel.py", "--rust-source", rust,
             "--target-dir", SOURCES / "target", "--wheel-dir", dist], "wheel")


def build_wheel(dist, platform_tag=None):
    _build_wheel(dist, platform_tag)
    # Retag for the target platform (explicit manylinux2014/musllinux_1_2 tags
    # for Linux, never linux_*), auditwheel the Linux policy, twine check.
    command = [sys.executable, str(ROOT / "scripts/wheel_tags.py"), str(dist)]
    if platform_tag:
        command += ["--platform-tag", platform_tag]
    subprocess.run(command, cwd=ROOT, check=True)


def environment():
    return ROOT / ".ci-venv"


def install_wheel(platform_tag=None):
    dist = ROOT / "dist"
    if dist.exists():
        shutil.rmtree(dist)
    build_wheel(dist, platform_tag)
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"expected one wheel, found {[w.name for w in wheels]}")
    if environment().exists():
        shutil.rmtree(environment())
    venv.EnvBuilder(with_pip=True, clear=True).create(environment())
    python = environment() / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    extra = json.loads(os.environ.get("CI_EXTRA_WHEELS", "[]"))  # e.g. unitsml needs the asciiunits wheel
    run([python, "-m", "pip", "install", "--no-index", *extra, wheels[0]], "install")
    (EVIDENCE / "wheel.json").write_text(json.dumps({"wheel": wheels[0].name, "sha256": digest(wheels[0])}, indent=2) + "\n")


def test_installed():
    blocked = {"PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
               "DYLD_FALLBACK_LIBRARY_PATH", "RUST_MIN_STACK"}
    clean = {key:value for key,value in os.environ.items()
             if key not in blocked and not key.startswith(("MML_", "OMML_", "PARSANOL_"))}
    if sys.platform == "win32":
        system = clean.get("SystemRoot", r"C:\Windows")
        clean["PATH"] = system + r"\System32;" + system
    python = environment() / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    with tempfile.TemporaryDirectory(prefix=f"{PACKAGE}-installed-") as work:
        tests = Path(work) / "tests"
        if (ROOT / "tests").exists():
            shutil.copytree(ROOT / "tests", tests)
        location = run([python, "-c", f"import {PACKAGE}, pathlib; print(pathlib.Path({PACKAGE}.__file__).resolve())"],
                       "import-location", cwd=work, env=clean).strip()
        if Path(location).is_relative_to(ROOT / "src"):
            raise SystemExit(f"{PACKAGE} imported from the source tree, not the installed wheel: {location}")
        if CONFIG["tests"]:
            names = [Path(t).stem for t in CONFIG["tests"]]
            run([python, "-m", "unittest", "-v", *names], "test-installed", cwd=tests, env=clean)
        else:
            run([python, "-c", SEAL_CHECK], "test-installed", cwd=work, env=clean)


SEAL_CHECK = """
import hashlib, json, importlib.resources as r
data = r.files('unitsdb') / 'data'
manifest = json.loads((data / 'manifest.json').read_text(encoding='utf-8'))
text = json.dumps(manifest)
for name in ('unitsdb.json', 'lookup-index.json'):
    sha = hashlib.sha256((data / name).read_bytes()).hexdigest()
    assert sha in text, (name, sha)
    print(name, sha)
print('seals ok')
"""


def provision_git():
    if shutil.which("git"):
        return
    if shutil.which("apk"):
        subprocess.run(["apk", "add", "-q", "git"], check=True)
    elif shutil.which("yum"):
        subprocess.run(["yum", "install", "-y", "-q", "git"], check=True)
    else:
        raise SystemExit("git is required inside the build container")


def provision_rust(record, toolchain):
    build = record["build"]
    if build.get("rust") == "alpine":
        # rustup has no i686/armv7 musl host; Alpine's packaged rustc links
        # musl dynamically (dynamic_linking=true) for the container's arch.
        subprocess.run(["apk", "add", "-q", "rust", "cargo", "--repository", ALPINE_EDGE,
                        "--allow-untrusted"], check=True)
        return
    home = Path.home()
    os.environ.setdefault("HOME", str(home))
    if shutil.which("rustup") is None:
        subprocess.run(
            f"curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | "
            f"sh -s -- -y --profile minimal --default-toolchain {toolchain}",
            shell=True, executable="/bin/bash", check=True)
        os.environ["PATH"] = str(home / ".cargo" / "bin") + os.pathsep + os.environ.get("PATH", "")
    else:
        # A container that already ships rustup still builds with the pinned toolchain.
        subprocess.run(["rustup", "toolchain", "install", toolchain, "--profile", "minimal"], check=True)
        subprocess.run(["rustup", "default", toolchain], check=True)
    for target in native_builder.platform_targets(record):
        subprocess.run(["rustup", "target", "add", target], check=True)


def container_build(platform_tag):
    pins = native_builder.load_pins(ROOT)
    native_builder.validate_platform_pins(pins)
    record = native_builder.platform_record(pins, platform_tag)
    provision_git()
    provision_rust(record, CONFIG["rust_toolchain"])
    build_native(platform_tag)


def container_install(platform_tag):
    install_wheel(platform_tag)
    test_installed()


def build_matrix():
    entries = []
    for platform_tag in native_builder.SUPPORTED_PLATFORMS:
        record = native_builder.platform_record(NATIVE, platform_tag)
        build = record["build"]
        entries.append({
            "platform_tag": platform_tag,
            "dist": record["dist"],
            "runner": build["runner"],
            "image": build.get("image") or "",
            "docker_platform": build.get("platform") or "",
            "python": build.get("python") or "",
            "qemu": bool(build.get("qemu", False)),
            "rust_targets": "" if build.get("image") else " ".join(native_builder.platform_targets(record)),
        })
    return {"include": entries}


def installed_matrix():
    entries = []
    for platform_tag in native_builder.SUPPORTED_PLATFORMS:
        record = native_builder.platform_record(NATIVE, platform_tag)
        smoke = record["smoke"]
        entries.append({
            "platform_tag": platform_tag,
            "dist": record["dist"],
            "runner": smoke["runner"],
            "image": smoke.get("image") or "",
            "docker_platform": smoke.get("platform") or "",
            "python": smoke.get("python") or "",
            "qemu": bool(smoke.get("qemu", False)),
            "python_arch": smoke.get("python_arch") or "",
        })
    return {"include": entries}


def matrix_output():
    return {"build": json.dumps(build_matrix(), separators=(",", ":")),
            "installed": json.dumps(installed_matrix(), separators=(",", ":"))}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("step", choices=("build-native", "install-wheel", "test-installed",
                                      "container-build", "container-install", "matrix"))
    cli.add_argument("--platform-tag", help="Pinned wheel platform (ci/native-source.json native.platforms)")
    arguments = cli.parse_args()
    if arguments.step == "build-native":
        build_native(arguments.platform_tag)
    elif arguments.step == "install-wheel":
        install_wheel(arguments.platform_tag)
    elif arguments.step == "test-installed":
        test_installed()
    elif arguments.step == "container-build":
        if not arguments.platform_tag:
            cli.error("container-build requires --platform-tag")
        container_build(arguments.platform_tag)
    elif arguments.step == "container-install":
        if not arguments.platform_tag:
            cli.error("container-install requires --platform-tag")
        container_install(arguments.platform_tag)
    elif arguments.step == "matrix":
        for key, value in matrix_output().items():
            print(f"{key}={value}")


if __name__ == "__main__":
    main()
