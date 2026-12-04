package com.aix.prmerge.api;

import com.fasterxml.jackson.annotation.JsonProperty;
import io.swagger.v3.oas.annotations.media.Schema;

@Schema(description = "R1 모델의 PR 머지 확률과 이번 요청의 모델 처리 시간")
public record PredictionResponse(
        @JsonProperty("merge_probability")
        @Schema(description = "PR이 머지될 확률의 추정값", minimum = "0", maximum = "1", example = "0.9165")
        double mergeProbability,
        @JsonProperty("model_version")
        @Schema(description = "이번 예측에 사용한 모델 버전", example = "r1-xgb-20260331")
        String modelVersion,
        @JsonProperty("elapsed_ms")
        @Schema(description = "새 예측의 Python 피처 준비 시간과 모델 추론 시간의 합(ms). Redis HIT에서는 추론 시간이 0이며 HTTP·Redis·DB 시간은 제외한다. Idempotency-Key 재전송은 최초 성공 응답의 값을 유지한다",
                minimum = "0", example = "2.125")
        double elapsedMs) {
}
