package com.aix.prmerge.api;

import com.aix.prmerge.service.PredictionOutcome;
import com.aix.prmerge.service.PredictionService;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.Parameter;
import io.swagger.v3.oas.annotations.headers.Header;
import io.swagger.v3.oas.annotations.media.Content;
import io.swagger.v3.oas.annotations.media.ExampleObject;
import io.swagger.v3.oas.annotations.media.Schema;
import io.swagger.v3.oas.annotations.responses.ApiResponse;
import io.swagger.v3.oas.annotations.responses.ApiResponses;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RestController;

import tools.jackson.databind.JsonNode;

@RestController
public class PredictionController {
    private final RequestValidator validator;
    private final PredictionService predictions;

    public PredictionController(RequestValidator validator, PredictionService predictions) {
        this.validator = validator;
        this.predictions = predictions;
    }

    @PostMapping("/predict")
    @Operation(summary = "PR 머지 확률 예측",
            description = "기본 동시 처리 8개·본문 1MiB·요청 예산 8초를 적용합니다. "
                    + "Idempotency-Key를 지정하면 같은 JSON의 재시도에 H2의 최초 성공 결과와 ID를 재전송합니다. "
                    + "객체 키 순서는 무시하고 배열 순서·값·null/누락은 구별합니다. 다른 JSON은 409이며 결과 키에는 자동 TTL이 없습니다. "
                    + "재전송의 elapsed_ms와 X-Cache는 최초 값이고 X-Processing-Time-Ms만 현재 재조회 시간입니다. "
                    + "429/503의 Retry-After는 1초이며, /health는 HTTP 생존·/ready는 모델/DB 준비 상태 점검입니다.",
            requestBody =
            @io.swagger.v3.oas.annotations.parameters.RequestBody(required = true, content =
                    @Content(mediaType = "application/json", examples =
                            @ExampleObject(name = "제공된 R1 예제", value = ApiExamples.PREDICTION_REQUEST))))
    @ApiResponses({
            @ApiResponse(responseCode = "200", description = "새 예측 성공 또는 같은 키의 저장된 결과 재전송. 응답 시간은 형식 설명용 예시입니다",
                    headers = {
                            @Header(name = "X-Request-ID", description = "H2 예측 ID. 같은 Idempotency-Key의 재전송도 최초 ID를 유지",
                                    schema = @Schema(type = "string")),
                            @Header(name = "X-Cache", description = "예측의 캐시 상태. Idempotency-Key 재전송에서는 최초 상태를 유지",
                                    schema = @Schema(type = "string", allowableValues = {"HIT", "MISS", "BYPASS"})),
                            @Header(name = "X-Processing-Time-Ms", description = "Spring 처리 시작부터 DB commit 이후까지의 시간(ms)",
                                    schema = @Schema(type = "number", format = "double"))
                    },
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = PredictionResponse.class),
                            examples = @ExampleObject(name = "예측 성공", value = """
                                    {"merge_probability":0.9165,"model_version":"r1-xgb-20260331","elapsed_ms":2.125}
                                    """))),
            @ApiResponse(responseCode = "400", description = "필수값 누락, 잘못된 JSON 또는 필드 형식",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(name = "잘못된 요청", value = """
                                    {"error":{"code":"bad_request","message":"agent 값이 필요합니다"}}
                                    """))),
            @ApiResponse(responseCode = "409", description = "같은 Idempotency-Key를 다른 JSON 요청에 재사용함",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(value = """
                                    {"error":{"code":"idempotency_conflict","message":"같은 Idempotency-Key를 다른 JSON 요청에 사용할 수 없습니다"}}
                                    """))),
            @ApiResponse(responseCode = "413", description = "요청 본문 상한 초과. 기본 1MiB",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(value = """
                                    {"error":{"code":"payload_too_large","message":"요청 본문이 허용 크기를 초과했습니다"}}
                                    """))),
            @ApiResponse(responseCode = "422", description = "미지원 에이전트 또는 파일 변경 정보 없음",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(name = "지원하지 않는 PR", value = """
                                    {"error":{"code":"invalid_pr","message":"지원하지 않는 agent입니다"}}
                                    """))),
            @ApiResponse(responseCode = "429", description = "동시 처리 상한 초과. 기본 8개",
                    headers = @Header(name = "Retry-After", description = "재시도 전 대기할 초", schema = @Schema(type = "string", example = "1")),
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(value = """
                                    {"error":{"code":"too_many_requests","message":"처리 중인 요청이 많습니다. 잠시 후 다시 요청하세요"}}
                                    """))),
            @ApiResponse(responseCode = "500", description = "모델 연결·추론 또는 결과 저장 실패",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(name = "모델 처리 실패", value = """
                                    {"error":{"code":"model_error","message":"예측 또는 결과 저장 중 오류가 발생했습니다"}}
                                    """))),
            @ApiResponse(responseCode = "503", description = "모델 처리 포화·회로 열림, DB 잠금·연결의 일시 장애 또는 서버 종료 중",
                    headers = @Header(name = "Retry-After", description = "재시도 전 대기할 초", schema = @Schema(type = "string", example = "1")),
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = {
                                    @ExampleObject(name = "모델 회로 열림", value = """
                                            {"error":{"code":"dependency_unavailable","message":"모델 서버 복구를 기다리고 있습니다. 잠시 후 다시 요청하세요"}}
                                            """),
                                    @ExampleObject(name = "DB 일시 장애", value = """
                                            {"error":{"code":"storage_unavailable","message":"저장소가 사용 중이거나 일시적으로 응답하지 않습니다. 잠시 후 다시 요청하세요"}}
                                            """),
                                    @ExampleObject(name = "종료 중", value = """
                                            {"error":{"code":"shutting_down","message":"서버가 종료 중입니다. 잠시 후 다시 요청하세요"}}
                                            """)
                            })),
            @ApiResponse(responseCode = "504", description = "요청 예산 만료. 같은 키와 JSON으로 다시 확인",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(value = """
                                    {"error":{"code":"request_timeout","message":"요청 처리 시간이 초과되었습니다. 같은 요청 키로 다시 확인하세요"}}
                                    """)))
    })
    public ResponseEntity<PredictionResponse> predict(@RequestBody JsonNode request,
            @Parameter(description = "선택 재시도 키. 동일 JSON(객체 키 순서 무시)은 H2의 최초 성공 결과·ID를 재사용하고 다른 JSON은 409. 자동 TTL 없음",
                    schema = @Schema(type = "string", minLength = 1, maxLength = 128, pattern = "^[A-Za-z0-9._:-]{1,128}$"),
                    example = "prediction-example-001")
            @RequestHeader(value = "Idempotency-Key", required = false) String idempotencyKey) {
        ValidatedRequest validated = validator.validate(request);
        PredictionOutcome result = idempotencyKey == null ? predictions.predict(validated)
                : predictions.predict(validated, idempotencyKey);
        return ResponseEntity.ok()
                .header("X-Request-ID", result.requestId())
                .header("X-Cache", result.cacheStatus())
                .header("X-Processing-Time-Ms", Double.toString(result.processingMs()))
                .body(new PredictionResponse(result.mergeProbability(), result.modelVersion(), result.elapsedMs()));
    }
}
