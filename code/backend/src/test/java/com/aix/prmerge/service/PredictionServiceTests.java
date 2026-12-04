package com.aix.prmerge.service;

import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.data.redis.RedisConnectionFailureException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.ValueOperations;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.api.RequestValidator;
import com.aix.prmerge.api.ValidatedRequest;
import com.aix.prmerge.cache.PredictionCache;
import com.aix.prmerge.cache.RedisPredictionCache;
import com.aix.prmerge.model.InferenceClient;
import com.aix.prmerge.model.ModelPrediction;
import com.aix.prmerge.model.ModelVersionChangedException;
import com.aix.prmerge.model.PreparedPrediction;
import com.aix.prmerge.persistence.PredictionStore;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

@SpringBootTest(properties = "spring.datasource.url=jdbc:h2:mem:service-test;DB_CLOSE_DELAY=-1")
class PredictionServiceTests {
    @Autowired PredictionService service;
    @Autowired PredictionStore store;
    @Autowired RequestValidator validator;
    @Autowired ObjectMapper mapper;
    @Autowired JdbcTemplate jdbc;
    @MockitoBean InferenceClient model;
    @MockitoBean PredictionCache cache;
    ObjectNode request;

    @BeforeEach
    void setup() throws Exception {
        jdbc.update("DELETE FROM idempotency_results");
        jdbc.update("DELETE FROM idempotency_locks");
        jdbc.update("DELETE FROM prediction_log");
        jdbc.update("DELETE FROM observed_prs");
        jdbc.update("DELETE FROM repo_locks");
        request = (ObjectNode) mapper.readTree(Files.readString(Path.of("../api/example_request.json")));
        when(cache.get(anyString())).thenReturn(PredictionCache.Lookup.bypass());
        when(model.prepare(any())).thenAnswer(call -> prepared("v1", (ObjectNode) call.getArgument(0)));
        when(model.infer(any())).thenReturn(new ModelPrediction(0.9165, "v1", 2.0));
    }

    private PreparedPrediction prepared(String version, ObjectNode effective) {
        ObjectNode features = mapper.createObjectNode();
        features.put("repo_prior_prs", effective.get("repo_prior_prs").longValue());
        features.putNull("deletions");
        return new PreparedPrediction(version, "a".repeat(64), features, 0.5);
    }

    @Test
    void missSavesOriginalFeaturesAndResultAndFillsCache() {
        when(cache.get(anyString())).thenReturn(PredictionCache.Lookup.miss());
        PredictionOutcome result = service.predict(validator.validate(request));
        assertThat(result.mergeProbability()).isEqualTo(0.9165);
        assertThat(result.elapsedMs()).isEqualTo(2.5);
        assertThat(result.cacheStatus()).isEqualTo("MISS");
        PredictionStore.LogEntry row = store.findById(result.requestId()).orElseThrow();
        assertThat(mapper.readTree(row.requestJson())).isEqualTo(request);
        assertThat(mapper.readTree(row.featuresJson()).get("deletions").isNull()).isTrue();
        assertThat(row.priorSource()).isEqualTo("explicit");
        assertThat(row.repoPriorPrs()).isEqualTo(5);
        verify(cache).put("prmerge:v1:v1:" + "a".repeat(64), 0.9165);
        verify(model).infer(any());
    }

    @Test
    void hitSkipsInferenceButStillCreatesNewLogAndCurrentTiming() {
        when(cache.get(anyString())).thenReturn(PredictionCache.Lookup.hit(0.8));
        PredictionOutcome first = service.predict(validator.validate(request));
        PredictionOutcome second = service.predict(validator.validate(request));
        assertThat(first.elapsedMs()).isEqualTo(0.5);
        assertThat(second.requestId()).isNotEqualTo(first.requestId());
        assertThat(store.recent(100)).hasSize(2);
        assertThat(second.mergeProbability()).isEqualTo(0.8);
        assertThat(second.processingMs()).isGreaterThanOrEqualTo(0);
        verify(model, never()).infer(any());
        verify(cache, never()).put(anyString(), anyDouble());
    }

    @Test
    void missingPriorIsComputedBeforePreparingFeaturesAndDoesNotChangeRawJson() {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        PredictionOutcome first = service.predict(validator.validate(request));
        request.put("pr_number", 2);
        PredictionOutcome second = service.predict(validator.validate(request));
        assertThat(store.findById(first.requestId()).orElseThrow().repoPriorPrs()).isZero();
        PredictionStore.LogEntry row = store.findById(second.requestId()).orElseThrow();
        assertThat(row.repoPriorPrs()).isEqualTo(1);
        assertThat(mapper.readTree(row.featuresJson()).get("repo_prior_prs").longValue()).isEqualTo(1);
        assertThat(mapper.readTree(row.requestJson()).has("repo_prior_prs")).isFalse();
        assertThat(request.has("repo_prior_prs")).isFalse();
    }

    @Test
    void modelFailureDoesNotLeaveAnObservedPrOrSuccessfulLog() {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        when(model.infer(any())).thenThrow(new ApiException(500, "model_error", "test failure"));
        assertThatThrownBy(() -> service.predict(validator.validate(request))).isInstanceOf(ApiException.class);
        assertThat(store.recent(100)).isEmpty();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isZero();
    }

    @Test
    void versionChangeRepreparesAndUsesOnlyNewVersionCacheKey() {
        AtomicInteger preparations = new AtomicInteger();
        when(cache.get(anyString())).thenReturn(PredictionCache.Lookup.miss());
        doAnswer(call -> prepared(
                preparations.incrementAndGet() == 1 ? "v1" : "v2", (ObjectNode) call.getArgument(0)))
                .when(model).prepare(any());
        when(model.infer(any())).thenThrow(new ModelVersionChangedException())
                .thenReturn(new ModelPrediction(0.7, "v2", 1));
        PredictionOutcome result = service.predict(validator.validate(request));
        assertThat(result.modelVersion()).isEqualTo("v2");
        verify(cache, never()).put(startsWith("prmerge:v1:v1:"), anyDouble());
        verify(cache).put("prmerge:v1:v2:" + "a".repeat(64), 0.7);
        assertThat(store.recent(100)).hasSize(1);
    }

    @Test
    void repeatedVersionRaceStopsAfterOneRetryAndRollsBack() {
        when(model.infer(any())).thenThrow(new ModelVersionChangedException());
        assertThatThrownBy(() -> service.predict(validator.validate(request))).isInstanceOf(ApiException.class);
        verify(model, times(2)).prepare(any());
        assertThat(store.recent(100)).isEmpty();
    }

    @Test
    void preparationFailureLeavesNoHistoryAndNeverAccessesCache() {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        ApiException failure = new ApiException(500, "model_error", "prepare unavailable");
        doThrow(failure).when(model).prepare(any());

        assertThatThrownBy(() -> service.predict(validator.validate(request))).isSameAs(failure);
        assertThat(store.recent(100)).isEmpty();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isZero();
        verifyNoInteractions(cache);
        verify(model, never()).infer(any());
    }

    @Test
    void versionRetryMayHitNewVersionCacheWithoutAnotherInference() {
        AtomicInteger preparations = new AtomicInteger();
        doAnswer(call -> prepared(
                preparations.incrementAndGet() == 1 ? "v1" : "v2", (ObjectNode) call.getArgument(0)))
                .when(model).prepare(any());
        when(cache.get(startsWith("prmerge:v1:v1:"))).thenReturn(PredictionCache.Lookup.miss());
        when(cache.get(startsWith("prmerge:v1:v2:"))).thenReturn(PredictionCache.Lookup.hit(0.7));
        when(model.infer(any())).thenThrow(new ModelVersionChangedException());

        PredictionOutcome result = service.predict(validator.validate(request));
        assertThat(result.modelVersion()).isEqualTo("v2");
        assertThat(result.mergeProbability()).isEqualTo(0.7);
        assertThat(result.cacheStatus()).isEqualTo("HIT");
        assertThat(result.elapsedMs()).isEqualTo(0.5);
        assertThat(store.findById(result.requestId()).orElseThrow().modelVersion()).isEqualTo("v2");
        assertThat(store.recent(100)).hasSize(1);
        verify(model, times(2)).prepare(any());
        verify(model, times(1)).infer(any());
        verify(cache, never()).put(anyString(), anyDouble());
    }

    @Test
    void preparationFailureOnVersionRetryDoesNotLeaveOldVersionCacheOrObservation() {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        AtomicInteger preparations = new AtomicInteger();
        doAnswer(call -> {
            if (preparations.incrementAndGet() == 2) {
                throw new ApiException(500, "model_error", "new model preparation failed");
            }
            return prepared("v1", (ObjectNode) call.getArgument(0));
        }).when(model).prepare(any());
        when(cache.get(anyString())).thenReturn(PredictionCache.Lookup.miss());
        when(model.infer(any())).thenThrow(new ModelVersionChangedException());

        assertThatThrownBy(() -> service.predict(validator.validate(request))).isInstanceOf(ApiException.class);
        assertThat(store.recent(100)).isEmpty();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isZero();
        verify(cache, times(1)).get(startsWith("prmerge:v1:v1:"));
        verify(cache, never()).put(anyString(), anyDouble());
        verify(model, times(1)).infer(any());
    }

    @Test
    @SuppressWarnings("unchecked")
    void redisWriteFailureStillReturnsAndSavesPredictionThenBypassesNextLookup() {
        StringRedisTemplate redis = mock(StringRedisTemplate.class);
        ValueOperations<String, String> values = mock(ValueOperations.class);
        when(redis.opsForValue()).thenReturn(values);
        doThrow(new RedisConnectionFailureException("write failed"))
                .when(values).set(anyString(), anyString(), any(Duration.class));
        RedisPredictionCache realCache = new RedisPredictionCache(redis, true, 60);
        PredictionService localService = new PredictionService(store, model, realCache, mapper);

        PredictionOutcome first = localService.predict(validator.validate(request));
        PredictionOutcome second = localService.predict(validator.validate(request));
        assertThat(first.cacheStatus()).isEqualTo("MISS");
        assertThat(second.cacheStatus()).isEqualTo("BYPASS");
        assertThat(first.mergeProbability()).isEqualTo(0.9165);
        assertThat(second.mergeProbability()).isEqualTo(0.9165);
        assertThat(store.recent(100)).hasSize(2);
        verify(values, times(1)).get(anyString());
        verify(values, times(1)).set(anyString(), anyString(), any(Duration.class));
        verify(model, times(2)).infer(any());
    }

    @ParameterizedTest
    @ValueSource(strings = {"MISS", "HIT"})
    void observationWriteFailureRollsBackEvenAfterAValidCacheResult(String cacheStatus) {
        request.remove("repo_prior_prs");
        request.put("pr_number", 77);
        when(cache.get(anyString())).thenReturn("HIT".equals(cacheStatus)
                ? PredictionCache.Lookup.hit(0.8) : PredictionCache.Lookup.miss());
        jdbc.execute("ALTER TABLE observed_prs ADD CONSTRAINT service_test_observation_failure CHECK (pr_number <> 77)");
        try {
            assertThatThrownBy(() -> service.predict(validator.validate(request)))
                    .isInstanceOf(DataIntegrityViolationException.class);
            assertThat(store.recent(100)).isEmpty();
            assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isZero();
            if ("MISS".equals(cacheStatus)) {
                // The derived cache write precedes the failed DB transaction and
                // is allowed to remain; it must not create a successful PR log.
                verify(cache).put(anyString(), anyDouble());
            } else {
                verify(cache, never()).put(anyString(), anyDouble());
                verify(model, never()).infer(any());
            }
        } finally {
            jdbc.execute("ALTER TABLE observed_prs DROP CONSTRAINT service_test_observation_failure");
        }

        request.put("pr_number", 78);
        PredictionOutcome recovered = service.predict(validator.validate(request));
        assertThat(store.findById(recovered.requestId()).orElseThrow().repoPriorPrs()).isZero();
        assertThat(store.recent(100)).hasSize(1);
    }

    @Test
    void oneConcurrentInferenceFailureDoesNotInflateSuccessfulPriors() throws Exception {
        AtomicInteger inferences = new AtomicInteger();
        when(model.infer(any())).thenAnswer(call -> {
            if (inferences.getAndIncrement() == 0) {
                throw new ApiException(500, "model_error", "injected concurrent inference failure");
            }
            return new ModelPrediction(0.9165, "v1", 2.0);
        });
        CyclicBarrier ready = new CyclicBarrier(6);
        List<PredictionOutcome> successes = new ArrayList<>();
        int failures = 0;
        try (ExecutorService pool = Executors.newFixedThreadPool(6)) {
            List<Future<PredictionOutcome>> futures = new ArrayList<>();
            for (int number = 1; number <= 6; number++) {
                ObjectNode raw = request.deepCopy();
                raw.remove("repo_prior_prs");
                raw.put("pr_number", number);
                ((ObjectNode) raw.get("repo")).put("full_name", "org/service-concurrent-failure");
                ValidatedRequest validated = validator.validate(raw);
                futures.add(pool.submit(() -> {
                    ready.await(5, TimeUnit.SECONDS);
                    return service.predict(validated);
                }));
            }
            for (Future<PredictionOutcome> future : futures) {
                try {
                    successes.add(future.get(10, TimeUnit.SECONDS));
                } catch (ExecutionException error) {
                    assertThat(error.getCause()).isInstanceOfSatisfying(ApiException.class, failure -> {
                        assertThat(failure.status()).isEqualTo(500);
                        assertThat(failure.code()).isEqualTo("model_error");
                    });
                    failures++;
                }
            }
        }
        assertThat(failures).isEqualTo(1);
        assertThat(successes).hasSize(5);
        assertThat(store.recent(100)).extracting(PredictionStore.LogEntry::repoPriorPrs)
                .containsExactlyInAnyOrder(0L, 1L, 2L, 3L, 4L);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isEqualTo(5);
        verify(model, times(6)).infer(any());
    }

    @Test
    void keyedReplayReturnsCommittedPredictionWithoutCallingUnavailableModelAgain() {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        ValidatedRequest validated = validator.validate(request);
        PredictionOutcome first = service.predict(validated, "replay-after-response-loss");
        doThrow(new ApiException(500, "model_error", "model is now unavailable")).when(model).prepare(any());

        PredictionOutcome replay = service.predict(validated, "replay-after-response-loss");
        assertThat(replay.requestId()).isEqualTo(first.requestId());
        assertThat(replay.mergeProbability()).isEqualTo(first.mergeProbability());
        assertThat(replay.modelVersion()).isEqualTo(first.modelVersion());
        assertThat(replay.elapsedMs()).isEqualTo(first.elapsedMs());
        assertThat(store.recent(100)).hasSize(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM idempotency_results", Integer.class)).isEqualTo(1);
        verify(model, times(1)).prepare(any());
        verify(model, times(1)).infer(any());
    }

    @Test
    void sameKeyWithDifferentJsonReturnsConflictBeforeAnotherModelCall() {
        request.put("pr_number", 1);
        service.predict(validator.validate(request), "conflicting-request");
        request.put("title", "fix: a different change");

        assertThatThrownBy(() -> service.predict(validator.validate(request), "conflicting-request"))
                .isInstanceOfSatisfying(ApiException.class, error -> {
                    assertThat(error.status()).isEqualTo(409);
                    assertThat(error.code()).isEqualTo("idempotency_conflict");
                });
        assertThat(store.recent(100)).hasSize(1);
        verify(model, times(1)).prepare(any());
        verify(model, times(1)).infer(any());
    }

    @Test
    void failedKeyedPredictionCanBeRetriedWithoutLeavingAnObservation() {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        when(model.infer(any())).thenThrow(new ApiException(500, "model_error", "failed inference"));
        ValidatedRequest validated = validator.validate(request);

        assertThatThrownBy(() -> service.predict(validated, "retry-failed-attempt")).isInstanceOf(ApiException.class);
        assertThat(store.recent(100)).isEmpty();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isZero();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM idempotency_results", Integer.class)).isZero();

        doReturn(new ModelPrediction(0.9165, "v1", 2.0)).when(model).infer(any());
        PredictionOutcome recovered = service.predict(validated, "retry-failed-attempt");
        assertThat(store.findById(recovered.requestId()).orElseThrow().repoPriorPrs()).isZero();
        assertThat(store.recent(100)).hasSize(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM idempotency_results", Integer.class)).isEqualTo(1);
    }

    @Test
    void concurrentKeyedRequestsUseOneModelCallAndOneLog() throws Exception {
        request.remove("repo_prior_prs");
        request.put("pr_number", 1);
        ValidatedRequest validated = validator.validate(request);
        CyclicBarrier ready = new CyclicBarrier(6);
        List<PredictionOutcome> results = new ArrayList<>();
        try (ExecutorService workers = Executors.newFixedThreadPool(6)) {
            List<Future<PredictionOutcome>> futures = new ArrayList<>();
            for (int i = 0; i < 6; i++) {
                futures.add(workers.submit(() -> {
                    ready.await(5, TimeUnit.SECONDS);
                    return service.predict(validated, "parallel-retry");
                }));
            }
            for (Future<PredictionOutcome> future : futures) results.add(future.get(10, TimeUnit.SECONDS));
        }
        assertThat(results).hasSize(6);
        assertThat(results).extracting(PredictionOutcome::requestId).containsOnly(results.getFirst().requestId());
        assertThat(store.recent(100)).hasSize(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM observed_prs", Integer.class)).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM idempotency_results", Integer.class)).isEqualTo(1);
        verify(model, times(1)).prepare(any());
        verify(model, times(1)).infer(any());
    }
}
