"""Python 모델 서버의 공개/내부 HTTP 계약. 원본 모델과 피처 함수는 수정하지 않는다."""
import copy
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from threading import Event

from fastapi.testclient import TestClient
import httpx
import pytest
from xgboost.core import XGBoostError

API_DIR = Path(__file__).resolve().parents[1] / "code" / "api"
sys.path.insert(0, str(API_DIR))

import model_server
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
@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), float("-inf")], ids=["nan", "infinity", "negative-infinity"])
def test_malformed_json_utf8_and_nonfinite_json_are_400(client, path, nonfinite):
    headers = {"Content-Type": "application/json"}
    assert_error(client.post(path, content=b'{"broken":', headers=headers), 400, "bad_request")
    assert_error(client.post(path, content=b'{"broken":"\xff"}', headers=headers), 400, "bad_request")
    payload = {**EXAMPLE, "extra": nonfinite} if path != "/internal/infer" else {
        "model_version": META["model_version"], "features": {**build_features(EXAMPLE), "stars": nonfinite},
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
    current = client.post("/internal/prepare", json=EXAMPLE).json()
    assert current["model_version"] == "new-model"
    assert current["feature_hash"] == prepared["feature_hash"]
    recovered = client.post("/internal/infer", json={
        "model_version": current["model_version"], "features": current["features"],
    })
    assert recovered.status_code == 200
    assert recovered.json()["model_version"] == "new-model"
    assert len(predictor.calls) == 1


@pytest.mark.parametrize("change", [
    {"stars": -1}, {"stars": True}, {"stars": "2"}, {"stars": 1.5},
    {"stars": {"nested": 1}}, {"agent": None}, {"agent": "new-agent"},
    {"has_test": 2}, {"has_test": 1.0}, {"test_line_share": 1.1},
    {"doc_file_share": -0.1}, {"title_len": None}, {"log_churn": -1}, {"stars": 10**400},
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


def prediction_payload(path):
    if path == "/internal/infer":
        return {"model_version": META["model_version"], "features": build_features(EXAMPLE)}
    return copy.deepcopy(EXAMPLE)


@pytest.mark.parametrize("path", ["/predict", "/internal/infer"])
@pytest.mark.parametrize("output", [
    True, False, float("nan"), float("inf"), float("-inf"), -0.01, 1.01, "0.5", None, [0.5], {"p": 0.5},
], ids=["true", "false", "nan", "positive-infinity", "negative-infinity", "negative", "over-one",
        "string", "null", "array", "object"])
def test_invalid_model_output_is_500_and_same_worker_recovers(client, predictor, path, output):
    predictor.probability = output
    payload = prediction_payload(path)
    assert_error(client.post(path, json=payload), 500, "model_error")
    assert client.get("/health").status_code == 200
    predictor.probability = 0.8123
    recovered = client.post(path, json=payload)
    assert recovered.status_code == 200
    assert recovered.json()["merge_probability"] == 0.8123
    assert len(predictor.calls) == 2


@pytest.mark.parametrize("path", ["/predict", "/internal/infer"])
@pytest.mark.parametrize("failure_type", [RuntimeError, ValueError], ids=["runtime-error", "value-error"])
def test_transient_inference_exception_is_500_and_same_worker_recovers(client, predictor, path, failure_type):
    predictor.failure = failure_type("private model inference failure")
    payload = prediction_payload(path)
    failed = client.post(path, json=payload)
    assert_error(failed, 500, "model_error")
    assert "private model inference failure" not in failed.text
    assert len(predictor.calls) == 1
    assert client.get("/health").status_code == 200
    assert client.post("/internal/prepare", json=EXAMPLE).status_code == 200
    assert len(predictor.calls) == 1  # 준비 단계는 장애 중인 추론을 호출하지 않는다.
    predictor.failure = None
    recovered = client.post(path, json=payload)
    assert recovered.status_code == 200
    assert recovered.json()["merge_probability"] == 0.9165
    assert len(predictor.calls) == 2


@pytest.mark.parametrize("path", ["/predict", "/internal/infer"])
@pytest.mark.parametrize("probability", [0.0, 1.0])
def test_probability_boundaries_are_successful(client, predictor, path, probability):
    predictor.probability = probability
    response = client.post(path, json=prediction_payload(path))
    assert response.status_code == 200
    assert response.json()["merge_probability"] == probability


@pytest.mark.parametrize("path", ["/predict", "/internal/prepare"])
@pytest.mark.parametrize("failure_type", [RuntimeError, ValueError], ids=["runtime-error", "value-error"])
def test_feature_builder_failure_is_server_error_and_recovers(client, predictor, monkeypatch, path, failure_type):
    calls = []

    def flaky_builder(raw):
        calls.append(copy.deepcopy(raw))
        if len(calls) == 1:
            raise failure_type("private feature pipeline failure")
        return build_features(raw)

    monkeypatch.setattr(model_server.pr_features, "build_features", flaky_builder)
    failed = client.post(path, json=EXAMPLE)
    assert_error(failed, 500, "model_error")
    assert "private feature pipeline failure" not in failed.text
    assert not predictor.calls
    assert client.get("/health").status_code == 200
    recovered = client.post(path, json=EXAMPLE)
    assert recovered.status_code == 200
    if path == "/internal/prepare":
        assert recovered.json()["features"] == build_features(EXAMPLE)
        assert not predictor.calls
    else:
        assert recovered.json()["merge_probability"] == predictor.probability
        assert len(predictor.calls) == 1
    assert calls == [EXAMPLE, EXAMPLE]


@pytest.mark.parametrize("path", ["/predict", "/internal/prepare"])
@pytest.mark.parametrize("fault", ["missing-key", "extra-key", "nested-number", "nan", "bad-ratio"])
def test_corrupt_generated_features_are_500_before_inference(client, predictor, monkeypatch, path, fault):
    calls = []

    def faulty_builder(raw):
        features = build_features(raw)
        calls.append(True)
        if len(calls) == 1:
            if fault == "missing-key":
                del features["stars"]
            elif fault == "extra-key":
                features["debug"] = 1
            elif fault == "nested-number":
                features["n_files"] = {"count": 1}
            elif fault == "nan":
                features["log_churn"] = float("nan")
            else:
                features["test_line_share"] = 1.5
        return features

    monkeypatch.setattr(model_server.pr_features, "build_features", faulty_builder)
    assert_error(client.post(path, json=EXAMPLE), 500, "model_error")
    assert not predictor.calls
    recovered = client.post(path, json=EXAMPLE)
    assert recovered.status_code == 200
    assert len(predictor.calls) == (1 if path == "/predict" else 0)


def test_hash_preparation_failure_recovers_without_loading_or_running_model(client, predictor, monkeypatch):
    original = model_server.canonical_feature_hash
    calls = []

    def flaky_hash(features):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("private hash preparation failure")
        return original(features)

    monkeypatch.setattr(model_server, "canonical_feature_hash", flaky_hash)
    failed = client.post("/internal/prepare", json=EXAMPLE)
    assert_error(failed, 500, "model_error")
    assert "private hash preparation failure" not in failed.text
    recovered = client.post("/internal/prepare", json=EXAMPLE)
    assert recovered.status_code == 200
    assert recovered.json()["feature_hash"] == original(build_features(EXAMPLE))
    assert not predictor.calls


@pytest.mark.parametrize("fault", ["missing-metadata", "corrupt-model"])
def test_real_worker_startup_failure_does_not_publish_service_and_can_restart(tmp_path, monkeypatch, fault):
    if fault == "corrupt-model":
        (tmp_path / "model_meta.json").write_text(json.dumps(META), encoding="utf-8")
        (tmp_path / "model_r1.json").write_text("not an XGBoost model", encoding="utf-8")
    monkeypatch.setenv("PR_API_MODEL_DIR", str(tmp_path))
    application = create_app()
    expected_error = FileNotFoundError if fault == "missing-metadata" else XGBoostError
    with pytest.raises(expected_error):
        with TestClient(application):
            pytest.fail("worker must not complete startup with missing/corrupt model artifacts")
    assert not hasattr(application.state, "service")

    monkeypatch.setenv("PR_API_MODEL_DIR", str(API_DIR))
    with TestClient(application) as recovered:
        assert recovered.get("/health").json() == {"status": "ok", "model_version": META["model_version"]}
        response = recovered.post("/predict", json=EXAMPLE)
        assert response.status_code == 200
        assert response.json()["merge_probability"] == 0.9165


def test_invalid_internal_input_does_not_call_model_and_next_request_succeeds(client, predictor):
    invalid = prediction_payload("/internal/infer")
    invalid["features"]["stars"] = True
    assert_error(client.post("/internal/infer", json=invalid), 422, "invalid_pr")
    assert not predictor.calls
    recovered = client.post("/internal/infer", json=prediction_payload("/internal/infer"))
    assert recovered.status_code == 200
    assert len(predictor.calls) == 1


def test_default_request_and_in_flight_limits(client):
    capacity = client.app.state.model_capacity
    assert capacity.maximum == 8
    assert capacity.maximum_body == 1024 * 1024
    assert capacity.body_read_timeout_ms == 2000
    assert capacity.task_stall_ms == 30000
    assert capacity.in_flight == 0


@pytest.mark.parametrize("name,value", [
    ("MODEL_MAX_IN_FLIGHT", "0"), ("MODEL_MAX_IN_FLIGHT", "-1"), ("MODEL_MAX_IN_FLIGHT", "no"),
    ("MODEL_MAX_REQUEST_BYTES", "0"), ("MODEL_MAX_REQUEST_BYTES", "-1"), ("MODEL_MAX_REQUEST_BYTES", "1.5"),
    ("MODEL_BODY_READ_TIMEOUT_MS", "0"), ("MODEL_BODY_READ_TIMEOUT_MS", "no"),
    ("MODEL_TASK_STALL_MS", "0"), ("MODEL_TASK_STALL_MS", "-1"),
])
def test_invalid_capacity_configuration_fails_before_loading_model(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    loaded = []

    def factory():
        loaded.append(True)
        return FakePredictor()

    with pytest.raises(ValueError, match=name):
        with TestClient(create_app(predictor_factory=factory)):
            pytest.fail("invalid limits must fail startup")
    assert loaded == []


def test_default_body_boundary_and_oversize_content_length(client, predictor):
    maximum = 1024 * 1024
    payload = json.dumps({"agent": "Copilot", "files": [{}]}).encode()
    exact = payload + b" " * (maximum - len(payload))
    response = client.post("/predict", content=exact, headers={"Content-Type": "application/json"})
    assert response.status_code == 200
    assert len(predictor.calls) == 1
    response = client.post("/predict", content=payload, headers={
        "Content-Type": "application/json", "Content-Length": str(maximum + 1),
    })
    assert_error(response, 413, "payload_too_large")
    assert len(predictor.calls) == 1
    assert client.app.state.model_capacity.in_flight == 0


@pytest.mark.parametrize("length", ["-1", "no", "1,2"])
def test_invalid_content_length_is_400_without_inference(client, predictor, length):
    response = client.post("/predict", content=b"{}", headers={"Content-Length": length})
    assert_error(response, 400, "bad_request")
    assert not predictor.calls


def test_chunked_body_is_bounded_and_stops_reading_after_overflow(monkeypatch, predictor):
    body = json.dumps({"agent": "Copilot", "files": [{}]}).encode()
    maximum = len(body) + 5
    monkeypatch.setenv("MODEL_MAX_REQUEST_BYTES", str(maximum))

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                consumed = []

                async def oversized():
                    consumed.append("json")
                    yield body
                    consumed.append("overflow")
                    yield b" " * 6
                    raise AssertionError("body must not be read after exceeding its limit")

                response = await active.post("/predict", content=oversized(), headers={"Content-Type": "application/json"})
                assert_error(response, 413, "payload_too_large")
                assert consumed == ["json", "overflow"]
                assert not predictor.calls
                assert application.state.model_capacity.in_flight == 0

                async def exact():
                    yield body[:8]
                    yield body[8:]
                    yield b" " * 5

                recovered = await active.post("/predict", content=exact(), headers={"Content-Type": "application/json"})
                assert recovered.status_code == 200
                assert len(predictor.calls) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["disconnect", "cancel"])
def test_partial_body_termination_releases_slot_before_native_work(monkeypatch, predictor, ending):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        scope = {"type": "http", "method": "POST", "path": "/predict", "raw_path": b"/predict",
                 "headers": [(b"content-type", b"application/json")], "query_string": b"",
                 "scheme": "http", "http_version": "1.1", "server": ("model", 80),
                 "client": ("client", 1234), "root_path": ""}
        entered = asyncio.Event()
        messages = []
        reads = []

        async def receive():
            reads.append(True)
            if len(reads) == 1:
                return {"type": "http.request", "body": b"{", "more_body": True}
            entered.set()
            if ending == "disconnect":
                return {"type": "http.disconnect"}
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        async with application.router.lifespan_context(application):
            request = asyncio.create_task(application(scope, receive, send))
            await asyncio.wait_for(entered.wait(), timeout=1)
            if ending == "cancel":
                assert application.state.model_capacity.in_flight == 1
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            else:
                await request
            assert application.state.model_capacity.in_flight == 0
            assert messages == []
            assert not predictor.calls
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                assert (await active.post("/predict", json=EXAMPLE)).status_code == 200
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["no-data", "slow-drip"])
def test_total_body_read_timeout_releases_capacity_and_next_request_recovers(monkeypatch, predictor, mode):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    monkeypatch.setenv("MODEL_BODY_READ_TIMEOUT_MS", "200")

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        scope = {"type": "http", "method": "POST", "path": "/predict", "raw_path": b"/predict",
                 "headers": [(b"content-type", b"application/json")], "query_string": b"",
                 "scheme": "http", "http_version": "1.1", "server": ("model", 80),
                 "client": ("client", 1234), "root_path": ""}
        entered = asyncio.Event()
        messages = []
        chunks = []

        async def receive():
            entered.set()
            if mode == "no-data":
                await asyncio.Event().wait()
            await asyncio.sleep(.03)  # 각 read는 짧아도 전체 기한을 계속 연장할 수 없다.
            chunks.append(True)
            return {"type": "http.request", "body": b" ", "more_body": True}

        async def send(message):
            messages.append(message)

        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                request = asyncio.create_task(application(scope, receive, send))
                await asyncio.wait_for(entered.wait(), timeout=1)
                assert (await active.get("/health")).status_code == 200
                assert application.state.model_capacity.in_flight == 1
                await asyncio.wait_for(request, timeout=2)
                start = next(message for message in messages if message["type"] == "http.response.start")
                body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
                assert start["status"] == 408
                assert dict(start["headers"])[b"connection"] == b"close"
                assert json.loads(body)["error"]["code"] == "request_body_timeout"
                assert application.state.model_capacity.in_flight == 0
                assert not predictor.calls
                if mode == "slow-drip":
                    assert len(chunks) >= 2
                recovered = await active.post("/predict", json=EXAMPLE)
                assert recovered.status_code == 200
    asyncio.run(scenario())


class HeldPredictor(FakePredictor):
    def __init__(self):
        super().__init__()
        self.started = Event()
        self.release = Event()

    def predict_features(self, features):
        self.calls.append(copy.deepcopy(features))
        self.started.set()
        if not self.release.wait(5):
            raise RuntimeError("test did not release native model work")
        return self.probability


async def wait_for_capacity_to_drain(application):
    async def drained():
        while application.state.model_capacity.in_flight:
            await asyncio.sleep(.01)
    await asyncio.wait_for(drained(), timeout=2)


@pytest.mark.parametrize("path", ["/predict", "/internal/prepare", "/internal/infer"])
def test_model_capacity_overflow_is_nonblocking_and_health_stays_available(monkeypatch, path):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    predictor = HeldPredictor()

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                first = asyncio.create_task(active.post("/predict", json=EXAMPLE))
                try:
                    assert await asyncio.to_thread(predictor.started.wait, 2)
                    response = await asyncio.wait_for(active.post(path, json=prediction_payload(path)), timeout=1)
                    assert_error(response, 503, "model_busy")
                    assert response.headers["retry-after"] == "1"
                    health = await asyncio.wait_for(active.get("/health"), timeout=1)
                    assert health.status_code == 200
                    assert application.state.model_capacity.in_flight == 1
                    assert len(predictor.calls) == 1
                finally:
                    predictor.release.set()
                    await asyncio.gather(first, return_exceptions=True)
                await wait_for_capacity_to_drain(application)
                assert (await active.post("/predict", json=EXAMPLE)).status_code == 200
    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["/predict", "/internal/infer"])
def test_cancelled_http_request_holds_slot_until_native_thread_finishes(monkeypatch, path):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    predictor = HeldPredictor()

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                first = asyncio.create_task(active.post(path, json=prediction_payload(path)))
                try:
                    assert await asyncio.to_thread(predictor.started.wait, 2)
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    assert application.state.model_capacity.in_flight == 1
                    assert_error(await active.post("/predict", json=EXAMPLE), 503, "model_busy")
                    assert len(predictor.calls) == 1
                finally:
                    predictor.release.set()
                    await asyncio.gather(first, return_exceptions=True)
                await wait_for_capacity_to_drain(application)
                assert (await active.post("/predict", json=EXAMPLE)).status_code == 200
    asyncio.run(scenario())


def test_lifespan_shutdown_does_not_release_running_native_work(monkeypatch):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    predictor = HeldPredictor()

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        try:
            async with application.router.lifespan_context(application):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                    first = asyncio.create_task(active.post("/predict", json=EXAMPLE))
                    assert await asyncio.to_thread(predictor.started.wait, 2)
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
            assert application.state.model_capacity.in_flight == 1
            assert not application.state.model_capacity.accepting
        finally:
            predictor.release.set()
        await wait_for_capacity_to_drain(application)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                assert (await active.post("/predict", json=EXAMPLE)).status_code == 200
    asyncio.run(scenario())


def test_readiness_reflects_real_capacity_after_http_cancellation(monkeypatch):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    predictor = HeldPredictor()

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                initial = await active.get("/ready")
                assert initial.status_code == 200
                assert initial.json()["status"] == "READY"
                first = asyncio.create_task(active.post("/predict", json=EXAMPLE))
                try:
                    assert await asyncio.to_thread(predictor.started.wait, 2)
                    busy = await asyncio.wait_for(active.get("/ready"), timeout=1)
                    assert busy.status_code == 503
                    assert busy.json()["status"] == "NOT_READY"
                    assert (await active.get("/health")).status_code == 200
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    assert (await active.get("/ready")).status_code == 503
                finally:
                    predictor.release.set()
                    await asyncio.gather(first, return_exceptions=True)
                await wait_for_capacity_to_drain(application)
                recovered = await active.get("/ready")
                assert recovered.status_code == 200
                assert recovered.json()["status"] == "READY"
        assert not application.state.model_capacity.ready
    asyncio.run(scenario())


def test_health_detects_only_unfinished_native_work_over_its_stall_sla(monkeypatch):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    predictor = HeldPredictor()

    async def scenario():
        application = create_app(predictor_factory=lambda: predictor)
        async with application.router.lifespan_context(application):
            clock = [0.0]
            application.state.model_capacity._clock = lambda: clock[0]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://model") as active:
                first = asyncio.create_task(active.post("/predict", json=EXAMPLE))
                try:
                    assert await asyncio.to_thread(predictor.started.wait, 2)
                    clock[0] = 29.999
                    assert (await active.get("/ready")).status_code == 503
                    assert (await active.get("/health")).status_code == 200
                    clock[0] = 30.001
                    stalled = await active.get("/health")
                    assert stalled.status_code == 503
                    assert stalled.json()["status"] == "STALLED"
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    assert application.state.model_capacity.in_flight == 1
                    assert (await active.get("/health")).status_code == 503
                finally:
                    predictor.release.set()
                    await asyncio.gather(first, return_exceptions=True)
                await wait_for_capacity_to_drain(application)
                health = await active.get("/health")
                assert health.status_code == 200
                assert health.json()["status"] == "ok"
    asyncio.run(scenario())


def test_model_error_frees_single_capacity_slot(monkeypatch):
    monkeypatch.setenv("MODEL_MAX_IN_FLIGHT", "1")
    predictor = FakePredictor(failure=RuntimeError("temporary failure"))
    with TestClient(create_app(predictor_factory=lambda: predictor)) as active:
        assert_error(active.post("/predict", json=EXAMPLE), 500, "model_error")
        assert active.app.state.model_capacity.in_flight == 0
        predictor.failure = None
        assert active.post("/predict", json=EXAMPLE).status_code == 200
