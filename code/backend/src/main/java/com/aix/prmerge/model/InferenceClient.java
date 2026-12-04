package com.aix.prmerge.model;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.ByteBuffer;
import java.time.Duration;
import java.util.List;
import java.util.Set;
import java.util.concurrent.CompletionStage;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Flow;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.Supplier;

import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.ObjectReader;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.resilience.ModelCircuitBreaker;
import com.aix.prmerge.resilience.RequestBudget;

@Component
public class InferenceClient {
    // R1 responses are normally a few KB. Stop a broken upstream before it fills the heap.
    private static final int MAX_RESPONSE_BYTES = 1024 * 1024;
    private static final Set<String> STRING_FEATURES = Set.of("agent", "lang", "task", "top_ext");
    private static final Set<String> INTEGER_FEATURES = Set.of("stars", "forks", "repo_prior_prs",
            "title_len", "body_len", "n_files", "additions", "deletions", "n_ext", "has_test");
    private static final Set<String> RATIO_FEATURES = Set.of("test_line_share", "doc_file_share");
    private static final Set<String> NULLABLE_FEATURES = Set.of("top_ext", "additions", "deletions", "log_churn");
    private static final Set<String> AGENTS = Set.of("Claude_Code", "Copilot", "OpenAI_Codex", "Cursor", "Devin", "Google_Jules");
    private final ObjectMapper mapper;
    private final ObjectReader responseReader;
    private final HttpClient client;
    private final String baseUrl;
    private final Duration requestTimeout;
    private final ModelCircuitBreaker preparationCircuit;
    private final ModelCircuitBreaker inferenceCircuit;

    /** Existing direct callers retain per-call behavior; Spring enables endpoint breakers below. */
    public InferenceClient(ObjectMapper mapper,
                           String baseUrl, long connectMs, long requestMs) {
        this(mapper, baseUrl, connectMs, requestMs, false, 3, 2000);
    }

    @Autowired
    public InferenceClient(ObjectMapper mapper,
                           @Value("${app.model.base-url}") String baseUrl,
                           @Value("${app.model.connect-timeout-ms:500}") long connectMs,
                           @Value("${app.model.request-timeout-ms:3000}") long requestMs,
                           @Value("${app.model.circuit.enabled:true}") boolean circuitEnabled,
                           @Value("${app.model.circuit.failure-threshold:3}") int failureThreshold,
                           @Value("${app.model.circuit.open-ms:2000}") long openMillis) {
        this.mapper = mapper;
        this.responseReader = mapper.reader().with(DeserializationFeature.FAIL_ON_TRAILING_TOKENS);
        this.baseUrl = baseUrl.replaceAll("/+$", "");
        this.requestTimeout = Duration.ofMillis(requestMs);
        this.client = HttpClient.newBuilder().connectTimeout(Duration.ofMillis(connectMs)).build();
        this.preparationCircuit = new ModelCircuitBreaker(circuitEnabled, failureThreshold, openMillis);
        this.inferenceCircuit = new ModelCircuitBreaker(circuitEnabled, failureThreshold, openMillis);
    }

    public PreparedPrediction prepare(JsonNode raw) {
        return withCircuit(preparationCircuit, () -> prepareResponse(raw));
    }

    private PreparedPrediction prepareResponse(JsonNode raw) {
        JsonNode node = post("/internal/prepare", raw);
        String version = text(node, "model_version");
        String hash = text(node, "feature_hash");
        JsonNode features = node.get("features");
        double elapsed = number(node, "feature_elapsed_ms");
        if (!hash.matches("[a-f0-9]{64}") || elapsed < 0) {
            throw invalidResponse();
        }
        validateFeatures(features);
        return new PreparedPrediction(version, hash, features, elapsed);
    }

    public ModelPrediction infer(PreparedPrediction prepared) {
        return withCircuit(inferenceCircuit, () -> inferResponse(prepared));
    }

    private ModelPrediction inferResponse(PreparedPrediction prepared) {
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

    public boolean canAttempt() {
        return preparationCircuit.canAttempt() && inferenceCircuit.canAttempt();
    }

    private <T> T withCircuit(ModelCircuitBreaker circuit, Supplier<T> call) {
        RequestBudget.check();
        try (var permit = circuit.acquire()) {
            try {
                T result = call.get();
                RequestBudget.check();
                permit.success();
                return result;
            } catch (ModelVersionChangedException versionChanged) {
                RequestBudget.check();
                permit.success();
                throw versionChanged;
            } catch (ApiException error) {
                RequestBudget.check();
                if (error.status() == 400 || error.status() == 422
                        || (error.status() == 503 && error.code().equals("model_busy"))) permit.success();
                else if (error.status() == 500 && !Thread.currentThread().isInterrupted()) permit.failure();
                throw error;
            } catch (RuntimeException error) {
                permit.failure();
                throw error;
            }
        }
    }

    private JsonNode post(String path, JsonNode body) {
        long timeoutMs = RequestBudget.remainingMillis(requestTimeout.toMillis());
        boolean budgetLimited = timeoutMs < requestTimeout.toMillis();
        try {
            HttpRequest request = HttpRequest.newBuilder(URI.create(baseUrl + path))
                    .timeout(Duration.ofMillis(timeoutMs)).header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(mapper.writeValueAsString(body))).build();
            HttpResponse<byte[]> response = sendWithDeadline(request);
            if (response.statusCode() == 409) {
                throw new ModelVersionChangedException();
            }
            if (response.statusCode() == 400 || response.statusCode() == 422) {
                JsonNode error = readResponse(response.body()).get("error");
                if (error == null || !error.isObject()) throw invalidResponse();
                String expectedCode = response.statusCode() == 400 ? "bad_request" : "invalid_pr";
                if (!expectedCode.equals(text(error, "code"))) throw invalidResponse();
                String message = text(error, "message");
                throw new ApiException(response.statusCode(), expectedCode, message);
            }
            if (response.statusCode() == 503) {
                JsonNode error = readResponse(response.body()).get("error");
                if (error == null || !error.isObject() || !"model_busy".equals(text(error, "code")))
                    throw invalidResponse();
                text(error, "message"); // A healthy capacity rejection still follows the error contract.
                throw new ApiException(503, "model_busy", "모델 서버가 사용 중입니다. 잠시 후 다시 요청하세요");
            }
            if (response.statusCode() != 200) {
                throw new ApiException(500, "model_error", "모델 서버가 예측을 완료하지 못했습니다");
            }
            return readResponse(response.body());
        } catch (InterruptedException exc) {
            Thread.currentThread().interrupt();
            throw new ApiException(500, "model_error", "모델 요청이 중단되었습니다");
        } catch (TimeoutException exc) {
            RequestBudget.check();
            if (budgetLimited) throw budgetTimeout();
            throw new ApiException(500, "model_error", "모델 서버에 연결할 수 없거나 응답 시간이 초과되었습니다");
        } catch (ExecutionException exc) {
            RequestBudget.check();
            if (budgetLimited && exc.getCause() instanceof HttpTimeoutException) throw budgetTimeout();
            if (exc.getCause() instanceof IOException) {
                throw new ApiException(500, "model_error", "모델 서버에 연결할 수 없거나 응답 시간이 초과되었습니다");
            }
            throw new ApiException(500, "model_error", "모델 서버 요청을 완료하지 못했습니다");
        } catch (JacksonException exc) {
            throw invalidResponse();
        }
    }

    private JsonNode readResponse(byte[] body) {
        JsonNode result = responseReader.readTree(body);
        if (result == null || !result.isObject()) throw invalidResponse();
        return result;
    }

    private HttpResponse<byte[]> sendWithDeadline(HttpRequest request)
            throws InterruptedException, ExecutionException, TimeoutException {
        long timeoutMs = RequestBudget.remainingMillis(request.timeout().orElse(requestTimeout).toMillis());
        var pending = client.sendAsync(request, ignored -> new LimitedBodySubscriber());
        try {
            // HttpRequest.timeout alone can stop timing after response headers.
            // This future completes only after the entire bounded body is read.
            return pending.get(timeoutMs, TimeUnit.MILLISECONDS);
        } catch (InterruptedException | TimeoutException exc) {
            pending.cancel(true);
            throw exc;
        }
    }

    private void validateFeatures(JsonNode features) {
        if (features == null || !features.isObject() || features.size() != 17) throw invalidResponse();
        for (String field : STRING_FEATURES) {
            JsonNode value = features.get(field);
            if (value == null) throw invalidResponse();
            if (value.isNull() && NULLABLE_FEATURES.contains(field)) continue;
            if (!value.isString()) throw invalidResponse();
        }
        if (!AGENTS.contains(features.get("agent").stringValue())) throw invalidResponse();
        for (String field : INTEGER_FEATURES) {
            JsonNode value = features.get(field);
            if (value == null) throw invalidResponse();
            if (value.isNull() && NULLABLE_FEATURES.contains(field)) continue;
            // Aggregated line counts can exceed Long.MAX_VALUE; keep the original integer node.
            if (!value.isIntegralNumber() || !Double.isFinite(value.doubleValue()) || value.doubleValue() < 0
                    || (field.equals("has_test") && value.doubleValue() > 1)) throw invalidResponse();
        }
        for (String field : RATIO_FEATURES) {
            double value = number(features, field);
            if (value < 0 || value > 1) throw invalidResponse();
        }
        JsonNode churn = features.get("log_churn");
        if (churn == null || (!churn.isNull() && number(features, "log_churn") < 0)) throw invalidResponse();
    }

    private static final class LimitedBodySubscriber implements HttpResponse.BodySubscriber<byte[]> {
        private final HttpResponse.BodySubscriber<byte[]> delegate = HttpResponse.BodySubscribers.ofByteArray();
        private Flow.Subscription subscription;
        private long bytes;
        private boolean failed;

        @Override
        public CompletionStage<byte[]> getBody() {
            return delegate.getBody();
        }

        @Override
        public void onSubscribe(Flow.Subscription subscription) {
            this.subscription = subscription;
            delegate.onSubscribe(subscription);
        }

        @Override
        public void onNext(List<ByteBuffer> buffers) {
            if (failed) return;
            for (ByteBuffer buffer : buffers) bytes += buffer.remaining();
            if (bytes > MAX_RESPONSE_BYTES) {
                failed = true;
                subscription.cancel();
                delegate.onError(new IOException("Model response exceeds the size limit"));
                return;
            }
            delegate.onNext(buffers);
        }

        @Override
        public void onError(Throwable error) {
            if (!failed) delegate.onError(error);
        }

        @Override
        public void onComplete() {
            if (!failed) delegate.onComplete();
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

    private ApiException budgetTimeout() {
        return new ApiException(504, "request_timeout", "요청 처리 시간이 초과되었습니다. 같은 요청 키로 다시 확인하세요");
    }
}
