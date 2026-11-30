#!/usr/bin/env python3
"""
soroban_modernize.py -- bring an old Soroban (Stellar) contract project up to
date so that it builds with a recent Rust toolchain, the `wasm32v1-none`
target, and (optionally) a recent soroban-sdk.

Why this is needed
------------------
* Rust >= 1.82 enables `reference-types` / `multi-value` for
  `wasm32-unknown-unknown`, which the Soroban VM rejects.  The supported
  target is now `wasm32v1-none` (Rust >= 1.84), which ships only `core` and
  `alloc` -- no `std`.  Anything in the contract's dependency graph that
  pulls in `std` (a crate without `#![no_std]`, a dependency with a default
  `std` feature, soroban-sdk's `testutils` enabled in normal deps, ...)
  now fails with "can't find crate for `std`".
* soroban-sdk >= 22 refuses to build for wasm32-unknown-unknown with a new
  rustc, and several APIs were renamed/deprecated between 20 and today.
* Old Cargo.lock files pin crates that no longer compile with new rustc
  (e.g. ethnum 1.5.2, old proc-macro2).

What it does (each step can be disabled, see --help)
---------------------------------------------------
 1. manifests: bump soroban-sdk & friends; move `testutils` out of normal
    dependencies of contract crates; make sure dev-dependencies have it.
 2. toolchain: rust-toolchain(.toml), .cargo/config.toml,
    Makefiles / scripts / CI workflows / docs / `contractimport!` paths:
    wasm32-unknown-unknown -> wasm32v1-none, `soroban contract` ->
    `stellar contract`, soroban-cli -> stellar-cli.
 3. sources: `#![no_std]` for contract crates that lack it; mechanical API
    rewrites for deprecated/changed SDK APIs (register_contract,
    register_stellar_asset_contract, budget(), TokenInterface::transfer
    taking MuxedAddress, ...).
 4. Cargo.lock: minimal re-resolution (`cargo update --workspace`); any
    locked crate that no longer compiles with the new rustc is then updated
    individually.  Third-party crates that depend on an older soroban-sdk
    are bumped to a release compatible with the target SDK when one exists.
 5. build loop: build every contract crate for wasm32v1-none, and fix
    "can't find crate for `std`" by disabling default features on the
    direct dependency responsible; then compile (and optionally run) tests.

Needs Python >= 3.9 (standard library only); `cargo`/`rustup` (and ideally
stellar-cli) are needed for steps 4-5.  Run it on a clean git checkout and
review the diff.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:  # Python >= 3.11
    import tomllib  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None


def _mini_toml(text: str) -> dict:
    """Tiny TOML subset reader (tables, arrays of tables, strings, bools, numbers, arrays of
    strings) -- enough for Cargo.toml/Cargo.lock on Pythons without tomllib."""
    root: dict = {}
    cur = root
    lines = text.splitlines()
    i = 0

    def value(v: str):
        v = v.strip()
        if v.startswith('"'):
            m = re.match(r'"((?:[^"\\]|\\.)*)"', v)
            return m.group(1) if m else v.strip('"')
        if v.startswith("'"):
            return v[1:].split("'", 1)[0]
        if v.startswith("["):
            return re.findall(r'"((?:[^"\\]|\\.)*)"', v)
        if v.startswith("{"):
            return {k: value(x) for k, x in re.findall(r'([\w-]+)\s*=\s*("[^"]*"|\[[^\]]*\]|[^,}]+)', v)}
        if v in ("true", "false"):
            return v == "true"
        return v

    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^\[\[\s*([^\]]+?)\s*\]\]", line)
        if m:
            d = root
            keys = [k.strip().strip('"') for k in m.group(1).split(".")]
            for k in keys[:-1]:
                d = d.setdefault(k, {})
            cur = {}
            d.setdefault(keys[-1], []).append(cur)
            continue
        m = re.match(r"^\[\s*([^\]]+?)\s*\]", line)
        if m:
            cur = root
            for k in re.findall(r"'[^']*'|\"[^\"]*\"|[^.]+", m.group(1)):
                cur = cur.setdefault(k.strip().strip("'\""), {})
            continue
        m = re.match(r"^([\w\-\"]+)\s*=\s*(.*)$", line)
        if m:
            v = m.group(2)
            if v.strip().startswith("[") and v.count("[") > v.count("]"):
                while i < len(lines) and v.count("[") > v.count("]"):
                    v += " " + lines[i].split("#")[0]
                    i += 1
            cur[m.group(1).strip('"')] = value(v)
    return root


def join_multiline_inline_tables(text: str) -> str:
    """Cargo accepts inline tables spread over several lines (TOML 1.1); fold them onto one line
    so that both tomllib and the line-based editing here can handle them."""
    out, buf, depth = [], None, 0
    for line in text.splitlines(keepends=True):
        code = re.sub(r"#.*$", "", re.sub(r'"(?:[^"\\]|\\.)*"', '""', line))
        if buf is None:
            d = code.count("{") - code.count("}")
            if d > 0 and re.match(r"^\s*[\w\-\".]+\s*=", line):
                buf, depth = line.rstrip("\n"), d
                continue
            out.append(line)
        else:
            depth += code.count("{") - code.count("}")
            buf += " " + line.split("#")[0].strip() if line.strip() else ""
            if depth <= 0:
                buf = re.sub(r",\s*([\]}])", r" \1", buf)
                buf = re.sub(r"\[\s+", "[", buf)
                buf = re.sub(r"\s+\]", "]", buf)
                out.append(buf + "\n")
                buf = None
    if buf is not None:
        out.append(buf + "\n")
    return "".join(out)


def toml_loads(text: str) -> dict:
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except Exception:  # noqa: BLE001
            return tomllib.loads(join_multiline_inline_tables(text))
    return _mini_toml(join_multiline_inline_tables(text))


NEW_TARGET = "wasm32v1-none"
OLD_TARGET = "wasm32-unknown-unknown"
MIN_RUST_FOR_V1_NONE = (1, 84, 0)

# Crates released in lock-step with soroban-sdk (same version number).
SDK_FAMILY = [
    "soroban-sdk",
    "soroban-token-sdk",
    "soroban-sdk-macros",
    "soroban-spec",
    "soroban-spec-rust",
    "soroban-ledger-snapshot",
]
SKIP_DIRS = {"target", ".git", "node_modules", ".venv", "venv", "vendor", ".cargo-home"}
TEXT_GLOBS = [
    "Makefile", "makefile", "*.mk", "justfile", "Justfile", "*.sh", "*.bash",
    "*.yml", "*.yaml", "*.md", "*.toml", "Dockerfile", "*.dockerfile", "*.json",
]

# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------


class Log:
    verbose = False

    @staticmethod
    def step(msg):
        print(f"\n\033[1m==> {msg}\033[0m", flush=True)

    @staticmethod
    def info(msg):
        print(f"    {msg}", flush=True)

    @staticmethod
    def warn(msg):
        print(f"    \033[33mwarning:\033[0m {msg}", flush=True)

    @staticmethod
    def debug(msg):
        if Log.verbose:
            print(f"    [debug] {msg}", flush=True)


@dataclass
class Report:
    changes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    todo: list[str] = field(default_factory=list)

    def change(self, msg):
        self.changes.append(msg)
        Log.info(msg)

    def warn(self, msg):
        self.warnings.append(msg)
        Log.warn(msg)


def parse_version(v: str):
    m = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?", v)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0), m.group(4) or "")


def vkey(v):
    """Sort key: pre-releases sort before the release."""
    p = parse_version(v) if isinstance(v, str) else v
    return (p[0], p[1], p[2], 0 if p[3] else 1, p[3])


def req_matches(req: str, version: str) -> bool:
    """Minimal Cargo semver requirement matcher."""
    ver = parse_version(version)
    if ver is None:
        return False
    for part in req.split(","):
        part = part.strip()
        if not part or part == "*":
            continue
        m = re.match(r"^(\^|~|=|>=|<=|>|<)?\s*(.+)$", part)
        op, rv = m.group(1) or "^", m.group(2)
        if "*" in rv or rv.endswith(".x"):
            nums = [x for x in re.split(r"\.", rv) if x not in ("*", "x")]
            r = tuple(int(x) for x in nums)
            if ver[: len(r)] != r:
                return False
            continue
        r = parse_version(rv)
        ncomp = len(rv.split("-")[0].split("."))
        if r is None:
            return False
        # pre-release versions only match requirements that mention a pre-release
        if ver[3] and not (r[3] and ver[:3] == r[:3]):
            return False
        vk, rk = vkey(ver), vkey(r)
        if op == "=":
            if ver[:ncomp] != r[:ncomp] or (r[3] and ver[3] != r[3]):
                return False
        elif op == ">=":
            if vk < rk:
                return False
        elif op == ">":
            if vk <= rk:
                return False
        elif op == "<=":
            if vk > rk:
                return False
        elif op == "<":
            if vk >= rk:
                return False
        elif op == "~":
            if vk < rk:
                return False
            upper = (r[0] + 1, 0, 0) if ncomp == 1 else (r[0], r[1] + 1, 0)
            if ver[:3] >= upper:
                return False
        else:  # caret
            if vk < rk:
                return False
            if r[0] > 0 or ncomp == 1:
                upper = (r[0] + 1, 0, 0)
            elif r[1] > 0 or ncomp == 2:
                upper = (0, r[1] + 1, 0)
            else:
                upper = (0, 0, r[2] + 1)
            if ver[:3] >= upper:
                return False
    return True


_index_cache: dict[str, list[dict]] = {}


def crate_index(name: str, offline=False) -> list[dict]:
    """Fetch a crate's entries from the crates.io sparse index."""
    if name in _index_cache:
        return _index_cache[name]
    if offline:
        return []
    n = name.lower()
    if len(n) == 1:
        path = f"1/{n}"
    elif len(n) == 2:
        path = f"2/{n}"
    elif len(n) == 3:
        path = f"3/{n[0]}/{n}"
    else:
        path = f"{n[:2]}/{n[2:4]}/{n}"
    url = f"https://index.crates.io/{path}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "soroban-modernize"})
        with urllib.request.urlopen(req, timeout=30) as r:
            entries = [json.loads(line) for line in r.read().decode().splitlines() if line.strip()]
    except Exception as e:  # noqa: BLE001
        Log.warn(f"could not query crates.io index for {name}: {e}")
        entries = []
    _index_cache[name] = entries
    return entries


def latest_stable(name: str, offline=False) -> str | None:
    vs = [e["vers"] for e in crate_index(name, offline) if not e.get("yanked") and "-" not in e["vers"]]
    return max(vs, key=vkey) if vs else None


def run(cmd, cwd, env=None, capture=True, timeout=None):
    Log.debug(f"$ {' '.join(cmd)}  (cwd={cwd})")
    e = os.environ.copy()
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=cwd, env=e, text=True, capture_output=capture, timeout=timeout)


FOREIGN_DIRS: set[Path] = set()  # sub-projects that are not part of the project being processed


def walk_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if ((d not in SKIP_DIRS and not d.startswith(".")) or d in (".github", ".cargo"))
                       and Path(dirpath, d) not in FOREIGN_DIRS]
        for f in filenames:
            yield Path(dirpath) / f


# --------------------------------------------------------------------------
# Edits are staged in memory so --dry-run can show a diff.
# --------------------------------------------------------------------------


class Workspace:
    def __init__(self, root: Path, dry_run: bool):
        self.root = root
        self.dry_run = dry_run
        self.pending: dict[Path, str] = {}
        self.original: dict[Path, str] = {}

    def read(self, p: Path) -> str:
        if p in self.pending:
            return self.pending[p]
        text = p.read_text(encoding="utf-8")
        if p.name == "Cargo.toml":
            text = join_multiline_inline_tables(text)
        return text

    def write(self, p: Path, text: str):
        if p not in self.original:
            self.original[p] = p.read_text(encoding="utf-8") if p.exists() else ""
        self.pending[p] = text

    def flush(self):
        if self.dry_run:
            return
        for p, t in self.pending.items():
            p.write_text(t, encoding="utf-8")

    def diff(self) -> str:
        out = []
        for p, new in sorted(self.pending.items()):
            old = self.original.get(p, "")
            if old == new:
                continue
            rel = p.relative_to(self.root) if p.is_relative_to(self.root) else p
            out.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{rel}", f"b/{rel}"))
        return "".join(out)


# --------------------------------------------------------------------------
# TOML (format-preserving, line based) helpers
# --------------------------------------------------------------------------

HEADER_RE = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")
DEP_TABLE_RE = re.compile(
    r"^(?:workspace\.)?(?:target\.(?:'[^']*'|\"[^\"]*\"|[^.]+)\.)?(dependencies|dev-dependencies|build-dependencies)$"
)


def split_sections(text: str):
    """Yield (header_or_None, start_line, end_line) over the lines of text."""
    lines = text.splitlines(keepends=True)
    sections = []
    cur, start = None, 0
    for i, line in enumerate(lines):
        m = HEADER_RE.match(line)
        if m:
            sections.append((cur, start, i))
            cur, start = m.group(1).replace(" ", ""), i
    sections.append((cur, start, len(lines)))
    return lines, sections


def norm_header(header: str) -> str:
    # Cargo still accepts the old `dev_dependencies` / `build_dependencies` spellings
    return re.sub(r"(^|\.)(dev|build)_dependencies(?=$|\.)", r"\1\2-dependencies", header)


def dep_kind(header: str | None):
    """Return ('dependencies'|'dev-dependencies'|..., dep_name_or_None)."""
    if header is None:
        return None, None
    header = norm_header(header)
    m = DEP_TABLE_RE.match(header)
    if m:
        return (("workspace." if header.startswith("workspace.") else "") + m.group(1)), None
    # [dependencies.foo] style
    for kind in ("dev-dependencies", "build-dependencies", "dependencies"):
        mm = re.match(r"^(?:workspace\.)?(?:target\.(?:'[^']*'|\"[^\"]*\"|[^.]+)\.)?" + kind + r"\.(.+)$", header)
        if mm:
            return (("workspace." if header.startswith("workspace.") else "") + kind), mm.group(1).strip("\"'")
    return None, None


def entry_line_re(name: str):
    return re.compile(r"^(\s*)(" + re.escape(name) + r"|\"" + re.escape(name) + r"\")(\s*=\s*)(.*?)\s*(#.*)?$")


def iter_dep_entries(text: str):
    """Yield dicts describing every dependency entry in a manifest."""
    lines, sections = split_sections(text)
    for header, s, e in sections:
        kind, tbl_name = dep_kind(header)
        if not kind:
            continue
        if tbl_name:  # [dependencies.foo]
            body = "".join(lines[s + 1 : e])
            pkg = re.search(r'^\s*package\s*=\s*"([^"]+)"', body, re.M)
            yield {"kind": kind, "key": tbl_name, "package": pkg.group(1) if pkg else tbl_name,
                   "style": "table", "line": s, "end": e, "header": header}
            continue
        for i in range(s + 1, e):
            m = re.match(r"^\s*([A-Za-z0-9_\-\"]+)\s*=\s*(.*)$", lines[i])
            if not m or lines[i].lstrip().startswith("#"):
                continue
            key = m.group(1).strip('"')
            val = m.group(2)
            pkg = re.search(r'package\s*=\s*"([^"]+)"', val)
            yield {"kind": kind, "key": key, "package": pkg.group(1) if pkg else key,
                   "style": "inline" if val.lstrip().startswith("{") else "string",
                   "line": i, "header": header}


def edit_dep_line(line: str, fn):
    """Apply fn(dict_of_inline_fields_as_text) -> new_inner on an inline dep line."""
    m = re.match(r"^(\s*[A-Za-z0-9_\-\"]+\s*=\s*)(.*?)(\s*#.*)?(\n?)$", line)
    prefix, val, comment, nl = m.group(1), m.group(2), m.group(3) or "", m.group(4)
    val = val.strip()
    if val.startswith('"'):
        inner = f"version = {val}"
    elif val.startswith("{"):
        inner = val[1:-1].strip()
    else:
        return line
    new_inner = fn(inner)
    if new_inner is None:
        return line
    if val.startswith('"') and re.fullmatch(r'version\s*=\s*"[^"]*"', new_inner):
        newval = new_inner.split("=", 1)[1].strip()
    else:
        newval = "{ " + new_inner + " }"
    return f"{prefix}{newval}{comment}{nl}"


def set_inline_field(inner: str, key: str, value: str) -> str:
    pat = re.compile(r"(^|,)\s*" + re.escape(key) + r"\s*=\s*(\"[^\"]*\"|\[[^\]]*\]|true|false|[^,]+)")
    if pat.search(inner):
        return pat.sub(lambda m: f"{m.group(1)}{' ' if m.group(1) else ''}{key} = {value}", inner, count=1)
    return f"{inner}, {key} = {value}" if inner else f"{key} = {value}"


def get_inline_field(inner: str, key: str):
    m = re.search(r"(?:^|,)\s*" + re.escape(key) + r"\s*=\s*(\"[^\"]*\"|\[[^\]]*\]|true|false)", inner)
    return m.group(1) if m else None


def features_list(raw: str | None) -> list[str]:
    return re.findall(r'"([^"]+)"', raw or "")


def fmt_features(feats: list[str]) -> str:
    return "[" + ", ".join(f'"{f}"' for f in feats) + "]"


def new_version_req(old_req: str, new_version: str) -> str:
    old_req = old_req.strip()
    for op in ("=", ">=", "~", "^"):
        if old_req.startswith(op):
            return op + new_version
    return new_version


# --------------------------------------------------------------------------
# project discovery
# --------------------------------------------------------------------------


@dataclass
class Crate:
    name: str
    manifest: Path
    is_contract: bool  # has cdylib crate-type
    lib_rs: Path | None


def find_roots(path: Path) -> list[Path]:
    if (path / "Cargo.toml").exists():
        return [path]
    manifests = sorted(p for p in walk_files(path) if p.name == "Cargo.toml")
    ws_roots = []
    for m in manifests:
        try:
            if "workspace" in toml_loads(m.read_text()):
                ws_roots.append(m.parent)
        except Exception:  # noqa: BLE001
            pass
    roots = []
    for m in manifests:
        d = m.parent
        if d in ws_roots:
            if not any(r != d and d.is_relative_to(r) for r in ws_roots):
                roots.append(d)
        elif not any(d.is_relative_to(r) for r in ws_roots):
            roots.append(d)
    # drop packages nested inside another standalone root's dir only if listed there
    return roots


def cargo_members(root: Path) -> list[Path] | None:
    """Member manifests according to `cargo metadata` (None if cargo is unavailable)."""
    if not shutil.which("cargo"):
        return None
    r = run(["cargo", "metadata", "--no-deps", "--format-version", "1", "--manifest-path", str(root / "Cargo.toml")], root)
    if r.returncode != 0:
        Log.debug(r.stderr)
        return None
    return [Path(p["manifest_path"]).resolve() for p in json.loads(r.stdout)["packages"]]


CONTRACTIMPORT_RE = re.compile(r'contractimport!\s*\(\s*file\s*=\s*"([^"]+)"')


def order_roots(roots: list[Path]) -> list[Path]:
    """Order independent projects so that a project whose tests `contractimport!` another
    project's wasm is processed (and built) after that project."""
    deps: dict[Path, set[Path]] = {r: set() for r in roots}
    for r in roots:
        for f in walk_files(r):
            if f.suffix != ".rs":
                continue
            crate_dir = next((d for d in f.parents if (d / "Cargo.toml").exists()), r)
            for imp in CONTRACTIMPORT_RE.findall(f.read_text(errors="ignore")):
                target = (crate_dir / imp).resolve() if not imp.startswith("/") else Path(imp)
                for o in roots:
                    if o != r and target.is_relative_to(o.resolve()):
                        deps[r].add(o)
        # path dependencies on crates that live in another root
        for m in walk_files(r):
            if m.name != "Cargo.toml":
                continue
            for pth in re.findall(r'path\s*=\s*"([^"]+)"', m.read_text(errors="ignore")):
                target = (m.parent / pth).resolve()
                for o in roots:
                    if o != r and target.is_relative_to(o.resolve()) and not target.is_relative_to(r.resolve()):
                        deps[r].add(o)
    ordered, seen = [], set()

    def visit(r, stack=()):
        if r in seen or r in stack:
            return
        for d in sorted(deps[r]):
            visit(d, stack + (r,))
        seen.add(r)
        ordered.append(r)

    for r in roots:
        visit(r)
    return ordered


def workspace_crates(root: Path) -> list[Crate]:
    members = cargo_members(root)
    all_manifests = sorted((p for p in walk_files(root) if p.name == "Cargo.toml"), key=lambda p: len(p.parts))
    if members is not None:
        manifests = members
        member_dirs = {m.parent for m in members} | {root}
        for m in all_manifests:
            if m.parent.resolve() not in member_dirs:
                if not any(m.parent.is_relative_to(f) for f in FOREIGN_DIRS):
                    Log.info(f"ignoring {m.parent.relative_to(root)}/ (not a member of this workspace)")
                FOREIGN_DIRS.add(m.parent)
    else:
        manifests = all_manifests
    crates = []
    for m in manifests:
        # skip manifests that belong to a nested independent workspace
        try:
            data = toml_loads(m.read_text())
        except Exception as e:  # noqa: BLE001
            Log.warn(f"cannot parse {m}: {e}")
            continue
        pkg = data.get("package")
        if not pkg:
            continue
        lib = data.get("lib", {})
        ctypes = lib.get("crate-type", [])
        lib_path = m.parent / lib.get("path", "src/lib.rs")
        is_contract = "cdylib" in ctypes
        if is_contract and (m.parent / "src").is_dir():
            # a cdylib without any #[contract]/#[contractimpl] is a test harness, not a contract
            is_contract = any(re.search(r"#\[\s*(soroban_sdk::)?contract(impl)?\b", f.read_text(errors="ignore"))
                              for f in (m.parent / "src").rglob("*.rs"))
            if not is_contract:
                Log.info(f"{pkg.get('name')}: cdylib without #[contract]; treated as a host-only crate")
        crates.append(Crate(pkg.get("name", m.parent.name), m, is_contract, lib_path if lib_path.exists() else None))
    return crates


def current_sdk_versions(ws: Workspace, manifests: list[Path]) -> set[str]:
    out = set()
    for m in manifests:
        text = ws.read(m)
        lines = text.splitlines()
        for d in iter_dep_entries(text):
            if d["package"] != "soroban-sdk":
                continue
            if d["style"] == "table":
                body = "\n".join(lines[d["line"] + 1 : d["end"]])
                v = re.search(r'^\s*version\s*=\s*"([^"]+)"', body, re.M)
                if v:
                    out.add(v.group(1))
            else:
                val = lines[d["line"]].split("=", 1)[1].strip()
                if val.startswith('"'):
                    out.add(val.strip('"'))
                else:
                    v = get_inline_field(val.strip("{} "), "version")
                    if v:
                        out.add(v.strip('"'))
    return out


# --------------------------------------------------------------------------
# step 1: manifests
# --------------------------------------------------------------------------


ENV_FAMILY_PREFIXES = ("soroban-env-", "soroban-wasmi")
# stellar-xdr / stellar-strkey are also used directly by off-chain code; a different major version
# can coexist with the one soroban-sdk pins, so they are left alone (their APIs change a lot).


def family_versions(target: str, offline: bool) -> dict:
    """Versions of the crates that must move together with soroban-sdk `target`:
    the SDK family itself, plus the exact soroban-env-* / stellar-xdr versions it pins."""
    out = {n: target for n in SDK_FAMILY}
    todo = [("soroban-sdk", target)]
    seen = set()
    while todo:
        name, ver = todo.pop()
        if (name, ver) in seen:
            continue
        seen.add((name, ver))
        entry = next((e for e in crate_index(name, offline) if e["vers"] == ver), None)
        if not entry:
            continue
        for d in entry.get("deps", []):
            dn = d.get("package") or d["name"]
            if d.get("kind", "normal") == "dev" or not dn.startswith(ENV_FAMILY_PREFIXES) or dn in out:
                continue
            req = d["req"].strip()
            cands = [e["vers"] for e in crate_index(dn, offline) if not e.get("yanked") and req_matches(req, e["vers"])]
            if cands:
                v = max(cands, key=vkey)
                out[dn] = v
                todo.append((dn, v))
    return out


def prune_removed_features(ws: Workspace, manifests: list[Path], versions: dict, offline: bool, rep: Report):
    """Drop features of soroban-sdk & co. that the target release no longer has
    (e.g. `experimental_spec_shaking_v2`, which became the default in 28)."""
    for m in manifests:
        text = ws.read(m)
        lines = text.splitlines(keepends=True)
        changed = False
        for d in iter_dep_entries(text):
            name = d["package"]
            if name not in SDK_FAMILY or d["style"] == "table":
                continue
            entry = next((e for e in crate_index(name, offline) if e["vers"] == versions.get(name)), None)
            if not entry:
                continue
            valid = set(entry.get("features", {})) | set(entry.get("features2", {}) or {}) | \
                {x["name"] for x in entry.get("deps", []) if x.get("optional")}
            line = lines[d["line"]]
            val = line.split("=", 1)[1].split("#")[0].strip()
            if not val.startswith("{"):
                continue
            feats = features_list(get_inline_field(val[1:-1], "features"))
            gone = [f for f in feats if f not in valid]
            if not gone:
                continue
            keep = [f for f in feats if f in valid]

            def fn(i, keep=keep):
                if keep:
                    return set_inline_field(i, "features", fmt_features(keep))
                return re.sub(r",?\s*features\s*=\s*\[[^\]]*\]", "", i).strip(", ")

            lines[d["line"]] = edit_dep_line(line, fn)
            changed = True
            rep.change(f"{rel(ws, m)}: {name}: removed feature(s) {', '.join(gone)} (not in {versions[name]})")
        if changed:
            ws.write(m, "".join(lines))


def bump_family(ws: Workspace, manifests: list[Path], versions: dict, rep: Report):
    for m in manifests:
        text = ws.read(m)
        lines = text.splitlines(keepends=True)
        changed = False
        for d in list(iter_dep_entries(text)):
            if d["package"] not in versions:
                if d["package"].startswith(ENV_FAMILY_PREFIXES):
                    rep.warn(f"{rel(ws, m)}: {d['package']} is not used by the target soroban-sdk; "
                             f"remove it or align it by hand")
                continue
            target_version = versions[d["package"]]
            if d["style"] == "table":
                if any(re.match(r"^\s*(git|path)\s*=", lines[i]) for i in range(d["line"] + 1, d["end"])):
                    rep.warn(f"{rel(ws, m)}: {d['package']} is a git/path dependency; update it manually")
                    continue
                for i in range(d["line"] + 1, d["end"]):
                    mm = re.match(r'^(\s*version\s*=\s*")([^"]+)(".*)$', lines[i], re.S)
                    if mm and mm.group(2).lstrip("=^~>") != target_version:
                        lines[i] = mm.group(1) + new_version_req(mm.group(2), target_version) + mm.group(3)
                        changed = True
                        rep.change(f"{rel(ws, m)}: [{d['header']}] {d['package']} {mm.group(2)} -> {target_version}")
                continue

            def fn(inner, d=d, target_version=target_version):
                if get_inline_field(inner, "git") or get_inline_field(inner, "path"):
                    rep.warn(f"{rel(ws, m)}: {d['package']} is a git/path dependency; update it manually")
                    return None
                if re.search(r"(^|,)\s*workspace\s*=\s*true", inner):
                    return None
                v = get_inline_field(inner, "version")
                if not v:
                    return None
                old = v.strip('"')
                if old.lstrip("=^~>") == target_version:
                    return None
                rep.change(f"{rel(ws, m)}: [{d['kind']}] {d['package']} {old} -> {target_version}")
                return set_inline_field(inner, "version", f'"{new_version_req(old, target_version)}"')

            new = edit_dep_line(lines[d["line"]], fn)
            if new != lines[d["line"]]:
                lines[d["line"]] = new
                changed = True
        if changed:
            ws.write(m, "".join(lines))


def fix_testutils(ws: Workspace, crates: list[Crate], root_manifest: Path, rep: Report):
    """`testutils` pulls in std; it must never be enabled for a wasm build."""
    # workspace-level dependency declaring testutils poisons every member
    targets = [(c.manifest, c.is_contract) for c in crates]
    if root_manifest.exists() and root_manifest not in [t[0] for t in targets]:
        targets.append((root_manifest, True))
    for m, is_contract in targets:
        text = ws.read(m)
        lines = text.splitlines(keepends=True)
        changed = False
        has_dev_sdk = None
        for d in iter_dep_entries(text):
            if d["package"] != "soroban-sdk" or d["style"] == "table":
                continue
            line = lines[d["line"]]
            inner = line.split("=", 1)[1].strip()
            if inner.startswith("{"):
                inner = inner.split("#")[0].strip()[1:-1]
            if d["kind"] in ("dependencies", "workspace.dependencies"):
                feats = features_list(get_inline_field(inner, "features"))
                if "testutils" in feats and is_contract:
                    feats.remove("testutils")

                    def fn(i, feats=feats):
                        if feats:
                            return set_inline_field(i, "features", fmt_features(feats))
                        return re.sub(r",?\s*features\s*=\s*\[[^\]]*\]", "", i).strip(", ")

                    lines[d["line"]] = edit_dep_line(line, fn)
                    changed = True
                    rep.change(f"{rel(ws, m)}: removed `testutils` from [{d['kind']}] soroban-sdk (it requires std)")
            elif d["kind"] == "dev-dependencies":
                has_dev_sdk = d
        text2 = "".join(lines)
        # make sure contract crates with tests still get testutils as a dev-dependency
        if m != root_manifest or toml_loads(text2).get("package"):
            pkg_dir = m.parent
            uses_testutils = any(
                "testutils" in p.read_text(errors="ignore") for p in (pkg_dir / "src").rglob("*.rs")
            ) if (pkg_dir / "src").exists() else False
            uses_testutils = uses_testutils or ((pkg_dir / "tests").exists() and any(
                "testutils" in p.read_text(errors="ignore") for p in (pkg_dir / "tests").rglob("*.rs")))
            normal_has_tu = any(
                d["package"] == "soroban-sdk" and d["kind"] == "dependencies" and d["style"] != "table"
                and "testutils" in text2.splitlines()[d["line"]] for d in iter_dep_entries(text2))
            if uses_testutils and not normal_has_tu:
                if has_dev_sdk:
                    line = text2.splitlines(keepends=True)[has_dev_sdk["line"]]
                    inner = line.split("=", 1)[1].strip()
                    inner = inner[1:-1] if inner.startswith("{") else f"version = {inner}"
                    feats = features_list(get_inline_field(inner, "features"))
                    if "testutils" not in feats:
                        ls = text2.splitlines(keepends=True)
                        ls[has_dev_sdk["line"]] = edit_dep_line(
                            line, lambda i: set_inline_field(i, "features", fmt_features(feats + ["testutils"])))
                        text2 = "".join(ls)
                        changed = True
                        rep.change(f"{rel(ws, m)}: added `testutils` to dev-dependency soroban-sdk")
                else:
                    spec = None
                    for d in iter_dep_entries(text2):
                        if d["package"] == "soroban-sdk" and d["kind"] == "dependencies" and d["style"] != "table":
                            ln = text2.splitlines()[d["line"]].split("=", 1)[1].strip()
                            if "workspace" in ln:
                                spec = '{ workspace = true, features = ["testutils"] }'
                            else:
                                v = ln.strip('"') if ln.startswith('"') else (get_inline_field(ln[1:-1], "version") or '""').strip('"')
                                spec = f'{{ version = "{v}", features = ["testutils"] }}'
                    if spec:
                        text2 = add_dep(text2, "dev-dependencies", "soroban-sdk", spec)
                        changed = True
                        rep.change(f"{rel(ws, m)}: added dev-dependency soroban-sdk with `testutils`")
        if changed:
            ws.write(m, text2)


def fix_testutils_features(ws: Workspace, crates: list[Crate], rep: Report):
    """A crate feature `testutils = []` that gates code using soroban_sdk::testutils only worked
    through accidental feature unification; make it enable soroban-sdk/testutils itself."""
    for c in crates:
        text = ws.read(c.manifest)
        try:
            feats = toml_loads(text).get("features", {})
        except Exception:  # noqa: BLE001
            continue
        if "testutils" not in feats:
            continue
        sdk_key = next((d["key"] for d in iter_dep_entries(text)
                        if d["kind"] == "dependencies" and d["package"] == "soroban-sdk"), None)
        if not sdk_key or any(f.startswith(f"{sdk_key}/") and f.endswith("testutils") for f in feats["testutils"]):
            continue
        src = c.manifest.parent / "src"
        if not src.is_dir() or not any("soroban_sdk::testutils" in f.read_text(errors="ignore") for f in src.rglob("*.rs")):
            continue
        m = re.search(r"^(\s*testutils\s*=\s*\[)([^\]]*)\]", text, re.M)
        if not m:
            continue
        inner = m.group(2).strip().rstrip(",")
        new_inner = (inner + ", " if inner else "") + f'"{sdk_key}/testutils"'
        text = text[: m.start()] + m.group(1) + new_inner + "]" + text[m.end():]
        ws.write(c.manifest, text)
        rep.change(f"{rel(ws, c.manifest)}: feature `testutils` now enables {sdk_key}/testutils")


def add_dep(text: str, table: str, name: str, spec: str) -> str:
    lines, sections = split_sections(text)
    for header, s, e in sections:
        if header is not None and norm_header(header) == table:
            j = e
            while j > s + 1 and not lines[j - 1].strip():
                j -= 1
            lines.insert(j, f"{name} = {spec}\n")
            return "".join(lines)
    if not text.endswith("\n"):
        text += "\n"
    return text + f"\n[{table}]\n{name} = {spec}\n"


def default_features_enable_std(root: Path, name: str) -> bool:
    """Does the locked release of `name` turn on a `std` feature by default (per the index)?"""
    vers = [p["version"] for p in lock_packages(root) if p["name"] == name and p.get("source", "").startswith("registry")]
    entries = [e for e in crate_index(name) if e["vers"] in vers]
    if not entries:
        return False
    feats = dict(entries[0].get("features", {}))
    feats.update(entries[0].get("features2", {}) or {})
    todo, seen = list(feats.get("default", [])), set()
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        if f == "std" or f.endswith("/std") or f.endswith("?/std"):
            return True
        todo.extend(feats.get(f, []))
    return False


def testutils_chain(ws: Workspace, crate: Crate, members: dict) -> str:
    """Describe which normal dependency of `crate` (through workspace crates) turns on testutils."""
    seen = set()

    def walk(c, path):
        if c.name in seen:
            return None
        seen.add(c.name)
        text = ws.read(c.manifest)
        for d in iter_dep_entries(text):
            if d["kind"] not in ("dependencies",):
                continue
            f = dep_fields(text, d)
            if "testutils" in str(f.get("features", "")):
                return " -> ".join(path + [f"{d['package']}[testutils]"]) + f" (in {rel(ws, c.manifest)})"
            if d["package"] in members:
                r = walk(members[d["package"]], path + [d["package"]])
                if r:
                    return r
        return None

    return walk(crate, [crate.name]) or ""


def set_default_features_false(ws: Workspace, manifest: Path, dep: str, rep: Report) -> bool:
    text = ws.read(manifest)
    lines = text.splitlines(keepends=True)
    for d in iter_dep_entries(text):
        if d["kind"] not in ("dependencies", "workspace.dependencies") or d["package"] != dep:
            continue
        if d["style"] == "table":
            body = "".join(lines[d["line"] + 1 : d["end"]])
            if re.search(r"^\s*default-features\s*=\s*false", body, re.M):
                return False
            lines.insert(d["line"] + 1, "default-features = false\n")
        else:
            line = lines[d["line"]]
            if re.search(r"workspace\s*=\s*true", line):
                # need to patch the workspace root instead
                return False
            if re.search(r"default-features\s*=\s*false", line):
                return False
            lines[d["line"]] = edit_dep_line(line, lambda i: set_inline_field(i, "default-features", "false"))
        ws.write(manifest, "".join(lines))
        rep.change(f"{rel(ws, manifest)}: {dep}: default-features = false (its default features need std)")
        return True
    return False


def normalize_dep_table_names(ws: Workspace, manifests: list[Path], rep: Report):
    """`[dev_dependencies]` / `[build_dependencies]` are deprecated (an error in edition 2024)."""
    for m in manifests:
        text = ws.read(m)
        new = text
        for kind in ("dev", "build"):
            old_re = re.compile(r"^(\s*\[(?:target\.[^\]]*\.)?)" + kind + r"_dependencies(\b[^\]]*\])", re.M)
            if not old_re.search(new):
                continue
            if re.search(r"^\s*\[(?:target\.[^\]]*\.)?" + kind + r"-dependencies\]", new, re.M):
                rep.warn(f"{rel(ws, m)}: has both [{kind}_dependencies] and [{kind}-dependencies]; merge them by hand")
                continue
            new = old_re.sub(r"\1" + kind + r"-dependencies\2", new)
        if new != text:
            ws.write(m, new)
            rep.change(f"{rel(ws, m)}: [dev_dependencies] -> [dev-dependencies]")


def ensure_release_profile(ws: Workspace, root_manifest: Path, rep: Report):
    text = ws.read(root_manifest)
    m = re.search(r"^\s*\[profile\.release\][^\n]*\n", text, re.M)
    if m:
        # `stellar contract build` (stellar-cli >= 23) refuses a release profile without
        # overflow checks
        end = re.search(r"^\s*\[", text[m.end():], re.M)
        body_end = m.end() + (end.start() if end else len(text) - m.end())
        body = text[m.end():body_end]
        oc = re.search(r"^(\s*overflow-checks\s*=\s*)(\w+)", body, re.M)
        if oc and oc.group(2) == "true":
            return
        if oc:
            body = body[:oc.start(2)] + "true" + body[oc.end(2):]
            rep.warn(f"{rel(ws, root_manifest)}: [profile.release] had overflow-checks = {oc.group(2)}; "
                     f"set to true (required by `stellar contract build`)")
        else:
            body = "overflow-checks = true\n" + body
        ws.write(root_manifest, text[:m.end()] + body + text[body_end:])
        rep.change(f"{rel(ws, root_manifest)}: [profile.release] overflow-checks = true")
        return
    text = text.rstrip("\n") + (
        "\n\n[profile.release]\n"
        'opt-level = "z"\n'
        "overflow-checks = true\n"
        "debug = 0\n"
        'strip = "symbols"\n'
        "debug-assertions = false\n"
        'panic = "abort"\n'
        "codegen-units = 1\n"
        "lto = true\n"
    )
    ws.write(root_manifest, text)
    rep.change(f"{rel(ws, root_manifest)}: added the recommended Soroban [profile.release]")


# --------------------------------------------------------------------------
# step 2: toolchain & scripts
# --------------------------------------------------------------------------


def fix_toolchain_files(ws: Workspace, root: Path, rust_channel: str, min_rust, rep: Report):
    for name in ("rust-toolchain.toml", "rust-toolchain"):
        p = root / name
        if not p.exists():
            continue
        text = ws.read(p)
        new = text
        if name == "rust-toolchain" and not re.search(r"\[toolchain\]", text):
            ch = text.strip()
            v = parse_version(ch)
            if v and v[:3] < min_rust:
                new = rust_channel + "\n"
        else:
            m = re.search(r'^(\s*channel\s*=\s*")([^"]+)(")', new, re.M)
            if m:
                ch = m.group(2)
                v = parse_version(ch)
                datev = re.match(r"nightly-(\d{4})-(\d{2})-(\d{2})", ch)
                if (v and v[:3] < min_rust) or (datev and datev.group(1) < "2025"):
                    new = new[: m.start(2)] + rust_channel + new[m.end(2):]
            if OLD_TARGET in new and NEW_TARGET not in new:
                new = new.replace(f'"{OLD_TARGET}"', f'"{NEW_TARGET}"')
            elif NEW_TARGET not in new:
                if re.search(r"^\s*targets\s*=\s*\[", new, re.M):
                    new = re.sub(r"^(\s*targets\s*=\s*\[)", rf'\1"{NEW_TARGET}", ', new, count=1, flags=re.M)
                else:
                    new = new.rstrip("\n") + f'\ntargets = ["{NEW_TARGET}"]\n'
        if new != text:
            ws.write(p, new)
            rep.change(f"{rel(ws, p)}: toolchain updated (needs rust >= {'.'.join(map(str, min_rust))} and target {NEW_TARGET})")
    cfg = root / ".cargo" / "config.toml"
    if not cfg.exists():
        cfg = root / ".cargo" / "config"
    if cfg.exists():
        text = ws.read(cfg)
        new = re.sub(r'(^\s*target\s*=\s*")' + re.escape(OLD_TARGET) + '"', rf'\g<1>{NEW_TARGET}"', text, flags=re.M)
        if new != text:
            ws.write(cfg, new)
            rep.change(f"{rel(ws, cfg)}: [build] target -> {NEW_TARGET}")
        if re.search(r"\[target\.wasm32-unknown-unknown\]", new):
            rep.warn(f"{rel(ws, cfg)}: keeps rustflags for {OLD_TARGET} (old reference-types workaround); "
                     f"they are not needed for {NEW_TARGET} and are left untouched")


TEXT_REWRITES = [
    (re.compile(r"\b" + re.escape(OLD_TARGET) + r"\b"), NEW_TARGET, "target triple"),
    (re.compile(r"\bsoroban(\s+)config(\s+)identity\b"), r"stellar\1keys", "`soroban config identity` -> `stellar keys`"),
    (re.compile(r"\bsoroban(\s+)config(\s+)network\b"), r"stellar\1network", "`soroban config network` -> `stellar network`"),
    (re.compile(r"\bsoroban(\s+)(contract|keys|network|lab|events|xdr|tx)\b"), r"stellar\1\2", "`soroban` CLI -> `stellar`"),
    (re.compile(r"cargo install(\s+--locked)?\s+soroban-cli(\s+--version\s+\S+|@\S+)?"), r"cargo install --locked stellar-cli", "soroban-cli -> stellar-cli"),
]


def fix_text_files(ws: Workspace, root: Path, include_docs: bool, sdk_major, rep: Report):
    import fnmatch

    for p in walk_files(root):
        rp = p.relative_to(root)
        if p.name in ("Cargo.lock",) or "test_snapshots" in rp.parts:
            continue
        is_rs = p.suffix == ".rs"
        if not is_rs and not any(fnmatch.fnmatch(p.name, g) for g in TEXT_GLOBS):
            continue
        if p.name == "Cargo.toml" or p.name.startswith("rust-toolchain") or rp.parts[:1] == (".cargo",):
            continue
        if p.suffix == ".md" and not include_docs:
            continue
        try:
            text = ws.read(p)
        except (UnicodeDecodeError, OSError):
            continue
        new = text
        kinds = []
        rewrites = TEXT_REWRITES[:1] if is_rs else TEXT_REWRITES
        if NEW_TARGET in text:  # already handles the new target (e.g. tries both); leave the triple alone
            rewrites = [r for r in rewrites if r[2] != "target triple"]
        for pat, repl, what in rewrites:
            new2 = pat.sub(repl, new)
            if new2 != new:
                kinds.append(what)
                new = new2
        if new != text:
            ws.write(p, new)
            rep.change(f"{rp}: {', '.join(kinds)}")
        if (sdk_major or 0) >= 28 and not is_rs and p.suffix != ".md" and \
                re.search(r"cargo\s+(build|rustc)\b[^\n]*--target[ =]" + NEW_TARGET, new):
            rep.todo.append(f"{rp}: builds wasm with plain `cargo build`; soroban-sdk >= 28 needs `stellar contract build`")


# --------------------------------------------------------------------------
# step 3: Rust sources
# --------------------------------------------------------------------------


def find_matching(text: str, open_idx: int) -> int:
    """Index of the bracket matching text[open_idx] ('(' or '{'), skipping strings."""
    pairs = {"(": ")", "{": "}", "[": "]"}
    stack = []
    i = open_idx
    in_str = False
    while i < len(text):
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in pairs:
            stack.append(pairs[c])
        elif c in ")}]":
            if not stack or stack.pop() != c:
                return -1
            if not stack:
                return i
        i += 1
    return -1


def split_args(s: str) -> list[str]:
    args, depth, cur, in_str = [], 0, "", False
    for i, c in enumerate(s):
        if in_str:
            cur += c
            if c == '"' and s[i - 1] != "\\":
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "([{<":
            depth += 1
        elif c in ")]}>":
            depth -= 1
        elif c == "," and depth == 0:
            args.append(cur.strip())
            cur = ""
            continue
        cur += c
    if cur.strip():
        args.append(cur.strip())
    return args


def rewrite_calls(text: str, method: str, fn) -> tuple[str, int]:
    """Rewrite `.method(args)` calls; fn(args) -> replacement string for '.method(args)' or None."""
    out, i, n = [], 0, 0
    pat = re.compile(r"\." + re.escape(method) + r"\s*\(")
    while True:
        m = pat.search(text, i)
        if not m:
            out.append(text[i:])
            break
        open_idx = m.end() - 1
        close = find_matching(text, open_idx)
        if close < 0:
            out.append(text[i:])
            break
        args = split_args(text[open_idx + 1 : close])
        rep = fn(args)
        out.append(text[i : m.start()])
        if rep is None:
            out.append(text[m.start() : close + 1])
        else:
            out.append(rep)
            n += 1
        i = close + 1
    return "".join(out), n


def as_ref(expr: str) -> str:
    expr = expr.strip()
    if expr.startswith("&"):
        return expr
    if re.fullmatch(r"[A-Za-z_][\w.]*(\(\))?", expr):
        return "&" + expr
    return f"&({expr})"


def rw_register_contract(args):
    if len(args) != 2:
        return None
    id_arg, contract = args
    id_arg = id_arg.strip()
    if re.fullmatch(r"&?\s*(None|Option::None|None::<[^>]*>)", id_arg):
        return f".register({contract}, ())"
    m = re.fullmatch(r"&?\s*Some\((.*)\)", id_arg, re.S)
    inner = m.group(1) if m else id_arg  # very old SDKs took `&BytesN`/`&Address` directly
    return f".register_at({as_ref(inner)}, {contract}, ())"


def rewrite_rust_sources(ws: Workspace, root: Path, crates: list[Crate], sdk_major: int | None, rep: Report):
    # 3a: no_std for contract crates
    for c in crates:
        if not c.is_contract or not c.lib_rs:
            continue
        text = ws.read(c.lib_rs)
        if re.search(r"#!\[\s*(cfg_attr\([^\]]*)?no_std", text):
            continue
        header = "#![no_std]\n"
        if not re.search(r"extern\s+crate\s+std\s*;", text):
            header += "#[cfg(test)]\nextern crate std;\n"
        # keep leading inner doc comments / attributes before our attribute
        m = re.match(r"((?:\s*//![^\n]*\n)*)", text)
        pos = m.end() if m else 0
        ws.write(c.lib_rs, text[:pos] + header + text[pos:])
        rep.change(f"{rel(ws, c.lib_rs)}: added #![no_std] (wasm32v1-none has no std)")

    # 3b: since soroban-sdk 20 a contract type needs #[contract] next to its #[contractimpl]
    for p in walk_files(root):
        if p.suffix != ".rs":
            continue
        text = ws.read(p)
        if "contractimpl" not in text:
            continue
        new = text
        for name in set(re.findall(r"#\[\s*(?:soroban_sdk::)?contractimpl\s*\]\s*impl\s+(\w+)\s*\{", text)):
            sm = re.search(r"(?m)^([ \t]*)(pub(?:\([^)]*\))?\s+)?struct\s+" + name + r"\b", new)
            if not sm:
                continue
            before = "\n".join(new[: sm.start()].splitlines()[-4:])
            if re.search(r"#\[\s*(soroban_sdk::)?contract\s*\]", before):
                continue
            new = new[: sm.start()] + sm.group(1) + "#[soroban_sdk::contract]\n" + new[sm.start():]
            rep.change(f"{rel(ws, p)}: added #[soroban_sdk::contract] to struct {name}")
        if new != text:
            ws.write(p, new)

    if sdk_major is None:
        return
    total = {}
    for p in walk_files(root):
        if p.suffix != ".rs":
            continue
        text = ws.read(p)
        if "soroban" not in text and "Env" not in text and "env" not in text:
            continue
        new = text
        counts = []
        if sdk_major >= 20:
            new, n = re.subn(r"(\.(?:persistent|temporary|instance)\(\)\s*\.)bump\(", r"\1extend_ttl(", new)
            counts.append(("storage bump() -> extend_ttl()", n))
            new, n = re.subn(r"\bAddress::random\(",
                             "<soroban_sdk::Address as soroban_sdk::testutils::Address>::generate(", new)
            counts.append(("Address::random -> generate", n))
        if sdk_major >= 22:
            new, n = rewrite_calls(new, "register_contract", rw_register_contract)
            counts.append(("register_contract -> register/register_at", n))
            new, n = rewrite_calls(new, "register_contract_wasm", rw_register_contract)
            counts.append(("register_contract_wasm -> register/register_at", n))
            new, n = rewrite_calls(
                new, "register_stellar_asset_contract",
                lambda a: f".register_stellar_asset_contract_v2({a[0]}).address()" if len(a) == 1 else None)
            counts.append(("register_stellar_asset_contract -> _v2(..).address()", n))
            new, n = re.subn(r"\b(env|e|self\.env|test\.env|t\.env)\.budget\(\)", r"\1.cost_estimate().budget()", new)
            counts.append(("budget() -> cost_estimate().budget()", n))
            new, n = re.subn(r"\bString::from_slice\(", "String::from_str(", new)
            counts.append(("String::from_slice -> from_str", n))
            new, n = rewrite_create_contract_auth(new)
            counts.append(("CreateContractHostFn -> CreateContractV2HostFn", n))
        if sdk_major >= 23:
            new, n = rewrite_token_transfer(new)
            counts.append(("TokenInterface::transfer `to` -> MuxedAddress", n))
        if sdk_major >= 26:
            new, n = rewrite_token_utils_events(new)
            counts.append(("TokenUtils::events() -> identical events().publish()", n))
        if new != text:
            ws.write(p, new)
            done = ", ".join(f"{what} x{n}" for what, n in counts if n)
            rep.change(f"{rel(ws, p)}: {done}")
            for what, n in counts:
                total[what] = total.get(what, 0) + n
        # things we only report
        if re.search(r"protocol_version\s*:\s*(1\d|2[01])\b", new):
            rep.warn(f"{rel(ws, p)}: test LedgerInfo sets an old protocol_version; newer SDKs need a recent protocol")
        if re.search(r"\.events\(\)\s*\.publish\(", new) and sdk_major >= 23:
            rep.todo.append(f"{rel(ws, p)}: env.events().publish(..) is deprecated -> #[contractevent] types")


def rewrite_create_contract_auth(text: str) -> tuple[str, int]:
    """Expected-auth trees in tests: the host now records CreateContractV2HostFn."""
    n = 0
    pat = re.compile(r"AuthorizedFunction::CreateContractHostFn\(\s*(?:[\w:]*::)?CreateContractArgs\s*\{")
    while True:
        m = pat.search(text)
        if not m:
            break
        brace = m.end() - 1
        close = find_matching(text, brace)
        if close < 0:
            break
        body = text[brace + 1 : close].rstrip()
        sep = "" if body.endswith(",") else ","
        repl = ("AuthorizedFunction::CreateContractV2HostFn(soroban_sdk::xdr::CreateContractArgsV2 {"
                + body + sep + " constructor_args: Default::default(),\n" + " " * 12 + "}")
        text = text[: m.start()] + repl + text[close + 1 :]
        n += 1
    return text, n


# soroban-token-sdk <= 25 `TokenUtils::events()` helpers, inlined with the exact same topics/data
# so the emitted events stay byte-for-byte identical (TokenUtils::events() was removed in 26).
TOKEN_EVENTS = {
    "approve": (4, 'soroban_sdk::Symbol::new(&{env}, "approve"), {0}, {1}', "({2}, {3})"),
    "transfer": (3, 'soroban_sdk::symbol_short!("transfer"), {0}, {1}', "{2}"),
    "mint": (3, 'soroban_sdk::symbol_short!("mint"), {0}, {1}', "{2}"),
    "clawback": (3, 'soroban_sdk::symbol_short!("clawback"), {0}, {1}', "{2}"),
    "set_authorized": (3, 'soroban_sdk::Symbol::new(&{env}, "set_authorized"), {0}, {1}', "{2}"),
    "set_admin": (2, 'soroban_sdk::symbol_short!("set_admin"), {0}', "{1}"),
    "burn": (2, 'soroban_sdk::symbol_short!("burn"), {0}', "{1}"),
}


def rewrite_token_utils_events(text: str) -> tuple[str, int]:
    pat = re.compile(r"(?:soroban_token_sdk::)?TokenUtils::new\(\s*(&?\s*[\w.]+)\s*\)\s*\.events\(\)\s*\.(\w+)\s*\(")
    n, pos = 0, 0
    while True:
        m = pat.search(text, pos)
        if not m:
            break
        close = find_matching(text, m.end() - 1)
        spec = TOKEN_EVENTS.get(m.group(2))
        args = split_args(text[m.end() : close]) if close > 0 else []
        if not spec or len(args) != spec[0]:
            pos = m.end()
            continue
        env = m.group(1).lstrip("&").strip()
        topics = spec[1].format(*args, env=env)
        data = spec[2].format(*args, env=env)
        repl = f"{env}.events().publish(({topics}), {data})"
        text = text[: m.start()] + repl + text[close + 1 :]
        pos = m.start() + len(repl)
        n += 1
    return text, n


def rewrite_token_transfer(text: str) -> tuple[str, int]:
    """In `impl ... TokenInterface for X`, change `fn transfer(.., to: Address, ..)` to take MuxedAddress."""
    n = 0
    for m in list(re.finditer(r"impl\s+(?:[\w:]+::)?(?:TokenInterface|token::Interface)\s+for\s+\w+\s*\{", text))[::-1]:
        open_idx = m.end() - 1
        close = find_matching(text, open_idx)
        if close < 0:
            continue
        body = text[open_idx:close]
        fm = re.search(r"fn\s+transfer\s*\(([^)]*)\)\s*\{", body)
        if not fm:
            continue
        params = split_args(fm.group(1))
        if len(params) != 4 or not re.fullmatch(r"\w+\s*:\s*Address", params[2]):
            continue
        to = params[2].split(":")[0].strip()
        params[2] = f"{to}_muxed: soroban_sdk::MuxedAddress"
        new_fn = (f"fn transfer({', '.join(params)}) {{\n        let {to}: Address = {to}_muxed.address();")
        body = body[: fm.start()] + new_fn + body[fm.end():]
        text = text[:open_idx] + body + text[close:]
        n += 1
    return text, n


# --------------------------------------------------------------------------
# step 4: lock file & dependents of soroban-sdk
# --------------------------------------------------------------------------


def lock_packages(root: Path) -> list[dict]:
    lock = root / "Cargo.lock"
    if not lock.exists():
        return []
    try:
        return toml_loads(lock.read_text()).get("package", [])
    except Exception:  # noqa: BLE001
        return []


@dataclass
class SdkBoundDep:
    name: str           # crates.io package name
    manifest: Path
    current_req: str
    releases: list      # non-yanked index entries that depend on soroban-sdk
    git: str | None = None
    pinned: bool = False


def sdk_req_of(entry: dict) -> str | None:
    for d in entry.get("deps", []):
        if d["name"] == "soroban-sdk" and d.get("kind", "normal") != "dev":
            return d["req"]
    return None


def _split_top_level(s: str) -> list[str]:
    """Split an inline-table body on commas that are not inside a string or an array
    (`version = ">= 0.4.0, <1", features = ["a", "b"]`)."""
    parts, cur, depth, quote = [], "", 0, False
    for ch in s:
        if ch == '"':
            quote = not quote
        elif not quote and ch == "[":
            depth += 1
        elif not quote and ch == "]":
            depth -= 1
        elif not quote and depth == 0 and ch == ",":
            parts.append(cur)
            cur = ""
            continue
        cur += ch
    parts.append(cur)
    return parts


def dep_fields(text: str, d: dict) -> dict:
    """Fields of a dependency entry (inline or [dependencies.x] table) as plain values."""
    lines = text.splitlines()
    if d["style"] == "table":
        body = "\n".join(lines[d["line"] + 1 : d["end"]])
    else:
        val = lines[d["line"]].split("=", 1)[1].split("#")[0].strip()
        body = f"version = {val}" if val.startswith('"') else "\n".join(_split_top_level(val.strip("{} ")))
    out = {}
    for k, v in re.findall(r'^\s*([\w-]+)\s*=\s*("[^"]*"|true|false|\[[^\]]*\])', body, re.M):
        out[k] = v.strip('"') if v.startswith('"') else (v == "true" if v in ("true", "false") else v)
    return out


_git_cache: dict = {}


def probe_git_dep(url: str, name: str, ref: dict) -> str | None:
    """soroban-sdk requirement of a git dependency at the given branch/tag/rev (default HEAD)."""
    key = (url, name, tuple(sorted(ref.items())))
    if key in _git_cache:
        return _git_cache[key]
    import hashlib
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "soroban_modernize" / "git"
    d = base / hashlib.sha1(repr(key).encode()).hexdigest()[:16]
    req = None
    try:
        if (d / ".git").exists() and run(["git", "rev-parse", "-q", "--verify", "HEAD"], d).returncode != 0:
            shutil.rmtree(d, ignore_errors=True)  # leftover of an earlier failed fetch
        if not (d / ".git").exists():
            d.mkdir(parents=True, exist_ok=True)
            run(["git", "init", "-q"], d)
            run(["git", "remote", "add", "origin", url], d)
            what = ref.get("rev") or ref.get("tag") or ref.get("branch") or "HEAD"
            r = run(["git", "fetch", "-q", "--depth", "1", "origin", what], d, timeout=120)
            if r.returncode == 0:
                run(["git", "checkout", "-q", "FETCH_HEAD"], d)
            else:
                # e.g. an abbreviated `rev`: fetch the history and resolve it locally
                r = run(["git", "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*", "--tags"], d, timeout=300)
                r2 = run(["git", "checkout", "-q", what], d) if r.returncode == 0 else r
                if r2.returncode != 0:
                    shutil.rmtree(d, ignore_errors=True)
                    raise RuntimeError((r2.stderr or r.stderr).strip())
        for m in d.rglob("Cargo.toml"):
            if "target" in m.parts:
                continue
            try:
                data = toml_loads(m.read_text())
            except Exception:  # noqa: BLE001
                continue
            if data.get("package", {}).get("name") != name:
                continue
            spec = data.get("dependencies", {}).get("soroban-sdk")
            if isinstance(spec, dict) and spec.get("workspace"):
                for anc in m.parents:
                    if (anc / "Cargo.toml").exists():
                        ws_data = toml_loads((anc / "Cargo.toml").read_text())
                        if "workspace" in ws_data:
                            spec = ws_data["workspace"].get("dependencies", {}).get("soroban-sdk")
                            break
                    if anc == d:
                        break
            if isinstance(spec, dict):
                spec = spec.get("version")
            req = spec if isinstance(spec, str) else None
            break
    except Exception as e:  # noqa: BLE001
        Log.warn(f"could not inspect git dependency {name} ({url}): {e}")
    _git_cache[key] = req
    return req


def find_sdk_bound_deps(ws: Workspace, manifests: list[Path], offline: bool) -> list[SdkBoundDep]:
    """Registry (and git) dependencies that depend on soroban-sdk (they must move in lock-step)."""
    out, seen = [], set()
    for m in manifests:
        text = ws.read(m)
        for d in iter_dep_entries(text):
            name = d["package"]
            if name in SDK_FAMILY or name.startswith(ENV_FAMILY_PREFIXES):
                continue
            f = dep_fields(text, d)
            if f.get("workspace") is True or "path" in f or (m, name) in seen:
                continue
            seen.add((m, name))
            if "git" in f:
                if offline:
                    continue
                ref = {k: f[k] for k in ("rev", "tag", "branch") if k in f}
                req = probe_git_dep(f["git"], name, ref)
                if req:
                    dep = SdkBoundDep(name, m, "git", [{"vers": "0.0.0-git", "deps": [
                        {"name": "soroban-sdk", "req": req, "kind": "normal"}]}])
                    dep.git = f["git"]
                    dep.pinned = "rev" in ref or "tag" in ref  # a branch moves with `cargo update -p`
                    out.append(dep)
                continue
            req = f.get("version")
            if not req:
                continue
            entries = [e for e in crate_index(name, offline) if not e.get("yanked") and "-" not in e["vers"]]
            current = [e for e in entries if req_matches(req, e["vers"])]
            if not current or not sdk_req_of(max(current, key=lambda e: vkey(e["vers"]))):
                continue  # the release in use does not depend on soroban-sdk
            # releases that dropped the soroban-sdk dependency work with any SDK version
            out.append(SdkBoundDep(name, m, req, entries))
    return out


def best_release_for(dep: SdkBoundDep, sdk: str):
    ok = [e for e in dep.releases if sdk_req_of(e) is None or req_matches(sdk_req_of(e), sdk)]
    return max(ok, key=lambda e: vkey(e["vers"])) if ok else None


def plan_sdk_version(deps: list[SdkBoundDep], requested: str | None, latest: bool, current: str | None,
                     offline: bool, rep: Report):
    """Pick the soroban-sdk version: the newest one (or the requested one) that every
    SDK-bound third-party dependency has a release for.  Returns (version | None, ok)."""
    if not deps:
        return requested, True
    names = sorted({d.name for d in deps})
    stable = sorted({e["vers"] for e in crate_index("soroban-sdk", offline)
                     if not e.get("yanked") and "-" not in e["vers"]}, key=vkey)

    def feasible(v):
        return all(best_release_for(d, v) for d in deps)

    def cap(d):
        sup = [v for v in stable if best_release_for(d, v)]
        return sup[-1] if sup else "none"

    if requested and not latest:
        if feasible(requested):
            return requested, True
        blockers: dict[str, list] = {}
        for d in deps:
            if not best_release_for(d, requested):
                blockers.setdefault(d.name, []).append(d)
        rep.warn(f"soroban-sdk {requested} is not possible: " + "; ".join(
            f"{n} (in {', '.join(str(rel(ws_for_report, x.manifest)) for x in ds)}) supports soroban-sdk up to {cap(ds[0])}"
            for n, ds in sorted(blockers.items()))
            + ". Pick a lower --sdk, or replace/upgrade those crates by hand.")
        return None, False
    floor = parse_version(current)[:3] if current else (0, 0, 0)
    cands = [v for v in stable if parse_version(v)[:3] >= floor and feasible(v)
             and (not requested or vkey(v) <= vkey(requested))]
    best = cands[-1] if cands else None
    if best and requested and best != requested:
        caps = {}
        for d in deps:
            caps.setdefault(d.name, cap(d))
        binding = sorted(n + (" (git)" if any(d.git for d in deps if d.name == n) else "")
                         for n, c in caps.items() if c == best)
        others = sorted({c for n, c in caps.items() if c != best and c != "none" and parse_version(c)}, key=vkey)
        msg = (f"latest soroban-sdk is {requested}, but {', '.join(binding)} only support(s) up to {best}, "
               f"so using {best}")
        if others:
            nxt = min(others, key=vkey)
            msg += (f". Without {', '.join(binding)} the next limit would be {nxt} "
                    f"({', '.join(sorted(n for n, c in caps.items() if c == nxt))})")
        rep.warn(msg)
    if not best:
        rep.warn("no soroban-sdk version >= the current one is supported by all of: "
                 + "; ".join(f"{n} (up to {cap(next(d for d in deps if d.name == n))})" for n in names)
                 + "; keeping the current version (pin a git `rev`, or upgrade/replace one of them)")
    return best, True


def bump_sdk_bound_deps(ws: Workspace, deps: list[SdkBoundDep], sdk: str, rep: Report):
    for d in deps:
        if d.git:
            continue
        best = best_release_for(d, sdk)
        if not best:
            continue
        text = ws.read(d.manifest)
        lines = text.splitlines(keepends=True)
        for e in iter_dep_entries(text):
            if e["package"] != d.name or e["kind"] not in ("dependencies", "dev-dependencies",
                                                          "workspace.dependencies", "build-dependencies"):
                continue
            old = dep_fields(text, e).get("version")
            if not old or old.lstrip("=^~>") == best["vers"]:
                continue
            newreq = new_version_req(old, best["vers"])
            if e["style"] == "table":
                for i in range(e["line"] + 1, e["end"]):
                    if re.match(r'^\s*version\s*=', lines[i]):
                        lines[i] = re.sub(r'"[^"]*"', f'"{newreq}"', lines[i], count=1)
            else:
                lines[e["line"]] = edit_dep_line(lines[e["line"]],
                                                 lambda i, nr=newreq: set_inline_field(i, "version", f'"{nr}"'))
            pv_old, pv_new = parse_version(old.lstrip("=^~>") or "0"), parse_version(best["vers"])
            major = " (major/minor API bump: check its changelog)" if pv_old and pv_old[:2] != pv_new[:2] else ""
            rep.change(f"{rel(ws, d.manifest)}: [{e['kind']}] {d.name} {old} -> {best['vers']} "
                       f"(newest release for soroban-sdk {sdk}){major}")
        ws.write(d.manifest, "".join(lines))


ws_for_report = None


def bump_sdk_dependents(ws: Workspace, root: Path, crates: list[Crate], target: str, offline: bool, rep: Report) -> bool:
    """Bump direct registry deps that are tied to an older soroban-sdk."""
    pkgs = lock_packages(root)
    sdk_versions = {p["version"] for p in pkgs if p["name"] == "soroban-sdk"}
    if len(sdk_versions) <= 1:
        return False
    # an open requirement (`>=20.5`) that is already satisfied by a locked old version is not
    # re-resolved by `cargo update --workspace`: try to move each old version to the target
    moved = []
    for v in sorted(sdk_versions - {target}, key=vkey):
        r = run(["cargo", "update", "-p", f"soroban-sdk@{v}", "--precise", target]
                + (["--offline"] if offline else []), root)
        if r.returncode == 0:
            moved.append(v)
    if moved:
        pkgs = lock_packages(root)
        sdk_versions = {p["version"] for p in pkgs if p["name"] == "soroban-sdk"}
        rep.change(f"Cargo.lock: unified soroban-sdk {', '.join(moved)} -> {target}")
        if len(sdk_versions) <= 1:
            return False
    rep.warn(f"Cargo.lock contains several soroban-sdk versions: {', '.join(sorted(sdk_versions, key=vkey))}")
    old = sdk_versions - {target}
    # reverse dependency graph from lock file
    by_name: dict[str, list[dict]] = {}
    for p in pkgs:
        by_name.setdefault(p["name"], []).append(p)
    def deps_of(p):
        for d in p.get("dependencies", []):
            parts = d.split(" ")
            yield parts[0], (parts[1] if len(parts) > 1 else None)
    bad = set()  # (name, version) packages pulling an old sdk
    changed_any = True
    while changed_any:
        changed_any = False
        for p in pkgs:
            key = (p["name"], p["version"])
            if key in bad or p.get("source") is None:
                continue
            for dn, dv in deps_of(p):
                cand = [q for q in by_name.get(dn, []) if dv is None or q["version"] == dv]
                if any((dn == "soroban-sdk" and q["version"] in old) or (q["name"], q["version"]) in bad for q in cand):
                    bad.add(key)
                    changed_any = True
                    break
    changed = False
    for c in crates:
        text = ws.read(c.manifest)
        for d in iter_dep_entries(text):
            name = d["package"]
            if name in SDK_FAMILY or name.startswith("soroban-env") or not any(b[0] == name for b in bad):
                continue
            f = dep_fields(text, d)
            if "git" in f or "path" in f:
                rep.warn(f"{rel(ws, c.manifest)}: {name} ({'git' if 'git' in f else 'path'}) still uses an older soroban-sdk; "
                         f"move it to a revision that supports {target}")
                continue
            entries = [e for e in crate_index(name, offline) if not e.get("yanked") and "-" not in e["vers"]]
            ok = [e for e in entries
                  if any(dd["name"] == "soroban-sdk" and req_matches(dd["req"], target) for dd in e.get("deps", []))]
            if not ok:
                reqs = sorted({dd["req"] for e in entries for dd in e.get("deps", []) if dd["name"] == "soroban-sdk"})
                rep.warn(f"{name}: no release supports soroban-sdk {target} (known requirements: {', '.join(reqs[-4:])}); "
                         f"pick an SDK version it supports with --sdk, or update it manually")
                continue
            best = max(ok, key=lambda e: vkey(e["vers"]))["vers"]
            lines = text.splitlines(keepends=True)
            if d["style"] == "table":
                continue
            def fn(inner, best=best, name=name):
                v = get_inline_field(inner, "version")
                if not v or get_inline_field(inner, "git") or re.search(r"workspace\s*=\s*true", inner):
                    return None
                return set_inline_field(inner, "version", f'"{new_version_req(v.strip(chr(34)), best)}"')
            new = edit_dep_line(lines[d["line"]], fn)
            if new != lines[d["line"]]:
                lines[d["line"]] = new
                text = "".join(lines)
                ws.write(c.manifest, text)
                rep.change(f"{rel(ws, c.manifest)}: {name} -> {best} (compatible with soroban-sdk {target})")
                changed = True
    return changed


# --------------------------------------------------------------------------
# step 5: build loop
# --------------------------------------------------------------------------


def rustc_version(root: Path):
    r = run(["rustc", "--version"], root)
    if r.returncode != 0:
        return None, (r.stderr or r.stdout).strip()
    return parse_version(r.stdout.split()[1]), r.stdout.strip()


def ensure_target(root: Path, rep: Report, offline: bool) -> bool:
    if os.environ.get("SOROBAN_MODERNIZE_SKIP_TARGET_CHECK"):
        return True
    if not shutil.which("rustup"):
        rep.warn("rustup not found; assuming the wasm32v1-none target is available")
        return True
    r = run(["rustup", "target", "list", "--installed"], root)
    if NEW_TARGET in r.stdout:
        return True
    if offline:
        rep.warn(f"target {NEW_TARGET} is not installed (run: rustup target add {NEW_TARGET})")
        return False
    Log.info(f"installing target {NEW_TARGET} ...")
    r = run(["rustup", "target", "add", NEW_TARGET], root)
    if r.returncode != 0:
        rep.warn(f"`rustup target add {NEW_TARGET}` failed:\n{r.stderr}")
        return False
    return True


STD_ERR_RE = re.compile(r"can't find crate for `std`")
COULD_NOT_COMPILE_RE = re.compile(r"error: could not compile `([^`]+)`")


def extra_cargo_args():
    return os.environ.get("SOROBAN_MODERNIZE_CARGO_ARGS", "").split()


SPEC_SHAKING_ENV = "SOROBAN_SDK_BUILD_SYSTEM_SUPPORTS_SPEC_SHAKING_V2"


def stellar_cli_version():
    exe = shutil.which("stellar")
    if not exe:
        return None
    r = subprocess.run([exe, "--version"], text=True, capture_output=True)
    m = re.search(r"stellar\s+(\d+\.\d+\.\d+)", r.stdout)
    return parse_version(m.group(1)) if m else None


class Builder:
    """Builds one contract crate for wasm32v1-none.

    soroban-sdk >= 28 refuses to compile for wasm unless built by `stellar contract build`
    (stellar-cli >= 25.2), which post-processes the contract spec.  If stellar-cli is not
    available we still compile with cargo (setting the env var the CLI would set) to check
    that the code builds, but such a wasm must not be deployed.
    """

    def __init__(self, sdk_major: int | None, rep: Report):
        self.needs_cli = (sdk_major or 0) >= 28
        self.cli = stellar_cli_version()
        self.use_cli = bool(self.cli and self.cli[:3] >= (25, 2, 0)) and not extra_cargo_args()
        # extra environment for wasm builds only, e.g. SOROBAN_MODERNIZE_WASM_ENV="CARGO_UNSTABLE_BUILD_STD=core,alloc"
        self.env = dict(kv.split("=", 1) for kv in os.environ.get("SOROBAN_MODERNIZE_WASM_ENV", "").split() if "=" in kv)
        if self.needs_cli and not self.use_cli:
            rep.warn("soroban-sdk >= 28 must be built with `stellar contract build` (stellar-cli >= 25.2); "
                     "it is not available, so contracts are only *compile-checked* with cargo "
                     f"({SPEC_SHAKING_ENV}=1). Do not deploy those wasm files.")

    def build(self, root: Path, crate: Crate):
        if self.use_cli:
            cmd = ["stellar", "contract", "build", "--manifest-path", str(crate.manifest), "--package", crate.name]
            return run(cmd, root, env=self.env)
        cmd = ["cargo", "build", "--release", "--target", NEW_TARGET, "--manifest-path", str(crate.manifest),
               "--lib", *extra_cargo_args()]
        env = dict(self.env, **({SPEC_SHAKING_ENV: "1"} if self.needs_cli else {}))
        return run(cmd, root, env=env)


def offending_direct_dep(root: Path, crate: Crate, culprit: str, members: set[str]):
    """Find which direct dependency of a workspace crate brings `culprit` into the wasm build."""
    r = run(["cargo", "tree", "--manifest-path", str(crate.manifest), "--target", NEW_TARGET, "-e", "normal",
             "-i", culprit, "--prefix", "depth", "--charset", "ascii"], root)
    if r.returncode != 0:
        return []
    chain: list[str] = []
    found = []
    for line in r.stdout.splitlines():
        m = re.match(r"^(\d+)(\S+)", line)
        if not m:
            continue
        depth, name = int(m.group(1)), m.group(2)
        chain = chain[:depth] + [name]
        if name in members and depth >= 1:
            found.append((name, chain[depth - 1]))
    return found


# Newer semver-compatible releases that break old soroban crates: (error regex, crate, version)
KNOWN_PINS = [
    # soroban-env-host <= 21 testutils vs rand 0.8.6+ (ChaCha20Rng no longer a CryptoRng there)
    (r"soroban-env-host[\s\S]{0,2000}ChaCha20Rng|ChaCha20Rng[\s\S]{0,2000}soroban-env-host", "rand", "0.8.5"),
]


HOST_SDK_TESTUTILS_RE = re.compile(r"cannot find `testutils` in `crate`[\s\S]{0,300}soroban-sdk-")


def fix_host_sdk_testutils(ws: Workspace, root: Path, crates: list[Crate], rep: Report) -> bool:
    """A workspace proc-macro crate that (transitively) depends on soroban-sdk makes Cargo build a
    second, host-side soroban-sdk without `testutils`, while the shared soroban-sdk-macros has
    `testutils` on in test builds -> "cannot find `testutils` in `crate`" inside soroban-sdk.
    Fix: forward a `testutils` feature along that chain and enable it from dev-dependencies."""
    info = {}
    for c in crates:
        text = ws.read(c.manifest)
        data = toml_loads(text)
        deps = {}
        sdk_direct = False
        for d in iter_dep_entries(text):
            if d["kind"] != "dependencies":
                continue
            if d["package"] == "soroban-sdk":
                sdk_direct = True
            else:
                deps[d["package"]] = d
        info[c.name] = {"crate": c, "proc": bool(data.get("lib", {}).get("proc-macro")), "deps": deps,
                        "sdk": sdk_direct, "features": data.get("features", {})}
    members = set(info)
    reach: dict[str, bool] = {}

    def reaches_sdk(n, stack=()):
        if n in reach:
            return reach[n]
        if n in stack:
            return False
        r = info[n]["sdk"] or any(reaches_sdk(m, stack + (n,)) for m in info[n]["deps"] if m in members)
        reach[n] = r
        return r

    procs = [n for n in members if info[n]["proc"] and reaches_sdk(n)]
    if not procs:
        return False
    chain = set()

    def collect(n):
        if n in chain or not reaches_sdk(n):
            return
        chain.add(n)
        for m in info[n]["deps"]:
            if m in members:
                collect(m)

    for pm in procs:
        collect(pm)
    changed = False
    for n in sorted(chain):
        i = info[n]
        if "testutils" in i["features"]:
            continue
        fwd = (["soroban-sdk/testutils"] if i["sdk"] else []) + \
              [f"{i['deps'][m]['key']}/testutils" for m in sorted(i["deps"]) if m in chain]
        text = ws.read(i["crate"].manifest)
        line = f"testutils = {fmt_features(fwd)}\n"
        if re.search(r"^\s*\[features\]\s*$", text, re.M):
            text = re.sub(r"^(\s*\[features\]\s*\n)", lambda m: m.group(1) + line, text, count=1, flags=re.M)
        else:
            text = text.rstrip("\n") + "\n\n[features]\n" + line
        ws.write(i["crate"].manifest, text)
        rep.change(f"{rel(ws, i['crate'].manifest)}: added feature testutils = {fmt_features(fwd)}")
        changed = True
    for n, i in info.items():
        for pm in procs:
            if pm not in i["deps"]:
                continue
            text = ws.read(i["crate"].manifest)
            if any(d["kind"] == "dev-dependencies" and d["package"] == pm for d in iter_dep_entries(text)):
                continue
            if not any(d["kind"] == "dev-dependencies" and d["package"] == "soroban-sdk" for d in iter_dep_entries(text)):
                continue
            d = i["deps"][pm]
            if d["style"] == "table":
                continue
            line = text.splitlines(keepends=True)[d["line"]]
            spec_line = edit_dep_line(line, lambda inner: set_inline_field(inner, "features", '["testutils"]'))
            spec = spec_line.split("=", 1)[1].strip()
            text = add_dep(text, "dev-dependencies", d["key"], spec)
            ws.write(i["crate"].manifest, text)
            rep.change(f"{rel(ws, i['crate'].manifest)}: dev-dependency {d['key']} with `testutils` "
                       f"(host-side soroban-sdk needs it in test builds)")
            changed = True
    ws.flush()
    return changed


MUXED_REF_ERR_RE = re.compile(
    r"error\[E0277\]: the trait bound `soroban_sdk::MuxedAddress: From<&&[\w:]*Address>` is not satisfied\n"
    r"\s*-->\s*([^:\n]+):(\d+):(\d+)")


def fix_muxed_double_ref(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    """`client.transfer(&from, &to, ..)` with `to: &Address` gives `&&Address`, which (unlike
    `&Address`) does not convert into the new `MuxedAddress` parameter: drop one `&`."""
    changed = False
    for path, line, col in sorted(set(MUXED_REF_ERR_RE.findall(out)), key=lambda t: (t[0], -int(t[1]), -int(t[2]))):
        f = root / path
        if not f.exists():
            continue
        lines = ws.read(f).splitlines(keepends=True)
        L = lines[int(line) - 1]
        c = int(col) - 1
        if L[c:c + 1] == "&":
            lines[int(line) - 1] = L[:c] + L[c + 1:]
            ws.write(f, "".join(lines))
            rep.change(f"{rel(ws, f)}:{line}: dropped a `&` (MuxedAddress argument)")
            changed = True
    ws.flush()
    return changed


def enable_sdk_alloc(ws: Workspace, crate: Crate, rep: Report) -> bool:
    """`no global memory allocator found`: the contract uses `alloc` but soroban-sdk's `alloc`
    feature (which provides the allocator) is off -- newer SDKs no longer enable it implicitly."""
    text = ws.read(crate.manifest)
    lines = text.splitlines(keepends=True)
    for d in iter_dep_entries(text):
        if d["kind"] != "dependencies" or d["package"] != "soroban-sdk" or d["style"] == "table":
            continue
        line = lines[d["line"]]
        val = line.split("=", 1)[1].strip()
        inner = val.split("#")[0].strip()[1:-1] if val.startswith("{") else f"version = {val.split('#')[0].strip()}"
        feats = features_list(get_inline_field(inner, "features"))
        if "alloc" in feats:
            return False
        lines[d["line"]] = edit_dep_line(line, lambda i: set_inline_field(i, "features", fmt_features(feats + ["alloc"])))
        ws.write(crate.manifest, "".join(lines))
        ws.flush()
        rep.change(f"{rel(ws, crate.manifest)}: soroban-sdk feature `alloc` (provides the global allocator)")
        return True
    return False


DEPRECATED_ERR_RE = re.compile(r"error: use of deprecated [^\n]*\n\s*-->\s*([^:\n]+):\d+:\d+")


IMPLIED_DENY_RE = re.compile(r"`#\[deny\(([\w:]+)\)\]` implied by `#\[deny\(warnings\)\]`")


def allow_deprecated(ws: Workspace, root: Path, out: str, crates: list[Crate], rep: Report) -> bool:
    """Crates with #![deny(warnings)] turn the SDK's deprecations (and lints added by newer rustc)
    into errors; allow exactly the lints that fire."""
    changed = False
    lints = set(IMPLIED_DENY_RE.findall(out))
    if DEPRECATED_ERR_RE.search(out):
        lints.add("deprecated")
    if not lints:
        return False
    files = set(DEPRECATED_ERR_RE.findall(out)) | set(re.findall(r"^error: [^\n]*\n\s*-->\s*([^:\n]+):\d+:\d+", out, re.M))
    for path in sorted(files):
        f = (root / path).resolve()
        owner = max((c for c in crates if c.lib_rs and f.is_relative_to(c.manifest.parent.resolve())),
                    key=lambda c: len(c.manifest.parent.parts), default=None)
        if not owner:
            continue
        text = ws.read(owner.lib_rs)
        have = set()
        for m in re.finditer(r"#!\[allow\(([^\]]*)\)\]", text):
            have |= {x.strip() for x in m.group(1).split(",")}
        need = sorted(lints - have)
        if not need:
            continue
        m = re.match(r"((?:\s*(?://[^\n]*|#!\[[^\n]*\])\n)*)", text)
        pos = m.end() if m else 0
        line = (f"#![allow({', '.join(need)})] // soroban_modernize: lints that fire with the newer "
                "SDK/rustc under #![deny(warnings)]\n")
        ws.write(owner.lib_rs, text[:pos] + line + text[pos:])
        rep.change(f"{rel(ws, owner.lib_rs)}: #![allow({', '.join(need)})] (crate denies warnings)")
        changed = True
    ws.flush()
    return changed


RENAMED_FIELDS = {
    # soroban-token-sdk 26+: events::Approve
    ("Approve", "expiration_ledger"): "live_until_ledger",
}
FIELD_ERR_RE = re.compile(
    r"error\[E0(?:560|609|026)\]: (?:struct|no field|variant)[^`]*`([\w:]+)`[^`]*`(\w+)`[^\n]*\n\s*-->\s*([^:\n]+):(\d+):(\d+)")


def fix_renamed_fields(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    changed = False
    for a, b, path, line, col in FIELD_ERR_RE.findall(out):
        # E0560 "struct `S` has no field named `f`"; E0609 "no field `f` on type `S`"
        for struct, fld in ((a.split("::")[-1], b), (b.split("::")[-1], a)):
            new = RENAMED_FIELDS.get((struct, fld))
            if not new:
                continue
            f = root / path
            if not f.exists():
                continue
            lines = ws.read(f).splitlines(keepends=True)
            L = lines[int(line) - 1]
            c = int(col) - 1
            if L[c:c + len(fld)] == fld:
                rest = L[c + len(fld):]
                shorthand = not re.match(r"\s*:", rest)  # `Approve { expiration_ledger, .. }`
                repl = f"{new}: {fld}" if shorthand else new
                lines[int(line) - 1] = L[:c] + repl + rest
                ws.write(f, "".join(lines))
                rep.change(f"{rel(ws, f)}:{line}: {struct}.{fld} -> {new}")
                changed = True
    ws.flush()
    return changed


HASH_ERR_RE = re.compile(
    r"error\[(E0599|E0308)\]:([^\n]*)\n\s*-->\s*([^:\n]+):(\d+):(\d+)((?:\n(?!error)[^\n]*){0,25})")
HASH_CALL_RE = re.compile(r"\.\s*(keccak256|sha256)\s*\(")


XDR_HASH_ERR_RE = re.compile(
    r"error\[E0308\]: mismatched types\n\s*-->\s*([^:\n]+):(\d+):(\d+)((?:\n(?!error)[^\n]*){0,12})")


def fix_contract_id_hash(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    """stellar-xdr >= 23: ScAddress::Contract(ContractId(Hash)) -- `c.0` is now a ContractId."""
    changed = False
    for path, line, col, body in XDR_HASH_ERR_RE.findall(out):
        if not re.search(r"expected `&?\[u8; 32\]`, found `&?(soroban_sdk::)?(xdr::)?(Hash|ContractId)`", body):
            continue
        f = root / path
        if not f.exists():
            continue
        lines = ws.read(f).splitlines(keepends=True)
        L = lines[int(line) - 1]
        c = int(col) - 1
        m = re.match(r"(&?\s*[A-Za-z_]\w*(?:\.\w+)*\.0)\b(?!\.0)", L[c:])
        if not m:
            continue
        lines[int(line) - 1] = L[: c + m.end()] + ".0" + L[c + m.end():]
        ws.write(f, "".join(lines))
        rep.change(f"{rel(ws, f)}:{line}: `{m.group(1).strip()}` -> `{m.group(1).strip()}.0` (ScAddress::Contract wraps ContractId)")
        changed = True
    ws.flush()
    return changed


def fix_hash_types(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    """soroban-sdk >= 22: crypto().keccak256()/sha256() return `Hash<32>` instead of `BytesN<32>`.
    Where the compiler complains that a hash is used like a BytesN, append `.to_bytes()` to the
    hashing call that produced it (other uses, e.g. secp256k1_recover, need the Hash)."""
    edits: dict[Path, set[int]] = {}
    for code, msg, path, line, col, body in HASH_ERR_RE.findall(out):
        if "Hash<" not in msg + body:
            continue
        if code == "E0308" and not re.search(r"found (struct )?`[^`]*Hash<", body):
            continue
        f = (root / path) if not Path(path).is_absolute() else Path(path)
        if not f.exists() or not f.resolve().is_relative_to(root.resolve()):
            continue
        text = ws.read(f)
        lines = text.splitlines(keepends=True)
        line, col = int(line), int(col)
        if line > len(lines):
            continue
        off = sum(len(x) for x in lines[: line - 1]) + col - 1
        L = lines[line - 1]
        call_pos = None
        if code == "E0308":
            m = re.match(r"[\w.&()\s]*?\.\s*(keccak256|sha256)\s*\(", text[off:off + 200])
            if m and "\n" not in m.group(0) and ";" not in m.group(0):
                call_pos = off + m.end() - 1
            ident_m = re.match(r"&?\s*([A-Za-z_]\w*)", L[col - 1:])
        else:
            ident_m = re.search(r"([A-Za-z_]\w*)\s*\.\s*$", L[: col - 1])
        if call_pos is None and ident_m:
            ident = ident_m.group(1)
            decls = list(re.finditer(r"\blet\s+(?:mut\s+)?" + re.escape(ident) + r"\b[^=;]*=", text[:off]))
            if decls:
                d = decls[-1]
                semi = text.find(";", d.end())
                hm = HASH_CALL_RE.search(text, d.end(), semi if semi > 0 else len(text))
                if hm:
                    call_pos = hm.end() - 1
        if call_pos is None:
            continue
        close = find_matching(text, call_pos)
        if close > 0 and not text[close + 1:].lstrip().startswith(".to_bytes()"):
            edits.setdefault(f, set()).add(close + 1)
    for f, positions in edits.items():
        text = ws.read(f)
        for pos in sorted(positions, reverse=True):
            text = text[:pos] + ".to_bytes()" + text[pos:]
        ws.write(f, text)
        rep.change(f"{rel(ws, f)}: keccak256/sha256 result -> .to_bytes() x{len(positions)} (now returns Hash<32>)")
    ws.flush()
    return bool(edits)


def targeted_update(root: Path, out: str, members: set[str], tried: set[str], rep: Report) -> bool:
    """A third-party crate failed to compile: its locked version may predate this rustc
    (update it), or a too-new dependency breaks an old soroban crate (pin it back)."""
    progressed = False
    for pat, crate, ver in KNOWN_PINS:
        key = f"{crate}@{ver}"
        if key in tried or not re.search(pat, out):
            continue
        tried.add(key)
        r = run(["cargo", "update", "-p", crate, "--precise", ver], root)
        if r.returncode == 0:
            rep.change(f"Cargo.lock: pinned {crate} to {ver} (newer versions break old soroban crates)")
            progressed = True
    for culprit in COULD_NOT_COMPILE_RE.findall(out):
        if culprit in members or culprit in tried:
            continue
        tried.add(culprit)
        r = run(["cargo", "update", "-p", culprit], root)
        msg = r.stderr + r.stdout
        m = re.search(r"Updating\s+" + re.escape(culprit) + r"\s+v(\S+)\s+->\s+v(\S+)", msg)
        if r.returncode == 0 and m:
            rep.change(f"Cargo.lock: {culprit} {m.group(1)} -> {m.group(2)} (old version does not build)")
            progressed = True
    return progressed


def provide_optimized_wasms(root: Path, crates: list[Crate], rep: Report):
    """Tests often `contractimport!` `<name>.optimized.wasm`, which projects produce with
    `stellar contract optimize` in a Makefile.  Create those from the fresh builds."""
    for c in crates:
        crate_dir = c.manifest.parent
        for f in walk_files(crate_dir):
            if f.suffix != ".rs":
                continue
            for imp in CONTRACTIMPORT_RE.findall(f.read_text(errors="ignore")):
                target = (crate_dir / imp).resolve()
                tparts = target.parts
                if NEW_TARGET not in tparts:
                    continue
                tdir = Path(*tparts[: tparts.index(NEW_TARGET) + 1])
                stem = target.name.replace(".optimized.wasm", "").replace(".wasm", "")
                plain = tdir / "release" / f"{stem}.wasm"
                if plain == target or not plain.exists():
                    continue
                if any(cmd for _, cmd, _ in _script_wasm_sources(_repo_top(root), target.name)):
                    continue  # built by a recipe of its own (e.g. with other features): see provide_missing_import
                if target.exists() and target.stat().st_mtime >= plain.stat().st_mtime:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                how = "copied"
                if shutil.which("stellar"):
                    r = run(["stellar", "contract", "optimize", "--wasm", str(plain), "--wasm-out", str(target)], root)
                    if r.returncode == 0:
                        how = "stellar contract optimize"
                if how == "copied":
                    shutil.copyfile(plain, target)
                rep.change(f"{target.relative_to(root) if target.is_relative_to(root) else target}: "
                           f"created for contractimport! ({how})")


def order_contracts(contracts: list[Crate], crates: list[Crate] | None = None) -> list[Crate]:
    """Build contracts that others `contractimport!` first (also through library crates)."""
    crates = crates or contracts
    by_name = {c.name: c for c in crates}
    by_wasm = {c.name.replace("-", "_"): c for c in contracts}
    member_deps = {}
    imports = {}
    for c in crates:
        text = c.manifest.read_text()
        member_deps[c.name] = {d["package"] for d in iter_dep_entries(text)
                               if d["kind"] == "dependencies" and d["package"] in by_name}
        imps = set()
        for f in walk_files(c.manifest.parent):
            if f.suffix == ".rs":
                ftext = f.read_text(errors="ignore")
                if ("tests" in f.parts or f.stem.startswith("test") or f.stem.endswith("_test")
                        or ftext.lstrip().startswith("#![cfg(test)]")):
                    continue  # imports used only by tests don't constrain the wasm build order
                for imp in CONTRACTIMPORT_RE.findall(ftext):
                    imps.add(Path(imp).name.replace(".optimized.wasm", "").replace(".wasm", ""))
        imports[c.name] = imps

    def all_imports(n, seen=()):
        out = set(imports.get(n, ()))
        for m in member_deps.get(n, ()):
            if m not in seen:
                out |= all_imports(m, seen + (n,))
        return out

    deps = {c.name: {by_wasm[w].name for w in all_imports(c.name) if w in by_wasm and by_wasm[w] is not c}
            for c in contracts}
    out, seen = [], set()
    named = {c.name: c for c in contracts}

    def visit(n, stack=()):
        if n in seen or n in stack:
            return
        for d in sorted(deps[n]):
            visit(d, stack + (n,))
        seen.add(n)
        out.append(named[n])

    for c in contracts:
        visit(c.name)
    return out


# tests that failed only because a contractimport! wasm of another project (not built yet) was
# missing: root -> {"build_ok": bool, "failed": set, "deferred": {crate name: manifest}}
ROOT_STATE: dict[Path, dict] = {}

MISSING_IMPORT_RE = re.compile(
    r'No such file or directory \(os error 2\)\s*\n\s*--> ([^\n]+?):\d+:\d+[\s\S]{0,800}?contractimport!\s*\([\s|\d]*?file\s*=\s*"([^"]+)"')
WASM_MAP_RES = [
    # stellar contract optimize --wasm SRC --wasm-out DST   (possibly split over lines with `\`)
    re.compile(r'--wasm\s+(\S+\.wasm)[\s\\]+--wasm-out\s+(\S+\.wasm)'),
    re.compile(r'--wasm-out\s+(\S+\.wasm)[\s\\]+--wasm\s+(\S+\.wasm)'),  # reversed (dst, src)
    re.compile(r'\bcp\s+(?:-\w+\s+)?(\S+\.wasm)\s+(\S+)'),
]
BUILD_SCRIPT_NAMES = {"Makefile", "makefile", "GNUmakefile", "Taskfile.yml", "Taskfile.yaml", "justfile", "Justfile"}


def _repo_top(root: Path) -> Path:
    for d in [root, *root.parents]:
        if (d / ".git").exists():
            return d
    return root


def _built_wasms(top: Path) -> dict[str, list[Path]]:
    """stem -> wasm files built for NEW_TARGET anywhere below `top` (release and optimized dirs)."""
    out: dict[str, list[Path]] = {}
    for dirpath, dirnames, filenames in os.walk(top):
        dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", "deps", "build", "incremental",
                                                         ".fingerprint", "debug")]
        if NEW_TARGET not in Path(dirpath).parts:
            continue
        for f in filenames:
            if f.endswith(".wasm"):
                stem = f[: -len(".optimized.wasm")] if f.endswith(".optimized.wasm") else f[:-5]
                out.setdefault(stem, []).append(Path(dirpath) / f)
    for v in out.values():
        v.sort(key=lambda p: -p.stat().st_mtime)
    return out


def _script_wasm_sources(top: Path, wanted: str) -> list[tuple[str, list[str] | None, Path]]:
    """(source stem, cargo command or None, directory) for every place where the project's build
    scripts copy/optimize a wasm into a file named `wanted`.  The command is the `cargo rustc` /
    `cargo build` that precedes it in the same recipe (it may select features, so the plain build
    of the crate is not necessarily the same contract)."""
    import shlex
    found = []
    for f in walk_files(top):
        if f.name not in BUILD_SCRIPT_NAMES and f.suffix not in (".sh", ".mk"):
            continue
        text = f.read_text(errors="ignore").replace("\\\n", " ").replace("$$", "$")
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            for i, rx in enumerate(WASM_MAP_RES):
                for a, b in rx.findall(line):
                    src, dst = (b, a) if i == 1 else (a, b)
                    dname = Path(dst).name
                    if not (dname == wanted or (not dname.endswith(".wasm") and Path(src).name == wanted)):
                        continue
                    cmd = None
                    for j in range(idx - 1, max(-1, idx - 8), -1):
                        prev = lines[j].strip()
                        if not prev or prev.endswith(":") or WASM_MAP_RES[0].search(prev):
                            break
                        prev = re.sub(r"^-\s+", "", prev).strip("'\"")
                        if re.match(r"cargo\s+(rustc|build)\b", prev) and "$(" not in prev and "${" not in prev:
                            try:
                                cmd = shlex.split(prev)
                            except ValueError:
                                cmd = None
                            break
                    found.append((Path(src).name.replace(".optimized.wasm", ".wasm")[:-5], cmd, f.parent))
    return found


def _wasm_stem(c: Crate) -> str:
    return c.name.replace("-", "_")


def provide_missing_import(root: Path, crates: list[Crate], target: Path, sdk_major, rep: Report,
                           provided: set[Path]):
    """Try to create the wasm file a `contractimport!` refers to.  Returns ("ok", None) when the
    file now exists, ("pending", crate) when it can be made once `crate` has been built, or
    (None, None)."""
    if target.exists():
        return "ok", None
    name = target.name
    stem = name[: -len(".optimized.wasm")] if name.endswith(".optimized.wasm") else name[:-5]
    top = _repo_top(root)
    built = _built_wasms(top)
    contracts = {_wasm_stem(c): c for c in crates if c.is_contract}

    def place(src: Path, how_hint: str) -> bool:
        target.parent.mkdir(parents=True, exist_ok=True)
        how = "copied"
        if (".optimized." in name or "optimized" in target.parts) and shutil.which("stellar"):
            r = run(["stellar", "contract", "optimize", "--wasm", str(src), "--wasm-out", str(target)], root)
            if r.returncode == 0 and target.exists():
                how = "stellar contract optimize"
        if how == "copied":
            shutil.copyfile(src, target)
        provided.add(target)
        shown = target.relative_to(top) if target.is_relative_to(top) else target
        src_shown = src.relative_to(top) if src.is_relative_to(top) else src
        rep.change(f"{shown}: created for contractimport! from {src_shown} ({how}; {how_hint})")
        return True

    # the project's own recipe for this file (a feature-specific build, then optimize/copy)
    for src_stem, cmd, cwd in _script_wasm_sources(top, name):
        if not cmd:
            continue
        env = {SPEC_SHAKING_ENV: "1"} if (sdk_major or 0) >= 28 else {}
        r = run(cmd, cwd, env=env)
        if r.returncode != 0:
            rep.warn(f"{name}: the project's recipe `{' '.join(cmd)}` failed:\n" + tail_errors(r.stdout + r.stderr))
            continue
        files = _built_wasms(top).get(src_stem, [])
        files = [f for f in files if f.resolve() != target.resolve() and "release" in f.parts]
        if files:
            return ("ok", None) if place(files[0], f"rebuilt with `{' '.join(cmd[:2])} ...` from the build script") \
                else (None, None)
    # candidate source stems, best first
    cands: list[tuple[str, str]] = [(stem, "same name")]
    cands += [(s, "mapping in the project's build scripts") for s, cmd, _ in _script_wasm_sources(top, name) if not cmd]
    subs = sorted((s for s in contracts if len(s) >= 4 and s in stem and s != stem), key=len, reverse=True)
    if subs and (len(subs) == 1 or len(subs[0]) > len(subs[1])):
        cands.append((subs[0], f"crate `{contracts[subs[0]].name}` matches the file name"))
    for s, why in cands:
        files = [f for f in built.get(s, []) if f.resolve() != target.resolve()]
        if files:
            return ("ok", None) if place(files[0], why) else (None, None)
    for s, why in cands:
        if s in contracts:
            return "pending", contracts[s]

    # a library crate (no cdylib) that defines a contract: build it as a cdylib once
    for c in crates:
        if c.is_contract or _wasm_stem(c) != stem or not c.lib_rs:
            continue
        srcs = "".join(f.read_text(errors="ignore") for f in walk_files(c.manifest.parent) if f.suffix == ".rs")
        if "#[contract]" not in srcs and "#[contractimpl" not in srcs:
            continue
        env = {SPEC_SHAKING_ENV: "1"} if (sdk_major or 0) >= 28 else {}
        r = run(["cargo", "rustc", "--release", "--target", NEW_TARGET, "--manifest-path", str(c.manifest),
                 "--lib", "--crate-type", "cdylib", *extra_cargo_args()], root, env=env)
        if r.returncode == 0:
            built = _built_wasms(top)
            if built.get(stem):
                return ("ok", None) if place(built[stem][0], f"library crate `{c.name}` built as a cdylib") \
                    else (None, None)

    # last resort: a wasm with that name committed to the repository (built with the old SDK)
    r = run(["git", "ls-files", "*.wasm"], top)
    for line in (r.stdout.splitlines() if r.returncode == 0 else []):
        f = top / line
        if f.name == name and f.resolve() != target.resolve() and f.exists():
            place(f, "committed file; it was built with the OLD SDK, rebuild it if the project builds it")
            rep.warn(f"{target.name}: used the committed {line} for contractimport!; it was built with the old SDK")
            return "ok", None
    return None, None


def missing_imports(root: Path, out: str) -> list[Path]:
    targets = []
    for src, imp in MISSING_IMPORT_RE.findall(out):
        f = Path(src.strip())
        f = f if f.is_absolute() else (root / f)
        crate_dir = next((d for d in f.parents if (d / "Cargo.toml").exists()), root)
        t = (crate_dir / imp).resolve()
        if t not in targets:
            targets.append(t)
    return targets


def resolve_missing_imports(root: Path, crates: list[Crate], out: str, sdk_major, rep: Report,
                            provided: set[Path]):
    """("ok", None) if every missing contractimport! file could be created, ("pending", crate) if
    one needs `crate` built first, else (None, None)."""
    targets = missing_imports(root, out)
    if not targets:
        return None, None
    pending = None
    for t in targets:
        status, crate = provide_missing_import(root, crates, t, sdk_major, rep, provided)
        if status is None:
            return None, None
        if status == "pending":
            pending = pending or crate
    return ("pending", pending) if pending else ("ok", None)


def build_loop(ws: Workspace, root: Path, crates: list[Crate], sdk_major, rep: Report, max_iter=6) -> bool:
    members = {c.name: c for c in crates}
    contracts = order_contracts([c for c in crates if c.is_contract], crates)
    if not contracts:
        rep.warn("no cdylib crates found; nothing to build for wasm")
        return True
    all_ok = True
    builder = Builder(sdk_major, rep)
    seen: dict[str, str] = {}
    tried: set[str] = set()
    deferred: dict[str, tuple] = {}
    provided: set[Path] = set()
    n_ok = 0
    built_ok: set[str] = set()
    for c in contracts:
        if c.name in built_ok:
            continue
        for attempt in range(max_iter):
            r = builder.build(root, c)
            out = r.stdout + r.stderr
            if r.returncode == 0:
                n_ok += 1
                built_ok.add(c.name)
                rep.change(f"build {c.name} for {NEW_TARGET}: OK")
                provide_optimized_wasms(root, crates, rep)
                break
            if not STD_ERR_RE.search(out) and targeted_update(root, out, set(members), tried, rep):
                continue
            if not STD_ERR_RE.search(out) and (sdk_major or 0) >= 22 and fix_hash_types(ws, root, out, rep):
                continue
            if not STD_ERR_RE.search(out) and fix_renamed_fields(ws, root, out, rep):
                continue
            if not STD_ERR_RE.search(out) and allow_deprecated(ws, root, out, crates, rep):
                continue
            if not STD_ERR_RE.search(out) and fix_muxed_double_ref(ws, root, out, rep):
                continue
            if not STD_ERR_RE.search(out) and apply_hint_fixes(ws, root, out, c, False, sdk_major, rep, tried, crates):
                continue
            if "no global memory allocator found" in out and enable_sdk_alloc(ws, c, rep):
                continue
            if not STD_ERR_RE.search(out) and MISSING_IMPORT_RE.search(out):
                status, dep = resolve_missing_imports(root, crates, out, sdk_major, rep, provided)
                if status == "ok":
                    continue  # the imported wasm exists now: retry
                # an imported contract may be built later in this loop: retry this one after the
                # others, as long as some build or file has succeeded since its last attempt
                mark = (n_ok, len(provided))
                if deferred.get(c.name) != mark:
                    deferred[c.name] = mark
                    contracts.append(c)
                    break
            if not STD_ERR_RE.search(out):
                errs = tail_errors(out)
                if errs in seen:
                    rep.warn(f"build {c.name} for {NEW_TARGET} FAILED (same error as {seen[errs]})")
                else:
                    seen[errs] = c.name
                    rep.warn(f"build {c.name} for {NEW_TARGET} FAILED:\n" + errs + hints(out))
                all_ok = False
                break
            if "feature is not supported on 'wasm' target" in out or "testutils' feature is not supported" in out:
                chain = testutils_chain(ws, c, members)
                rep.warn(f"build {c.name} for {NEW_TARGET} FAILED: soroban-sdk `testutils` (needs std) is enabled "
                         f"for the wasm build" + (f" via {chain}" if chain else "")
                         + "; make that a dev-dependency or put it behind a cargo feature")
                all_ok = False
                break
            culprits = [x for x in COULD_NOT_COMPILE_RE.findall(out)]
            fixed = False
            for culprit in culprits:
                culprit = culprit.split(" ")[0]
                if culprit in members:
                    cr = members[culprit]
                    if cr.lib_rs and not re.search(r"no_std", ws.read(cr.lib_rs)):
                        t = ws.read(cr.lib_rs)
                        ws.write(cr.lib_rs, "#![no_std]\n#[cfg(test)]\nextern crate std;\n" + t)
                        ws.flush()
                        rep.change(f"{rel(ws, cr.lib_rs)}: added #![no_std]")
                        fixed = True
                    continue
                for member, direct in offending_direct_dep(root, c, culprit, set(members)):
                    if direct in members or direct in SDK_FAMILY or direct.startswith("soroban-env"):
                        continue  # members are handled on their own; never touch the SDK's features
                    if not default_features_enable_std(root, direct):
                        continue  # its default features don't pull std; disabling them would not help
                    m = members[member].manifest
                    if set_default_features_false(ws, m, direct, rep):
                        fixed = True
                    else:
                        # maybe declared in [workspace.dependencies]
                        rm = root / "Cargo.toml"
                        if set_default_features_false(ws, rm, direct, rep):
                            fixed = True
                if not fixed:
                    rep.warn(f"{c.name}: `{culprit}` needs std on {NEW_TARGET} and could not be fixed automatically "
                             f"(see `cargo tree -i {culprit} --target {NEW_TARGET} -e features`)")
            if not fixed:
                rep.warn(f"build {c.name} still fails:\n" + tail_errors(out))
                all_ok = False
                break
            ws.flush()
        else:
            all_ok = False
    return all_ok


# --------------------------------------------------------------------------
# automatic fixes for errors that have a documented, mechanical migration
# --------------------------------------------------------------------------

HINT_FIX_MARK = "soroban_modernize"


def _error_locations(out: str, rx: str, root: Path):
    """(file, 1-based line) of the `-->` location following each error matching `rx`."""
    locs = []
    for m in re.finditer(rx + r"[^\n]*\n\s*--> ([^\n]+?):(\d+):\d+", out):
        f = Path(m.group(m.lastindex - 1).strip())
        f = f if f.is_absolute() else root / f
        if f.exists() and f.is_relative_to(root) and (f, int(m.group(m.lastindex))) not in locs:
            locs.append((f, int(m.group(m.lastindex))))
    return locs


def _item_bounds(text: str, start: int) -> tuple[int, int]:
    """[begin, end) of the item whose `fn`/`impl` keyword is at `start`, including the doc
    comments and attributes above it and the matching closing brace."""
    begin = text.rfind("\n", 0, start) + 1
    while True:  # extend upwards over attributes, doc comments and blank lines
        prev_end = begin - 1
        if prev_end <= 0:
            break
        prev_begin = text.rfind("\n", 0, prev_end) + 1
        line = text[prev_begin:prev_end].strip()
        if line.startswith(("#[", "///", "//")) or (line.endswith("]") and line.startswith("#")):
            begin = prev_begin
        else:
            break
    i = text.index("{", start)
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                end = j + 1
                if text[end:end + 1] == "\n":
                    end += 1
                return begin, end
    raise ValueError("unbalanced braces")


def fix_removed_spendable_balance(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    """`spendable_balance` is no longer part of the token interface: drop it from impls."""
    changed = False
    for f, line in _error_locations(out, r"error\[E0407\]: method `spendable_balance` is not a member of trait", root):
        text = ws.read(f)
        line_start = sum(len(l) + 1 for l in text.split("\n")[: line - 1])
        k = text.find("fn spendable_balance", max(0, line_start - 200))
        if k < 0:
            continue
        b, e = _item_bounds(text, k)
        head, tail = text[:b], text[e:]
        if head.endswith("\n\n") and tail.lstrip(" \t").startswith("\n"):
            tail = tail.lstrip(" \t")[1:]
        ws.write(f, head + tail)
        rep.change(f"{rel(ws, f)}: removed `fn spendable_balance` (no longer in the token interface)")
        changed = True
    return changed


def fix_missing_trust(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    """soroban-sdk 29 added `trust` to StellarAssetInterface.  A contract implementing that
    interface itself has no trustlines, so add the no-op the SAC uses for contract addresses."""
    changed = False
    for f, line in _error_locations(out, r"error\[E0046\]: not all trait items implemented, missing: `trust`", root):
        text = ws.read(f)
        lines = text.split("\n")
        line_start = sum(len(l) + 1 for l in lines[: line - 1])
        k = text.find("impl", line_start)
        if k < 0 or f"{HINT_FIX_MARK}: StellarAssetInterface::trust" in text:
            continue
        b, e = _item_bounds(text, k)
        close = text.rfind("}", b, e)
        indent = re.match(r"\s*", text[text.rfind("\n", 0, k) + 1:]).group(0) + "    "
        add = (f"{indent}// {HINT_FIX_MARK}: StellarAssetInterface::trust (soroban-sdk >= 29). This contract\n"
               f"{indent}// has no trustlines, so like the SAC for contract addresses this is a no-op.\n"
               f"{indent}// TODO: review: {SDK_DOCS}token/trait.StellarAssetInterface.html#tymethod.trust\n"
               f"{indent}fn trust(_env: soroban_sdk::Env, _addr: soroban_sdk::Address) {{}}\n")
        ls = text.rfind("\n", 0, close) + 1
        if text[ls:close].strip():  # `}` shares its line with code: put it on a line of its own
            text, close = text[:close] + "\n" + text[close:], close + 1
            ls = close
        sep = "" if text[:ls].endswith("\n\n") else "\n"
        ws.write(f, text[:ls] + sep + add + text[ls:])
        rep.change(f"{rel(ws, f)}: added a no-op `fn trust` (StellarAssetInterface, soroban-sdk >= 29); review it")
        changed = True
    return changed


def fix_nonexhaustive_sdk_match(ws: Workspace, root: Path, manifest: Path, tests: bool, sdk_major,
                                rep: Report) -> bool:
    """New soroban-sdk enum variants (ContractExecutable::ExternalRef, v28): take rustc's own
    suggestion for the missing match arm and make it reject the new variant (what the migration
    guide recommends for accounts that only authorized Wasm deployments)."""
    cmd = ["cargo", "check", "--message-format=json", "--manifest-path", str(manifest)]
    cmd += ["--all-targets"] if tests else ["--lib", "--target", NEW_TARGET]
    env = {SPEC_SHAKING_ENV: "1"} if (sdk_major or 0) >= 28 else {}
    r = run(cmd, root, env=env)
    edits: dict[Path, list[tuple[int, int, str]]] = {}
    for line in r.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        d = msg.get("message") or {}
        if msg.get("reason") != "compiler-message" or (d.get("code") or {}).get("code") != "E0004":
            continue
        if "soroban_sdk::" not in d.get("message", ""):
            continue
        for ch in d.get("children", []):
            for sp in ch.get("spans", []):
                repl = sp.get("suggested_replacement")
                if not repl or "todo!()" not in repl:
                    continue
                what = "ContractExecutable::ExternalRef" if "ExternalRef" in repl else "this soroban-sdk variant"
                repl = repl.replace("todo!()", f'panic!("{what} is not supported (added in a newer soroban-sdk; '
                                               f'{HINT_FIX_MARK}: review)")')
                f = Path(sp["file_name"])
                f = f if f.is_absolute() else root / f
                if f.is_relative_to(root):
                    edits.setdefault(f, []).append((sp["byte_start"], sp["byte_end"], repl))
            if any(f for f in edits):
                break
    for f, es in edits.items():
        data = ws.read(f).encode()
        for a, b, repl in sorted(set(es), reverse=True):
            data = data[:a] + repl.encode() + data[b:]
        ws.write(f, data.decode())
        rep.change(f"{rel(ws, f)}: added match arm(s) rejecting new soroban-sdk enum variants; review them")
    return bool(edits)



# ---- user-defined types named like a soroban-sdk type (`Hash`, `Duration`, `Fp`, `G1Affine`, ...)

RESERVED_TYPE_RE = re.compile(r"type `(?:r#)?(\w+)` conflicts with a soroban_sdk type")
SPEC_TYPE_NAME_LIMIT = 60


def _code_mask(text: str) -> list[bool]:
    """True for every character of `text` that is Rust code (not inside a comment, string or
    char literal)."""
    mask = [True] * len(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
        elif c == "r" and re.match(r'r(#*)"', text[i:i + 10]) and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            hashes = re.match(r'r(#*)"', text[i:]).group(1)
            end = text.find('"' + hashes, i + 2 + len(hashes))
            j = n if end < 0 else end + 1 + len(hashes)
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            j += 1
        elif c == "'" and re.match(r"'(\\.|[^\\'])'", text[i:i + 12]):
            j = i + len(re.match(r"'(\\.[^']*|[^\\'])'", text[i:i + 12]).group(0))
        else:
            i += 1
            continue
        for k in range(i, min(j, n)):
            mask[k] = False
        i = j
    return mask


def _crate_of(path: Path, crates: list[Crate]) -> Crate | None:
    best = None
    for c in crates:
        d = c.manifest.parent
        if path.is_relative_to(d) and (best is None or len(d.parts) > len(best.manifest.parent.parts)):
            best = c
    return best


def rename_reserved_type(ws: Workspace, root: Path, crates: list[Crate], name: str, rep: Report) -> bool:
    """Rename a #[contracttype]/#[contracterror]/#[contractevent] type whose name is reserved by
    soroban-sdk to `<crate name>_<name>` (the convention for this script), and every reference to
    it in the workspace."""
    defn_rx = re.compile(r"((?:#\[[^\]]*\]\s*)*)(pub(?:\([^)]*\))?\s+)?(struct|enum)\s+" + name + r"\b")
    owner = None
    for c in crates:
        for f in walk_files(c.manifest.parent):
            if f.suffix != ".rs" or _crate_of(f, crates) is not c:
                continue
            for m in defn_rx.finditer(ws.read(f)):
                if re.search(r"#\[\s*(soroban_sdk::)?contract(type|error|event)\b", m.group(1) or ""):
                    owner = owner or (c, f)
    if owner is None:
        return False
    crate, def_file = owner
    lib = crate.name.replace("-", "_")
    new = f"{lib}_{name}"
    if len(new) > SPEC_TYPE_NAME_LIMIT:
        rep.warn(f"{name}: `{new}` is longer than the {SPEC_TYPE_NAME_LIMIT} characters a contract spec allows; "
                 f"rename `{name}` by hand")
        return False
    # modules of the owning crate (paths starting with them are local)
    local_mods = set()
    for f in walk_files(crate.manifest.parent):
        if f.suffix == ".rs" and _crate_of(f, crates) is crate:
            local_mods |= set(re.findall(r"\bmod\s+(\w+)", ws.read(f)))
    local_heads = {"crate", "self", "super"} | local_mods

    changed_files = []
    for c in crates:
        same_crate = c is crate
        heads = (local_heads if same_crate else set()) | {lib}
        for f in walk_files(c.manifest.parent):
            if f.suffix != ".rs" or _crate_of(f, crates) is not c:
                continue
            text = ws.read(f)
            if not re.search(r"\b" + name + r"\b", text):
                continue
            mask = _code_mask(text)
            code = "".join(ch if mask[i] else " " for i, ch in enumerate(text))
            defines = same_crate and bool(defn_rx.search(code))
            imported_local = imported_foreign = glob_local = False
            for u in re.finditer(r"\buse\s+([^;]+);", code):
                body = re.sub(r"\s+", "", u.group(1))
                head = body.split("::")[0].lstrip(":")
                local = head in heads
                if re.search(r"(^|::|\{|,)" + name + r"(?:as\w+)?($|,|\})", body):
                    imported_local |= local
                    imported_foreign |= not local
                elif body.endswith("*") and local:
                    glob_local = True
            bare_local = defines or imported_local or (glob_local and not imported_foreign)
            out, last, n = [], 0, 0
            for m in re.finditer(r"(?<![\w.])((?:(?:r#)?\w+\s*::\s*)*)" + name + r"\b", code):
                start = m.start() + len(m.group(1))
                prefix = re.sub(r"\s+", "", m.group(1))
                if prefix:
                    head = prefix.split("::")[0]
                    ok = head in heads and head != "Self"
                else:
                    before = code[max(0, start - 12):start]
                    ok = bare_local and not re.search(r"\btype\s+$", before)
                if not ok:
                    continue
                out.append(text[last:start] + new)
                last = start + len(name)
                n += 1
            if not n:
                continue
            text = "".join(out) + text[last:]
            if f == def_file:
                text = re.sub(r"((?:#\[[^\]]*\]\s*)*)((?:pub(?:\([^)]*\))?\s+)?(?:struct|enum)\s+" + new + r"\b)",
                              lambda m: m.group(1) + "#[allow(non_camel_case_types)]\n" + m.group(2)
                              if "non_camel_case_types" not in m.group(1) else m.group(0), text, count=1)
            ws.write(f, text)
            changed_files.append(f"{rel(ws, f)} x{n}")
    if changed_files:
        rep.change(f"renamed type `{name}` (reserved by soroban-sdk) to `{new}`: " + ", ".join(changed_files))
        rep.warn(f"`{name}` is now `{new}`: its name in the contract spec changed, so regenerate clients/bindings")
    return bool(changed_files)


def fix_reserved_type_names(ws: Workspace, root: Path, out: str, crates: list[Crate], rep: Report, tried: set) -> bool:
    changed = False
    for name in dict.fromkeys(RESERVED_TYPE_RE.findall(out)):
        if ("reserved", name) in tried:
            continue
        tried.add(("reserved", name))
        changed |= rename_reserved_type(ws, root, crates, name, rep)
    return changed

def apply_hint_fixes(ws: Workspace, root: Path, out: str, crate: Crate | None, tests: bool, sdk_major,
                     rep: Report, tried: set, crates: list[Crate] | None = None) -> bool:
    """Apply the automatic fix for each hint that matches `out`.  Returns True if anything changed
    (the caller retries the build)."""
    changed = False
    if "`spendable_balance` is not a member of trait" in out and "spendable" not in tried:
        tried.add("spendable")
        changed |= fix_removed_spendable_balance(ws, root, out, rep)
    if re.search(r"missing: `trust`", out) and "trust" not in tried:
        tried.add("trust")
        changed |= fix_missing_trust(ws, root, out, rep)
    if (re.search(r"non-exhaustive patterns: `soroban_sdk::", out) and crate is not None
            and ("e0004", crate.name, tests) not in tried):
        tried.add(("e0004", crate.name, tests))
        changed |= fix_nonexhaustive_sdk_match(ws, root, crate.manifest, tests, sdk_major, rep)
    if crates and RESERVED_TYPE_RE.search(out):
        changed |= fix_reserved_type_names(ws, root, out, crates, rep, tried)
    if changed:
        ws.flush()
    return changed


HINTS = [
    (r"conflicts with a soroban_sdk type and cannot be used as a user-defined type",
     "soroban-sdk reserves the names of its own types (Hash, Duration, Fp, G1Affine, ...) in contract specs; "
     "the script renames the user type to `<crate>_<Type>` when it can"),
    (r"non-exhaustive patterns: `soroban_sdk::",
     "a soroban-sdk enum gained variants (e.g. ContractExecutable::ExternalRef); add the missing match arms"),
    (r"no associated function or constant named `random` found for struct `soroban_sdk::Address`",
     "Address::random(&env) is now Address::generate(&env) (with `use soroban_sdk::testutils::Address as _;`)"),
    (r"`spendable_balance` is not a member of trait",
     "spendable_balance was removed from the token interface; delete that method from the impl"),
    (r"undefined symbol: CERTORA_",
     "old Certora (solana-cvt) harness externs can't be linked for a deployable wasm; build with the "
     "prover's settings or port the harness to cvlr / cvlr-soroban"),
    (r"cannot find `testutils` in `crate`",
     "a proc-macro dependency itself depends on soroban-sdk, so Cargo builds a second host-side "
     "soroban-sdk without `testutils`; give that crate a `testutils` feature forwarding to "
     "soroban-sdk/testutils and enable it from [dev-dependencies]"),
    (r"unresolved import `soroban_sdk::xdr::\w+`",
     "the XDR definitions changed with the newer stellar-xdr; adapt the code to the renamed/removed type"),
    (r"missing: `trust`",
     "soroban-sdk 29 added `fn trust(env: Env, addr: Address)` to StellarAssetInterface; implement it "
     "(a no-op is what the SAC does for contract addresses)"),
    (r"this (method|function) takes \d+ arguments? but \d+ arguments? (was|were) supplied",
     "an API changed signature; if it belongs to a third-party crate the script upgraded, see its changelog"),
    (r"unresolved imports? `crate::[\w:]*::\w+`[\s\S]{0,400}no `\w+` in `[\w:]*`",
     "if that module comes from `contractimport!`: since soroban-sdk 28 the contract spec is shaken: types that only appear in old-style events "
     "(published with events().publish) are no longer in the wasm, so `contractimport!` can't "
     "generate them; declare them with #[contractevent] or share them through a Rust crate"),
    (r"Result<Result<_, _>, Result<Error, \.\.\.>>|Result<\w+, InvokeError>",
     "`try_*` client methods now return Result<Result<T, ConversionError>, Result<E, InvokeError>>; "
     "adapt helpers that unpack them"),
    (r"found `&(soroban_sdk::)?(xdr::)?Hash`",
     "xdr::ScAddress::Contract now wraps a ContractId(Hash): use `.0.0` instead of `.0`"),
    (r"generating values like addresses is unavailable inside a contract function",
     "newer SDKs forbid Address::generate()/random test values inside contract functions; "
     "generate them in the test and pass them in"),
    (r"`__SPEC_XDR_TYPE_\w+` is defined multiple times",
     "duplicate contract spec entries in an imported wasm: build the imported contracts with "
     "`stellar contract build` (stellar-cli >= 25.2), which de-duplicates/shakes the spec"),
    (r"failed to select a version",
     "a dependency (see the `... required by package` chain) is tied to a different soroban-sdk "
     "release; pick an --sdk version it supports, or upgrade/replace it"),
    (r"legacy_events_all",
     "since soroban-sdk 23 env.events().all() only holds the events of the most recent top-level "
     "invocation, so any contract call (even a balance query) between the action and the event "
     "check clears them; read the events right after the call"),
    (r"left: \[ContractEvent \{|right: \[ContractEvent \{",
     "since soroban-sdk 23 env.events().all() only holds the events of the most recent top-level "
     "invocation (it used to accumulate); assert right after each call"),
    (r"`ContractEvents`",
     "env.events().all() now returns `ContractEvents`: use `.events()` for the raw XDR list, "
     "`.filter_by_contract(&id)`, or compare against #[contractevent] values"),
    (r"MuxedAddress",
     "token `transfer` now takes `MuxedAddress` for `to`; use `to.address()` to get the Address"),
    (r"requires stellar-cli",
     "soroban-sdk >= 28 must be built with `stellar contract build` (stellar-cli >= 25.2)"),
    (r"no method named `(register_contract|deploy)`",
     "use `env.register(Contract, ctor_args)` / `deployer().with_..().deploy_v2(hash, ctor_args)`"),
    (r"symbol `\w+` is already defined",
     "two #[contractimpl]s exporting the same function end up in one wasm: gate the extra contract "
     "behind a cargo feature or move it to its own crate (this is a pre-existing problem, not a migration issue)"),
    (r"BinaryReaderError|Error\(WasmVm, InvalidAction\)",
     "newer hosts validate uploaded Wasm: tests that upload empty/fake bytes via upload_contract_wasm "
     "must upload a real contract Wasm"),
    (r"Error\(Budget, ExceededLimit\)",
     "tests exceed the default budget; call `env.cost_estimate().budget().reset_unlimited()`"),
    (r"No such file or directory \(os error 2\)[\s\S]{0,400}contractimport",
     "a `contractimport!` wasm file is missing: build the imported contract first (`stellar contract build`)"),
    (r"cannot transmute between types of different sizes",
     "an old dependency in Cargo.lock does not compile with this rustc; `cargo update -p <crate>`"),
    (r"unresolved import `soroban_sdk::testutils",
     "the crate needs `soroban-sdk = { ..., features = [\"testutils\"] }` in [dev-dependencies]"),
]


MIGRATING = "https://docs.rs/soroban-sdk/latest/soroban_sdk/_migrating/"
SDK_DOCS = "https://docs.rs/soroban-sdk/latest/soroban_sdk/"
# where each hint's change is documented (keyed by the HINTS pattern)
HINT_DOCS = {
    r"non-exhaustive patterns: `soroban_sdk::": MIGRATING + "v28_check_auth_executable/index.html",
    r"no associated function or constant named `random` found for struct `soroban_sdk::Address`":
        SDK_DOCS + "testutils/trait.Address.html",
    r"`spendable_balance` is not a member of trait": SDK_DOCS + "token/trait.TokenInterface.html",
    r"unresolved import `soroban_sdk::xdr::\w+`": "https://github.com/stellar/rs-stellar-xdr/releases",
    r"missing: `trust`": SDK_DOCS + "token/trait.StellarAssetInterface.html#tymethod.trust",
    r"unresolved imports? `crate::[\w:]*::\w+`[\s\S]{0,400}no `\w+` in `[\w:]*`":
        MIGRATING + "v28_spec_shaking/index.html",
    r"Result<Result<_, _>, Result<Error, \.\.\.>>|Result<\w+, InvokeError>": SDK_DOCS + "enum.InvokeError.html",
    r"found `&(soroban_sdk::)?(xdr::)?Hash`": SDK_DOCS + "xdr/enum.ScAddress.html",
    r"`__SPEC_XDR_TYPE_\w+` is defined multiple times": MIGRATING + "v30_duplicate_names/index.html",
    r"legacy_events_all": MIGRATING + "v25_event_testing/index.html",
    r"left: \[ContractEvent \{|right: \[ContractEvent \{": MIGRATING + "v25_event_testing/index.html",
    r"`ContractEvents`": MIGRATING + "v25_event_testing/index.html",
    r"MuxedAddress": "https://docs.rs/soroban-token-sdk/latest/soroban_token_sdk/_migrating/index.html",
    r"requires stellar-cli": MIGRATING + "v30_cli_version/index.html",
    r"no method named `(register_contract|deploy)`": MIGRATING + "index.html#migrating-from-v21-to-v22",
    r"Error\(Budget, ExceededLimit\)": MIGRATING + "v25_resource_limits/index.html",
}
GENERIC_DOCS = (f"migration guide: {MIGRATING}index.html, "
                "release notes: https://github.com/stellar/rs-soroban-sdk/releases")


def hints(out: str) -> str:
    hs = [(h, HINT_DOCS.get(pat)) for pat, h in HINTS if re.search(pat, out)]
    lines = "".join(f"\n      hint: {h}" + (f"\n            docs: {d}" if d else "") for h, d in hs)
    if not hs and re.search(r"error\[E0(061|308|407|425|432|433|46|599|609|576)\]", out) and "soroban_sdk" in out:
        lines += f"\n      hint: if this comes from a soroban-sdk API change, see the {GENERIC_DOCS}"
    return lines


def tail_errors(out: str, n=40) -> str:
    lines = out.splitlines()
    if any(" panicked at " in l or re.match(r"^test .* FAILED$", l) for l in lines) and \
            not any(l.startswith("error[") for l in lines):
        # test *run* failure: show failing tests and their panic messages
        sel = [l for l in lines if re.match(r"^test .* FAILED$", l)][:15]
        for i, l in enumerate(lines):
            if " panicked at " in l:
                sel.extend(x[:300] for x in lines[i : i + 4] if not x.startswith("stack backtrace"))
            if len(sel) > n:
                break
        if sel:
            return "\n".join("      " + l for l in sel[:n])
    idx = [i for i, l in enumerate(lines) if l.startswith("error")]
    if not idx:
        return "\n".join("      " + l for l in lines[-n:])
    sel, last = [], -1
    for i in idx:
        if i < last:
            continue
        j = i + 1
        while j < len(lines) and j < i + 10 and not lines[j].startswith(("error", "warning")):
            j += 1
        sel.extend(lines[i:j])
        last = j
        if len(sel) >= n:
            break
    more = len(idx) - sum(1 for l in sel if l.startswith("error"))
    return "\n".join("      " + l for l in sel[:n]) + (f"\n      ... and {more} more error line(s)" if more > 0 else "")


LEGACY_EVENTS_FN = """
// Added by soroban_modernize.py: since soroban-sdk 23, `env.events().all()` returns
// `ContractEvents` (XDR events). This rebuilds the old `Vec<(Address, Vec<Val>, Val)>`
// so the existing assertions keep working. Consider migrating to #[contractevent] types.
#[allow(dead_code)]
fn legacy_events_all(
    env: &soroban_sdk::Env,
) -> soroban_sdk::Vec<(soroban_sdk::Address, soroban_sdk::Vec<soroban_sdk::Val>, soroban_sdk::Val)> {
    use soroban_sdk::{testutils::Events as _, xdr, Address, TryFromVal, Val, Vec};
    let mut out = Vec::new(env);
    for e in env.events().all().events() {
        if let (Some(cid), xdr::ContractEventBody::V0(body)) = (&e.contract_id, &e.body) {
            let addr = Address::try_from_val(env, &xdr::ScAddress::Contract(cid.clone())).unwrap();
            let mut topics = Vec::<Val>::new(env);
            for t in body.topics.iter() {
                topics.push_back(Val::try_from_val(env, t).unwrap());
            }
            out.push_back((addr, topics, Val::try_from_val(env, &body.data).unwrap()));
        }
    }
    out
}
"""

CONTRACT_EVENTS_ERR_RE = re.compile(
    r"error\[E0\d+\]:[^\n]*`ContractEvents`[^\n]*\n\s*-->\s*([^:\n]+):\d+:\d+")
EVENTS_ALL_RE = re.compile(r"(&?)\b((?:self\.)?[A-Za-z_][\w.]*?)\.events\(\)\s*\.all\(\)")


def fix_legacy_events(ws: Workspace, root: Path, out: str, rep: Report) -> bool:
    files = {root / f for f in CONTRACT_EVENTS_ERR_RE.findall(out)}
    changed = False
    for f in sorted(files):
        if not f.exists():
            continue
        text = ws.read(f)
        if "fn legacy_events_all(" in text:
            continue
        new, n = EVENTS_ALL_RE.subn(lambda m: f"legacy_events_all(&{m.group(2)})", text)
        if not n:
            continue
        # the helper goes after the leading `use`/attribute block of the file
        ws.write(f, new.rstrip("\n") + "\n" + LEGACY_EVENTS_FN)
        rep.change(f"{rel(ws, f)}: env.events().all() -> legacy_events_all(&env) x{n} (helper added to the file)")
        changed = True
    ws.flush()
    return changed


def check_tests(ws: Workspace, root: Path, crates: list[Crate], run_tests: bool, sdk_major, rep: Report) -> bool:
    """Compile the tests of every package separately (one broken package must not hide the
    errors of the others), apply automatic fixes, then optionally run the whole suite."""
    members = {c.name for c in crates}
    tried: set[str] = set()
    provided: set[Path] = set()
    failed = []
    seen: dict[str, str] = {}
    for c in crates:
        cmd = ["cargo", "test", "--no-run", "--manifest-path", str(c.manifest), "-p", c.name]
        for attempt in range(6):
            r = run(cmd, root, capture=True)
            out = r.stdout + r.stderr
            if r.returncode == 0:
                break
            if (sdk_major or 0) >= 23 and fix_legacy_events(ws, root, out, rep):
                continue
            if targeted_update(root, out, members, tried, rep):
                continue
            if (sdk_major or 0) >= 22 and fix_hash_types(ws, root, out, rep):
                continue
            if (sdk_major or 0) >= 23 and fix_contract_id_hash(ws, root, out, rep):
                continue
            if fix_renamed_fields(ws, root, out, rep):
                continue
            if allow_deprecated(ws, root, out, crates, rep):
                continue
            if fix_muxed_double_ref(ws, root, out, rep):
                continue
            if MISSING_IMPORT_RE.search(out):
                status, _ = resolve_missing_imports(root, crates, out, sdk_major, rep, provided)
                if status == "ok":
                    continue
            if apply_hint_fixes(ws, root, out, c, True, sdk_major, rep, tried, crates):
                continue
            if HOST_SDK_TESTUTILS_RE.search(out) and "host_testutils" not in tried:
                tried.add("host_testutils")
                if fix_host_sdk_testutils(ws, root, crates, rep):
                    continue
            break
        if r.returncode == 0:
            rep.change(f"tests of {c.name} compile")
        else:
            failed.append(c.name)
            st = ROOT_STATE.setdefault(root, {"failed": set(), "deferred": {}, "build_ok": True})
            st["failed"].add(c.name)
            if MISSING_IMPORT_RE.search(out):
                st["deferred"][c.name] = (c.manifest, cmd)
            errs = tail_errors(out)
            if errs in seen:
                rep.warn(f"tests of {c.name} do not compile (same errors as {seen[errs]})")
            else:
                seen[errs] = c.name
                rep.warn(f"tests of {c.name} do not compile:\n" + errs + hints(out))
    if not run_tests or len(failed) == len(crates):
        return not failed
    cmd = ["cargo", "test", "--workspace", "--no-fail-fast"]
    for f in failed:
        cmd += ["--exclude", f]
    r = run(cmd, root, capture=True)
    out = r.stdout + r.stderr
    results = re.findall(r"test result: \w+\. (\d+) passed; (\d+) failed", out)
    passed = sum(int(a) for a, _ in results)
    nfail = sum(int(b) for _, b in results)
    if r.returncode == 0:
        rep.change(f"cargo test: {passed} passed" + (f" (excluding {', '.join(failed)})" if failed else ""))
    else:
        rep.warn(f"cargo test: {passed} passed, {nfail} failed"
                 + (f" (excluding {', '.join(failed)})" if failed else "") + ":\n" + tail_errors(out) + hints(out))
    return r.returncode == 0 and not failed


def is_workspace(root: Path) -> bool:
    try:
        return "workspace" in toml_loads((root / "Cargo.toml").read_text())
    except Exception:  # noqa: BLE001
        return False


def rel(ws: Workspace, p: Path):
    try:
        return p.relative_to(ws.root)
    except ValueError:
        return p


def git_dirty(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    r = run(["git", "status", "--porcelain", "--untracked-files=no"], root)
    return r.returncode == 0 and bool(r.stdout.strip())


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def plan_root_target(root: Path, args):
    """Dry planning: the soroban-sdk version this project would be moved to."""
    FOREIGN_DIRS.clear()
    ws = Workspace(root, True)
    crates = workspace_crates(root)
    manifests = [c.manifest for c in crates]
    if (root / "Cargo.toml").exists() and root / "Cargo.toml" not in manifests:
        manifests.append(root / "Cargo.toml")
    current = [v.lstrip("=^~>") for v in current_sdk_versions(ws, manifests) if parse_version(v.lstrip("=^~>"))]
    if not current:
        return None
    rep = Report()
    target, ok = plan_sdk_version(find_sdk_bound_deps(ws, manifests, args.offline),
                                  latest_stable("soroban-sdk", args.offline), True,
                                  max(current, key=vkey), args.offline, rep)
    return target if ok else None


def modernize(root: Path, args) -> bool:
    FOREIGN_DIRS.clear()
    rep = Report()
    ws = Workspace(root, args.dry_run)
    crates = workspace_crates(root)
    manifests = [c.manifest for c in crates]
    root_manifest = root / "Cargo.toml"
    if root_manifest not in manifests and root_manifest.exists():
        manifests.append(root_manifest)
    print(f"\n\033[1m### {root}\033[0m  ({len(crates)} crates, "
          f"{sum(c.is_contract for c in crates)} contract crates)")

    current = current_sdk_versions(ws, manifests)
    Log.info(f"soroban-sdk currently: {', '.join(sorted(current)) or 'not found'}")
    target = None
    if args.sdk == "keep":
        target = None
    elif args.sdk == "latest":
        target = latest_stable("soroban-sdk", args.offline)
        if not target:
            rep.warn("could not determine latest soroban-sdk; keeping current version")
    else:
        target = args.sdk.lstrip("=")
    cur_versions = [v.lstrip("=^~>") for v in current if parse_version(v.lstrip("=^~>"))]
    cur_best = max(cur_versions, key=vkey) if cur_versions else None
    global ws_for_report
    ws_for_report = ws
    bound = []
    if target and not args.skip_manifests:
        Log.step("third-party crates tied to soroban-sdk")
        bound = find_sdk_bound_deps(ws, manifests, args.offline)
        for d in bound:
            Log.info(f"{d.name} {d.current_req} ({rel(ws, d.manifest)})")
        explicit = args.sdk not in ("latest", "keep") and not getattr(args, "sdk_common", False)
        target, feasible_ok = plan_sdk_version(bound, target, not explicit, cur_best, args.offline, rep)
        if not feasible_ok:
            summarize(rep)
            return False
        if target:
            Log.info(f"target soroban-sdk: {target}")
    cur_major = max((parse_version(v)[0] for v in cur_versions), default=None)
    if any(parse_version(v) and parse_version(v)[:3] == (20, 0, 0) and parse_version(v)[3] for v in cur_versions):
        rep.warn("soroban-sdk 20.0.0 pre-release: several APIs changed before 20.0.0 (bump -> extend_ttl, "
                 "Address::random -> Address::generate, ...); expect some manual migration")
    if cur_major is not None and cur_major < 20:
        rep.warn(f"soroban-sdk {cur_major}.x predates the 20.0 stable API; expect substantial manual migration")
    sdk_major = parse_version(target)[0] if target else cur_major

    min_rust = MIN_RUST_FOR_V1_NONE
    if target:
        idx = [e for e in crate_index("soroban-sdk", args.offline) if e["vers"] == target]
        if args.offline is False and not idx:
            rep.warn(f"soroban-sdk {target} not found on crates.io")
        if idx and idx[0].get("rust_version"):
            min_rust = max(min_rust, parse_version(idx[0]["rust_version"])[:3])

    if not args.skip_manifests:
        Log.step("manifests")
        normalize_dep_table_names(ws, manifests, rep)
        if target:
            fam = family_versions(target, args.offline)
            bump_family(ws, manifests, fam, rep)
            prune_removed_features(ws, manifests, fam, args.offline, rep)
            bump_sdk_bound_deps(ws, bound, target, rep)
        fix_testutils(ws, crates, root_manifest, rep)
        fix_testutils_features(ws, crates, rep)
        if root_manifest.exists():
            ensure_release_profile(ws, root_manifest, rep)

    if not args.skip_toolchain:
        Log.step("toolchain, build scripts, CI")
        fix_toolchain_files(ws, root, args.rust, min_rust, rep)
        fix_text_files(ws, root, not args.no_docs, sdk_major, rep)

    if not args.skip_sources:
        Log.step("Rust sources")
        rewrite_rust_sources(ws, root, crates, sdk_major, rep)

    if args.dry_run:
        Log.step("dry run: proposed changes")
        print(ws.diff() or "    (no changes)")
        summarize(rep)
        return True
    ws.flush()

    ok = True
    if not args.no_cargo:
        Log.step("toolchain check")
        v, desc = rustc_version(root)
        if v is None:
            rep.warn(f"rustc not usable: {desc}")
            summarize(rep)
            return False
        Log.info(desc)
        if v[:3] < min_rust:
            rep.warn(f"rustc {'.'.join(map(str, v[:3]))} is too old; need >= {'.'.join(map(str, min_rust))} "
                     f"(run `rustup update stable`)")
            summarize(rep)
            return False
        target_ok = ensure_target(root, rep, args.offline)

        Log.step("Cargo.lock")
        # Conservative by default: only re-resolve what the manifest changes require; crates
        # that turn out not to compile with this rustc are then updated one by one.
        git_unpinned = [d.name for d in bound if d.git and not d.pinned] if target else []
        if git_unpinned and not args.offline:
            # the lock pins an old commit of these; their HEAD is what the SDK plan was based on
            r = run(["cargo", "update"] + sum((["-p", n] for n in sorted(set(git_unpinned))), []), root)
            if r.returncode == 0:
                rep.change(f"Cargo.lock: moved git dependencies to their latest commit: {', '.join(sorted(set(git_unpinned)))}")
        cmd = ["cargo", "update"] + ([] if args.full_update else ["--workspace"]) + \
              (["--offline"] if args.offline else [])
        r = run(cmd, root)
        if r.returncode != 0:
            rep.warn("cargo update failed:\n" + tail_errors(r.stdout + r.stderr))
            ok = False
        else:
            rep.change("Cargo.lock refreshed (" + " ".join(cmd) + ")")
            if target and bump_sdk_dependents(ws, root, crates, target, args.offline, rep):
                ws.flush()
                r = run(cmd, root)
                if r.returncode != 0:
                    rep.warn("cargo update failed after bumping dependents:\n" + tail_errors(r.stdout + r.stderr))
                    ok = False

        if ok and target_ok and not args.no_build:
            Log.step(f"building contracts for {NEW_TARGET}")
            b_ok = build_loop(ws, root, crates, sdk_major, rep)
            ROOT_STATE.setdefault(root, {"failed": set(), "deferred": {}})["build_ok"] = b_ok
            ok = b_ok and ok
            ws.flush()
            provide_optimized_wasms(root, crates, rep)
            if not args.no_tests:
                Log.step("tests")
                ok = check_tests(ws, root, crates, args.run_tests, sdk_major, rep) and ok
        if args.remove_snapshots:
            snaps = sorted({f.parent for f in walk_files(root) if f.parent.name == "test_snapshots"
                            or "test_snapshots" in f.parts})
            snaps = sorted({Path(*s.parts[: s.parts.index("test_snapshots") + 1]) for s in snaps})
            for s in snaps:
                shutil.rmtree(s)
            if snaps:
                rep.change(f"removed {len(snaps)} stale test_snapshots directories (regenerated by `cargo test`)")
    summarize(rep)
    return ok


def summarize(rep: Report):
    Log.step("summary")
    print(f"    {len(rep.changes)} change(s), {len(rep.warnings)} warning(s)")
    if rep.todo:
        print("    Remaining (not automated, compile with deprecation warnings):")
        seen = set()
        for t in rep.todo:
            if t not in seen:
                print(f"      - {t}")
                seen.add(t)
    if rep.warnings:
        print("    Warnings:")
        for w in rep.warnings:
            print(f"      - {w.splitlines()[0]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="Environment: SOROBAN_MODERNIZE_CARGO_ARGS adds extra args to the wasm "
                                        "`cargo build` (e.g. `-Zbuild-std=core,alloc`).")
    ap.add_argument("path", type=Path, help="project root (a crate, a workspace, or a directory of projects)")
    ap.add_argument("--sdk", default="latest",
                    help="target soroban-sdk version: 'latest' (default), 'keep', or e.g. 22.0.8")
    ap.add_argument("--rust", default="stable", help="channel to write into an outdated rust-toolchain file")
    ap.add_argument("--dry-run", action="store_true", help="show the diff of file edits, change nothing")
    ap.add_argument("--no-cargo", action="store_true", help="only edit files; don't run cargo at all")
    ap.add_argument("--no-build", action="store_true", help="update Cargo.lock but don't build")
    ap.add_argument("--no-tests", action="store_true", help="don't compile tests")
    ap.add_argument("--run-tests", action="store_true", help="run the tests instead of just compiling them")
    ap.add_argument("--remove-snapshots", action="store_true", help="delete test_snapshots/ dirs (they are regenerated)")
    ap.add_argument("--no-docs", action="store_true", help="don't touch *.md files")
    ap.add_argument("--skip-manifests", action="store_true")
    ap.add_argument("--skip-toolchain", action="store_true")
    ap.add_argument("--skip-sources", action="store_true")
    ap.add_argument("--full-update", action="store_true",
                    help="run a full `cargo update` (default: minimal re-resolution + targeted updates)")
    ap.add_argument("--offline", action="store_true", help="no network: no crates.io lookups, cargo --offline")
    ap.add_argument("--force", action="store_true", help="run even if the git work tree has uncommitted changes")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    Log.verbose = args.verbose

    path = args.path.resolve()
    if not path.is_dir():
        sys.exit(f"{path} is not a directory")
    if not args.dry_run and not args.force and git_dirty(path):
        sys.exit("the git work tree has uncommitted changes; commit/stash first or pass --force")
    roots = order_roots(find_roots(path))
    if not roots:
        sys.exit("no Cargo.toml found")
    if path not in roots:
        # e.g. a repo of independent example crates sharing a top-level rust-toolchain.toml
        top_rep = Report()
        top_ws = Workspace(path, args.dry_run)
        if not args.skip_toolchain:
            fix_toolchain_files(top_ws, path, args.rust, MIN_RUST_FOR_V1_NONE, top_rep)
        if args.dry_run:
            print(top_ws.diff())
        top_ws.flush()
    if len(roots) > 1 and args.sdk == "latest" and not args.skip_manifests:
        # one repository, several independent Cargo projects: use one SDK version for all of
        # them (they often share path dependencies or import each other's wasm)
        targets = []
        for r in roots:
            t = plan_root_target(r, args)
            if t:
                targets.append(t)
        if targets:
            common = min(targets, key=vkey)
            if len(set(targets)) > 1:
                Log.warn(f"projects here could go to different soroban-sdk versions ({', '.join(sorted(set(targets), key=vkey))}); "
                         f"using {common} for all of them so they stay compatible")
            args.sdk = common
            args.sdk_common = True
    results = {r: modernize(r, args) for r in roots}
    retry = [(r, n, m, cmd) for r in roots for n, (m, cmd) in ROOT_STATE.get(r, {}).get("deferred", {}).items()]
    if len(roots) > 1 and retry and not args.dry_run:
        # e.g. pair's tests import factory's wasm while factory imports pair's: now that every
        # project has been built, compile those tests again
        Log.step("tests that needed another project's wasm")
        for r, n, m, cmd in retry:
            rep = Report()
            out = ""
            for _ in range(3):
                p = run(cmd, r)
                out = p.stdout + p.stderr
                if p.returncode == 0 or not MISSING_IMPORT_RE.search(out):
                    break
                crates = workspace_crates(r)
                if resolve_missing_imports(r, crates, out, None, rep, set())[0] != "ok":
                    break
            for ch in rep.changes:
                print(f"    {ch}")
            st = ROOT_STATE[r]
            if p.returncode == 0:
                print(f"    tests of {n} compile ({r.relative_to(path) if r != path else '.'})")
                st["failed"].discard(n)
            else:
                print(f"    warning: tests of {n} still do not compile:\n" + tail_errors(out))
            if st.get("build_ok") and not st["failed"]:
                results[r] = True
    if len(roots) > 1:
        Log.step("all projects")
        for r, ok in results.items():
            print(f"    {'OK  ' if ok else 'FAIL'} {r.relative_to(path) if r != path else '.'}")
    sys.exit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    main()
