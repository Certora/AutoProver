#!/bin/bash
# refresh_rag.sh — rebuild the built-in RAG corpora from the published docs, end to end.
#
#   1. (re)generate the docs HTML   -> gen_docs.sh
#   2. rebuild the corpus files     -> populate_rag.sh, populate_extended_rag.sh,
#                                      populate_foundry_rag.sh, populate_cvlr_rag.sh
#
# The corpora are committed in composer/rag/corpora/ and ship in the package, so a refresh ends in
# a commit of the rebuilt files. Each corpus adds its full size to the git history whenever it
# changes, so refresh when the docs have changed. Each rebuild writes a scratch file and swaps it
# in only when it finishes.
set -euo pipefail

script_dir="$(realpath "$(dirname "$0")")"

do_gen=1        # 0 with --skip-gen-docs to reuse existing scripts/prover-docs/*.html

usage() {
    cat <<'EOF'
Usage: scripts/refresh_rag.sh [options]

Regenerate the documentation and rebuild the built-in RAG corpora in composer/rag/corpora/:
cvl.sqlite, extended.sqlite, foundry.sqlite, cvlr.sqlite and cvlr_api.sqlite.

Options:
  --skip-gen-docs   Skip the gen_docs.sh step and rebuild from the HTML already
                    present in scripts/prover-docs/. Use when the docs are fresh.
  -h, --help        Show this help.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-gen-docs) do_gen=0 ;;
        -h|--help)       usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; echo >&2; usage >&2; exit 1 ;;
    esac
    shift
done

if [[ $do_gen -eq 1 ]]; then
    echo "==> Regenerating documentation HTML (gen_docs.sh) ..."
    bash "$script_dir/gen_docs.sh"
fi

echo "==> Rebuilding the CVL corpus (populate_rag.sh) ..."
bash "$script_dir/populate_rag.sh"

echo "==> Rebuilding the extended corpus (populate_extended_rag.sh) ..."
bash "$script_dir/populate_extended_rag.sh"

echo "==> Rebuilding the Foundry cheatcode corpus (populate_foundry_rag.sh) ..."
bash "$script_dir/populate_foundry_rag.sh"

echo "==> Rebuilding the CVLR manual and API corpora (populate_cvlr_rag.sh) ..."
bash "$script_dir/populate_cvlr_rag.sh"

echo
echo "✅ RAG refresh complete. Commit the rebuilt files in composer/rag/corpora/."
