package com.aix.prmerge.api;

import io.swagger.v3.oas.annotations.media.Schema;

@Schema(description = "모든 API 오류의 공통 응답 형식")
public record ApiErrorResponse(
        @Schema(description = "오류 코드와 설명") ErrorDetail error) {

    public record ErrorDetail(
            @Schema(description = "오류 종류", example = "bad_request") String code,
            @Schema(description = "오류 설명", example = "agent 값이 필요합니다") String message) {
    }
}
