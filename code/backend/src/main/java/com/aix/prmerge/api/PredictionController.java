package com.aix.prmerge.api;

import com.aix.prmerge.service.PredictionOutcome;
import com.aix.prmerge.service.PredictionService;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.headers.Header;
import io.swagger.v3.oas.annotations.media.Content;
import io.swagger.v3.oas.annotations.media.ExampleObject;
import io.swagger.v3.oas.annotations.media.Schema;
import io.swagger.v3.oas.annotations.responses.ApiResponse;
import io.swagger.v3.oas.annotations.responses.ApiResponses;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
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
    @Operation(summary = "PR 머지 확률 예측", requestBody =
            @io.swagger.v3.oas.annotations.parameters.RequestBody(required = true, content =
                    @Content(mediaType = "application/json", examples =
                            @ExampleObject(name = "제공된 R1 예제", value = ApiExamples.PREDICTION_REQUEST))))
    @ApiResponses({
            @ApiResponse(responseCode = "200", description = "예측 성공. 응답 시간은 형식 설명용 예시입니다",
                    headers = {
                            @Header(name = "X-Request-ID", description = "H2에 저장된 이번 요청의 ID",
                                    schema = @Schema(type = "string")),
                            @Header(name = "X-Cache", description = "이번 요청의 캐시 조회 결과",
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
            @ApiResponse(responseCode = "422", description = "미지원 에이전트 또는 파일 변경 정보 없음",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(name = "지원하지 않는 PR", value = """
                                    {"error":{"code":"invalid_pr","message":"지원하지 않는 agent입니다"}}
                                    """))),
            @ApiResponse(responseCode = "500", description = "모델 연결·추론 또는 결과 저장 실패",
                    content = @Content(mediaType = "application/json", schema = @Schema(implementation = ApiErrorResponse.class),
                            examples = @ExampleObject(name = "모델 처리 실패", value = """
                                    {"error":{"code":"model_error","message":"예측 또는 결과 저장 중 오류가 발생했습니다"}}
                                    """)))
    })
    public ResponseEntity<PredictionResponse> predict(@RequestBody JsonNode request) {
        PredictionOutcome result = predictions.predict(validator.validate(request));
        return ResponseEntity.ok()
                .header("X-Request-ID", result.requestId())
                .header("X-Cache", result.cacheStatus())
                .header("X-Processing-Time-Ms", Double.toString(result.processingMs()))
                .body(new PredictionResponse(result.mergeProbability(), result.modelVersion(), result.elapsedMs()));
    }
}
