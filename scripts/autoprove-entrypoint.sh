#!/usr/bin/env bash
# Entrypoint for the autoprove container.
#
# Responsibilities:
#   1. Patch /etc/passwd for the host UID compose is running us as, so
#      libraries that call pwd.getpwuid() (torch via getpass.getuser(), etc.)
#      don't crash.
#   2. `setup-db` subcommand — applies the schema (checkpoints, store, memory)
#      to a postgres that was not initialized from init-db.sql. The compose
#      postgres applies it on first boot, so it needs no setup-db. The RAG
#      corpora are not in postgres: they ship in the installed package, and
#      every entry point opens them by default.
#   3. For console-foundry / tui-foundry, enable the hardened forge's guards.
#   4. For console-solana / tui-solana and console-soroban / tui-soroban, refuse
#      to start when this container was not given what a confined cargo build
#      needs — both are things only the operator can fix, and both otherwise
#      surface much later.

set -euo pipefail

: "${ANTHROPIC_API_KEY:?ANTHROPIC_API_KEY must be set in the container env}"
: "${AUTOPROVE_HOME:?AUTOPROVE_HOME not set (image misconfigured)}"

# Synthetic passwd/group entry for the host UID compose runs us as.
_uid=$(id -u)
_gid=$(id -g)
if ! getent passwd "$_uid" >/dev/null 2>&1; then
  echo "autoprove:x:${_uid}:${_gid}:autoprove:${HOME}:/bin/bash" >> /etc/passwd
fi
if ! getent group "$_gid" >/dev/null 2>&1; then
  echo "autoprove:x:${_gid}:" >> /etc/group
fi
export USER=autoprove LOGNAME=autoprove

if [[ "${1:-}" == "setup-db" ]]; then
  shift
  PGHOST="${CERTORA_AI_COMPOSER_PGHOST:-postgres}"
  PGPORT="${CERTORA_AI_COMPOSER_PGPORT:-5432}"
  export PGPASSWORD=postgres_admin_password
  # Always applied: init-db.sql is safe to run again, and re-running it creates what a cluster
  # provisioned by an older init-db.sql is missing.
  #
  # composer ships init-db.sql as package-data of composer.scripts, so it's at
  # site-packages/composer/scripts/init-db.sql in this image. It contains psql
  # \c meta-commands and must go through psql.
  init_sql=$(python -c "import importlib.resources; print(importlib.resources.files('composer.scripts').joinpath('init-db.sql'))")
  echo "[autoprove] applying schema from ${init_sql} ..."
  psql -h "$PGHOST" -p "$PGPORT" -U postgres -d postgres \
      -v ON_ERROR_STOP=1 -f "$init_sql"
  echo "[autoprove] setup-db done."
  exit 0
fi

case "${1:-}" in
  console-solana|tui-solana|console-soroban|tui-soroban)
    # Each chain's front ends live in its own image (scripts/Dockerfile.solana,
    # scripts/Dockerfile.soroban), which carries the Rust toolchain and is run with the sandbox
    # overlay. Each check below is something only the operator can fix, and each otherwise surfaces
    # much later: the missing launcher as a fail-closed provider error several services in, the
    # missing toolchain as a compile failure mid-run.
    case "$1" in
      *solana) chain=solana chain_name=Solana ;;
      *) chain=soroban chain_name=Soroban ;;
    esac
    if [[ "${COMPOSER_SANDBOX_PROVIDER:-launcher}" != "none" && ! -x "${RUN_CONFINED_BIN:-}" ]]; then
      echo "[autoprove] $1 confines its builds, and no run-confined launcher is mounted." >&2
      echo "[autoprove] Add the sandbox overlay to the compose invocation:" >&2
      echo "[autoprove]   docker compose -f scripts/docker-compose.yml \\" >&2
      echo "[autoprove]       -f scripts/docker-compose.sandbox.yml \\" >&2
      echo "[autoprove]       -f scripts/docker-compose.$chain.yml \\" >&2
      echo "[autoprove]       --profile $chain --profile sandbox run --rm \\" >&2
      echo "[autoprove]       autoprove-$chain $1 ..." >&2
      echo "[autoprove] Or set COMPOSER_SANDBOX_PROVIDER=none to build this project unconfined —" >&2
      echo "[autoprove] development only: the results are not production results." >&2
      exit 2
    fi
    # A confined build has no network, so a missing toolchain cannot be repaired at run time.
    if ! command -v cargo >/dev/null 2>&1; then
      echo "[autoprove] $1 needs a Rust toolchain, which this image does not carry." >&2
      echo "[autoprove] This is the base AutoProver image; $1 runs in the $chain_name one." >&2
      echo "[autoprove] Add -f scripts/docker-compose.$chain.yml and run autoprove-$chain." >&2
      exit 2
    fi
    exec "$@"
    ;;
  console-foundry|tui-foundry)
    # Foundry mode runs the project's own `forge test`, which can use the `ffi`
    # cheatcode and external cheatcodes. Enable the hardened fork's guards so
    # untrusted project tests can't shell out via FFI or reach external
    # cheatcodes. These guards only affect test/script execution; the autoprove
    # path calls forge only for `forge remappings` (a static config query that
    # runs no cheatcodes/FFI), so it needs no guard either way.
    export FOUNDRY_DISABLE_EXTERNAL_CHEATCODES=true FOUNDRY_FFI=false
    exec "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
