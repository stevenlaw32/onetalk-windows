import json
import threading


def test_concurrent_history_prepend_is_lossless_and_assigns_stable_ids(
    monkeypatch, tmp_path
):
    from onetalk.web import backend

    history_file = tmp_path / "history.json"
    monkeypatch.setattr(backend, "HISTORY_FILE", history_file)

    threads = [
        threading.Thread(
            target=backend._prepend_history,
            args=({"llmText": f"record-{index}"},),
        )
        for index in range(24)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert all(not thread.is_alive() for thread in threads)
    items = json.loads(history_file.read_text(encoding="utf-8"))
    assert len(items) == 24
    assert {item["llmText"] for item in items} == {
        f"record-{index}" for index in range(24)
    }
    assert len({item["recordId"] for item in items}) == 24


def test_history_update_by_id_does_not_modify_a_newer_record(monkeypatch, tmp_path):
    from onetalk.web import backend

    history_file = tmp_path / "history.json"
    monkeypatch.setattr(backend, "HISTORY_FILE", history_file)

    older_id, _ = backend._prepend_history({"llmText": "older", "humanText": ""})
    newer_id, _ = backend._prepend_history({"llmText": "newer", "humanText": ""})

    found, human_changed = backend._update_history(
        {"humanText": "edited older"}, record_id=older_id
    )
    assert found and human_changed
    items = json.loads(history_file.read_text(encoding="utf-8"))
    by_id = {item["recordId"]: item for item in items}

    assert by_id[older_id]["humanText"] == "edited older"
    assert by_id[newer_id]["humanText"] == ""


def test_history_prepend_is_idempotent_by_record_id(monkeypatch, tmp_path):
    from onetalk.web import backend

    history_file = tmp_path / "history.json"
    monkeypatch.setattr(backend, "HISTORY_FILE", history_file)

    backend._prepend_history({"recordId": "stable", "llmText": "first"})
    backend._prepend_history({"recordId": "stable", "llmText": "duplicate"})

    items = json.loads(history_file.read_text(encoding="utf-8"))
    assert items == [{"recordId": "stable", "llmText": "first"}]


def test_repeated_human_text_update_does_not_relearn(monkeypatch, tmp_path):
    from onetalk.web import backend

    history_file = tmp_path / "history.json"
    monkeypatch.setattr(backend, "HISTORY_FILE", history_file)
    record_id, _ = backend._prepend_history({"humanText": ""})
    learned = []
    monkeypatch.setattr(
        backend, "update_history_keywords", lambda text: learned.append(("history", text))
    )
    monkeypatch.setattr(
        backend, "update_user_profile", lambda text: learned.append(("profile", text))
    )
    client = backend.app.test_client()

    first = client.post(
        "/api/history/update",
        json={"record_id": record_id, "updates": {"humanText": "edited"}},
    )
    second = client.post(
        "/api/history/update",
        json={"record_id": record_id, "updates": {"humanText": "edited"}},
    )

    assert first.status_code == second.status_code == 200
    assert learned == [("history", "edited"), ("profile", "edited")]


def test_history_list_migrates_legacy_records_to_ids(monkeypatch, tmp_path):
    from onetalk.web import backend

    history_file = tmp_path / "history.json"
    history_file.write_text('[{"llmText":"legacy"}]', encoding="utf-8")
    monkeypatch.setattr(backend, "HISTORY_FILE", history_file)

    response = backend.app.test_client().get("/api/history/list")

    assert response.status_code == 200
    assert response.get_json()[0]["recordId"]
    assert json.loads(history_file.read_text(encoding="utf-8"))[0]["recordId"]
