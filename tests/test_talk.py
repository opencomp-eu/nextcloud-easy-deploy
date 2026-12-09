from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from scripts import configure, talk
from tests.conftest import TALK_HOST, base_config


def settings(tmp_path, **talk_block) -> talk.TalkSettings:
    return talk.talk_settings(base_config(tmp_path, talk={"enabled": True, **talk_block}))


def test_defaults_match_the_example_and_cloud_firewall(tmp_path):
    s = settings(tmp_path)
    assert s.turn_port == 3478
    assert s.janus_ports == (20000, 29999)
    assert s.relay_ports == (49152, 49400)
    assert s.signaling_url == "wss://cloud.acme.test/standalone-signaling/"
    assert s.turn_server == "cloud.acme.test:3478"
    assert not s.recording
    example = yaml.safe_load((talk.Path(__file__).parent.parent / "deploy.yaml.example").read_text())
    from_example = talk.talk_settings({**example, "nextcloud": {"domain": "cloud.acme.test"}})
    assert from_example.janus_ports == s.janus_ports and from_example.relay_ports == s.relay_ports
    for image, default in (
        (from_example.signaling_image, talk.DEFAULT_SIGNALING_IMAGE),
        (from_example.janus_image, talk.DEFAULT_JANUS_IMAGE),
        (from_example.turn_image, talk.DEFAULT_TURN_IMAGE),
        (from_example.recording_image, talk.DEFAULT_RECORDING_IMAGE),
    ):
        assert image.split(":")[0] == default[0]


def test_older_turn_port_key_still_works(tmp_path):
    assert settings(tmp_path, turn_port=3479).turn_port == 3479
    assert settings(tmp_path, turn_port=3479, turn={"port": 3480}).turn_port == 3480


@pytest.mark.parametrize("block, message", [
    ({"janus": {"port_range": "30000"}}, "range of ports"),
    ({"janus": {"port_range": "abc-def"}}, "must look like"),
    ({"janus": {"port_range": "49000-49200"}}, "must not overlap"),
    ({"turn": {"relay_port_range": "3000-4000"}}, "must not contain the TURN port"),
    ({"public_ipv4": "2001:db8::1"}, "IPv4"),
    ({"public_ipv6": "not-an-ip"}, "IPv6"),
])
def test_bad_settings_are_rejected(tmp_path, block, message):
    with pytest.raises(ValueError, match=message):
        settings(tmp_path, **block)


def test_janus_listens_for_its_api_only_on_the_kit_gateway(tmp_path):
    ws = talk.janus_websockets_config(TALK_HOST)
    assert 'ws_ip = "172.30.0.1"' in ws
    assert "admin_ws = false" in ws and "wss = false" in ws
    jcfg = talk.janus_config(settings(tmp_path), TALK_HOST)
    assert "ipv6 = true" in jcfg
    assert 'ice_ignore_list = "docker,br-,veth,vmnet,vboxnet,virbr"' in jcfg
    assert "nat_1_1_mapping" not in jcfg
    assert "full_trickle = true" in jcfg


def test_one_to_one_nat_announces_the_public_address(tmp_path):
    host = talk.TalkHost(ipv4="203.0.113.10", ipv6="", local_ipv4="10.0.0.5",
                         gateway="172.30.0.1", dual_stack=False)
    jcfg = talk.janus_config(settings(tmp_path, public_ipv4="203.0.113.10"), host)
    assert 'nat_1_1_mapping = "203.0.113.10"' in jcfg
    assert "ipv6 = false" in jcfg
    turn = yaml.safe_load(talk.eturnal_config(settings(tmp_path), host))["eturnal"]
    assert turn["relay_ipv4_addr"] == "203.0.113.10"
    assert "relay_ipv6_addr" not in turn
    assert {entry["ip"] for entry in turn["listen"]} == {"0.0.0.0"}


def test_eturnal_config_relays_on_the_configured_range_and_keeps_no_secret(tmp_path):
    turn = yaml.safe_load(talk.eturnal_config(settings(tmp_path), TALK_HOST))["eturnal"]
    assert turn["relay_min_port"] == 49152 and turn["relay_max_port"] == 49400
    assert turn["relay_ipv6_addr"] == "2001:db8::10"
    assert turn["blacklist_peers"] == ["recommended"]
    assert {(entry["port"], entry["transport"]) for entry in turn["listen"]} == {(3478, "udp"), (3478, "tcp")}
    assert "secret" not in turn


def test_detect_host_warns_about_private_addresses(tmp_path, monkeypatch):
    monkeypatch.setattr(talk, "route_source", lambda family: "10.0.0.5" if family == 4 else "")
    monkeypatch.setattr(talk, "ipv6_available", lambda: False)
    host, notes = talk.detect_host(settings(tmp_path), "172.30.0.1")
    assert host.ipv4 == "10.0.0.5" and host.ipv6 == "" and host.nat_mapping == ""
    assert notes and "talk.public_ipv4" in notes[0]
    host, notes = talk.detect_host(settings(tmp_path, public_ipv4="203.0.113.10"), "172.30.0.1")
    assert host.nat_mapping == "203.0.113.10" and notes == []
    with pytest.raises(RuntimeError, match="gateway"):
        talk.detect_host(settings(tmp_path), "")


def test_network_gateway_reads_the_ipv4_gateway():
    def run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, "fd00::1 172.30.0.1 \n", "")

    assert talk.network_gateway("nextcloud-net", run) == "172.30.0.1"
    assert talk.network_gateway("x", lambda cmd, **_: subprocess.CompletedProcess(cmd, 1, "", "")) == ""


def test_configure_talk_sets_signaling_turn_stun_and_drops_recording(tmp_path, fake_occ):
    secrets = configure.TalkSecrets(turn="turn-secret", signaling="sig-secret")
    configure.configure_talk(fake_occ, settings(tmp_path), secrets)
    assert fake_occ.secret_calls == [
        ("talk:signaling:add", "wss://cloud.acme.test/standalone-signaling/", "sig-secret", "--verify"),
        ("talk:turn:add", "turn", "cloud.acme.test:3478", "udp,tcp", "--secret=turn-secret"),
    ]
    assert ("talk:stun:delete", "stun.nextcloud.com:443") in fake_occ.calls
    assert ("talk:stun:add", "cloud.acme.test:3478") in fake_occ.calls
    assert ("config:app:delete", "spreed", "recording_servers") in fake_occ.calls


def test_configure_talk_registers_the_recording_server(tmp_path, fake_occ):
    secrets = configure.TalkSecrets(turn="t", signaling="s", recording="rec-secret")
    configure.configure_talk(fake_occ, settings(tmp_path, recording={"enabled": True}), secrets)
    command = fake_occ.secret_calls[-1]
    assert command[:3] == ("config:app:set", "spreed", "recording_servers")
    assert command[-1] == "--type=array"
    value = json.loads(command[3].split("=", 1)[1])
    assert value == {"servers": [{"server": "http://talk-recording:1234", "verify": False}],
                     "secret": "rec-secret"}
    assert "rec-secret" not in " ".join(" ".join(call) for call in fake_occ.calls)


def test_render_writes_world_readable_configs(tmp_path):
    root = talk.render(tmp_path / "state", settings(tmp_path), TALK_HOST)
    names = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
    assert names == ["eturnal.yml", "janus/janus.jcfg", "janus/janus.plugin.videoroom.jcfg",
                     "janus/janus.transport.websockets.jcfg"]
    assert all((root / name).stat().st_mode & 0o004 for name in names)


def _runner(outputs):
    """Fake subprocess.run answering by the first matching command prefix."""
    seen = []

    def run(cmd, **_kwargs):
        seen.append(cmd)
        for prefix, (code, out) in outputs.items():
            if tuple(cmd[:len(prefix)]) == prefix:
                return subprocess.CompletedProcess(cmd, code, out, "")
        return subprocess.CompletedProcess(cmd, 1, "", "")

    run.seen = seen
    return run


def test_janus_hint_names_the_bridge_and_a_ufw_rule(tmp_path):
    run = _runner({
        ("docker", "exec"): (1, ""),
        ("docker", "network", "inspect"): (0, "0123456789abcdef <no value>\n"),
        ("systemctl",): (0, ""),
    })
    hint = talk.janus_unreachable_hint(settings(tmp_path), "172.30.0.1", run)
    assert "sudo ufw allow in on br-0123456789ab to 172.30.0.1 port 8188 proto tcp" in hint


def test_janus_hint_is_empty_when_signaling_reaches_janus(tmp_path):
    run = _runner({("docker", "exec"): (0, "")})
    assert talk.janus_unreachable_hint(settings(tmp_path), "172.30.0.1", run) == ""


def test_ufw_commands_cover_public_ports_and_the_api(tmp_path):
    commands = talk.ufw_commands(settings(tmp_path), "br-nextcloud", "172.30.0.1")
    assert commands == [
        "sudo ufw allow 3478/tcp",
        "sudo ufw allow 3478/udp",
        "sudo ufw allow 20000:29999/udp",
        "sudo ufw allow 49152:49400/udp",
        "sudo ufw allow in on br-nextcloud to 172.30.0.1 port 8188 proto tcp",
    ]
    assert talk.network_bridge("n", _runner({("docker",): (0, "abc123 br-custom\n")})) == "br-custom"
