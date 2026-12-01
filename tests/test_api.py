"""API contract and persistence checks; no training dataset is required."""

import copy
import json
from pathlib import Path
import sqlite3
import sys
import time

import pytest
from fastapi.testclient import TestClient


API_DIR = Path(__file__).resolve().parents[1] / "code" / "api"
sys.path.insert(0, str(API_DIR))

from backend_app import create_app
from pr_features import build_features


class RecordingPredictor:
    """Exercise the HTTP/storage boundary without repeatedly loading XGBoost."""

    def __init__(self, delay=0, failure=None):
        self.meta = {"model_version": "test-r1"}
        self.model_version = self.meta["model_version"]
        self.calls = []
        self.delay = delay
        self.failure = failure

    def predict_features(self, features):
        self.calls.append(copy.deepcopy(features))
        if self.delay:
            time.sleep(self.delay)
        if self.failure:
            raise self.failure
        return 0.812345


@pytest.fixture
def example_request():
    return json.loads((API_DIR / "example_request.json").read_text(encoding="utf-8"))


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "predictions.sqlite3"


@pytest.fixture
def predictor():
    return RecordingPredictor()


@pytest.fixture
def client(db_path, predictor):
    with TestClient(create_app(db_path=db_path, predictor_factory=lambda: predictor)) as active:
        yield active


def saved_rows(db_path):
    with sqlite3.connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM predictions ORDER BY rowid")]


def assert_error(response, status, code):
    assert response.status_code == status
    payload = response.json()
    assert set(payload) == {"error"}
    assert set(payload["error"]) == {"code", "message"}
    assert payload["error"]["code"] == code
    assert isinstance(payload["error"]["message"], str)
    assert payload["error"]["message"].strip()


def test_example_with_real_model_matches_supplied_prediction(db_path, example_request):
    with TestClient(create_app(db_path=db_path)) as client:
        response = client.post("/predict", json=example_request)

    assert response.status_code == 200
    result = response.json()
    assert set(result) == {"merge_probability", "model_version", "elapsed_ms"}
    assert result["merge_probability"] == pytest.approx(0.9165, abs=5e-5)
    assert result["model_version"] == "r1-xgb-20260331"
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] >= 0
    row, = saved_rows(db_path)
    assert json.loads(row["request_json"]) == example_request
    assert json.loads(row["features_json"]) == build_features(example_request)
    for field in ("merge_probability", "model_version", "elapsed_ms"):
        assert row[field] == result[field]
    assert row["repo_prior_prs"] == 5
    assert row["prior_source"] == "explicit"
    assert row["repo_full_name"] == example_request["repo"]["full_name"]
    assert row["request_id"]


def test_model_is_loaded_once_per_lifespan(db_path, example_request):
    creations = []

    def factory():
        model = RecordingPredictor()
        creations.append(model)
        return model

    app = create_app(db_path=db_path, predictor_factory=factory)
    with TestClient(app) as client:
        assert len(creations) == 1
        for _ in range(2):
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok", "model_version": "test-r1"}
            assert client.post("/predict", json=example_request).status_code == 200
        assert len(creations) == 1
        assert len(creations[0].calls) == 2


@pytest.mark.parametrize("body", ["{", "[]", "null", '"text"', "42"])
def test_malformed_or_nonobject_json_has_common_400_envelope(client, db_path, body):
    response = client.post("/predict", content=body, headers={"Content-Type": "application/json"})
    assert_error(response, 400, "bad_request")
    assert saved_rows(db_path) == []


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"files": [{}]},
        {"agent": "Claude_Code"},
        {"agent": [], "files": [{}]},
        {"agent": "Claude_Code", "files": "not-a-list"},
        {"agent": "Claude_Code", "files": ["not-an-object"]},
        {"agent": "Claude_Code", "commits": ["not-an-object"]},
        {"agent": "Claude_Code", "commits": [{"files": {}}]},
        {"agent": "Claude_Code", "files": [{}], "repo": []},
        {"agent": "Claude_Code", "files": [{}], "repo": {"stars": -1}},
        {"agent": "Claude_Code", "files": [{}], "repo": {"forks": "3"}},
        {"agent": "Claude_Code", "files": [{}], "repo_prior_prs": -1},
        {"agent": "Claude_Code", "files": [{"additions": -1}]},
        {"agent": "Claude_Code", "files": [{"deletions": True}]},
        {"agent": "Claude_Code", "files": [{"filename": []}]},
    ],
)
def test_bad_structure_and_numeric_values_are_rejected_before_inference(client, predictor, db_path, payload):
    assert_error(client.post("/predict", json=payload), 400, "bad_request")
    assert predictor.calls == []
    assert saved_rows(db_path) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"agent": "unknown-agent", "files": [{"filename": "a.py"}]},
        {"agent": "Claude_Code", "files": []},
        {"agent": "Claude_Code", "commits": []},
        {"agent": "Claude_Code", "commits": [{"files": []}]},
    ],
)
def test_unsupported_prs_have_common_422_envelope(client, predictor, db_path, payload):
    assert_error(client.post("/predict", json=payload), 422, "invalid_pr")
    assert predictor.calls == []
    assert saved_rows(db_path) == []


def test_official_feature_builder_handles_commit_rows_and_missing_values(client, predictor, db_path):
    payload = {
        "agent": "OpenAI_Codex",
        "title": "fix: preserve empty fields",
        "body": None,
        "repo": {"language": None, "stars": None, "forks": None},
        "commits": [
            {"files": [{"filename": "src/CONFIG.py", "additions": 3, "deletions": None}]},
            {"files": [
                {"filename": "src/CONFIG.py", "additions": 2, "deletions": 1},
                {"filename": "tests/test_config.py", "additions": 5, "deletions": 0},
                {"filename": None, "additions": None, "deletions": None},
            ]},
        ],
    }
    response = client.post("/predict", json=payload)
    assert response.status_code == 200
    expected = build_features(payload)
    assert predictor.calls == [expected]
    row, = saved_rows(db_path)
    assert json.loads(row["request_json"]) == payload
    assert json.loads(row["features_json"]) == expected
    assert row["repo_prior_prs"] == 0
    assert row["prior_source"] == "default"


def test_elapsed_time_includes_inference(db_path, example_request):
    model = RecordingPredictor(delay=0.02)
    with TestClient(create_app(db_path=db_path, predictor_factory=lambda: model)) as client:
        response = client.post("/predict", json=example_request)
    assert response.status_code == 200
    assert response.json()["elapsed_ms"] >= 15


def test_prior_count_is_distinct_per_repo_and_excludes_current_pr(db_path, example_request):
    model = RecordingPredictor()

    def request(number, repo="org/a", explicit=None):
        payload = copy.deepcopy(example_request)
        payload.pop("repo_prior_prs")
        payload["repo"]["full_name"] = repo
        payload["pr_number"] = number
        if explicit is not None:
            payload["repo_prior_prs"] = explicit
        return payload

    with TestClient(create_app(db_path=db_path, predictor_factory=lambda: model)) as client:
        requests = [request(10), request(10), request(11), request(11), request(12, explicit=7), request(20, "org/b")]
        for payload in requests:
            assert client.post("/predict", json=payload).status_code == 200

    rows = saved_rows(db_path)
    assert [row["repo_prior_prs"] for row in rows] == [0, 0, 1, 1, 7, 0]
    assert [row["prior_source"] for row in rows] == ["history", "history", "history", "history", "explicit", "history"]
    assert len({row["request_id"] for row in rows}) == len(rows)
    assert [features["repo_prior_prs"] for features in model.calls] == [0, 0, 1, 1, 7, 0]

    # A new app instance must recover history from SQLite, not process memory.
    with TestClient(create_app(db_path=db_path, predictor_factory=lambda: model)) as client:
        assert client.post("/predict", json=request(13)).status_code == 200
        # An explicit zero must not be replaced by the nonzero historical count.
        assert client.post("/predict", json=request(14, explicit=0)).status_code == 200
    assert [row["repo_prior_prs"] for row in saved_rows(db_path)[-2:]] == [3, 0]
    assert saved_rows(db_path)[-1]["prior_source"] == "explicit"


def test_requests_without_pr_identity_do_not_invent_history(client, predictor, db_path, example_request):
    payload = copy.deepcopy(example_request)
    payload.pop("repo_prior_prs")
    for _ in range(2):
        assert client.post("/predict", json=payload).status_code == 200
    assert [features["repo_prior_prs"] for features in predictor.calls] == [0, 0]
    assert [row["prior_source"] for row in saved_rows(db_path)] == ["default", "default"]


def test_prediction_failure_has_common_500_envelope_and_is_not_saved(db_path, example_request):
    model = RecordingPredictor(failure=RuntimeError("test inference failure"))
    with TestClient(create_app(db_path=db_path, predictor_factory=lambda: model)) as client:
        response = client.post("/predict", json=example_request)
    assert_error(response, 500, "model_error")
    assert saved_rows(db_path) == []


@pytest.mark.parametrize(
    "created_at",
    [
        1767225600,
        1767225600.5,
        "2026-01-01",
        "2026-01-01T00:00:00",
        "2026-01-01t00:00:00Z",
        "2026-01-01T00:00:00z",
        "not-a-timestamp",
    ],
)
def test_created_at_requires_a_strict_timezone_iso_string(client, predictor, db_path, example_request, created_at):
    payload = copy.deepcopy(example_request)
    payload["created_at"] = created_at
    assert_error(client.post("/predict", json=payload), 400, "bad_request")
    assert predictor.calls == []
    assert saved_rows(db_path) == []


@pytest.mark.parametrize(
    ("created_at", "expected_utc"),
    [
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000000+00:00"),
        ("2026-01-01T09:00:00+09:00", "2026-01-01T00:00:00.000000+00:00"),
        ("2025-12-31T18:30:00-05:30", "2026-01-01T00:00:00.000000+00:00"),
    ],
)
def test_timezone_offsets_are_normalized_only_in_storage(client, db_path, example_request, created_at, expected_utc):
    payload = copy.deepcopy(example_request)
    payload["created_at"] = created_at
    assert client.post("/predict", json=payload).status_code == 200
    row, = saved_rows(db_path)
    assert row["created_at"] == expected_utc
    assert json.loads(row["request_json"])["created_at"] == created_at


def test_created_at_history_uses_strict_utc_cutoff(client, predictor, db_path, example_request):
    def request(number, created_at=None):
        payload = copy.deepcopy(example_request)
        payload.pop("repo_prior_prs")
        payload["repo"]["full_name"] = "org/time"
        payload["pr_number"] = number
        if created_at is not None:
            payload["created_at"] = created_at
        return payload

    # These arrive out of PR creation order. Missing times cannot prove precedence.
    inputs = [
        request(1, "2026-01-01T01:00:00+09:00"),
        request(2, "2026-01-02T00:00:00Z"),
        request(3, "2026-01-01T00:00:00Z"),
        request(4),
        request(5, "2026-01-01T09:00:00+09:00"),
    ]
    for payload in inputs:
        assert client.post("/predict", json=payload).status_code == 200

    row = saved_rows(db_path)[-1]
    assert row["repo_prior_prs"] == 1
    assert row["prior_basis"] == "created_at"
    assert predictor.calls[-1]["repo_prior_prs"] == 1
    assert row["created_at"] == "2026-01-01T00:00:00.000000+00:00"
    # The current PR must stay excluded when predicting it again with a later cutoff.
    assert client.post("/predict", json=request(5, "2026-01-02T00:00:00Z")).status_code == 200
    assert saved_rows(db_path)[-1]["repo_prior_prs"] == 2


def test_repository_identity_is_trimmed_and_casefolded(client, db_path, example_request):
    for number, repo in [(11, "Org/Repo"), (11, "org/repo"), (12, " ORG/REPO "), (13, "other/repo")]:
        payload = copy.deepcopy(example_request)
        payload.pop("repo_prior_prs")
        payload["pr_number"] = number
        payload["repo"]["full_name"] = repo
        assert client.post("/predict", json=payload).status_code == 200
    rows = saved_rows(db_path)
    assert [row["repo_prior_prs"] for row in rows] == [0, 0, 1, 0]
    assert [row["repo_full_name"] for row in rows] == ["org/repo", "org/repo", "org/repo", "other/repo"]
    with sqlite3.connect(db_path) as connection:
        count, = connection.execute("SELECT count(*) FROM observed_prs WHERE repo_full_name='org/repo'").fetchone()
    assert count == 2


@pytest.mark.parametrize("commits", [None, []])
def test_falsy_commits_fall_back_to_files(client, predictor, example_request, commits):
    payload = copy.deepcopy(example_request)
    payload["commits"] = commits
    payload["files"] = [{"filename": "src/fallback.py", "additions": 4, "deletions": 1}]
    assert client.post("/predict", json=payload).status_code == 200
    assert predictor.calls == [build_features(payload)]


def test_truthy_commits_take_precedence_over_top_level_files(client, predictor, example_request):
    payload = copy.deepcopy(example_request)
    payload["files"] = [{"filename": "ignored.py", "additions": 1000, "deletions": 1000}]
    assert client.post("/predict", json=payload).status_code == 200
    assert predictor.calls == [build_features(payload)]
    assert predictor.calls[0]["additions"] == 37


def test_nonempty_commit_list_without_rows_does_not_use_files_fallback(client, predictor, db_path, example_request):
    payload = copy.deepcopy(example_request)
    payload["commits"] = [{"files": []}]
    payload["files"] = [{"filename": "fallback.py", "additions": 1, "deletions": 0}]
    assert_error(client.post("/predict", json=payload), 422, "invalid_pr")
    assert predictor.calls == []
    assert saved_rows(db_path) == []


def test_all_null_line_counts_preserve_original_feature_nulls(client, predictor, db_path):
    payload = {
        "agent": "Claude_Code",
        "files": [{"filename": "src/main.py", "additions": None, "deletions": None}],
    }
    assert client.post("/predict", json=payload).status_code == 200
    expected = build_features(payload)
    assert predictor.calls == [expected]
    row, = saved_rows(db_path)
    assert json.loads(row["features_json"]) == expected
    assert expected["additions"] is None
    assert expected["deletions"] is None
    assert expected["log_churn"] is None


def test_concurrent_unique_prs_have_serialized_prior_counts(client, db_path, example_request):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(6)

    def send(number):
        payload = copy.deepcopy(example_request)
        payload.pop("repo_prior_prs")
        payload["repo"]["full_name"] = "org/concurrent"
        payload["pr_number"] = number
        ready.wait(timeout=10)
        return client.post("/predict", json=payload)

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(send, range(101, 107)))
    assert [response.status_code for response in responses] == [200] * 6
    rows = saved_rows(db_path)
    assert len(rows) == 6
    assert sorted(row["repo_prior_prs"] for row in rows) == list(range(6))
    assert len({row["request_id"] for row in rows}) == 6


def test_concurrent_duplicate_prs_are_observed_once(client, db_path, example_request):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(6)

    def send(number):
        payload = copy.deepcopy(example_request)
        payload.pop("repo_prior_prs")
        payload["repo"]["full_name"] = "org/duplicates"
        payload["pr_number"] = number
        ready.wait(timeout=10)
        return client.post("/predict", json=payload)

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(send, [21, 21, 22, 22, 23, 23]))
    assert [response.status_code for response in responses] == [200] * 6
    with sqlite3.connect(db_path) as connection:
        observed, = connection.execute("SELECT count(*) FROM observed_prs").fetchone()
    assert observed == 3
    assert len(saved_rows(db_path)) == 6

    payload = copy.deepcopy(example_request)
    payload.pop("repo_prior_prs")
    payload["repo"]["full_name"] = "org/duplicates"
    payload["pr_number"] = 24
    assert client.post("/predict", json=payload).status_code == 200
    assert saved_rows(db_path)[-1]["repo_prior_prs"] == 3


@pytest.mark.parametrize("failure_point", ["model", "save"])
def test_failed_request_rolls_back_prediction_and_observed_history(db_path, example_request, monkeypatch, failure_point):
    model = RecordingPredictor()
    app = create_app(db_path=db_path, predictor_factory=lambda: model)
    payload = copy.deepcopy(example_request)
    payload.pop("repo_prior_prs")
    payload["repo"]["full_name"] = "org/rollback"
    payload["pr_number"] = 1

    with TestClient(app) as client:
        store = app.state.store
        original_save = store.save
        if failure_point == "model":
            model.failure = RuntimeError("injected model failure")
        else:
            def save_then_fail(*args, **kwargs):
                # Fail after both INSERTs to verify transaction rollback, not just
                # an early exit before any persistence has happened.
                original_save(*args, **kwargs)
                raise sqlite3.OperationalError("injected database failure")

            monkeypatch.setattr(store, "save", save_then_fail)

        assert_error(client.post("/predict", json=payload), 500, "model_error")
        assert saved_rows(db_path) == []
        with sqlite3.connect(db_path) as connection:
            observed, = connection.execute("SELECT count(*) FROM observed_prs").fetchone()
        assert observed == 0

        model.failure = None
        monkeypatch.setattr(store, "save", original_save)
        payload["pr_number"] = 2
        assert client.post("/predict", json=payload).status_code == 200
        row, = saved_rows(db_path)
        assert row["repo_prior_prs"] == 0


def test_invalid_utf8_json_uses_common_400_envelope(client, predictor, db_path):
    body = b'{"agent":"Claude_Code","title":"' + bytes([255]) + b'","files":[{}]}'
    response = client.post("/predict", content=body, headers={"Content-Type": "application/json"})
    assert_error(response, 400, "bad_request")
    assert predictor.calls == []
    assert saved_rows(db_path) == []


@pytest.mark.parametrize("field", ["pr_number", "repo_prior_prs"])
def test_values_outside_sqlite_integer_range_are_rejected(client, predictor, db_path, example_request, field):
    payload = copy.deepcopy(example_request)
    payload[field] = 2**63
    assert_error(client.post("/predict", json=payload), 400, "bad_request")
    assert predictor.calls == []
    assert saved_rows(db_path) == []


def test_nan_in_extra_json_field_is_rejected_before_inference(client, predictor, db_path, example_request):
    payload = copy.deepcopy(example_request)
    payload["extra"] = float("nan")
    response = client.post(
        "/predict", content=json.dumps(payload), headers={"Content-Type": "application/json"},
    )
    assert_error(response, 400, "bad_request")
    assert predictor.calls == []
    assert saved_rows(db_path) == []
