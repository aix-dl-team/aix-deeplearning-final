"""DB 없는 내부 모델 API. 실행: uvicorn model_server:app --host 127.0.0.1 --port 8001."""
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

import pr_features
from predict import MergePredictor
from request_schema import ErrorResponse, PRRequest, PredictionResponse

HERE = Path(__file__).resolve().parent
logger = logging.getLogger("pr_model_api")
CATEGORICAL = {"agent", "lang", "task", "top_ext"}
NULLABLE = {"top_ext", "additions", "deletions", "log_churn"}
RATIOS = {"test_line_share", "doc_file_share"}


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
    @asynccontextmanager
    async def lifespan(app):
        factory = predictor_factory or (
            lambda: MergePredictor(model_dir=os.environ.get("PR_API_MODEL_DIR", str(HERE)))
        )
        # 워커가 시작될 때 한 번만 로드한다. DB/Redis와 Java 이력 계산은 사용하지 않는다.
        app.state.predictor = factory()
        app.state.service = ModelService(app.state.predictor)
        yield

    app = FastAPI(title="Internal PR Model API", version="1.0.0", lifespan=lifespan)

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

    async def invoke(function, *args):
        try:
            return await run_in_threadpool(function, *args)
        except ModelVersionMismatch as exc:
            return error_response(409, "model_version_mismatch", str(exc))
        except InvalidPR as exc:
            return error_response(422, "invalid_pr", str(exc))
        except Exception:
            logger.exception("Model preparation or inference failed")
            return error_response(500, "model_error", "피처 계산 또는 모델 예측 중 오류가 발생했습니다")

    errors = {status: {"model": ErrorResponse} for status in (400, 422, 500)}

    @app.get("/health")
    def health():
        return {"status": "ok", "model_version": app.state.service.model_version}

    @app.post("/predict", response_model=PredictionResponse, responses=errors)
    async def predict(pr: PRRequest, request: Request):
        raw = await raw_json(request)
        if raw is None:
            return error_response(400, "bad_request", "NaN, Infinity 또는 유효하지 않은 Unicode는 사용할 수 없습니다")
        return await invoke(app.state.service.predict, raw)

    @app.post("/internal/prepare", response_model=PreparationResponse, responses=errors)
    async def prepare(pr: PRRequest, request: Request):
        raw = await raw_json(request)
        if raw is None:
            return error_response(400, "bad_request", "NaN, Infinity 또는 유효하지 않은 Unicode는 사용할 수 없습니다")
        return await invoke(app.state.service.prepare, raw)

    @app.post(
        "/internal/infer", response_model=InferenceResponse,
        responses={**errors, 409: {"model": ErrorResponse}},
    )
    async def infer(payload: InferenceRequest, request: Request):
        if await raw_json(request) is None:
            return error_response(400, "bad_request", "NaN, Infinity 또는 유효하지 않은 Unicode는 사용할 수 없습니다")
        return await invoke(app.state.service.infer, payload.model_version, payload.features)

    return app


app = create_app()
