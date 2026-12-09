from __future__ import annotations

import stat

import yaml

from scripts import migrations

STOCK = """\
# operator comment
nextcloud:
  domain: cloud.acme.test   # keep me

postgres:
  image: docker.io/library/postgres
  tag: "16-alpine"

redis:
  image: docker.io/library/redis
  tag: "7.4.12-alpine"

# Euro-Office
office:
  enabled: true
"""


def test_stock_redis_section_becomes_valkey_and_keeps_comments(tmp_path):
    deploy = tmp_path / "deploy.yaml"
    deploy.write_text(STOCK)
    notes = migrations.migrate_redis_config(deploy, tmp_path / "state")
    text = deploy.read_text()
    assert notes and "Valkey" in notes[0]
    assert "# operator comment" in text and "# keep me" in text and "# Euro-Office" in text
    data = yaml.safe_load(text)
    assert "redis" not in data
    assert data["valkey"] == {"image": migrations.VALKEY_IMAGE, "tag": migrations.VALKEY_TAG}
    assert list(data) == ["nextcloud", "postgres", "valkey", "office"]
    assert (tmp_path / "state" / "deploy.yaml.bak-redis").read_text() == STOCK
    # Second run: nothing left to do.
    assert migrations.migrate_redis_config(deploy, tmp_path / "state") == []
    assert deploy.read_text() == text


def test_engine_synced_valkey_tag_is_kept(tmp_path):
    # The engine's tag sync adds valkey.tag before the kit applies.
    deploy = tmp_path / "deploy.yaml"
    deploy.write_text(yaml.safe_dump({
        "nextcloud": {"domain": "cloud.acme.test"},
        "redis": {"image": "docker.io/library/redis", "tag": "7.4.12-alpine"},
        "office": {"enabled": True},
        "valkey": {"tag": "9.9.9-alpine"},
    }, sort_keys=False))
    migrations.migrate_redis_config(deploy, tmp_path / "state")
    data = yaml.safe_load(deploy.read_text())
    assert "redis" not in data
    assert data["valkey"] == {"tag": "9.9.9-alpine"}
    assert data["office"] == {"enabled": True}


def test_custom_redis_image_is_left_with_a_warning(tmp_path):
    deploy = tmp_path / "deploy.yaml"
    original = "redis:\n  image: registry.acme.test/redis\n  tag: '7'\n"
    deploy.write_text(original)
    notes = migrations.migrate_redis_config(deploy, tmp_path / "state")
    assert notes[0].startswith("Warning:")
    assert deploy.read_text() == original


def test_redis_password_carries_over(tmp_path):
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(yaml.safe_dump({"POSTGRES_ADMIN_PASSWORD": "pg", "REDIS_PASSWORD": "abc"}))
    migrations.migrate_redis_secret(secrets)
    data = yaml.safe_load(secrets.read_text())
    assert data == {"POSTGRES_ADMIN_PASSWORD": "pg", "VALKEY_PASSWORD": "abc"}
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600


def test_missing_files_are_fine(tmp_path):
    assert migrations.run_migrations(tmp_path / "deploy.yaml", tmp_path / "secrets.yaml") == []
