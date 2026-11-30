package com.aix.prmerge.health;

import java.util.Map;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class HealthController {

    /** Java 서버의 HTTP 응답을 확인한다. 모델·DB 연결 상태는 포함하지 않는다. */
    @GetMapping("/health")
    public Map<String, String> health() {
        return Map.of("status", "UP", "service", "pr-merge-backend");
    }
}
