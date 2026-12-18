#!/bin/bash
# Rebuild the two CVLR corpora in composer/rag/corpora/.
#
#   cvlr.sqlite      the Solana manual (solana.html, from gen_docs.sh). Prose and methodology,
#                    hand-written, allowed to lag the crates.
#   cvlr_api.sqlite  the CVLR API (cvlr_api_kb), generated here by composer.scripts.cvlr_api_docs
#                    from rustdoc over the releases composer/spec/cvlr/reference.py pins.
#
# Each manifest declares its own knowledge_base, and rag_import routes by that tag. Each corpus
# file is rebuilt from scratch and replaces the old one only once its build finishes. The corpora
# are committed, so a rebuild ends in a commit of the rebuilt files. Any source can be missing and
# the others are still rebuilt; all missing is an error.
#
# Manifest resolution, in order:
#   1. paths given before `--`, which skip generation
#   2. the generated cvlr_api_kb manifest
#
# --crate-source PATH (repeatable) generates cvlr_api_kb from a local CVLR checkout instead of the
# published crates, which is how documentation gets read before it is released. The pin still says
# which crates the corpus holds; the checkout only says what is in them. The entries are identical
# to the ones the same crates produce once published -- a corpus like this is built to be tried,
# so only the manifest's source line records that a checkout was read.
#
# Args after `--` go to rag_import:
#   ./populate_cvlr_rag.sh -- --print                          # dry run
#   ./populate_cvlr_rag.sh --crate-source ~/src/cvlr --crate-source ~/src/cvlr-solana
set -euo pipefail

script_dir="$(realpath "$(dirname "$0")")"
parent="$(realpath "$script_dir/..")"
docs_dir="$script_dir/prover-docs"

# A missing manual is not fatal: the API corpus can still be rebuilt without it. A manual that
# fails to build is, and ingest_manual returns ragbuild's status for it.
manual_missing=100
ingest_manual() {
    if [[ ! -f "$docs_dir/solana.html" ]]; then
        echo "No $docs_dir/solana.html -- run ./gen_docs.sh. Skipping the manual." >&2
        return $manual_missing
    fi
    # PROVENANCE names the docs revision, which is the only record of what this HTML is.
    [[ -f "$docs_dir/PROVENANCE" ]] && cat "$docs_dir/PROVENANCE" >&2
    (cd "$parent"; uv run --isolated --group ragbuild \
        python -m composer.scripts.ragbuild --corpus cvlr "$docs_dir/solana.html")
}

# The API corpus is built here rather than found: it needs cargo and a nightly toolchain and
# nothing else, which is the whole reason it moved into this repo.
build_api_docs() {
    local out="$1"
    if ! (cd "$parent"; uv run --isolated --group ragbuild python -m composer.scripts.cvlr_api_docs \
            --chain solana --output "$out" "${crate_sources[@]+"${crate_sources[@]}"}"); then
        echo "Could not generate the CVLR API corpus; continuing with whatever else is available." >&2
        echo "  It needs the pinned nightly (PINNED_NIGHTLY in composer/scripts/cvlr_api_docs.py) and a warm cargo registry." >&2
        return 1
    fi
}

manifests=()
forward=()
crate_sources=()
seen_ddash=0
want_source=0
for arg in "$@"; do
    if [[ $seen_ddash -eq 1 ]]; then
        forward+=("$arg")
    elif [[ $want_source -eq 1 ]]; then
        # Every command below runs from the repo root, so a relative path is resolved here.
        crate_sources+=(--crate-source "$(realpath "$arg")")
        want_source=0
    elif [[ "$arg" == "--" ]]; then
        seen_ddash=1
    elif [[ "$arg" == "--crate-source" ]]; then
        want_source=1
    elif [[ "$arg" == --crate-source=* ]]; then
        crate_sources+=(--crate-source "$(realpath "${arg#*=}")")
    else
        manifests+=("$(realpath "$arg")")
    fi
done
if [[ $want_source -eq 1 ]]; then
    echo "Error: --crate-source needs a path." >&2
    exit 2
fi

# A dry run (-- --print) reaches only rag_import, which writes nothing. Rebuilding the manual would
# replace its corpus file, so a dry run skips it.
dry_run=0
for arg in "${forward[@]+"${forward[@]}"}"; do
    [[ "$arg" == "--print" ]] && dry_run=1
done

# An explicit manifest list skips generation entirely, so a checkout passed with one would be
# silently ignored -- and "it ingested the published API" is indistinguishable from success.
if [[ ${#crate_sources[@]} -gt 0 && ${#manifests[@]} -gt 0 ]]; then
    echo "Error: --crate-source generates a manifest, so it cannot be combined with manifest" >&2
    echo "paths, which skip generation. Pass one or the other." >&2
    exit 2
fi

# Unmatched globs must vanish rather than being passed through as literal patterns.
shopt -s nullglob

# Generated first so it joins the same rag_import call as everything else; an explicit manifest
# list on the command line means the caller is driving, so nothing is generated.
if [[ ${#manifests[@]} -eq 0 ]]; then
    generated="$(mktemp -t cvlr_api_kb.XXXXXX.rag.json)"
    trap 'rm -f "$generated"' EXIT
    if build_api_docs "$generated"; then
        manifests+=("$generated")
    elif [[ ${#crate_sources[@]} -gt 0 ]]; then
        # The caller asked for a corpus of that checkout; the manual alone is not what they asked for.
        echo "Error: the CVLR API corpus could not be generated from the --crate-source checkout." >&2
        exit 1
    fi
fi

if [[ ${#manifests[@]} -eq 0 ]]; then
    if [[ $dry_run -eq 1 ]]; then
        echo "Dry run, and the API corpus could not be generated: nothing to print." >&2
        exit 1
    fi
    status=0
    ingest_manual || status=$?
    if [[ $status -eq 0 ]]; then
        echo "The API corpus could not be generated; rebuilt the manual alone." >&2
        exit 0
    elif [[ $status -ne $manual_missing ]]; then
        echo "Error: the API corpus could not be generated, and the manual failed to build (exit $status)." >&2
        exit "$status"
    fi
    cat >&2 <<'MSG'
Error: nothing to ingest -- the API corpus could not be generated and there is no local manual.

  cvlr_api.sqlite  needs the pinned nightly and a warm cargo registry; see the error above.
  cvlr.sqlite      needs ./gen_docs.sh for the manual.

Pass manifest paths explicitly to skip generation.
MSG
    exit 1
fi

manual_status=0
if [[ $dry_run -eq 1 ]]; then
    echo "Dry run: the manual is not rebuilt." >&2
else
    ingest_manual || manual_status=$?
    [[ $manual_status -eq $manual_missing ]] && manual_status=0
fi

# No --output: each manifest carries its own knowledge_base, and rag_import builds the corpus that
# tag resolves to.
echo "Ingesting ${#manifests[@]} manifest(s) ..." >&2
(cd "$parent"; uv run --isolated --group ragbuild \
    python -m composer.scripts.rag_import "${manifests[@]}" "${forward[@]+"${forward[@]}"}")

# The API corpus is still rebuilt when the manual fails, and the failure is still the exit status.
if [[ $manual_status -ne 0 ]]; then
    echo "Error: the manual failed to build (exit $manual_status); the other corpora were rebuilt." >&2
    exit "$manual_status"
fi
