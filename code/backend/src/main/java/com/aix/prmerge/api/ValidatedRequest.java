package com.aix.prmerge.api;

import java.time.Instant;

import tools.jackson.databind.JsonNode;

/** 원본 JSON을 보존하고 이력 계산에 필요한 메타데이터만 추출한 요청이다. */
public record ValidatedRequest(
        JsonNode raw,
        String repoFullName,
        Long prNumber,
        Instant createdAt,
        Long explicitPrior) {
}
