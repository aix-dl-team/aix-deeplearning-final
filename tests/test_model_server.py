"""Python 모델 서버의 공개/내부 HTTP 계약. 원본 모델과 피처 함수는 수정하지 않는다."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

API_DIR = Path(__file__).resolve().parents[1] / "code" / "api"
sys.path.insert(0, str(API_DIR))

from model_server import create_app
from pr_features import build_features

META = json.loads((API_DIR / "model_meta.json").read_text(encoding="utf-8"))
EXAMPLE = json.loads((API_DIR / "example_request.json").read_text(encoding="utf-8"))


class FakePredictor:
    def __init__(self, failure=None, probability=0.9165):
        self.meta = {"model_version": META["model_version"]}
        self.features = META["features"]
        self.calls = []
        self.failure = failure
        self.probability = probability

    def predict_features(self, features):
        self.calls.append(copy.deepcopy(features))
        if self.failure:
            raise self.failure
        return self.probability


@pytest.fixture
def predictor():
    return FakePredictor()


@pytest.fixture
def client(predictor):
    with TestClient(create_app(predictor_factory=lambda: predictor)) as active:
        yield active


def assert_error(response, status, code):
    assert response.status_code == status
    payload = response.json()
    assert set(payload) == {"error"}
    assert set(payload["error"]) == {"code", "message"}
    assert payload["error"]["code"] == code
    assert payload["error"]["message"]


def test_actual_model_matches_original_cli_and_split_inference():
    completed = subprocess.run(
        [sys.executable, str(API_DIR / "predict.py"), str(API_DIR / "example_request.json")],
        capture_output=True, text=True, check=True,
    )
    original = json.loads(completed.stdout)
    assert original["merge_probability"] == 0.9165
    with TestClient(create_app()) as active:
        direct = active.post("/predict", json=EXAMPLE)
        assert direct.status_code == 200
        assert set(direct.json()) == {"merge_probability", "model_version", "elapsed_ms"}
        assert direct.json()["merge_probability"] == original["merge_probability"]
        assert direct.json()["model_version"] == original["model_version"]
        assert direct.json()["elapsed_ms"] >= 0
        prepared = active.post("/internal/prepare", json=EXAMPLE)
        assert prepared.status_code == 200
        prepared = prepared.json()
        assert prepared["features"] == build_features(EXAMPLE)
        inferred = active.post("/internal/infer", json={
            "model_version": prepared["model_version"], "features": prepared["features"],
        })
        assert inferred.status_code == 200
        assert set(inferred.json()) == {"merge_probability", "model_version", "inference_elapsed_ms"}
        assert inferred.json()["merge_probability"] == original["merge_probability"]
        assert inferred.json()["inference_elapsed_ms"] >= 0


def test_model_loads_once_for_all_endpoints():
    loaded = []

    def factory():
        loaded.append(FakePredictor())
        return loaded[-1]

    with TestClient(create_app(predictor_factory=factory)) as active:
        assert active.get("/health").json() == {"status": "ok", "model_version": META["model_version"]}
        for _ in range(2):
            assert active.post("/predict", json=EXAMPLE).status_code == 200
            prepared = active.post("/internal/prepare", json=EXAMPLE).json()
            assert active.post("/internal/infer", json={
                "model_version": prepared["model_version"], "features": prepared["features"],
            }).status_code == 200
        assert len(loaded) == 1
        assert len(loaded[0].calls) == 4  # prepare는 모델 추론을 호출하지 않는다.


def test_prepare_preserves_nulls_and_hashes_canonical_features(client, predictor):
    raw = {"agent": "Copilot", "files": [{"filename": None, "additions": None, "deletions": None}]}
    response = client.post("/internal/prepare", json=raw)
    assert response.status_code == 200
    prepared = response.json()
    features = build_features(raw)
    assert prepared["features"] == features
    for name in ("top_ext", "additions", "deletions", "log_churn"):
        assert prepared["features"][name] is None
    canonical = json.dumps(features, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    assert prepared["feature_hash"] == hashlib.sha256(canonical.encode()).hexdigest()
    reordered = {"files": raw["files"], "agent": "Copilot", "pr_number": 42}
    assert client.post("/internal/prepare", json=reordered).json()["feature_hash"] == prepared["feature_hash"]
    assert not predictor.calls
    assert client.post("/internal/infer", json={
        "model_version": prepared["model_version"], "features": features,
    }).status_code == 200


def test_file_order_tie_changes_feature_hash(client):
    raw = {"agent": "Copilot", "files": [
        {"filename": "src/a.py", "additions": 1, "deletions": 0},
        {"filename": "src/a.ts", "additions": 1, "deletions": 0},
    ]}
    first = client.post("/internal/prepare", json=raw).json()
    raw["files"].reverse()
    second = client.post("/internal/prepare", json=raw).json()
    assert first["features"]["top_ext"] == "py"
    assert second["features"]["top_ext"] == "ts"
    assert first["feature_hash"] != second["feature_hash"]


@pytest.mark.parametrize("path", ["/predict", "/internal/prepare"])
@pytest.mark.parametrize("payload,status,code", [
    ({"files": [{}]}, 400, "bad_request"),
    ({"agent": "Copilot"}, 400, "bad_request"),
    ({"agent": "new-agent", "files": [{}]}, 422, "invalid_pr"),
    ({"agent": "Copilot", "files": []}, 422, "invalid_pr"),
    ({"agent": "Copilot", "commits": [{}], "files": [{}]}, 422, "invalid_pr"),
    ({"agent": "Copilot", "files": [{"additions": -1}]}, 400, "bad_request"),
    ({"agent": "Copilot", "files": [{"additions": True}]}, 400, "bad_request"),
    ({"agent": "Copilot", "files": [{"additions": "1"}]}, 400, "bad_request"),
])
def test_raw_request_errors_use_common_envelope(client, path, payload, status, code):
    assert_error(client.post(path, json=payload), status, code)


def test_empty_commits_falls_back_and_nonempty_commits_take_priority(client):
    fallback = {"agent": "Copilot", "commits": [], "files": [{"filename": "a.py"}]}
    assert client.post("/internal/prepare", json=fallback).json()["features"] == build_features(fallback)
    priority = {**fallback, "commits": [{"files": [{"filename": "b.ts"}]}]}
    prepared = client.post("/internal/prepare", json=priority).json()
    assert prepared["features"] == build_features(priority)
    assert prepared["features"]["top_ext"] == "ts"


@pytest.mark.parametrize("path", ["/predict", "/internal/prepare", "/internal/infer"])
def test_malformed_json_utf8_and_nonfinite_json_are_400(client, path):
    headers = {"Content-Type": "application/json"}
    assert_error(client.post(path, content=b'{"broken":', headers=headers), 400, "bad_request")
    assert_error(client.post(path, content=b'{"broken":"\xff"}', headers=headers), 400, "bad_request")
    payload = {**EXAMPLE, "extra": float("nan")} if path != "/internal/infer" else {
        "model_version": META["model_version"], "features": {**build_features(EXAMPLE), "stars": float("nan")},
    }
    assert_error(client.post(path, content=json.dumps(payload), headers=headers), 400, "bad_request")


@pytest.mark.parametrize("path", ["/predict", "/internal/prepare", "/internal/infer"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"], ids=["high", "low"])
@pytest.mark.parametrize("placement", ["value", "key"])
def test_isolated_unicode_surrogates_are_400(client, path, surrogate, placement):
    if path == "/internal/infer":
        payload = {"model_version": META["model_version"], "features": build_features(EXAMPLE)}
        target = payload["features"]
        field = "lang"
    else:
        payload = copy.deepcopy(EXAMPLE)
        target = payload["repo"] if placement == "value" else payload
        field = "language"
    target[field if placement == "value" else surrogate] = surrogate if placement == "value" else 0
    # ASCII JSON escapes reach the server without the HTTP client's UTF-8 encoder rejecting them first.
    response = client.post(path, content=json.dumps(payload), headers={"Content-Type": "application/json"})
    assert_error(response, 400, "bad_request")
    response.content.decode("utf-8")


@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"], ids=["high", "low"])
def test_invalid_unicode_key_in_validation_error_has_safe_400_response(client, surrogate):
    # InferenceRequest forbids unknown top-level keys before raw_json runs.
    payload = {"model_version": META["model_version"], "features": build_features(EXAMPLE), surrogate: 0}
    response = client.post("/internal/infer", content=json.dumps(payload), headers={"Content-Type": "application/json"})
    assert_error(response, 400, "bad_request")
    response.content.decode("utf-8")


@pytest.mark.parametrize("escaped", [True, False], ids=["escaped-surrogate-pair", "utf8"])
def test_valid_emoji_korean_keys_and_filenames_are_preserved(client, escaped):
    payload = {
        "agent": "Copilot", "title": "fix: 한글 😀", "body": "정상 Unicode 본문 😀",
        "repo": {"language": "한글😀"}, "한글키😀": "추가 정보",
        "files": [{"filename": "tests/test_한글😀.py", "additions": 1, "deletions": None}],
    }
    content = json.dumps(payload, ensure_ascii=escaped).encode("utf-8")
    if escaped:
        assert b"\\ud83d\\ude00" in content
    headers = {"Content-Type": "application/json"}
    direct = client.post("/predict", content=content, headers=headers)
    prepared = client.post("/internal/prepare", content=content, headers=headers)
    assert direct.status_code == prepared.status_code == 200
    prepared = prepared.json()
    expected = build_features(payload)
    assert prepared["features"] == expected
    canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    assert prepared["feature_hash"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    inferred = client.post("/internal/infer", json={
        "model_version": prepared["model_version"], "features": prepared["features"],
    })
    assert inferred.status_code == 200
    assert inferred.json()["merge_probability"] == direct.json()["merge_probability"]


def test_model_version_change_requires_reprepare(client, predictor):
    prepared = client.post("/internal/prepare", json=EXAMPLE).json()
    predictor.meta["model_version"] = "new-model"
    assert_error(client.post("/internal/infer", json={
        "model_version": prepared["model_version"], "features": prepared["features"],
    }), 409, "model_version_mismatch")
    assert not predictor.calls


@pytest.mark.parametrize("change", [
    {"stars": -1}, {"stars": True}, {"stars": "2"}, {"stars": 1.5},
    {"stars": {"nested": 1}}, {"agent": None}, {"agent": "new-agent"},
    {"has_test": 2}, {"has_test": 1.0}, {"test_line_share": 1.1},
    {"doc_file_share": -0.1}, {"title_len": None}, {"log_churn": -1},
])
def test_inference_rejects_invalid_feature_values(client, change):
    features = {**build_features(EXAMPLE), **change}
    assert_error(client.post("/internal/infer", json={
        "model_version": META["model_version"], "features": features,
    }), 422, "invalid_pr")


@pytest.mark.parametrize("extra", [False, True])
def test_inference_requires_exact_model_feature_keys(client, extra):
    features = build_features(EXAMPLE)
    if extra:
        features["extra"] = 1
    else:
        del features["stars"]
    assert_error(client.post("/internal/infer", json={
        "model_version": META["model_version"], "features": features,
    }), 422, "invalid_pr")


@pytest.mark.parametrize("failure,probability", [(RuntimeError("private details"), 0.5), (None, float("nan"))])
def test_inference_failures_are_generic_500(failure, probability):
    predictor = FakePredictor(failure=failure, probability=probability)
    with TestClient(create_app(predictor_factory=lambda: predictor)) as active:
        for path, payload in [("/predict", EXAMPLE), ("/internal/infer", {
            "model_version": META["model_version"], "features": build_features(EXAMPLE),
        })]:
            response = active.post(path, json=payload)
            assert_error(response, 500, "model_error")
            assert "private details" not in response.text
