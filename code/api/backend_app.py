"""실행: uvicorn backend_app:app --host 127.0.0.1 --port 8000"""
from contextlib import asynccontextmanager
import json
import logging
import math
import os
from pathlib import Path
import time
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

import pr_features
from predict import MergePredictor
from prediction_store import PredictionStore
from request_schema import ErrorResponse, PRRequest, PredictionResponse

HERE = Path(__file__).resolve().parent
logger = logging.getLogger("pr_api")
EXAMPLE = json.loads((HERE / "example_request.json").read_text(encoding="utf-8"))


class InvalidPR(ValueError):
    pass


def error_response(status, code, message):
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


class PredictionService:
    def __init__(self, predictor, store):
        self.predictor, self.store = predictor, store

    def predict(self, raw):
        if raw["agent"] not in pr_features.AGENTS:
            raise InvalidPR("학습하지 않은 에이전트입니다: " + raw["agent"])
        has_files = (
            any(commit.get("files") for commit in raw["commits"])
            if raw.get("commits") else bool(raw.get("files"))
        )
        if not has_files:
            raise InvalidPR("파일 변경 정보가 없는 PR은 예측할 수 없습니다")
        with self.store.transaction() as con:
            prior, source, basis = self.store.resolve_prior(con, raw)
            # 원문은 그대로 저장하고 추론에 사용할 복사본에만 이력을 보완한다.
            effective = {**raw, "repo_prior_prs": prior}
            start = time.perf_counter()
            try:
                features = pr_features.build_features(effective)
            except ValueError as exc:
                raise InvalidPR(str(exc)) from exc
            probability = self.predictor.predict_features(features)
            if not math.isfinite(probability) or not 0 <= probability <= 1:
                raise RuntimeError("모델이 유효하지 않은 확률을 반환했습니다")
            result = {
                "merge_probability": round(probability, 4),
                "model_version": self.predictor.meta["model_version"],
                "elapsed_ms": round((time.perf_counter() - start) * 1000, 3),
            }
            request_id = str(uuid4())
            self.store.save(con, request_id, raw, features, result, source, basis)
        return result, request_id


def create_app(db_path=None, predictor_factory=None):
    store = PredictionStore(db_path or os.environ.get("PR_API_DB_PATH", HERE / "data/predictions.sqlite3"))

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        factory = predictor_factory or (
            lambda: MergePredictor(model_dir=os.environ.get("PR_API_MODEL_DIR", str(HERE)))
        )
        # 워커 프로세스의 시작 시점에만 로드한다. 요청마다 모델을 로드하지 않는다.
        app.state.predictor = factory()
        app.state.store = store
        app.state.service = PredictionService(app.state.predictor, store)
        yield

    app = FastAPI(
        title="AI PR Merge Prediction API", version="1.0.0", lifespan=lifespan,
        description=("R1 모델의 피처 계산과 예측 결과를 SQLite에 저장합니다. "
                     "elapsed_ms는 피처 계산+모델 추론 시간이며 HTTP/DB 시간은 제외합니다."),
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        fields = [".".join(str(v) for v in e["loc"] if v != "body") or "body" for e in exc.errors()]
        return error_response(400, "bad_request", "JSON 형식 또는 필수값/타입을 확인하세요: " + ", ".join(fields))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error_response(
            exc.status_code, "bad_request" if exc.status_code == 400 else "http_error",
            "JSON 본문 인코딩을 확인하세요" if exc.status_code == 400 else str(exc.detail),
        )

    @app.get("/health")
    def health():
        return {"status": "ok", "model_version": app.state.predictor.meta["model_version"]}

    @app.post(
        "/predict", response_model=PredictionResponse,
        responses={status: {"model": ErrorResponse} for status in (400, 422, 500)},
        openapi_extra={"requestBody": {"content": {"application/json": {"example": EXAMPLE}}}},
    )
    async def predict(pr: PRRequest, request: Request):
        raw = await request.json()
        try:
            json.dumps(raw, allow_nan=False)
        except ValueError:
            return error_response(400, "bad_request", "NaN과 Infinity는 JSON 값으로 사용할 수 없습니다")
        try:
            result, request_id = await run_in_threadpool(app.state.service.predict, raw)
            return JSONResponse(content=result, headers={"X-Request-ID": request_id})
        except InvalidPR as exc:
            return error_response(422, "invalid_pr", str(exc))
        except Exception:
            logger.exception("Prediction or persistence failed")
            return error_response(500, "model_error", "예측 또는 결과 저장 중 오류가 발생했습니다")

    return app


app = create_app()
