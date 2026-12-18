#!/bin/bash
set -euo pipefail

host_dir="$(realpath "$(dirname "$0")")/prover-docs"
mkdir -p "$host_dir"
doc_dir="$(mktemp -d)"
venv_dir="$(mktemp -d)"
build_dir="$(mktemp -d)"

cleanup() {
    [[ $(type -t deactivate) == function ]] && deactivate
    rm -rf "$doc_dir" "$venv_dir" "$build_dir"
}
trap cleanup EXIT

git clone --depth 1 git@github.com:Certora/Documentation.git "$doc_dir"

# Record which revision these manuals were built from. The clone is a temp dir that this script
# deletes, so without this the built HTML has no traceable origin — and a corpus derived from it
# could not say which docs it is reporting. populate_cvlr_rag.sh prints it when it ingests the
# Solana manual.
printf 'Certora/Documentation %s (%s)\n' \
    "$(git -C "$doc_dir" rev-parse HEAD)" \
    "$(git -C "$doc_dir" log -1 --format=%cI)" \
    > "$host_dir/PROVENANCE"

python3 -m venv "$venv_dir"
source "$venv_dir/bin/activate"
pip install -r "$doc_dir/requirements.txt"

for target in "$doc_dir"/docs/{cvl,solana,prover,user-guide}/ ; do
    cp "$doc_dir/conf.py" "$target"
    cd "$target"
    sphinx-build -M singlehtml . tmp
    cp tmp/singlehtml/index.html "$build_dir/$(basename "$target").html"
done

# The revision every HTML file above was built from. The clone is deleted on exit, so this is the
# HTML's only record of its origin; populate_cvlr_rag.sh prints it when it ingests the Solana
# manual. Everything is built aside and moved in only once every target has built, so a failed
# build leaves the previous HTML under the previous stamp.
printf 'Certora/Documentation %s (%s)\n' \
    "$(git -C "$doc_dir" rev-parse HEAD)" \
    "$(git -C "$doc_dir" log -1 --format=%cI)" \
    > "$build_dir/PROVENANCE"
mv "$build_dir"/*.html "$host_dir/"
mv "$build_dir/PROVENANCE" "$host_dir/PROVENANCE"
