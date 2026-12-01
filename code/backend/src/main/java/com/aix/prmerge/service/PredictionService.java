package com.aix.prmerge.service;

import java.time.Instant;
import java.util.UUID;

import org.springframework.stereotype.Service;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.api.ValidatedRequest;
import com.aix.prmerge.cache.PredictionCache;
import com.aix.prmerge.model.InferenceClient;
import com.aix.prmerge.model.ModelPrediction;
import com.aix.prmerge.model.ModelVersionChangedException;
import com.aix.prmerge.model.PreparedPrediction;
import com.aix.prmerge.persistence.PredictionStore;

@Service
public class PredictionService {
    private final PredictionStore store;
    private final InferenceClient model;
    private final PredictionCache cache;
    private final ObjectMapper mapper;

    public PredictionService(PredictionStore store, InferenceClient model,
                             PredictionCache cache, ObjectMapper mapper) {
        this.store = store;
        this.model = model;
        this.cache = cache;
        this.mapper = mapper;
    }

    public PredictionOutcome predict(ValidatedRequest request) {
        long start = System.nanoTime();
        Instant requestedAt = Instant.now();
        PredictionStore.Identity identity = new PredictionStore.Identity(
                request.repoFullName(), request.prNumber(), request.createdAt(), request.explicitPrior());
        PredictionOutcome partial = store.inTransaction(identity, prior -> {
            ObjectNode effective = ((ObjectNode) request.raw()).deepCopy();
            effective.put("repo_prior_prs", prior.value());
            for (int attempt = 0; attempt < 2; attempt++) {
                PreparedPrediction prepared = model.prepare(effective);
                PredictionCache.Lookup cached = cache.get(prepared.cacheKey());
                double probability;
                double inferenceMs = 0;
                if ("HIT".equals(cached.status())) {
                    probability = cached.probability();
                } else {
                    try {
                        ModelPrediction predicted = model.infer(prepared);
                        probability = predicted.probability();
                        inferenceMs = predicted.inferenceElapsedMs();
                    } catch (ModelVersionChangedException exc) {
                        if (attempt == 0) continue;
                        throw new ApiException(500, "model_error", "모델 버전이 변경되었습니다. 다시 요청하세요");
                    }
                    if ("MISS".equals(cached.status())) cache.put(prepared.cacheKey(), probability);
                }
                probability = Math.round(probability * 10_000d) / 10_000d;
                double elapsedMs = Math.round((prepared.featureElapsedMs() + inferenceMs) * 1000d) / 1000d;
                String requestId = UUID.randomUUID().toString();
                double processingMs = elapsed(start);
                store.save(new PredictionStore.LogEntry(requestId, requestedAt,
                        request.repoFullName(), request.prNumber(), request.createdAt(),
                        mapper.writeValueAsString(request.raw()), mapper.writeValueAsString(prepared.features()),
                        prior.value(), prior.source(), prior.basis(), probability,
                        prepared.modelVersion(), elapsedMs, processingMs, cached.status(), prepared.cacheKey()));
                return new PredictionOutcome(probability, prepared.modelVersion(), elapsedMs,
                        requestId, cached.status(), processingMs);
            }
            throw new ApiException(500, "model_error", "모델 버전을 확인하세요");
        });
        // 응답 헤더는 DB commit이 끝난 뒤의 현재 요청 처리 시간을 사용한다.
        return new PredictionOutcome(partial.mergeProbability(), partial.modelVersion(), partial.elapsedMs(),
                partial.requestId(), partial.cacheStatus(), elapsed(start));
    }

    private static double elapsed(long start) {
        return Math.round((System.nanoTime() - start) / 1000d) / 1000d;
    }
}
