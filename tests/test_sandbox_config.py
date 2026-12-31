"""Unit tests for the sandbox config + the Rust-build policy recipe (step 3).

Pure: no subprocess, no Rust binary. They pin provider selection (default ``none``,
``$COMPOSER_SANDBOX_PROVIDER`` override) and that the recipe grants the workdir
read-write, discoverable toolchain dirs read-only, and a scrubbed env with the
network off.
"""

from pathlib import Path

import pytest

from composer.sandbox.config import SandboxConfig
from composer.sandbox.launcher import LauncherProvider
from composer.sandbox.policy import NoneProvider
from composer.sandbox import recipes
from composer.sandbox.recipes import (
    git_config_ro_paths,
    rust_build_policy,
    shared_cargo_ro_paths,
)


def test_config_default_is_none_and_disabled():
    cfg = SandboxConfig()
    assert cfg.provider == "none"
    assert cfg.enabled is False
    assert isinstance(cfg.resolve_provider(), NoneProvider)


def test_config_from_env_default(monkeypatch):
    monkeypatch.delenv("COMPOSER_SANDBOX_PROVIDER", raising=False)
    assert SandboxConfig.from_env().provider == "none"


def test_config_from_env_launcher(monkeypatch):
    monkeypatch.setenv("COMPOSER_SANDBOX_PROVIDER", "launcher")
    cfg = SandboxConfig.from_env(extra_ro=(Path("/usr"),))
    assert cfg.provider == "launcher"
    assert cfg.enabled is True
    assert isinstance(cfg.resolve_provider(), LauncherProvider)
    assert cfg.extra_ro == (Path("/usr"),)


def test_resolve_provider_unknown_is_value_error():
    cfg = SandboxConfig(provider="bogus")
    with pytest.raises(ValueError, match="unknown sandbox provider 'bogus'"):
        cfg.resolve_provider()


def test_config_none_build_policy_is_none():
    """A passthrough config has no confinement to describe — build_policy returns
    None rather than a misleading empty policy."""
    assert SandboxConfig().build_policy("/work") is None


def test_config_enabled_build_policy_grants_workdir(tmp_path):
    cfg = SandboxConfig(provider="launcher", mem_bytes=1 << 30)
    pol = cfg.build_policy(tmp_path)
    assert tmp_path in pol.rw_paths
    assert pol.network is False
    assert pol.mem_bytes == (1 << 30)


@pytest.mark.asyncio
async def test_backend_spec_none_is_passthrough():
    """A passthrough config yields an empty ``argv_prefix`` — the backend runs the
    command directly, with no confinement wrapper to prepend."""
    assert await SandboxConfig().backend_spec("/work", timeout_s=42) == {
        "argv_prefix": [],
        "timeout_s": 42,
    }


@pytest.mark.asyncio
async def test_backend_spec_enabled_ships_provider_argv_prefix(tmp_path, monkeypatch):
    """An enabled config ships the resolved provider's ``argv_prefix`` verbatim, so a
    Rust backend launches ``[*argv_prefix, program, *args]`` with no mechanism knowledge.
    The provider/availability check is stubbed to stay a pure unit test (no real binary)."""
    import composer.sandbox.config as config_mod

    async def _ok(prov):
        return None

    provider = LauncherProvider(binary="/opt/run-confined")
    monkeypatch.setattr(SandboxConfig, "resolve_provider", lambda self: provider)
    monkeypatch.setattr(config_mod, "ensure_available", _ok)

    cfg = SandboxConfig(provider="launcher", mem_bytes=1 << 30)
    spec = await cfg.backend_spec(tmp_path, timeout_s=900)

    policy = cfg.build_policy(tmp_path)
    assert policy is not None
    assert spec["timeout_s"] == 900
    assert spec["argv_prefix"] == provider.argv_prefix(policy)
    assert spec["argv_prefix"][0] == "/opt/run-confined"
    assert spec["argv_prefix"][-1] == "--"


def test_rust_build_policy_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("MY_SECRET", "do-not-pass")
    extra_ro_dir = tmp_path / "toolchain"
    extra_ro_dir.mkdir()
    extra_rw_dir = tmp_path / "scratch"
    extra_rw_dir.mkdir()

    pol = rust_build_policy(
        tmp_path,
        extra_ro=(extra_ro_dir, tmp_path / "does-not-exist"),
        extra_rw=(extra_rw_dir,),
        cpu_seconds=900,
    )

    # workdir + existing extra_rw are writable
    assert tmp_path in pol.rw_paths
    assert extra_rw_dir in pol.rw_paths
    # existing extra_ro granted; non-existent dropped
    assert extra_ro_dir in pol.ro_paths
    assert (tmp_path / "does-not-exist") not in pol.ro_paths
    # env: only allowlisted names pass through; secrets do not
    assert pol.env_allowlist.get("PATH") == "/usr/bin:/bin"
    assert "MY_SECRET" not in pol.env_allowlist
    # network off, caps threaded
    assert pol.network is False
    assert pol.cpu_seconds == 900


def test_rust_build_policy_sets_fixed_variables_but_not_over_the_ones_it_owns(tmp_path):
    """A caller can choose the toolchain. It cannot point the build at the shared cargo home or
    the shared temp dir, which is what the private ones exist to prevent."""
    policy = rust_build_policy(
        tmp_path, env={"RUSTUP_TOOLCHAIN": "1.90.0", "CARGO_HOME": "/shared", "TMPDIR": "/tmp"}
    )
    assert policy.env_allowlist["RUSTUP_TOOLCHAIN"] == "1.90.0"
    assert policy.env_allowlist["CARGO_HOME"] != "/shared"
    assert policy.env_allowlist["TMPDIR"] != "/tmp"


def test_rust_build_policy_offline_sets_cargo_net_offline(tmp_path):
    """Default (offline) forces every cargo — incl. a nested one a checker spawns — offline via
    CARGO_NET_OFFLINE; opting out drops it.

    The value has to be exactly `true`: cargo parses this as a config boolean and refuses
    anything else, so `1` fails the build *and* leaves it online."""
    on = rust_build_policy(tmp_path)
    assert on.env_allowlist.get("CARGO_NET_OFFLINE") == "true"
    off = rust_build_policy(tmp_path, offline=False)
    assert "CARGO_NET_OFFLINE" not in off.env_allowlist


def test_config_enabled_policy_is_offline_by_default(tmp_path):
    pol = SandboxConfig(provider="launcher").build_policy(tmp_path)
    assert pol.env_allowlist.get("CARGO_NET_OFFLINE") == "true"
    pol_net = SandboxConfig(provider="launcher", offline=False).build_policy(tmp_path)
    assert "CARGO_NET_OFFLINE" not in pol_net.env_allowlist


def test_rust_build_policy_includes_system_and_dev_when_present(tmp_path):
    pol = rust_build_policy(tmp_path)
    if Path("/usr").exists():
        assert Path("/usr") in pol.ro_paths
    if Path("/dev/null").exists():
        assert Path("/dev/null") in pol.rw_paths


def test_rust_build_policy_grants_cargo_bin_not_home_root(tmp_path, monkeypatch):
    """Shared CARGO_HOME root must not be RO-granted (credentials.toml lives there)."""
    cargo = tmp_path / "cargo_home"
    (cargo / "bin").mkdir(parents=True)
    (cargo / "credentials.toml").write_text('token = "secret"\n')
    monkeypatch.setenv("CARGO_HOME", str(cargo))
    # Isolate RUSTUP_HOME so a real ~/.rustup does not pollute path assertions.
    rustup = tmp_path / "rustup"
    rustup.mkdir()
    monkeypatch.setenv("RUSTUP_HOME", str(rustup))

    pol = rust_build_policy(tmp_path / "work")
    assert (cargo / "bin").resolve() in pol.ro_paths
    assert cargo.resolve() not in pol.ro_paths


def test_rust_build_policy_grants_the_platform_tools_root(tmp_path, monkeypatch):
    """A confined build cannot download platform tools, so it must be able to read the installed ones."""
    root = tmp_path / "solana"
    root.mkdir()
    monkeypatch.setattr(recipes, "PLATFORM_TOOLS_ROOT", root)

    pol = rust_build_policy(tmp_path / "work")
    assert root.resolve() in pol.ro_paths


@pytest.mark.parametrize("environ", [{}, {"CERTORA_PLATFORM_TOOLS_ROOT": ""}])
def test_an_unset_platform_tools_root_is_where_the_tool_installs(environ):
    """Empty reads as unset. The Solana image sets the variable when its tools live elsewhere."""
    assert recipes.platform_tools_root(environ) == Path.home() / ".cache" / "solana"


def test_a_build_reads_the_sandboxs_cargo_home_and_cannot_write_it(tmp_path):
    pol = rust_build_policy(tmp_path)
    home = recipes.sandbox_cargo_home()
    assert pol.env_allowlist["CARGO_HOME"] == str(home)
    assert home in pol.ro_paths
    assert not any(home.is_relative_to(granted) for granted in pol.rw_paths)


@pytest.mark.parametrize("workdir", ["project", "project/home/registry"])
def test_a_policy_that_could_write_the_cargo_home_is_refused(tmp_path, monkeypatch, workdir):
    monkeypatch.setenv(recipes.CARGO_HOME_ENV, str(tmp_path / "project" / "home"))
    with pytest.raises(recipes.CargoHomeWritable, match=recipes.CARGO_HOME_ENV):
        rust_build_policy(tmp_path / workdir)


@pytest.mark.parametrize("chosen", ["cargo", "."])
def test_the_users_own_cargo_home_is_refused_as_the_sandboxs(tmp_path, monkeypatch, chosen):
    """It would be readable whole, ``credentials.toml`` included. Through a link too."""
    (tmp_path / "users" / "cargo").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "users")
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "link" / "cargo"))
    monkeypatch.setenv(recipes.CARGO_HOME_ENV, str(tmp_path / "users" / chosen))
    with pytest.raises(recipes.CargoHomeExposesCredentials, match=recipes.CARGO_HOME_ENV):
        rust_build_policy(tmp_path / "work")


@pytest.mark.parametrize(("workdir", "cargo_home"), [
    ("work", "cache/autoprover"),
    ("work", "cache/autoprover/setup/cargo"),
    ("cache", "cargo"),
])
def test_a_policy_that_reaches_the_setup_directory_is_refused(
    tmp_path, monkeypatch, workdir, cargo_home
):
    """The settings carried there can hold a registry token, and cargo trusts what it finds."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv(recipes.CARGO_HOME_ENV, str(tmp_path / cargo_home))
    with pytest.raises(recipes.SetupDirectoryGranted, match="registry tokens"):
        rust_build_policy(tmp_path / workdir)


def test_the_sandboxs_cargo_home_is_in_the_users_cache(tmp_path, monkeypatch):
    monkeypatch.delenv(recipes.CARGO_HOME_ENV)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert recipes.sandbox_cargo_home() == tmp_path / "autoprover" / "cargo"
    monkeypatch.delenv("XDG_CACHE_HOME")
    assert recipes.sandbox_cargo_home() == (Path.home() / ".cache/autoprover/cargo").resolve()


def test_the_sandboxs_cargo_home_follows_the_users_config(tmp_path, monkeypatch):
    """What is there from an earlier run is not kept."""
    users = tmp_path / "cargo"
    users.mkdir()
    monkeypatch.setenv("CARGO_HOME", str(users))
    monkeypatch.setenv(recipes.CARGO_HOME_ENV, str(tmp_path / "home"))
    config = recipes.prepare_sandbox_cargo_home() / "config.toml"

    config.write_text("[build]\nrustc = 'planted'\n")
    recipes.prepare_sandbox_cargo_home()
    assert not config.exists()

    for text in ("[net]\nretry = 3\n", "[net]\nretry = 4\n"):
        (users / "config.toml").write_text(text)
        recipes.prepare_sandbox_cargo_home()
        assert config.read_text() == text


def test_shared_cargo_ro_paths_excludes_credentials(tmp_path):
    """Unit-level: grant bin/ only, never the home root that holds credentials."""
    cargo = tmp_path / "cargo_home"
    (cargo / "bin").mkdir(parents=True)
    (cargo / "credentials.toml").write_text('token = "secret"\n')
    (cargo / "registry").mkdir()
    paths = shared_cargo_ro_paths(cargo)
    assert paths == (cargo / "bin",)
    assert cargo not in paths


def test_git_config_ro_paths_grants_files_not_the_home(tmp_path, monkeypatch):
    # Files, not directories: Landlock's PathBeneath is hierarchical, so granting ``~/.config``
    # would hand an untrusted ``build.rs`` every other application's configuration.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".gitconfig").write_text("[user]\n\tname = Someone\n")
    (home / ".config" / "git" / "config").write_text("[core]\n")
    (home / ".config" / "secrets.json").write_text('{"token": "secret"}\n')
    (home / ".ssh").mkdir()

    paths = git_config_ro_paths(home)

    assert set(paths) == {home / ".gitconfig", home / ".config" / "git" / "config"}
    assert home not in paths and (home / ".config") not in paths


def test_git_config_ro_paths_follows_the_xdg_and_override_spellings(tmp_path, monkeypatch):
    # Three spellings of the same file; a host uses whichever one it uses.
    home = tmp_path / "home"
    home.mkdir()
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    (xdg / "git" / "config").write_text("[core]\n")
    override = tmp_path / "elsewhere.gitconfig"
    override.write_text("[core]\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(override))

    assert set(git_config_ro_paths(home)) == {xdg / "git" / "config", override}


def test_git_config_ro_paths_drops_what_is_not_there(tmp_path, monkeypatch):
    # A host with no global git config is the ordinary case, not an error.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    home = tmp_path / "home"
    home.mkdir()

    assert git_config_ro_paths(home) == ()


def test_the_policy_grants_the_git_config(tmp_path, monkeypatch):
    # The failure this prevents reads as a *network* error, not a permission one — see
    # :func:`git_config_ro_paths`.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    gitconfig = home / ".gitconfig"
    gitconfig.write_text("[user]\n\tname = Someone\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo"))
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path / "rustup"))

    pol = rust_build_policy(tmp_path / "work")

    assert gitconfig.resolve() in pol.ro_paths
    assert home.resolve() not in pol.ro_paths
