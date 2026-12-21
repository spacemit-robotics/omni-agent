#!/bin/sh
# The Robotics SDK sets PREFIX. A standalone build writes to dist/.
set -eu
cd "$(dirname "$0")"
if [ "${1:-}" = deb ]; then
    # Keep dpkg-buildpackage's working files out of the SDK component tree.
    scratch=$(mktemp -d)
    trap 'rm -rf "$scratch"' EXIT
    mkdir -p "$scratch/src"
    tar --exclude=__pycache__ --exclude=.pybuild --exclude=debian/.debhelper \
        --exclude=debian/spacemit-omni-agent -cf "$scratch/src.tar" \
        LICENSE NOTICE README.md pyproject.toml contracts debian deploy examples plugins robot_brain
    tar -xf "$scratch/src.tar" -C "$scratch/src"
    (cd "$scratch/src" && dpkg-buildpackage -us -uc -b)
    mkdir -p dist
    cp "$scratch"/spacemit-omni-agent_*_all.deb dist/
    exit 0
fi
out="${PREFIX:+$PREFIX/share/omni-agent/wheels}"
out="${out:-$PWD/dist}"
mkdir -p "$out"
if [ -n "${PREFIX:-}" ] && python3 -c "import hatchling" 2>/dev/null; then
    exec python3 -m build --no-isolation --wheel --outdir "$out" .
fi
if command -v uv >/dev/null 2>&1; then
    exec uv build --wheel --out-dir "$out" .
fi
exec python3 -m build --wheel --outdir "$out" .
