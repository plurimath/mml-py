#!/usr/bin/env bash
# Run a scripts/ci.py step inside a pinned build/smoke container.
#
# pypa manylinux/musllinux images keep their Pythons under /opt/python and
# leave MML_CONTAINER_PYTHON naming the one to use (target-arch under qemu for
# the cross cells). rust-cross build images leave it empty: their /opt/python
# is the foreign-arch interpreter, and the host python3 drives the pure-Python
# build scripts.
set -euo pipefail
if [ -n "${MML_CONTAINER_PYTHON:-}" ]; then
  export PATH="/opt/python/${MML_CONTAINER_PYTHON}/bin:${PATH}"
fi
cd "$(dirname "$0")/.."
exec python3 scripts/ci.py "$@"
