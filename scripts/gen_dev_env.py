"""Generate local-only dev secrets (.env) and the rendered Keycloak realm.

    uv run python scripts/gen_dev_env.py                # first run: writes .env
    uv run python scripts/gen_dev_env.py --add-missing  # later: append new keys only

``--add-missing`` keeps every existing line of ``.env`` untouched and appends
only the keys that ``.env.example`` gained since, with fresh random values for
placeholders. Secret values are never printed.

A project that shares this stack adds its own logins with
``--extra-env-example``, ``--extra-clients`` and ``--env-out`` (see the README).
Every input is checked before anything is written.
"""

import argparse
import json
import re
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PLACEHOLDER = "change-me"
_UNRESOLVED = re.compile(r"\$\{[^}]*\}")
# Safe to paste into JSON, and read the same way by Keycloak and Compose.
_REALM_VALUE = re.compile(r"[A-Za-z0-9._~+/=-]+")
_ROOT = Path(__file__).resolve().parent.parent


def _pairs(text: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key] = value
    return env


def _fill(value: str) -> str:
    return secrets.token_urlsafe(32) if value == PLACEHOLDER else value


def generate_env(
    example: Path | Sequence[Path],
    out: Path,
    *,
    overwrite: bool = False,
    add_missing: bool = False,
) -> dict[str, str]:
    env, text = _plan_env(example, out, overwrite=overwrite, add_missing=add_missing)
    if text is not None:
        out.write_text(text)
    return env


def _example_lines(examples: Sequence[Path]) -> list[str]:
    """Lines of all example files, in order. A key may belong to one file only."""
    lines: list[str] = []
    seen: set[str] = set()
    for example in examples:
        text = example.read_text(encoding="utf-8-sig")  # a BOM would hide a key
        keys = set(_pairs(text))
        if seen & keys:
            raise ValueError(
                f"{example}: keys already defined by an earlier example file: "
                f"{sorted(seen & keys)}"
            )
        seen |= keys
        lines.extend(text.splitlines())
    return lines


def _plan_env(
    example: Path | Sequence[Path],
    out: Path,
    *,
    overwrite: bool = False,
    add_missing: bool = False,
) -> tuple[dict[str, str], str | None]:
    """Return the env and the new text of ``out`` (None: leave it). Writes nothing."""
    if overwrite and add_missing:
        raise ValueError("overwrite and add_missing are mutually exclusive")
    examples = [example] if isinstance(example, Path) else list(example)
    if out.exists() and not (overwrite or add_missing):
        raise FileExistsError(f"{out} already exists; pass overwrite=True to replace")
    lines = _example_lines(examples)
    if out.exists() and add_missing:
        return _add_missing(lines, out.read_text())
    env: dict[str, str] = {}
    new_lines: list[str] = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _, value = line.partition("=")
        value = _fill(value)
        env[key] = value
        new_lines.append(f"{key}={value}")
    return env, "\n".join(new_lines) + "\n"


def _add_missing(
    lines: list[str], existing_text: str
) -> tuple[dict[str, str], str | None]:
    env = _pairs(existing_text)
    new_lines: list[str] = []
    for key, value in _pairs("\n".join(lines)).items():
        if key in env:
            continue
        env[key] = _fill(value)
        new_lines.append(f"{key}={env[key]}")
    if not new_lines:
        return env, None
    prefix = existing_text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return env, prefix + "\n".join(new_lines) + "\n"


def load_extra_clients(path: Path) -> list[dict[str, Any]]:
    """Read a JSON list of Keycloak client objects, each with a unique clientId."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON list of client objects")  # noqa: TRY004
    seen: set[str] = set()
    for client in data:
        client_id = client.get("clientId") if isinstance(client, dict) else None
        if not isinstance(client_id, str) or not client_id:
            raise ValueError(f"{path}: every client must be an object with a clientId")
        if client_id in seen:
            raise ValueError(f"{path}: duplicate clientId {client_id!r}")
        seen.add(client_id)
    return data


def _client_ids(realm_text: str) -> list[str]:
    return [c["clientId"] for c in json.loads(realm_text).get("clients", [])]


def _realm_text(
    template: Path, env: dict[str, str], extra_clients: Sequence[dict[str, Any]]
) -> str:
    text = template.read_text()
    if extra_clients:
        realm = json.loads(text)
        realm["clients"].extend(extra_clients)
        text = json.dumps(realm, indent=2) + "\n"
    written_ids = _client_ids(text)  # as written, so errors show no env value
    for key, value in env.items():
        placeholder = "${" + key + "}"
        if placeholder not in text:
            continue
        if not _REALM_VALUE.fullmatch(value):
            raise ValueError(
                f"{key}: the realm uses this value, so it must be unquoted and use "
                "only the characters A-Z a-z 0-9 . _ ~ + / = -"
            )
        text = text.replace(placeholder, value)
    left = _UNRESOLVED.findall(text)
    if left:
        raise ValueError(f"unresolved placeholders: {sorted(set(left))}")
    seen: set[str] = set()
    for written, client_id in zip(written_ids, _client_ids(text), strict=True):
        if client_id in seen:
            raise ValueError(f"client {written!r} is already defined")
        seen.add(client_id)
    return text


def _write_realm(out: Path, text: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_dir():  # Docker may create one when Compose starts before this script
        out.rmdir()  # only removes it if empty
    out.write_text(text)


def render_realm(
    template: Path,
    out: Path,
    env: dict[str, str],
    extra_clients: Sequence[dict[str, Any]] = (),
) -> None:
    _write_realm(out, _realm_text(template, env, extra_clients))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--add-missing",
        action="store_true",
        help="keep an existing .env and append only keys new in the example files",
    )
    parser.add_argument(
        "--extra-env-example",
        type=Path,
        metavar="PATH",
        help="a project's own example file, merged after .env.example",
    )
    parser.add_argument(
        "--extra-clients",
        type=Path,
        metavar="PATH",
        help="JSON list of a project's own Keycloak clients",
    )
    parser.add_argument(
        "--env-out",
        type=Path,
        metavar="PATH",
        help="env file to write (default: .env in the stack root)",
    )
    args = parser.parse_args(argv)
    examples = [_ROOT / ".env.example"]
    if args.extra_env_example is not None:
        examples.append(args.extra_env_example)
    env_out = _ROOT / ".env" if args.env_out is None else args.env_out
    extra_clients = (
        [] if args.extra_clients is None else load_extra_clients(args.extra_clients)
    )
    keycloak = _ROOT / "infra" / "keycloak"
    realm_out = keycloak / "generated" / "toolgate-realm.json"
    try:
        env, env_text = _plan_env(examples, env_out, add_missing=args.add_missing)
    except FileExistsError:
        raise SystemExit(
            f"{env_out} already exists; pass --add-missing to keep it "
            "and append only new keys"
        ) from None
    realm_text = _realm_text(
        keycloak / "toolgate-realm.template.json", env, extra_clients
    )
    if env_text is not None:
        env_out.write_text(env_text)
    _write_realm(realm_out, realm_text)
    print(f"wrote {env_out.name} and {realm_out.relative_to(_ROOT).as_posix()}")


if __name__ == "__main__":
    main()
