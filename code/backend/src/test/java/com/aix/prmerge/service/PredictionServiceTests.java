package com.aix.prmerge.service;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.atomic.AtomicInteger;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.api.RequestValidator;
import com.aix.prmerge.cache.PredictionCache;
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
}
