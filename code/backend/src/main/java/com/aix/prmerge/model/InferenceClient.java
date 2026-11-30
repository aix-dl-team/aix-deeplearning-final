package com.aix.prmerge.model;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;

@Component
public class InferenceClient {
    private final ObjectMapper mapper;
    private final HttpClient client;
    private final String baseUrl;
    private final Duration requestTimeout;

    public InferenceClient(ObjectMapper mapper,
                           @Value("${app.model.base-url}") String baseUrl,
                           @Value("${app.model.connect-timeout-ms:500}") long connectMs,
                           @Value("${app.model.request-timeout-ms:3000}") long requestMs) {
        this.mapper = mapper;
        this.baseUrl = baseUrl.replaceAll("/+$", "");
        this.requestTimeout = Duration.ofMillis(requestMs);
        this.client = HttpClient.newBuilder().connectTimeout(Duration.ofMillis(connectMs)).build();
    }

    public PreparedPrediction prepare(JsonNode raw) {
        JsonNode node = post("/internal/prepare", raw);
        String version = text(node, "model_version");
        String hash = text(node, "feature_hash");
        JsonNode features = node.get("features");
        double elapsed = number(node, "feature_elapsed_ms");
        if (!hash.matches("[a-f0-9]{64}") || features == null || !features.isObject()
                || features.size() != 17 || elapsed < 0) {
            throw invalidResponse();
        }
        return new PreparedPrediction(version, hash, features, elapsed);
    }

    public ModelPrediction infer(PreparedPrediction prepared) {
        ObjectNode body = mapper.createObjectNode();
        body.put("model_version", prepared.modelVersion());
        body.set("features", prepared.features());
        JsonNode node = post("/internal/infer", body);
        String version = text(node, "model_version");
        double probability = number(node, "merge_probability");
        double elapsed = number(node, "inference_elapsed_ms");
        if (!version.equals(prepared.modelVersion()) || probability < 0 || probability > 1 || elapsed < 0) {
            throw invalidResponse();
        }
        return new ModelPrediction(probability, version, elapsed);
    }

    private JsonNode post(String path, JsonNode body) {
        try {
            HttpRequest request = HttpRequest.newBuilder(URI.create(baseUrl + path))
                    .timeout(requestTimeout).header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(mapper.writeValueAsString(body))).build();
            HttpResponse<String> response = sendWithDeadline(request);
            if (response.statusCode() == 409) {
                throw new ModelVersionChangedException();
            }
            if (response.statusCode() == 400 || response.statusCode() == 422) {
                JsonNode error = mapper.readTree(response.body()).path("error");
                throw new ApiException(response.statusCode(),
                        response.statusCode() == 400 ? "bad_request" : "invalid_pr",
                        error.path("message").stringValue("모델 입력을 확인하세요"));
            }
            if (response.statusCode() != 200) {
                throw new ApiException(500, "model_error", "모델 서버가 예측을 완료하지 못했습니다");
            }
            JsonNode result = mapper.readTree(response.body());
            if (result == null || !result.isObject()) throw invalidResponse();
            return result;
        } catch (InterruptedException exc) {
            Thread.currentThread().interrupt();
            throw new ApiException(500, "model_error", "모델 요청이 중단되었습니다");
        } catch (TimeoutException exc) {
            throw new ApiException(500, "model_error", "모델 서버에 연결할 수 없거나 응답 시간이 초과되었습니다");
        } catch (ExecutionException exc) {
            if (exc.getCause() instanceof IOException) {
                throw new ApiException(500, "model_error", "모델 서버에 연결할 수 없거나 응답 시간이 초과되었습니다");
            }
            throw new ApiException(500, "model_error", "모델 서버 요청을 완료하지 못했습니다");
        } catch (JacksonException exc) {
            throw invalidResponse();
        }
    }

    private HttpResponse<String> sendWithDeadline(HttpRequest request)
            throws InterruptedException, ExecutionException, TimeoutException {
        var pending = client.sendAsync(request, HttpResponse.BodyHandlers.ofString());
        try {
            // HttpRequest.timeout alone can stop timing after response headers.
            // This future completes only after the entire String body is read.
            return pending.get(requestTimeout.toMillis(), TimeUnit.MILLISECONDS);
        } catch (InterruptedException | TimeoutException exc) {
            pending.cancel(true);
            throw exc;
        }
    }

    private String text(JsonNode node, String field) {
        JsonNode value = node.get(field);
        if (value == null || !value.isString() || value.stringValue().isBlank()) throw invalidResponse();
        return value.stringValue();
    }

    private double number(JsonNode node, String field) {
        JsonNode value = node.get(field);
        if (value == null || !value.isNumber() || !Double.isFinite(value.doubleValue())) throw invalidResponse();
        return value.doubleValue();
    }

    private ApiException invalidResponse() {
        return new ApiException(500, "model_error", "모델 서버 응답 형식이 올바르지 않습니다");
    }
}
