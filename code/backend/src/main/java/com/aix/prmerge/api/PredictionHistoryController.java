package com.aix.prmerge.api;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import com.aix.prmerge.persistence.PredictionStore;
import com.aix.prmerge.persistence.PredictionStore.LogEntry;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import tools.jackson.databind.ObjectMapper;

/** 로컬 실습에서 실제 저장 결과를 확인하기 위한 읽기 API다. */
@RestController
public class PredictionHistoryController {
    private final PredictionStore store;
    private final ObjectMapper json;

    public PredictionHistoryController(PredictionStore store, ObjectMapper json) {
        this.store = store;
        this.json = json;
    }

    @GetMapping("/predictions/{requestId}")
    public Map<String, Object> find(@PathVariable String requestId) {
        return view(store.findById(requestId)
                .orElseThrow(() -> new ApiException(404, "not_found", "저장된 예측 기록을 찾을 수 없습니다")));
    }

    @GetMapping("/predictions")
    public Map<String, Object> recent(@RequestParam(defaultValue = "20") int limit) {
        if (limit < 1 || limit > 100) {
            throw new ApiException(400, "bad_request", "limit은 1~100 사이여야 합니다");
        }
        List<Map<String, Object>> items = store.recent(limit).stream().map(this::view).toList();
        return Map.of("items", items, "limit", limit);
    }

    private Map<String, Object> view(LogEntry entry) {
        Map<String, Object> view = new LinkedHashMap<>();
        view.put("request_id", entry.requestId());
        view.put("requested_at", entry.requestedAt());
        view.put("repo_full_name", entry.repoFullName());
        view.put("pr_number", entry.prNumber());
        view.put("created_at", entry.createdAt());
        view.put("request", json.readTree(entry.requestJson()));
        view.put("features", json.readTree(entry.featuresJson()));
        view.put("repo_prior_prs", entry.repoPriorPrs());
        view.put("prior_source", entry.priorSource());
        view.put("prior_basis", entry.priorBasis());
        view.put("merge_probability", entry.probability());
        view.put("model_version", entry.modelVersion());
        view.put("elapsed_ms", entry.elapsedMs());
        view.put("processing_before_save_ms", entry.processingMs());
        view.put("cache_status", entry.cacheStatus());
        view.put("cache_key", entry.cacheKey());
        return view;
    }
}
