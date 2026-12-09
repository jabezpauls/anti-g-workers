"""Load, merge, validate and render agw configuration (defaults, user TOML, project TOML, env, CLI)."""
from __future__ import annotations

import getpass
import json
import os
import pathlib
import re
import stat
import tempfile
import tomllib
from typing import Any, Callable

from agw.models import EFFORTS, ENGINES, TIERS, Config

CONFIG_KEYS: tuple[str, ...] = (
    "model", "max_parallel", "timeout_seconds", "sandbox", "retry_limit", "accept",
    "accept_timeout_seconds", "setup", "link", "deny_write", "agy_path", "worktree_dir",
    "accounts", "quota_floor", "usage_ttl_seconds",
    "engine", "codex_path", "codex_model", "codex_effort", "codex_network",
    "tiers",
)

PROJECT_CONFIG_NAME = ".agw.toml"


class ConfigError(Exception):
    """Raised for an unreadable or invalid configuration. Message: '<file>: <key>: <problem>'."""


def user_config_path() -> pathlib.Path:
    """Where the user config lives: $AGW_CONFIG, else the platform default."""
    explicit = os.environ.get("AGW_CONFIG")
    if explicit:
        return pathlib.Path(os.path.expanduser(explicit))
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return pathlib.Path(appdata) / "agw" / "config.toml"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return pathlib.Path(xdg) / "agw" / "config.toml"
    return pathlib.Path.home() / ".config" / "agw" / "config.toml"


def default_worktree_dir() -> str:
    """The default parent directory for worker worktrees: <user cache dir>/agw/worktrees. It is on disk on
    purpose: the system temp dir is often RAM (tmpfs). Windows keeps <system temp>/agw-<user>."""
    if os.name != "nt":
        cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        return _real_parent(os.path.join(cache, "agw", "worktrees"))
    try:
        user = getpass.getuser() or "user"
    except Exception:  # noqa: BLE001 - getuser can raise KeyError/OSError/ImportError on odd systems
        user = "user"
    return _real_parent(os.path.join(tempfile.gettempdir(), f"agw-{user}"))


def _real_parent(path: str) -> str:
    """Absolute path with every symlink resolved except a symlink in the last component, which must stay visible
    so the worktree root check can reject it."""
    path = os.path.abspath(path)
    parent, name = os.path.split(path)
    return os.path.join(os.path.realpath(parent), name) if name else os.path.realpath(path)


def worktree_dir_problem(path: str, create: bool = False) -> str:
    """Why `path` is not safe as agw's worktree root ("" when it is). With `create`, a missing directory is made
    with mode 0o700. Safe means: a real directory (no symlink), owned by the current user, not accessible to
    group or others. The owner and mode checks are skipped on Windows."""
    if create and not os.path.lexists(path):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.mkdir(path, 0o700)
            if os.name == "posix":
                os.chmod(path, 0o700)          # umask must not leave it looser (or tighter) than 0o700
        except FileExistsError:
            pass
        except OSError as exc:
            return f"cannot create {path}: {exc.strerror or exc}"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"cannot inspect {path}: {exc.strerror or exc}"
    if stat.S_ISLNK(info.st_mode):
        return f"{path} is a symlink; remove it or choose another worktree_dir"
    if not stat.S_ISDIR(info.st_mode):
        return f"{path} exists but is not a directory"
    if os.name == "posix":
        if info.st_uid != os.getuid():
            return f"{path} is owned by another user (uid {info.st_uid}); choose another worktree_dir"
        if info.st_mode & 0o077:
            return f"{path} has mode {stat.S_IMODE(info.st_mode):04o}; run: chmod 700 {path}"
    return ""


# ---- validation --------------------------------------------------------------------------------

def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _string(value: object) -> str | None:
    if not isinstance(value, str):
        return "must be a string"
    return None


def _nonempty_string(value: object) -> str | None:
    if not isinstance(value, str):
        return "must be a string"
    if not value:
        return "must not be empty"
    return None


def _int_range(lo: int, hi: int) -> Callable[[object], str | None]:
    def check(value: object) -> str | None:
        if not _is_int(value):
            return "must be an integer"
        if not lo <= value <= hi:  # type: ignore[operator]
            return f"must be between {lo} and {hi}"
        return None
    return check


def _boolean(value: object) -> str | None:
    return None if isinstance(value, bool) else "must be a boolean"


def _string_list(value: object) -> str | None:
    return None if _is_str_list(value) else "must be a list of strings"


def _link_list(value: object) -> str | None:
    if not _is_str_list(value):
        return "must be a list of strings"
    for entry in value:  # type: ignore[attr-defined]
        parts = os.path.normpath(entry).split(os.sep) if entry else [""]
        if os.path.isabs(entry) or parts[0] in ("", ".", "..", ".git"):
            return f"{entry!r} must be a path inside the repository, relative to its root"
    return None


def _agy_path(value: object) -> str | None:
    if isinstance(value, str):
        return None if value else "must not be empty"
    if _is_str_list(value):
        if not value or not value[0]:  # type: ignore[index]
            return "must not be empty"
        return None
    return "must be a string or a list of strings"


_ACCOUNT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")


def _accounts(value: object) -> str | None:
    """[accounts.NAME] tables, each with an optional `home` string; an empty or missing home is the normal login."""
    if not isinstance(value, dict):
        return "must be a table of [accounts.NAME] sections"
    for name, body in value.items():
        if not _ACCOUNT_NAME_RE.fullmatch(str(name)):
            return f"account name {name!r} must match [a-z0-9][a-z0-9_-]*"
        if not isinstance(body, dict) or set(body) - {"home"}:
            return f"account {name!r}: only a `home` key is allowed"
        if "home" in body and not isinstance(body["home"], str):
            return f"account {name!r}: home must be a string"
    homes = [b.get("home", "") for b in value.values()]
    if sum(1 for h in homes if not h) > 1:
        return "only one account may omit `home` (the normal login)"
    return None


def _engine(value: object) -> str | None:
    return None if value in ENGINES else f"must be one of: {', '.join(ENGINES)}"


def _effort(value: object) -> str | None:
    if value == "" or value in EFFORTS:
        return None
    return f"must be empty or one of: {', '.join(EFFORTS)}"


def _tiers(value: object) -> str | None:
    """[tiers.agy] / [tiers.codex] tables mapping a tier to "model" (codex: "model@effort")."""
    if not isinstance(value, dict):
        return "must be a table of [tiers.<engine>] sections"
    for engine, body in value.items():
        if engine not in ENGINES or not isinstance(body, dict):
            return f"only [tiers.agy] and [tiers.codex] tables are allowed, not {engine!r}"
        for tier, spec in body.items():
            if tier not in TIERS:
                return f"{engine}: unknown tier {tier!r} (use {', '.join(TIERS)})"
            if not isinstance(spec, str) or not spec.partition("@")[0]:
                return f"{engine}.{tier}: must be a model name"
            _, at, effort = spec.partition("@")
            if at and engine == "agy":
                return f"agy.{tier}: agy has no @effort; the effort is the end of the model name"
            if at and effort not in EFFORTS:
                return f"{engine}.{tier}: unknown effort {effort!r}"
    return None


_VALIDATORS: dict[str, Callable[[object], str | None]] = {
    "model": _nonempty_string,
    "max_parallel": _int_range(1, 8),
    "timeout_seconds": _int_range(60, 7200),
    "sandbox": _boolean,
    "retry_limit": _int_range(0, 5),
    "accept": _string_list,
    "accept_timeout_seconds": _int_range(10, 7200),
    "setup": _string_list,
    "link": _link_list,
    "deny_write": _string_list,
    "agy_path": _agy_path,
    "worktree_dir": _string,
    "accounts": _accounts,
    "quota_floor": _int_range(0, 50),
    "usage_ttl_seconds": _int_range(0, 3600),
    "engine": _engine,
    "codex_path": _agy_path,
    "codex_model": _string,
    "codex_effort": _effort,
    "codex_network": _boolean,
    "tiers": _tiers,
}
assert tuple(_VALIDATORS) == CONFIG_KEYS


def _validate_layer(label: str, data: dict[str, Any]) -> dict[str, Any]:
    """Validate one layer's keys and values; return a copy. Raises ConfigError on the first problem."""
    for key, value in data.items():
        validator = _VALIDATORS.get(key)
        if validator is None:
            raise ConfigError(f"{label}: {key}: unknown key")
        problem = validator(value)
        if problem:
            raise ConfigError(f"{label}: {key}: {problem}")
    return dict(data)


def _read_toml(path: pathlib.Path) -> dict[str, Any] | None:
    """Parse a TOML file. None when the file does not exist."""
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read: {exc.strerror or exc}") from exc
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc


def _anchor(value: str, base: str) -> str:
    value = os.path.expanduser(value)
    return value if os.path.isabs(value) else os.path.join(base, value)


def _normalize_agy_path(value: object) -> list[str]:
    return [value] if isinstance(value, str) else list(value)  # type: ignore[call-overload]


def load_config(main_root: str | None, overrides: dict[str, object] | None = None) -> Config:
    """Merge defaults, the user file, the project file, $AGW_AGY and `overrides`; validate every layer."""
    values: dict[str, Any] = {k: getattr(Config(), k) for k in CONFIG_KEYS}
    sources: dict[str, str] = {k: "default" for k in CONFIG_KEYS}

    def apply(label: str, layer: dict[str, Any], base: str) -> None:
        # Relative paths mean "relative to the file that set them" (the cwd for CLI overrides).
        for key, value in _validate_layer(label, layer).items():
            if key == "worktree_dir" and value:
                value = _anchor(value, base)
            elif key == "deny_write":
                value = [_anchor(v, base) for v in value]
            elif key == "accounts":
                value = {n: (_anchor(b["home"], base) if b.get("home") else "") for n, b in value.items()}
            elif key == "tiers":           # a later file overrides single tiers, not the whole table
                value = {e: {**values[key].get(e, {}), **value.get(e, {})} for e in {*values[key], *value}}
            values[key] = value
            sources[key] = label

    layers: list[tuple[str, pathlib.Path]] = [(str(user_config_path()), user_config_path())]
    if main_root:
        project = pathlib.Path(main_root) / PROJECT_CONFIG_NAME
        layers.append((str(project), project))
    for label, path in layers:
        data = _read_toml(path)
        if data is not None:
            apply(label, data, str(path.parent))

    env_agy = os.environ.get("AGW_AGY")
    if env_agy:   # an empty value is treated as unset
        values["agy_path"] = [env_agy]
        sources["agy_path"] = "env"

    if overrides:
        apply("cli", {k: v for k, v in overrides.items() if v is not None}, os.getcwd())

    values["agy_path"] = _normalize_agy_path(values["agy_path"])
    values["codex_path"] = _normalize_agy_path(values["codex_path"])
    worktree_dir = values["worktree_dir"]
    values["worktree_dir"] = _real_parent(os.path.expanduser(worktree_dir)) if worktree_dir else default_worktree_dir()
    values["deny_write"] = [os.path.realpath(os.path.expanduser(p)) for p in values["deny_write"]]
    values["accept"] = list(values["accept"])
    values["setup"] = list(values["setup"])
    values["link"] = [os.path.normpath(p) for p in values["link"]]
    values["accounts"] = dict(values["accounts"])
    return Config(**values, sources=sources)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value)   # JSON strings and string arrays are valid TOML


def render_config(cfg: Config) -> str:
    """One `key = value  # source` line per key, in CONFIG_KEYS order."""
    lines = [f"{key} = {_toml_value(getattr(cfg, key))}  # {cfg.sources.get(key, 'default')}"
             for key in CONFIG_KEYS]
    return "\n".join(lines) + "\n"
