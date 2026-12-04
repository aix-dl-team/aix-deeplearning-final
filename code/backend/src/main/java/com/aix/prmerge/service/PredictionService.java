package com.aix.prmerge.service;

import java.time.Instant;
import java.util.UUID;

import org.springframework.beans.factory.annotation.Autowired;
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
import com.aix.prmerge.resilience.RequestBudget;

@Service
public class PredictionService {
    private final PredictionStore store;
    private final InferenceClient model;
    private final PredictionCache cache;
    private final ObjectMapper mapper;
    private final IdempotencyCoordinator idempotency;

    public PredictionService(PredictionStore store, InferenceClient model,
                             PredictionCache cache, ObjectMapper mapper) {
        this(store, model, cache, mapper, null);
    }

    @Autowired
    public PredictionService(PredictionStore store, InferenceClient model,
                             PredictionCache cache, ObjectMapper mapper, IdempotencyCoordinator idempotency) {
        this.store = store;
        this.model = model;
        this.cache = cache;
        this.mapper = mapper;
        this.idempotency = idempotency;
    }

    public PredictionOutcome predict(ValidatedRequest request) {
        return predict(request, null);
    }

    public PredictionOutcome predict(ValidatedRequest request, String key) {
        long start = System.nanoTime();
        RequestBudget.check();
        PredictionOutcome result;
        if (key == null) {
            result = predictOnce(request, start);
        } else {
            if (idempotency == null) {
                throw new IllegalStateException("Keyed predictions require an IdempotencyCoordinator");
            }
            result = idempotency.execute(key, request.raw(), () -> predictOnce(request, start));
        }
        // A replay keeps the original prediction body and request ID. The header
        // measures this request, including the outer idempotency commit/wait.
        return new PredictionOutcome(result.mergeProbability(), result.modelVersion(), result.elapsedMs(),
                result.requestId(), result.cacheStatus(), elapsed(start));
    }

    private PredictionOutcome predictOnce(ValidatedRequest request, long start) {
        Instant requestedAt = Instant.now();
        PredictionStore.Identity identity = new PredictionStore.Identity(
                request.repoFullName(), request.prNumber(), request.createdAt(), request.explicitPrior());
        PredictionOutcome partial = store.inTransaction(identity, prior -> {
            RequestBudget.check();
            ObjectNode effective = ((ObjectNode) request.raw()).deepCopy();
            effective.put("repo_prior_prs", prior.value());
            for (int attempt = 0; attempt < 2; attempt++) {
                RequestBudget.check();
                PreparedPrediction prepared = model.prepare(effective);
                RequestBudget.check();
                PredictionCache.Lookup cached = cache.get(prepared.cacheKey());
                RequestBudget.check();
                double probability;
                double inferenceMs = 0;
                if ("HIT".equals(cached.status())) {
                    probability = cached.probability();
                } else {
                    try {
                        ModelPrediction predicted = model.infer(prepared);
                        RequestBudget.check();
                        probability = predicted.probability();
                        inferenceMs = predicted.inferenceElapsedMs();
                    } catch (ModelVersionChangedException exc) {
                        if (attempt == 0) continue;
                        throw new ApiException(500, "model_error", "모델 버전이 변경되었습니다. 다시 요청하세요");
                    }
                    RequestBudget.check();
                    if ("MISS".equals(cached.status())) cache.put(prepared.cacheKey(), probability);
                }
                RequestBudget.check();
                probability = Math.round(probability * 10_000d) / 10_000d;
                double elapsedMs = Math.round((prepared.featureElapsedMs() + inferenceMs) * 1000d) / 1000d;
                String requestId = UUID.randomUUID().toString();
                double processingMs = elapsed(start);
                store.save(new PredictionStore.LogEntry(requestId, requestedAt,
                        request.repoFullName(), request.prNumber(), request.createdAt(),
                        mapper.writeValueAsString(request.raw()), mapper.writeValueAsString(prepared.features()),
                        prior.value(), prior.source(), prior.basis(), probability,
                        prepared.modelVersion(), elapsedMs, processingMs, cached.status(), prepared.cacheKey()));
                RequestBudget.enforceBeforeCommit();
                return new PredictionOutcome(probability, prepared.modelVersion(), elapsedMs,
                        requestId, cached.status(), processingMs);
            }
            throw new ApiException(500, "model_error", "모델 버전을 확인하세요");
        });
        return partial;
    }

    private static double elapsed(long start) {
        return Math.round((System.nanoTime() - start) / 1000d) / 1000d;
    }
}
