# Native MathML for Python

MathML v3 and v4 models, presence-aware typed snapshots and native XML
codecs for Python, bound to the [mml-rs](https://github.com/plurimath/mml-rs)
engine through a PyO3 extension. Python 3.10+.

```python
from mml import parse
with parse('<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>') as model:
    attributes = model.snapshot()
    xml = model.to_xml()
```

Select `version=4` for MathML v4 and `model="Mi"` for a standalone
identifier. `NativeError.details` retains the generated codec error fields
(and `.reason` names the refusal); `runtime_info(version)` returns the
source-model manifest and JSON profile. The model owns its parsed tree until
`close()` or context exit.

## Distribution

The PyPI distribution is **`plurimath-mml`** (the bare name `mml` belongs to
an unrelated project); the import module is `mml`. Platform wheels carry the
compiled extension module `mml._native`; one wheel per platform serves every
Python >= 3.10 through the abi3 stable API. No native discovery, environment
override or `ctypes` loading is involved.

Source builds require Git and a Rust toolchain:

```sh
python -m pip install maturin
python -m maturin build --release --out dist
python -m pip install dist/plurimath_mml-*.whl
```

or `python -m maturin develop` to build and install into the active
environment. `native/Cargo.toml` pins the mml-rs engine revision the wheel
ships, with the `python-extension` feature; `native/Cargo.lock` records the
exact dependency set.

The snapshot profile is `mml-typed-model-snapshot-v1`. It retains native
present empty values and nulls, omits absent fields, and includes
`__lml_content` ordering tokens. Numeric scalar fields use
`portable-exact-json-v1` strings. Ruby getter defaults and ordinary JSON
behavior have independent source-oracle receipts.

## Source compatibility observations

Ruby stores the integer input 9007199254740993 as 9007199254740992 in the
probed Mglyph field. The native candidate retains the exact input value.
An empty Ruby Mi getter returns a value collection containing an empty string.
The native candidate records absent text content as absent.
Ruby null/default getters and native field presence are recorded separately.
These cases remain explicit compatibility differences in the qualification
receipt.

## Provenance and notices

`ci/native-source.json` pins the public mml-rs engine revision and the
lutaml-rs revision it builds on; `build_native.py` verifies `native/Cargo.toml`
and `native/Cargo.lock` against that pin, resolves the Cargo dependency set,
and records the wheel's provenance in `src/mml/provenance.json` and the
resolved build-source notices in `src/mml/runtime-licenses/manifest.json`.
The model-source notices stay under `src/mml/licenses/`. `python
build_native.py --check` refuses when the committed files differ from a fresh
resolution. The wheel retains all of these under `mml/`.

## Verification

`ci.yml` builds the wheel on Linux, macOS and Windows, verifies the pins,
provenance, notices and wheel contents, then installs the built wheel in
fresh environments across the Python matrix and runs the installed tests; it
also replays the pinned plurimath-testsuite mathml generation 3 against the
installed wheel. `wheels.yml` builds the 14-platform release wheel matrix with
maturin-action and smokes each installable platform. Publishing to PyPI is the
separate, owner-gated `publish.yml` (trusted publishing).
