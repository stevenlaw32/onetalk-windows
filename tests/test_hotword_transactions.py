import json
import threading


def test_duplicate_concurrent_correction_requests_commit_and_learn_once(
    monkeypatch, tmp_path
):
    from onetalk.web import backend

    hotwords_file = tmp_path / "user_hotwords.json"
    monkeypatch.setattr(backend, "USER_HOTWORDS_FILE", hotwords_file)
    monkeypatch.setattr(backend, "_sync_jieba_user_dict", lambda *_args: None)
    learned = []
    learned_lock = threading.Lock()

    def record_once(source, target):
        with learned_lock:
            learned.append((source, target))

    monkeypatch.setattr(backend, "record_correction_pattern", record_once)
    statuses = []

    def submit():
        response = backend.app.test_client().post(
            "/api/hotwords/add_corrections",
            json={"corrections": [{"from": "旧词", "to": "新词"}]},
        )
        statuses.append(response.status_code)

    threads = [threading.Thread(target=submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert all(not thread.is_alive() for thread in threads)
    assert statuses == [200] * 8
    data = json.loads(hotwords_file.read_text(encoding="utf-8"))
    assert data["corrections"] == [
        {"from": "旧词", "to": "新词", "type": "hard"}
    ]
    assert learned == [("旧词", "新词")]
