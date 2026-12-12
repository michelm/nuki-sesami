import json

import pytest

from nuki_sesami.clients import SesamiClient, get_clients


def test_sesami_client_properties():
    client = SesamiClient({"macaddr": "AA:BB:CC:DD:EE:FF", "pubkey": "secret-pub-key"})

    assert client.macaddr == "AA:BB:CC:DD:EE:FF"
    assert client.pubkey == "secret-pub-key"


def test_get_clients_loads_entries(tmp_path):
    entries = [
        {"macaddr": "11:22:33:44:55:66", "pubkey": "key-1"},
        {"macaddr": "AA:BB:CC:DD:EE:FF", "pubkey": "key-2"},
    ]
    (tmp_path / "clients.json").write_text(json.dumps(entries))

    clients = get_clients(str(tmp_path))

    assert len(clients) == 2
    assert [(c.macaddr, c.pubkey) for c in clients] == [
        ("11:22:33:44:55:66", "key-1"),
        ("AA:BB:CC:DD:EE:FF", "key-2"),
    ]


def test_get_clients_empty_list(tmp_path):
    (tmp_path / "clients.json").write_text("[]")

    assert get_clients(str(tmp_path)) == []


def test_get_clients_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        get_clients(str(tmp_path))
