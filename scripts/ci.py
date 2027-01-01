"""Repository-native CI: pinned PyO3 extension build, wheel, fresh install, installed tests.

Configuration lives in ci/native-source.json. The extension module `mml._native`
is compiled by maturin from native/Cargo.toml, which pins the public mml-rs
engine revision; build_native.py verifies the pins against ci/native-source.json
and the committed provenance and runtime notices.

Steps:
  verify              check the pins, the committed provenance and the notices
  build-wheel         maturin build --locked --release, then the wheel checks
  install-wheel       build-wheel, then install that wheel into a fresh .ci-venv
  install-built-wheel install the already-built dist/*.whl into a fresh .ci-venv
  test-installed      run the repository tests against the installed wheel
"""
from __future__ import annotations
import argparse, hashlib, importlib.util, json, os, shutil, subprocess, sys, tempfile, time, venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "ci/native-source.json").read_text(encoding="utf-8"))
PACKAGE = CONFIG["package"]
DISTRIBUTION = CONFIG["distribution"]
NATIVE = CONFIG.get("native")
EVIDENCE = ROOT / ".ci-evidence"
MATURIN = "maturin>=1.7,<2"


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
                            encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=timeout)
    output = result.stdout or ""
    (EVIDENCE / f"{label}.log").write_text(output, encoding="utf-8")
    (EVIDENCE / f"{label}.json").write_text(json.dumps({
        "command": [str(c) for c in command], "exit_code": result.returncode,
        "seconds": round(time.monotonic() - start, 3)}, indent=2) + "\n", encoding="utf-8")
    if result.returncode:
        print(output[-6000:])
        raise SystemExit(f"{label} exited {result.returncode}; full output in .ci-evidence")
    return output


def build_python():
    """The isolated build environment that carries maturin."""
    env_dir = ROOT / ".ci-build-venv"
    python = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.exists():
        venv.EnvBuilder(with_pip=True, clear=True).create(env_dir)
    try:
        subprocess.run([python, "-c", "import maturin"], capture_output=True, check=True)
    except subprocess.CalledProcessError:
        run([python, "-m", "pip", "install", "--quiet", MATURIN], "build-env")
    return python


def verify():
    """The native pins agree with the manifest, the lock, and the committed provenance."""
    pins = native_builder.verify_pins(ROOT)
    provenance = json.loads((ROOT / "src" / PACKAGE / "provenance.json").read_bytes())
    if provenance.get("engine_source", {}).get("revision") != pins["revision"]:
        raise SystemExit("Committed provenance engine revision differs from the pin")
    if provenance.get("framework", {}).get("revision") != pins["framework"]["revision"]:
        raise SystemExit("Committed provenance framework revision differs from the pin")
    if provenance.get("cargo_lock_sha256") != pins["cargo_lock_sha256"]:
        raise SystemExit("Committed provenance Cargo.lock differs from the pin")
    if provenance.get("distribution") != DISTRIBUTION or provenance.get("extension") != "mml._native":
        raise SystemExit("Committed provenance names a different distribution or extension")
    return pins


def build_wheel(dist, run_provenance_check=True):
    dist = Path(dist)
    dist.mkdir(parents=True, exist_ok=True)
    verify()
    py = build_python()
    env = dict(os.environ)
    run([py, "-m", "maturin", "build", "--locked", "--release", "--out", dist], "wheel", env=env)
    if run_provenance_check:
        # The build has resolved every locked Cargo source; regenerate the
        # notices and provenance and refuse when the committed files differ.
        run([sys.executable, ROOT / "build_native.py", "--check"], "provenance-check", env=env)
    subprocess.run([sys.executable, str(ROOT / "scripts/wheel_tags.py"), str(dist)],
                   cwd=ROOT, check=True)


def environment():
    return ROOT / ".ci-venv"


def install_built_wheel():
    dist = ROOT / "dist"
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"expected one wheel in {dist}, found {[w.name for w in wheels]}")
    if environment().exists():
        shutil.rmtree(environment())
    venv.EnvBuilder(with_pip=True, clear=True).create(environment())
    python = environment() / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    extra = json.loads(os.environ.get("CI_EXTRA_WHEELS", "[]"))
    run([python, "-m", "pip", "install", "--no-index", *extra, wheels[0]], "install")
    (EVIDENCE / "wheel.json").write_text(json.dumps({
        "wheel": wheels[0].name, "sha256": digest(wheels[0])}, indent=2) + "\n")


def install_wheel():
    dist = ROOT / "dist"
    if dist.exists():
        shutil.rmtree(dist)
    build_wheel(dist)
    install_built_wheel()


def test_installed():
    blocked = {"PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
               "DYLD_FALLBACK_LIBRARY_PATH", "RUST_MIN_STACK"}
    clean = {key: value for key, value in os.environ.items()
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
        names = [Path(t).stem for t in CONFIG["tests"]]
        run([python, "-m", "unittest", "-v", *names], "test-installed", cwd=tests, env=clean)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("step", choices=("verify", "build-wheel", "install-wheel",
                                      "install-built-wheel", "test-installed"))
    step = cli.parse_args().step
    if step == "verify":
        verify()
    elif step == "build-wheel":
        build_wheel(ROOT / "dist")
    elif step == "install-wheel":
        install_wheel()
    elif step == "install-built-wheel":
        install_built_wheel()
    elif step == "test-installed":
        test_installed()


if __name__ == "__main__":
    main()
