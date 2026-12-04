"""DB 없는 내부 모델 API. 실행: uvicorn model_server:app --host 127.0.0.1 --port 8001."""
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
import asyncio
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import time
from threading import Lock
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from starlette.exceptions import HTTPException as StarletteHTTPException

import pr_features
from predict import MergePredictor
from request_schema import ErrorResponse, PRRequest, PredictionResponse

HERE = Path(__file__).resolve().parent
logger = logging.getLogger("pr_model_api")
CATEGORICAL = {"agent", "lang", "task", "top_ext"}
NULLABLE = {"top_ext", "additions", "deletions", "log_churn"}
RATIOS = {"test_line_share", "doc_file_share"}
MODEL_LEASE_KEY = "pr_model_request_lease"


class InvalidPR(ValueError):
    pass


class ModelVersionMismatch(ValueError):
    pass


class InferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_version: StrictStr
    features: dict[str, Any]


class PreparationResponse(BaseModel):
    model_version: str
    feature_hash: str
    features: dict[str, Any]
    feature_elapsed_ms: float = Field(ge=0)


class InferenceResponse(BaseModel):
    merge_probability: float = Field(ge=0, le=1)
    model_version: str
    inference_elapsed_ms: float = Field(ge=0)


def canonical_feature_hash(features):
    """Java는 이 해시와 model_version을 함께 캐시 키로 사용한다. None은 null로 유지한다."""
    canonical = json.dumps(
        features, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def error_response(status, code, message, headers=None):
    # 검증 오류의 loc에 잘못된 Unicode 객체 키가 포함돼도 오류 응답 자체는 UTF-8로 보낸다.
    message = message.encode("utf-8", errors="backslashreplace").decode("utf-8")
    return JSONResponse(
        status_code=status, content={"error": {"code": code, "message": message}}, headers=headers,
    )


def positive_environment_integer(name, default):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


class ModelCapacity:
    """프로세스 안의 HTTP 요청과 아직 끝나지 않은 실제 native 작업을 함께 센다."""
    def __init__(self):
        self._lock = Lock()
        self._active = 0
        self.accepting = False
        self.maximum = 8
        self.maximum_body = 1024 * 1024
        self.body_read_timeout_ms = 2000
        self.task_stall_ms = 30000
        self._tasks = {}
        self._next_task = 0
        self._clock = time.monotonic

    def start(self, maximum, maximum_body, body_read_timeout_ms, task_stall_ms):
        with self._lock:
            self.maximum = maximum
            self.maximum_body = maximum_body
            self.body_read_timeout_ms = body_read_timeout_ms
            self.task_stall_ms = task_stall_ms
            self.accepting = True

    def stop(self):
        with self._lock:
            self.accepting = False

    @property
    def in_flight(self):
        with self._lock:
            return self._active

    @property
    def ready(self):
        with self._lock:
            return self.accepting and self._active < self.maximum

    @property
    def stalled(self):
        with self._lock:
            now = self._clock()
            return any((now - started) * 1000 >= self.task_stall_ms for started in self._tasks.values())

    def begin_task(self):
        with self._lock:
            self._next_task += 1
            token = self._next_task
            self._tasks[token] = self._clock()
            return token

    def finish_task(self, token):
        with self._lock:
            self._tasks.pop(token, None)

    def acquire(self):
        with self._lock:
            if not self.accepting or self._active >= self.maximum:
                return None
            self._active += 1
        return ModelRequestLease(self)

    def release(self):
        with self._lock:
            self._active -= 1


class ModelRequestLease:
    def __init__(self, capacity):
        self.capacity = capacity
        self._lock = Lock()
        self._workers = 0
        self._request_finished = False
        self._released = False

    def add_worker(self):
        with self._lock:
            self._workers += 1

    def finish_worker(self):
        with self._lock:
            self._workers -= 1
            self._release_if_finished()

    def finish_request(self):
        with self._lock:
            self._request_finished = True
            self._release_if_finished()

    def _release_if_finished(self):
        if self._request_finished and self._workers == 0 and not self._released:
            self._released = True
            self.capacity.release()


class ModelTrafficMiddleware:
    """본문은 상한 안에서만 버퍼링한다. 기다리는 요청 큐를 만들지 않는다."""
    def __init__(self, app, capacity):
        self.app, self.capacity = app, capacity

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or (scope["method"] == "GET" and scope["path"] in {"/health", "/ready"}):
            return await self.app(scope, receive, send)
        maximum = self.capacity.maximum_body
        lengths = [value.strip() for key, value in scope.get("headers", []) if key.lower() == b"content-length"]
        declared = None
        if lengths:
            try:
                if len(lengths) != 1 or not lengths[0].isdigit():
                    raise ValueError("invalid Content-Length")
                declared = int(lengths[0])
            except ValueError:
                return await error_response(400, "bad_request", "Content-Length가 올바르지 않습니다")(scope, receive, send)
            if declared > maximum:
                return await self.too_large(scope, receive, send)
        lease = self.capacity.acquire()
        if lease is None:
            return await error_response(503, "model_busy", "모델 서버가 사용 중입니다. 잠시 후 다시 요청하세요",
                                        headers={"Retry-After": "1", "Connection": "close"})(scope, receive, send)
        try:
            chunks, length, overflow = [], 0, False
            try:
                # 전체 본문 수신 기한이며, 조금씩 도착하는 chunk로 기한을 연장하지 않는다.
                async with asyncio.timeout(self.capacity.body_read_timeout_ms / 1000):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        length += len(chunk)
                        if length > maximum:
                            overflow = True
                            break
                        if chunk:
                            chunks.append(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                return await error_response(408, "request_body_timeout", "요청 본문 수신 시간이 초과되었습니다",
                                            headers={"Connection": "close"})(scope, receive, send)
            if overflow:
                return await self.too_large(scope, receive, send)
            if declared is not None and length != declared:
                return await error_response(400, "bad_request", "Content-Length와 본문 길이가 다릅니다")(scope, receive, send)
            body = b"".join(chunks)
            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            scope[MODEL_LEASE_KEY] = lease
            await self.app(scope, replay, send)
        finally:
            lease.finish_request()

    async def too_large(self, scope, receive, send):
        return await error_response(413, "payload_too_large", "요청 본문이 모델 서버의 크기 제한을 초과했습니다",
                                    headers={"Connection": "close"})(scope, receive, send)


class ModelService:
    def __init__(self, predictor):
        self.predictor = predictor

    @property
    def model_version(self):
        return self.predictor.meta["model_version"]

    def build_features(self, raw):
        if raw["agent"] not in pr_features.AGENTS:
            raise InvalidPR("학습하지 않은 에이전트입니다: " + raw["agent"])
        # 원본 _rows와 똑같이 non-empty commits가 files보다 우선한다.
        has_files = (
            any(commit.get("files") for commit in raw["commits"])
            if raw.get("commits") else bool(raw.get("files"))
        )
        if not has_files:
            raise InvalidPR("파일 변경 정보가 없는 PR은 예측할 수 없습니다")
        # 문서에 정의된 잘못된 agent/빈 변경 목록은 위에서 이미 걸렀다.
        # 그 이후 계산기의 예외나 잘못된 출력은 클라이언트 오류가 아닌 서버 오류다.
        features = pr_features.build_features(raw)
        try:
            self.validate_features(features)
        except InvalidPR as exc:
            raise RuntimeError("모델 메타데이터 또는 피처 함수의 출력이 올바르지 않습니다") from exc
        return features

    def prepare(self, raw):
        start = time.perf_counter()
        features = self.build_features(raw)
        feature_hash = canonical_feature_hash(features)
        return {
            "model_version": self.model_version,
            "feature_hash": feature_hash,
            "features": features,
            "feature_elapsed_ms": round((time.perf_counter() - start) * 1000, 3),
        }

    def validate_features(self, features):
        if set(features) != set(self.predictor.features):
            raise InvalidPR("features에는 모델이 사용하는 17개 피처가 정확히 있어야 합니다")
        for name, value in features.items():
            if value is None:
                if name in NULLABLE:
                    continue
                raise InvalidPR(f"{name}에는 null을 사용할 수 없습니다")
            if name in CATEGORICAL:
                if not isinstance(value, str):
                    raise InvalidPR(f"{name}은 문자열이어야 합니다")
                if name == "agent" and value not in pr_features.AGENTS:
                    raise InvalidPR("학습하지 않은 에이전트입니다: " + value)
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidPR(f"{name}은 유효한 숫자여야 합니다")
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite or value < 0:
                raise InvalidPR(f"{name}은 유한한 0 이상의 숫자여야 합니다")
            if name in RATIOS:
                if value > 1:
                    raise InvalidPR(f"{name}은 0부터 1 사이여야 합니다")
            elif name == "has_test":
                if not isinstance(value, int) or value not in (0, 1):
                    raise InvalidPR("has_test는 정수 0 또는 1이어야 합니다")
            elif name != "log_churn" and not isinstance(value, int):
                raise InvalidPR(f"{name}은 정수여야 합니다")

    def probability(self, features):
        probability = self.predictor.predict_features(features)
        if isinstance(probability, bool) or not math.isfinite(probability) or not 0 <= probability <= 1:
            raise RuntimeError("모델이 유효하지 않은 확률을 반환했습니다")
        return round(probability, 4)

    def infer(self, model_version, features):
        if model_version != self.model_version:
            raise ModelVersionMismatch("모델 버전이 변경되었습니다. 피처를 다시 준비하세요")
        self.validate_features(features)
        start = time.perf_counter()
        probability = self.probability(features)
        return {
            "merge_probability": probability,
            "model_version": self.model_version,
            "inference_elapsed_ms": round((time.perf_counter() - start) * 1000, 3),
        }

    def predict(self, raw):
        start = time.perf_counter()
        probability = self.probability(self.build_features(raw))
        return {
            "merge_probability": probability,
            "model_version": self.model_version,
            "elapsed_ms": round((time.perf_counter() - start) * 1000, 3),
        }


def create_app(predictor_factory=None):
    capacity = ModelCapacity()

    @asynccontextmanager
    async def lifespan(app):
        maximum = positive_environment_integer("MODEL_MAX_IN_FLIGHT", 8)
        maximum_body = positive_environment_integer("MODEL_MAX_REQUEST_BYTES", 1024 * 1024)
        body_timeout = positive_environment_integer("MODEL_BODY_READ_TIMEOUT_MS", 2000)
        task_stall = positive_environment_integer("MODEL_TASK_STALL_MS", 30000)
        factory = predictor_factory or (
            lambda: MergePredictor(model_dir=os.environ.get("PR_API_MODEL_DIR", str(HERE)))
        )
        # 워커가 시작될 때 한 번만 로드한다. DB/Redis와 Java 이력 계산은 사용하지 않는다.
        app.state.predictor = factory()
        app.state.service = ModelService(app.state.predictor)
        executor = ThreadPoolExecutor(max_workers=maximum, thread_name_prefix="pr-model")
        app.state.model_executor = executor
        app.state.model_capacity = capacity
        capacity.start(maximum, maximum_body, body_timeout, task_stall)
        try:
            yield
        finally:
            capacity.stop()
            # 실행 중 native 연산을 강제로 취소하지 않는다. 실제 완료 callback이 슬롯을 반환한다.
            executor.shutdown(wait=False, cancel_futures=False)

    app = FastAPI(title="Internal PR Model API", version="1.0.0", lifespan=lifespan)
    app.add_middleware(ModelTrafficMiddleware, capacity=capacity)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        fields = [".".join(str(v) for v in e["loc"] if v != "body") or "body" for e in exc.errors()]
        return error_response(400, "bad_request", "JSON 형식 또는 필수값/타입을 확인하세요: " + ", ".join(fields))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error_response(
            exc.status_code, "bad_request" if exc.status_code == 400 else "http_error",
            "JSON 본문 인코딩을 확인하세요" if exc.status_code == 400 else str(exc.detail),
            headers=exc.headers,
        )

    async def raw_json(request):
        raw = await request.json()
        try:
            # ensure_ascii=True는 고립 surrogate를 숨기므로 실제 UTF-8 인코딩도 확인한다.
            json.dumps(raw, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (ValueError, UnicodeEncodeError):
            return None
        return raw

    async def invoke(request, function, *args):
        try:
            lease = request.scope[MODEL_LEASE_KEY]
            lease.add_worker()

            def compute():
                token = capacity.begin_task()
                try:
                    return function(*args)
                finally:
                    capacity.finish_task(token)

            try:
                native = app.state.model_executor.submit(compute)
            except BaseException:
                lease.finish_worker()
                raise
            # concurrent.Future는 실행 중 작업의 취소를 허용하지 않는다. HTTP task가 취소돼도
            # 실제 thread 완료 전에는 이 callback이 슬롯을 반환할 수 없다.
            native.add_done_callback(lambda completed: lease.finish_worker())
            response = asyncio.wrap_future(native)
            response.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
            return await asyncio.shield(response)
        except ModelVersionMismatch as exc:
            return error_response(409, "model_version_mismatch", str(exc))
        except InvalidPR as exc:
            return error_response(422, "invalid_pr", str(exc))
        except Exception:
            logger.exception("Model preparation or inference failed")
            return error_response(500, "model_error", "피처 계산 또는 모델 예측 중 오류가 발생했습니다")

    errors = {status: {"model": ErrorResponse} for status in (400, 408, 413, 422, 500, 503)}

    @app.get("/health")
    async def health():
        if capacity.stalled:
            return JSONResponse(status_code=503, content={"status": "STALLED", "model_version": app.state.service.model_version})
        return {"status": "ok", "model_version": app.state.service.model_version}

    @app.get("/ready")
    async def ready():
        available = capacity.ready
        return JSONResponse(status_code=200 if available else 503, content={
            "status": "READY" if available else "NOT_READY", "model_version": app.state.service.model_version,
        })

    @app.post("/predict", response_model=PredictionResponse, responses=errors)
    async def predict(pr: PRRequest, request: Request):
        raw = await raw_json(request)
        if raw is None:
            return error_response(400, "bad_request", "NaN, Infinity 또는 유효하지 않은 Unicode는 사용할 수 없습니다")
        return await invoke(request, app.state.service.predict, raw)

    @app.post("/internal/prepare", response_model=PreparationResponse, responses=errors)
    async def prepare(pr: PRRequest, request: Request):
        raw = await raw_json(request)
        if raw is None:
            return error_response(400, "bad_request", "NaN, Infinity 또는 유효하지 않은 Unicode는 사용할 수 없습니다")
        return await invoke(request, app.state.service.prepare, raw)

    @app.post(
        "/internal/infer", response_model=InferenceResponse,
        responses={**errors, 409: {"model": ErrorResponse}},
    )
    async def infer(payload: InferenceRequest, request: Request):
        if await raw_json(request) is None:
            return error_response(400, "bad_request", "NaN, Infinity 또는 유효하지 않은 Unicode는 사용할 수 없습니다")
        return await invoke(request, app.state.service.infer, payload.model_version, payload.features)

    return app


app = create_app()
