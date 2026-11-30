package com.aix.prmerge.api;

import io.swagger.v3.oas.annotations.OpenAPIDefinition;
import io.swagger.v3.oas.annotations.info.Info;
import org.springframework.context.annotation.Configuration;

@Configuration(proxyBeanMethods = false)
@OpenAPIDefinition(info = @Info(
        title = "PR Merge Prediction API",
        version = "1.0",
        description = "AI 코딩 에이전트의 PR 정보를 받아 R1 모델로 머지 확률을 추정합니다. "
                + "Spring Boot가 요청 검증·Redis 캐시·H2 기록을 맡고 Python이 공식 피처 계산과 모델 추론을 수행합니다. "
                + "X-Cache는 HIT/MISS/BYPASS를, X-Request-ID는 저장된 요청 ID를 나타냅니다. "
                + "문서의 응답 시간은 형식을 설명하는 예시이며 실제 측정 결과는 요청마다 달라집니다."))
public class ApiDocumentation {
}
