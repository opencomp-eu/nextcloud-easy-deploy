"""One-way migrations of operator state, run at the start of every apply.

update.sh pulls this kit and then runs apply.sh from the new checkout, so a
migration here runs on the first update after it ships. Each migration checks
whether it is still needed and does nothing otherwise.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

VALKEY_IMAGE = "docker.io/valkey/valkey"
VALKEY_TAG = "9.2.2-alpine"
# Image names under which the kit shipped Redis. Any other image was chosen by
# the operator, and apply leaves it for them to move.
STOCK_REDIS_IMAGES = frozenset({
    "redis",
    "library/redis",
    "docker.io/redis",
    "docker.io/library/redis",
})
VALKEY_BLOCK = f'valkey:\n  image: {VALKEY_IMAGE}\n  tag: "{VALKEY_TAG}"\n'


def _load(path: Path) -> dict:
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a mapping")
    return data


def _replace_top_level_block(text: str, key: str, replacement: str) -> str:
    """Swap the top-level ``key:`` block for ``replacement``, keeping comments elsewhere."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if re.match(rf"{key}:\s*(#.*)?$", line)), None)
    if start is None:
        return text
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"):
        end += 1
    # Blank lines before the next key belong to the layout, not to the block.
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return "".join(lines[:start]) + replacement + "".join(lines[end:])


def migrate_redis_config(deploy_path: Path, backup_dir: Path) -> list[str]:
    """Replace a stock ``redis:`` section in deploy.yaml with ``valkey:``.

    The backup goes to the git-ignored state directory: an untracked file in the
    checkout would make every update look like a local change and never skip.
    """
    if not deploy_path.is_file():
        return []
    config = _load(deploy_path)
    if "redis" not in config:
        return []
    redis = config["redis"] if isinstance(config["redis"], dict) else {}
    redis_image = str(redis.get("image") or "docker.io/library/redis").strip()
    if redis_image not in STOCK_REDIS_IMAGES:
        return [(f"Warning: deploy.yaml sets redis.image to {redis_image}, which apply does not "
                 "move by itself. The cache now runs Valkey: set valkey.image and valkey.tag, "
                 "then remove the redis: section.")]

    has_valkey = isinstance(config.get("valkey"), dict)
    expected = {k: v for k, v in config.items() if k != "redis"}
    if not has_valkey:
        # Keep the operator's key order: valkey takes redis's place.
        expected = {}
        for key, value in config.items():
            if key == "redis":
                expected["valkey"] = {"image": VALKEY_IMAGE, "tag": VALKEY_TAG}
            else:
                expected[key] = value

    original = deploy_path.read_text()
    text = _replace_top_level_block(original, "redis", "" if has_valkey else VALKEY_BLOCK)
    if yaml.safe_load(text) != expected:
        # Unusual layout (flow style, anchors): fall back to a plain rewrite.
        text = yaml.safe_dump(expected, default_flow_style=False, sort_keys=False)
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / (deploy_path.name + ".bak-redis")
    backup.write_text(original)
    backup.chmod(deploy_path.stat().st_mode & 0o777)
    deploy_path.write_text(text)
    return [(f"Moved the cache from Redis to Valkey in {deploy_path.name} "
             f"(previous file kept as {backup}).")]


def migrate_redis_secret(secrets_path: Path) -> list[str]:
    """Carry REDIS_PASSWORD over as VALKEY_PASSWORD."""
    if not secrets_path.is_file():
        return []
    secrets = _load(secrets_path)
    if "REDIS_PASSWORD" not in secrets:
        return []
    old = secrets.pop("REDIS_PASSWORD")
    if not str(secrets.get("VALKEY_PASSWORD") or "").strip():
        secrets["VALKEY_PASSWORD"] = old
    secrets_path.write_text(yaml.safe_dump(secrets, default_flow_style=False, sort_keys=False))
    secrets_path.chmod(0o600)
    return []


def run_migrations(deploy_path: Path, secrets_path: Path) -> list[str]:
    notes = migrate_redis_config(deploy_path, secrets_path.parent)
    notes += migrate_redis_secret(secrets_path)
    return notes
