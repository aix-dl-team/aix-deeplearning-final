package com.aix.prmerge.api;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.UUID;

import com.aix.prmerge.persistence.PredictionStore;
import com.aix.prmerge.service.PredictionOutcome;
import com.aix.prmerge.service.PredictionService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;

import static org.hamcrest.Matchers.containsString;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

/** 실제 Spring MVC의 JSON 변환·예외 처리·헤더·문서 경로를 검사한다. */
@SpringBootTest(properties = {
        "spring.datasource.url=jdbc:h2:mem:api_contract;DB_CLOSE_DELAY=-1",
        "spring.sql.init.mode=always",
        "app.cache.enabled=false"
})
@AutoConfigureMockMvc
class PredictionControllerTests {
    @Autowired MockMvc mvc;
    @Autowired ObjectMapper json;
    @Autowired PredictionStore store;
    @MockitoBean PredictionService predictions;

    @BeforeEach
    void prepareModelResponse() {
        when(predictions.predict(any(ValidatedRequest.class))).thenReturn(
                new PredictionOutcome(0.9165, "r1-xgb-20260331", 2.125,
                        "test-request-id", "HIT", 4.75));
    }

    @Test
    void predictionKeepsThreeBodyFieldsAndReturnsCurrentRequestHeaders() throws Exception {
        String response = mvc.perform(post("/predict")
                        .contentType(MediaType.APPLICATION_JSON).content(ApiExamples.PREDICTION_REQUEST))
                .andExpect(status().isOk())
                .andExpect(content().contentTypeCompatibleWith(MediaType.APPLICATION_JSON))
                .andExpect(jsonPath("$.merge_probability").value(0.9165))
                .andExpect(jsonPath("$.model_version").value("r1-xgb-20260331"))
                .andExpect(jsonPath("$.elapsed_ms").value(2.125))
                .andExpect(header().string("X-Request-ID", "test-request-id"))
                .andExpect(header().string("X-Cache", "HIT"))
                .andExpect(header().string("X-Processing-Time-Ms", "4.75"))
                .andReturn().getResponse().getContentAsString(StandardCharsets.UTF_8);
        assertEquals(3, json.readTree(response).size());
        verify(predictions).predict(any(ValidatedRequest.class));
    }

    @ParameterizedTest
    @ValueSource(strings = {
            "{", "null", "[]", "true", "42", "\"text\"", "{}",
            "{\"agent\":\"Claude_Code\"}",
            "{\"agent\":\"Claude_Code\",\"files\":[{}],\"repo_prior_prs\":\"5\"}",
            "{\"agent\":\"Claude_Code\",\"files\":[{}],\"repo_prior_prs\":true}",
            "{\"agent\":\"Claude_Code\",\"files\":[{}],\"pr_number\":9223372036854775808}",
            "{\"agent\":\"Claude_Code\",\"files\":[{\"additions\":-1}]}",
            "{\"agent\":\"Claude_Code\",\"files\":[{}],\"extra\":NaN}"
    })
    void malformedOrInvalidRequestsHaveCommon400Envelope(String body) throws Exception {
        mvc.perform(post("/predict").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.code").value("bad_request"))
                .andExpect(jsonPath("$.error.message").isNotEmpty())
                .andExpect(jsonPath("$.detail").doesNotExist());
        verifyNoInteractions(predictions);
    }

    @Test
    void invalidUtf8AlsoUsesCommon400Envelope() throws Exception {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        bytes.writeBytes("{\"agent\":\"Claude_Code\",\"title\":\"".getBytes(StandardCharsets.UTF_8));
        bytes.write(0xff);
        bytes.writeBytes("\",\"files\":[{}]}".getBytes(StandardCharsets.UTF_8));
        mvc.perform(post("/predict").contentType(MediaType.APPLICATION_JSON).content(bytes.toByteArray()))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.code").value("bad_request"))
                .andExpect(jsonPath("$.error.message").isNotEmpty());
        verifyNoInteractions(predictions);
    }

    @Test
    void escapedUnpairedSurrogateIsRejectedBeforeCallingPredictionService() throws Exception {
        String body = "{\"agent\":\"Claude_Code\",\"repo\":{\"language\":\"\\ud800\"},\"files\":[{}]}";
        mvc.perform(post("/predict").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.code").value("bad_request"))
                .andExpect(jsonPath("$.error.message").isNotEmpty());
        verifyNoInteractions(predictions);
    }

    @Test
    void wrongContentTypeIsReportedAsBadRequest() throws Exception {
        mvc.perform(post("/predict").contentType(MediaType.TEXT_PLAIN).content(ApiExamples.PREDICTION_REQUEST))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.code").value("bad_request"));
        verifyNoInteractions(predictions);
    }

    @ParameterizedTest
    @ValueSource(strings = {
            "{\"agent\":\"unknown\",\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"files\":[]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{\"files\":[]}],\"files\":[{}]}"
    })
    void unsupportedPrsHaveCommon422Envelope(String body) throws Exception {
        mvc.perform(post("/predict").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().is(422))
                .andExpect(jsonPath("$.error.code").value("invalid_pr"))
                .andExpect(jsonPath("$.error.message").isNotEmpty());
        verifyNoInteractions(predictions);
    }

    @Test
    void expectedModelFailureRetainsCommon500Envelope() throws Exception {
        when(predictions.predict(any())).thenThrow(new ApiException(500, "model_error", "모델 서버에 연결할 수 없습니다"));
        mvc.perform(post("/predict").contentType(MediaType.APPLICATION_JSON).content(ApiExamples.PREDICTION_REQUEST))
                .andExpect(status().isInternalServerError())
                .andExpect(jsonPath("$.error.code").value("model_error"))
                .andExpect(jsonPath("$.error.message").value("모델 서버에 연결할 수 없습니다"));
    }

    @Test
    void unexpectedFailureDoesNotLeakInternalException() throws Exception {
        when(predictions.predict(any())).thenThrow(new IllegalStateException("internal-sensitive-test-detail"));
        String body = mvc.perform(post("/predict").contentType(MediaType.APPLICATION_JSON)
                        .content(ApiExamples.PREDICTION_REQUEST))
                .andExpect(status().isInternalServerError())
                .andExpect(jsonPath("$.error.code").value("model_error"))
                .andReturn().getResponse().getContentAsString(StandardCharsets.UTF_8);
        assertFalse(body.contains("internal-sensitive-test-detail"));
    }

    @Test
    void predictionHistoryKeepsOriginalJsonAndFeaturesAsObjects() throws Exception {
        String id = UUID.randomUUID().toString();
        Instant created = Instant.parse("2026-01-01T00:00:00Z");
        store.inTransaction(new PredictionStore.Identity("org/mvc", 81L, created, 3L), prior -> {
            store.save(new PredictionStore.LogEntry(id, Instant.now(), "org/mvc", 81L, created,
                    "{\"title\":\"fix: saved request\",\"extra\":null}",
                    "{\"agent\":\"Claude_Code\",\"additions\":null}",
                    3, prior.source(), prior.basis(), 0.8123, "test-r1", 1.2, 2.3, "HIT", "cache:test"));
            return null;
        });
        mvc.perform(get("/predictions/{requestId}", id))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.request_id").value(id))
                .andExpect(jsonPath("$.request.title").value("fix: saved request"))
                .andExpect(jsonPath("$.request.extra").isEmpty())
                .andExpect(jsonPath("$.features.agent").value("Claude_Code"))
                .andExpect(jsonPath("$.features.additions").isEmpty())
                .andExpect(jsonPath("$.created_at").value("2026-01-01T00:00:00Z"))
                .andExpect(jsonPath("$.processing_before_save_ms").value(2.3))
                .andExpect(jsonPath("$.processing_ms").doesNotExist())
                .andExpect(jsonPath("$.cache_status").value("HIT"));
        mvc.perform(get("/predictions").param("limit", "10"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.items").isArray())
                .andExpect(jsonPath("$.limit").value(10));
    }

    @Test
    void unknownPredictionIs404() throws Exception {
        mvc.perform(get("/predictions/{requestId}", UUID.randomUUID().toString()))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.error.code").value("not_found"));
    }

    @ParameterizedTest
    @ValueSource(strings = {"0", "-1", "101", "bad", "9223372036854775808"})
    void invalidHistoryLimitsAre400(String limit) throws Exception {
        mvc.perform(get("/predictions").param("limit", limit))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.code").value("bad_request"));
    }

    @Test
    void wrongHttpMethodHasCommon405Envelope() throws Exception {
        mvc.perform(get("/predict"))
                .andExpect(status().isMethodNotAllowed())
                .andExpect(jsonPath("$.error.code").value("method_not_allowed"));
    }

    @Test
    void runtimeOpenApiIncludesPredictionAndWorkingRequestExample() throws Exception {
        String body = mvc.perform(get("/v3/api-docs"))
                .andExpect(status().isOk())
                .andReturn().getResponse().getContentAsString(StandardCharsets.UTF_8);
        JsonNode specification = json.readTree(body);
        assertTrue(specification.get("openapi").stringValue().startsWith("3."));
        assertEquals("PR Merge Prediction API", specification.get("info").get("title").stringValue());
        assertTrue(specification.get("info").get("description").stringValue().contains("R1"));
        JsonNode operation = specification.get("paths").get("/predict").get("post");
        JsonNode example = operation
                .get("requestBody").get("content").get("application/json")
                .get("examples").get("제공된 R1 예제").get("value");
        assertEquals(json.readTree(ApiExamples.PREDICTION_REQUEST), example);

        JsonNode success = operation.get("responses").get("200");
        JsonNode successContent = success.get("content").get("application/json");
        JsonNode properties = resolveSchema(specification, successContent.get("schema")).get("properties");
        assertEquals(3, properties.size());
        assertEquals("number", properties.get("merge_probability").get("type").stringValue());
        assertEquals("string", properties.get("model_version").get("type").stringValue());
        assertEquals("number", properties.get("elapsed_ms").get("type").stringValue());
        JsonNode responseExample = successContent.get("examples").get("예측 성공").get("value");
        assertEquals(json.readTree("""
                {"merge_probability":0.9165,"model_version":"r1-xgb-20260331","elapsed_ms":2.125}
                """), responseExample);
        assertNotNull(success.get("headers").get("X-Request-ID"));
        assertNotNull(success.get("headers").get("X-Cache"));
        assertNotNull(success.get("headers").get("X-Processing-Time-Ms"));

        for (String status : new String[]{"400", "422", "500"}) {
            JsonNode errorContent = operation.get("responses").get(status).get("content").get("application/json");
            JsonNode errorProperties = resolveSchema(specification, errorContent.get("schema")).get("properties");
            assertEquals(1, errorProperties.size());
            JsonNode detailProperties = resolveSchema(specification, errorProperties.get("error")).get("properties");
            assertEquals(2, detailProperties.size());
            assertEquals("string", detailProperties.get("code").get("type").stringValue());
            assertEquals("string", detailProperties.get("message").get("type").stringValue());
        }
        assertEquals("bad_request", operation.get("responses").get("400").get("content").get("application/json")
                .get("examples").get("잘못된 요청").get("value").get("error").get("code").stringValue());
        assertEquals("invalid_pr", operation.get("responses").get("422").get("content").get("application/json")
                .get("examples").get("지원하지 않는 PR").get("value").get("error").get("code").stringValue());
        assertEquals("model_error", operation.get("responses").get("500").get("content").get("application/json")
                .get("examples").get("모델 처리 실패").get("value").get("error").get("code").stringValue());
    }

    private static JsonNode resolveSchema(JsonNode specification, JsonNode schema) {
        JsonNode reference = schema.get("$ref");
        if (reference == null) return schema;
        String component = reference.stringValue();
        return specification.get("components").get("schemas").get(component.substring(component.lastIndexOf('/') + 1));
    }

    @Test
    void swaggerUiResourcesAreServedByCurrentSpringdocVersion() throws Exception {
        mvc.perform(get("/docs"))
                .andExpect(status().is3xxRedirection())
                .andExpect(header().string("Location", containsString("/swagger-ui/index.html")));
        mvc.perform(get("/swagger-ui/index.html"))
                .andExpect(status().isOk())
                .andExpect(content().contentTypeCompatibleWith(MediaType.TEXT_HTML))
                .andExpect(content().string(containsString("Swagger UI")));
        mvc.perform(get("/v3/api-docs/swagger-config"))
                .andExpect(status().isOk());
    }
}
