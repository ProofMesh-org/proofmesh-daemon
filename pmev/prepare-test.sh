#!/usr/bin/env bash
# Never reuse an operator's configuration.
set -euo pipefail
umask 022  # Public test artifacts must be readable by the non-root container user.
here=$(cd "$(dirname "$0")" && pwd)
src=${PMEV_SOURCE:?set PMEV_SOURCE}
work=${1:?usage: prepare-test.sh ABSOLUTE_NEW_DIRECTORY}
revision=$(python3 -B "$here/pin.py")
if [[ ${PMEV_REVISION-$revision} != "$revision" ]]; then
    echo "PMEV_REVISION disagrees with pmev/edge.sha" >&2
    exit 1
fi
mkdir "$work"
git -C "$src" archive --format=tar "$revision" | tar -xC "$work"
cd "$work"
mkdir fixture lean crates/pmev-server/examples
cp "$here/fixture.rs" crates/pmev-server/examples/
file=lean-4.36.0-linux.tar.zst
curl -fsSL --retry 3 "https://github.com/leanprover/lean4/releases/download/v4.36.0/$file" -o "$file"
echo "2b7ab1ed8b92d2e6abfaf41344823b510064dbc9c0260cac73eb496ab2dea6eb  $file" | sha256sum -c -
tar --zstd -xf "$file" -C lean --strip-components=1
export PATH="$PWD/lean/bin:$PATH"
(cd tools/kproof-export && lake build)
echo 'theorem tiny : 1 + 1 = 2 := by rfl' > Tiny.lean
lean -o Tiny.olean Tiny.lean
export PMEV_TEST_LEAN="$PWD/lean"
export PMEV_REPLAY="$PWD/tools/kproof-export/.lake/build/bin/kproof-replay"
export PMEV_KPROOF_EXPORT="$PWD/tools/kproof-export/.lake/build/bin/kproof-export"
CARGO_PROFILE_DEV_DEBUG=0 cargo run --locked -p pmev-server --example fixture
"$PMEV_KPROOF_EXPORT" Tiny Tiny.olean fixture/Tiny.kproof
