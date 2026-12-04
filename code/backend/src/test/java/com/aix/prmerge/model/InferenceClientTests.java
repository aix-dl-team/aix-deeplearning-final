package com.aix.prmerge.model;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.io.IOException;
import java.math.BigInteger;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.resilience.RequestBudget;

/** Real loopback HTTP verifies the Java/model boundary without Redis or a model. */
class InferenceClientTests {
    private final JsonMapper mapper = JsonMapper.builder().build();
    private final AtomicReference<Reply> reply = new AtomicReference<>();
    private final AtomicReference<Received> received = new AtomicReference<>();
    private final AtomicReference<byte[]> rawResponse = new AtomicReference<>();
    private final AtomicBoolean chunkedResponse = new AtomicBoolean();
    private final AtomicBoolean truncatedResponse = new AtomicBoolean();
    private final AtomicInteger requestCount = new AtomicInteger();
    private final CountDownLatch requestReceived = new CountDownLatch(1);
    private final CountDownLatch headersSent = new CountDownLatch(1);
    private HttpServer server;
    private ExecutorService workers;
    private InferenceClient client;
    private String baseUrl;

    private record Reply(int status, String body, long delayMs, boolean headersFirst) {
        private Reply(int status, String body, long delayMs) {
            this(status, body, delayMs, false);
        }
    }
    private record Received(String method, String path, String contentType, String body) {}

    @BeforeEach
    void startModelStub() throws IOException {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        workers = Executors.newCachedThreadPool();
        server.setExecutor(workers);
        server.createContext("/", this::respond);
        server.start();
        baseUrl = "http://127.0.0.1:" + server.getAddress().getPort();
        // A trailing slash must not create an unexpected //internal path.
        client = new InferenceClient(mapper, baseUrl + "/", 500, 2000);
    }

    @AfterEach
    void stopModelStub() {
        if (server != null) server.stop(0);
        if (workers != null) workers.shutdownNow();
    }

    @Test
    void preparePostsOriginalJsonAndPreservesReturnedFeatures() {
        ObjectNode raw = mapper.createObjectNode();
        raw.put("agent", "Claude_Code");
        raw.put("title", "fix: 빈 설정 파일");
        raw.putNull("body");
        raw.put("repo_prior_prs", 0);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));

        PreparedPrediction result = client.prepare(raw);

        assertThat(result.modelVersion()).isEqualTo("r1-test");
        assertThat(result.featureHash()).isEqualTo("a".repeat(64));
        assertThat(result.featureElapsedMs()).isEqualTo(0.125);
        assertThat(result.features()).isEqualTo(features());
        assertThat(result.features().get("deletions").isNull()).isTrue();
        assertThat(result.cacheKey()).isEqualTo("prmerge:v1:r1-test:" + "a".repeat(64));
        assertRequest("/internal/prepare", raw);
    }

    @Test
    void inferPostsPreparedVersionAndFeaturesAndReadsProbability() {
        reply.set(new Reply(200, """
                {"model_version":"r1-test","merge_probability":0.9165,"inference_elapsed_ms":2.75}
                """, 0));

        ModelPrediction result = client.infer(prepared());

        assertThat(result).isEqualTo(new ModelPrediction(0.9165, "r1-test", 2.75));
        ObjectNode expected = mapper.createObjectNode();
        expected.put("model_version", "r1-test");
        expected.set("features", features());
        assertRequest("/internal/infer", expected);
    }

    @ParameterizedTest
    @ValueSource(ints = {400, 422})
    void forwardsInputErrorStatusCodeAndMessage(int status) {
        String code = status == 400 ? "bad_request" : "invalid_pr";
        reply.set(new Reply(status, "{\"error\":{\"code\":\"" + code
                + "\",\"message\":\"파일 정보를 확인하세요\"}}", 0));

        assertThatThrownBy(() -> client.prepare(mapper.createObjectNode()))
                .isInstanceOfSatisfying(ApiException.class, error -> {
                    assertThat(error.status()).isEqualTo(status);
                    assertThat(error.code()).isEqualTo(status == 400 ? "bad_request" : "invalid_pr");
                    assertThat(error.getMessage()).isEqualTo("파일 정보를 확인하세요");
                });
    }

    @Test
    void conflictSignalsAChangedModelVersionForServiceRetry() {
        reply.set(new Reply(409, """
                {"error":{"code":"model_version_mismatch","message":"prepare again"}}
                """, 0));

        assertThatThrownBy(() -> client.infer(prepared())).isInstanceOf(ModelVersionChangedException.class);
    }

    @Test
    void modelServerFailureIsA500ModelError() {
        reply.set(new Reply(500, "private upstream diagnostic", 0));

        assertModelError(() -> client.prepare(mapper.createObjectNode()));
    }

    @Test
    void malformedSuccessfulJsonIsA500ModelError() {
        reply.set(new Reply(200, "{", 0));

        assertModelError(() -> client.prepare(mapper.createObjectNode()));
    }

    @Test
    void incompleteOrMalformedPreparationCannotBeUsedForCaching() {
        ObjectNode missingFields = mapper.createObjectNode();
        missingFields.put("model_version", "r1-test");
        ObjectNode shortHash = preparationResponse();
        shortHash.put("feature_hash", "not-a-sha256");
        ObjectNode missingFeatures = preparationResponse();
        ((ObjectNode) missingFeatures.get("features")).remove("agent");
        ObjectNode negativeTiming = preparationResponse();
        negativeTiming.put("feature_elapsed_ms", -0.1);

        for (JsonNode invalid : new JsonNode[]{missingFields, shortHash, missingFeatures, negativeTiming}) {
            reply.set(new Reply(200, mapper.writeValueAsString(invalid), 0));
            assertModelError(() -> client.prepare(mapper.createObjectNode()));
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"wrong_name", "unsupported_agent", "string_type", "required_null", "nullable_type",
            "negative_integer", "fractional_integer", "boolean_integer", "invalid_flag", "invalid_ratio", "negative_churn"})
    void seventeenFieldsAreInsufficientWhenThePreparedFeatureContractIsBroken(String problem) {
        ObjectNode response = preparationResponse();
        ObjectNode values = (ObjectNode) response.get("features");
        switch (problem) {
            case "wrong_name" -> {
                values.remove("stars");
                values.put("unrelated_counter", 350);
            }
            case "unsupported_agent" -> values.put("agent", "unknown_agent");
            case "string_type" -> values.put("lang", true);
            case "required_null" -> values.putNull("task");
            case "nullable_type" -> values.put("top_ext", 1);
            case "negative_integer" -> values.put("deletions", -1);
            case "fractional_integer" -> values.put("stars", 1.5);
            case "boolean_integer" -> values.put("n_files", true);
            case "invalid_flag" -> values.put("has_test", 2);
            case "invalid_ratio" -> values.put("test_line_share", 1.01);
            case "negative_churn" -> values.put("log_churn", -0.1);
            default -> throw new AssertionError(problem);
        }
        assertThat(values.size()).isEqualTo(17);
        reply.set(new Reply(200, mapper.writeValueAsString(response), 0));

        assertModelError(() -> client.prepare(mapper.createObjectNode()));
    }

    @Test
    void validLargeAggregatedIntegersAndUnseenCategoriesArePreserved() {
        ObjectNode response = preparationResponse();
        ObjectNode values = (ObjectNode) response.get("features");
        BigInteger additions = new BigInteger("18446744073709551614");
        values.put("additions", additions);
        values.put("lang", "unseen language");
        values.put("task", "unseen task");
        values.put("top_ext", "unseen extension");
        reply.set(new Reply(200, mapper.writeValueAsString(response), 0));

        JsonNode actual = client.prepare(mapper.createObjectNode()).features();

        assertThat(actual.get("additions").bigIntegerValue()).isEqualTo(additions);
        assertThat(actual.get("lang").stringValue()).isEqualTo("unseen language");
        assertThat(actual.get("task").stringValue()).isEqualTo("unseen task");
        assertThat(actual.get("top_ext").stringValue()).isEqualTo("unseen extension");
    }

    @ParameterizedTest
    @ValueSource(strings = {"", "null", "[]", "{}", "{\"error\":[]}",
            "{\"error\":{\"message\":null}}", "{\"error\":{\"message\":7}}", "{\"error\":{\"message\":\" \"}}"})
    void brokenUpstreamErrorEnvelopeIsAModelFailureRatherThanAClientError(String body) {
        for (int status : new int[]{400, 422}) {
            reply.set(new Reply(status, body, 0));
            assertModelError(() -> client.prepare(mapper.createObjectNode()));
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"missing", "null", "number", "server_error", "unknown", "blank", "opposite_status"})
    void upstreamErrorCodeMustMatchItsClientErrorStatus(String problem) {
        for (int status : new int[]{400, 422}) {
            ObjectNode response = mapper.createObjectNode();
            ObjectNode error = response.putObject("error");
            error.put("message", "입력을 확인하세요");
            switch (problem) {
                case "missing" -> { }
                case "null" -> error.putNull("code");
                case "number" -> error.put("code", 400);
                case "server_error" -> error.put("code", "model_error");
                case "unknown" -> error.put("code", "unknown_code");
                case "blank" -> error.put("code", " ");
                case "opposite_status" -> error.put("code", status == 400 ? "invalid_pr" : "bad_request");
                default -> throw new AssertionError(problem);
            }
            reply.set(new Reply(status, mapper.writeValueAsString(response), 0));

            assertModelError(() -> client.prepare(mapper.createObjectNode()));
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"{}", "trailing-not-json"})
    void aSecondJsonValueOrTrailingGarbageCannotBeAcceptedAsASuccess(String suffix) {
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()) + suffix, 0));

        assertModelError(() -> client.prepare(mapper.createObjectNode()));
    }

    @Test
    void invalidUtf8InAnOtherwiseValidResponseIsRejectedInsteadOfReplaced() {
        String body = mapper.writeValueAsString(preparationResponse());
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        bytes[body.indexOf("Python")] = (byte) 0xff;
        rawResponse.set(bytes);
        reply.set(new Reply(200, body, 0));

        assertModelError(() -> client.prepare(mapper.createObjectNode()));
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void oversizedFixedOrChunkedBodyIsRejectedAndTheClientCanRecover(boolean chunked) {
        ObjectNode oversized = preparationResponse();
        oversized.put("padding", "x".repeat(1024 * 1024));
        chunkedResponse.set(chunked);
        reply.set(new Reply(200, mapper.writeValueAsString(oversized), 0));

        assertModelError(() -> client.prepare(mapper.createObjectNode()));

        chunkedResponse.set(false);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        assertThat(client.prepare(mapper.createObjectNode()).modelVersion()).isEqualTo("r1-test");
    }

    @Test
    void prematurelyClosedResponseIsA500ModelError() {
        truncatedResponse.set(true);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        InferenceClient impatient = new InferenceClient(mapper, baseUrl, 500, 500);

        assertModelError(() -> impatient.prepare(mapper.createObjectNode()));
    }

    @Test
    void refusedConnectionIsA500ModelError() {
        server.stop(0);
        server = null;

        assertModelError(() -> client.prepare(mapper.createObjectNode()));
    }

    @ParameterizedTest
    @ValueSource(strings = {"null", "true", "\"0.5\"", "-0.001", "1.001", "1e400"})
    void invalidProbabilityCannotBecomeASuccessfulPrediction(String probability) {
        reply.set(new Reply(200, "{\"model_version\":\"r1-test\",\"merge_probability\":" + probability
                + ",\"inference_elapsed_ms\":1}", 0));

        assertModelError(() -> client.infer(prepared()));
    }

    @Test
    void successfulInferWithDifferentVersionIsRejected() {
        reply.set(new Reply(200, """
                {"model_version":"unexpected-v2","merge_probability":0.5,"inference_elapsed_ms":1}
                """, 0));

        assertModelError(() -> client.infer(prepared()));
    }

    @Test
    void delayedModelResponseTimesOutAsA500ModelError() {
        InferenceClient impatient = new InferenceClient(mapper, baseUrl, 500, 100);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 500));

        long start = System.nanoTime();
        assertModelError(() -> impatient.prepare(mapper.createObjectNode()));
        long elapsedMs = (System.nanoTime() - start) / 1_000_000;
        assertThat(elapsedMs).isLessThan(2000);
    }

    @Test
    void responseBodyMustFinishBeforeDeadlineEvenWhenHeadersArriveImmediately() {
        InferenceClient impatient = new InferenceClient(mapper, baseUrl, 500, 100);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 500, true));

        long start = System.nanoTime();
        assertModelError(() -> impatient.prepare(mapper.createObjectNode()));
        long elapsedMs = (System.nanoTime() - start) / 1_000_000;
        assertThat(headersSent.getCount()).isZero();
        assertThat(elapsedMs).isLessThan(2000);
    }

    @Test
    void enabledCircuitRejectsTheFourthFailureWithoutCallingTheModel() {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 3, 2000);
        reply.set(new Reply(500, "private diagnostic", 0));
        for (int index = 0; index < 3; index++) assertModelError(() -> guarded.prepare(mapper.createObjectNode()));

        assertDependencyUnavailable(() -> guarded.prepare(mapper.createObjectNode()));

        assertThat(requestCount.get()).isEqualTo(3);
        assertThat(guarded.canAttempt()).isFalse();
    }

    @Test
    void successfulPreparationDoesNotResetTheInferenceCircuit() {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 3, 2000);
        for (int index = 0; index < 3; index++) {
            reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
            guarded.prepare(mapper.createObjectNode());
            reply.set(new Reply(500, "broken inference", 0));
            assertModelError(() -> guarded.infer(prepared()));
        }
        assertDependencyUnavailable(() -> guarded.infer(prepared()));
        assertThat(requestCount.get()).isEqualTo(6);
        assertThat(guarded.canAttempt()).isFalse();
        // A cached prediction still needs preparation but does not need inference.
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        guarded.prepare(mapper.createObjectNode());
        assertThat(requestCount.get()).isEqualTo(7);
    }

    @Test
    void validClientErrorsAndVersionConflictsDoNotOpenTheCircuit() {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 1, 2000);
        for (int status : new int[]{400, 422}) {
            String code = status == 400 ? "bad_request" : "invalid_pr";
            reply.set(new Reply(status, "{\"error\":{\"code\":\"" + code + "\",\"message\":\"check input\"}}", 0));
            assertThatThrownBy(() -> guarded.prepare(mapper.createObjectNode()))
                    .isInstanceOfSatisfying(ApiException.class, error -> assertThat(error.status()).isEqualTo(status));
        }
        reply.set(new Reply(409, "{\"error\":{\"code\":\"model_version_mismatch\"}}", 0));
        assertThatThrownBy(() -> guarded.infer(prepared())).isInstanceOf(ModelVersionChangedException.class);
        assertThat(guarded.canAttempt()).isTrue();
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        guarded.prepare(mapper.createObjectNode());
    }

    @ParameterizedTest
    @ValueSource(strings = {"json", "features", "error_envelope"})
    void malformedUpstreamResponsesCountAsCircuitFailures(String failure) {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 1, 2000);
        ObjectNode malformed = preparationResponse();
        ((ObjectNode) malformed.get("features")).put("stars", true);
        reply.set(switch (failure) {
            case "json" -> new Reply(200, "{", 0);
            case "features" -> new Reply(200, mapper.writeValueAsString(malformed), 0);
            case "error_envelope" -> new Reply(400, "{\"detail\":\"wrong envelope\"}", 0);
            default -> throw new AssertionError(failure);
        });

        assertModelError(() -> guarded.prepare(mapper.createObjectNode()));
        assertDependencyUnavailable(() -> guarded.prepare(mapper.createObjectNode()));
        assertThat(requestCount.get()).isEqualTo(1);
    }

    @Test
    void transportFailureOpensTheEnabledCircuit() {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 1, 2000);
        server.stop(0);
        server = null;

        assertModelError(() -> guarded.prepare(mapper.createObjectNode()));
        assertDependencyUnavailable(() -> guarded.prepare(mapper.createObjectNode()));
    }

    @Test
    void aHealthyRecoveryProbeAllowsLaterCallsAgain() throws InterruptedException {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 1, 100);
        reply.set(new Reply(500, "temporary failure", 0));
        assertModelError(() -> guarded.prepare(mapper.createObjectNode()));
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(2);
        while (!guarded.canAttempt() && System.nanoTime() < deadline) Thread.sleep(5);
        assertThat(guarded.canAttempt()).isTrue();
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));

        guarded.prepare(mapper.createObjectNode());
        guarded.prepare(mapper.createObjectNode());

        assertThat(requestCount.get()).isEqualTo(3);
        assertThat(guarded.canAttempt()).isTrue();
    }

    @Test
    void prepareAndInferShareTheOuterRequestBudget() {
        try (var ignored = RequestBudget.open(1000)) {
            reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 150));
            PreparedPrediction prepared = client.prepare(mapper.createObjectNode());
            reply.set(new Reply(200, "{\"model_version\":\"r1-test\",\"merge_probability\":0.5,\"inference_elapsed_ms\":1}", 2000));
            long start = System.nanoTime();

            assertRequestTimeout(() -> client.infer(prepared));

            assertThat(received.get().path()).isEqualTo("/internal/infer");
            assertThat((System.nanoTime() - start) / 1_000_000).isLessThan(1800);
        }
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        assertThat(client.prepare(mapper.createObjectNode()).modelVersion()).isEqualTo("r1-test");
    }

    @Test
    void budgetCancellationDoesNotBlameTheDependencyOrPoisonItsCircuit() {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 1, 2000);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 500));
        try (var ignored = RequestBudget.open(100)) {
            assertRequestTimeout(() -> guarded.prepare(mapper.createObjectNode()));
        }
        assertThat(guarded.canAttempt()).isTrue();
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        guarded.prepare(mapper.createObjectNode());
    }

    @Test
    void anExpiredBudgetRejectsBeforeSendingAnyModelRequest() throws InterruptedException {
        try (var ignored = RequestBudget.open(1)) {
            Thread.sleep(10);
            assertRequestTimeout(() -> client.prepare(mapper.createObjectNode()));
        }
        assertThat(requestCount.get()).isZero();
    }

    @Test
    void aShorterPerCallTimeoutRetainsTheExisting500Contract() {
        InferenceClient impatient = new InferenceClient(mapper, baseUrl, 500, 100);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 500));
        try (var ignored = RequestBudget.open(5000)) {
            assertModelError(() -> impatient.prepare(mapper.createObjectNode()));
        }
    }

    @Test
    void interruptedRequestStopsWaitingAndPreservesItsThreadInterruptFlag() throws InterruptedException {
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 1000));
        AtomicReference<Throwable> failure = new AtomicReference<>();
        AtomicBoolean interrupted = new AtomicBoolean();
        Thread caller = new Thread(() -> {
            try {
                client.prepare(mapper.createObjectNode());
            } catch (Throwable error) {
                failure.set(error);
                interrupted.set(Thread.currentThread().isInterrupted());
            }
        });
        caller.start();
        try {
            assertThat(requestReceived.await(1, TimeUnit.SECONDS)).isTrue();
            caller.interrupt();
            caller.join(1000);
            assertThat(caller.isAlive()).isFalse();
            assertThat(failure.get()).isInstanceOfSatisfying(ApiException.class, error -> {
                assertThat(error.status()).isEqualTo(500);
                assertThat(error.code()).isEqualTo("model_error");
            });
            assertThat(interrupted.get()).isTrue();
        } finally {
            caller.interrupt();
        }
    }

    @Test
    void healthyModelCapacityRejectionStays503WithoutOpeningItsCircuit() {
        InferenceClient guarded = new InferenceClient(mapper, baseUrl, 500, 2000, true, 1, 2000);
        reply.set(new Reply(503, "{\"error\":{\"code\":\"model_busy\",\"message\":\"busy\"}}", 0));
        for (int attempt = 0; attempt < 4; attempt++) {
            assertThatThrownBy(() -> guarded.prepare(mapper.createObjectNode()))
                    .isInstanceOfSatisfying(ApiException.class, error -> {
                        assertThat(error.status()).isEqualTo(503);
                        assertThat(error.code()).isEqualTo("model_busy");
                    });
            assertThat(guarded.canAttempt()).isTrue();
        }
        assertThat(requestCount.get()).isEqualTo(4);
        reply.set(new Reply(200, mapper.writeValueAsString(preparationResponse()), 0));
        guarded.prepare(mapper.createObjectNode());
    }

    private void assertRequest(String path, JsonNode expectedBody) {
        Received request = received.get();
        assertThat(request.method()).isEqualTo("POST");
        assertThat(request.path()).isEqualTo(path);
        assertThat(request.contentType()).startsWith("application/json");
        assertThat(mapper.readTree(request.body())).isEqualTo(expectedBody);
    }

    private void assertModelError(Runnable action) {
        assertThatThrownBy(action::run).isInstanceOfSatisfying(ApiException.class, error -> {
            assertThat(error.status()).isEqualTo(500);
            assertThat(error.code()).isEqualTo("model_error");
            assertThat(error.getMessage()).isNotBlank();
        });
    }

    private void assertDependencyUnavailable(Runnable action) {
        assertThatThrownBy(action::run).isInstanceOfSatisfying(ApiException.class, error -> {
            assertThat(error.status()).isEqualTo(503);
            assertThat(error.code()).isEqualTo("dependency_unavailable");
        });
    }

    private void assertRequestTimeout(Runnable action) {
        assertThatThrownBy(action::run).isInstanceOfSatisfying(ApiException.class, error -> {
            assertThat(error.status()).isEqualTo(504);
            assertThat(error.code()).isEqualTo("request_timeout");
        });
    }

    private PreparedPrediction prepared() {
        return new PreparedPrediction("r1-test", "a".repeat(64), features(), 0.125);
    }

    private ObjectNode preparationResponse() {
        ObjectNode body = mapper.createObjectNode();
        body.put("model_version", "r1-test");
        body.put("feature_hash", "a".repeat(64));
        body.set("features", features());
        body.put("feature_elapsed_ms", 0.125);
        return body;
    }

    private ObjectNode features() {
        ObjectNode values = mapper.createObjectNode();
        values.put("agent", "Claude_Code");
        values.put("lang", "Python");
        values.put("task", "fix");
        values.put("stars", 350);
        values.put("forks", 40);
        values.put("repo_prior_prs", 0);
        values.put("title_len", 10);
        values.put("body_len", 0);
        values.put("n_files", 1);
        values.put("additions", 3);
        values.putNull("deletions");
        values.putNull("log_churn");
        values.put("n_ext", 1);
        values.put("top_ext", "py");
        values.put("has_test", 0);
        values.put("test_line_share", 0.0);
        values.put("doc_file_share", 0.0);
        return values;
    }

    private void respond(HttpExchange exchange) throws IOException {
        try (exchange) {
            requestCount.incrementAndGet();
            received.set(new Received(exchange.getRequestMethod(), exchange.getRequestURI().getPath(),
                    exchange.getRequestHeaders().getFirst("Content-Type"),
                    new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8)));
            requestReceived.countDown();
            Reply next = reply.get();
            byte[] body = rawResponse.get() != null ? rawResponse.get() : next.body().getBytes(StandardCharsets.UTF_8);
            long contentLength = chunkedResponse.get() ? 0 : body.length + (truncatedResponse.get() ? 20 : 0);
            exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
            if (next.headersFirst()) {
                exchange.sendResponseHeaders(next.status(), contentLength);
                exchange.getResponseBody().write(body, 0, 1);
                exchange.getResponseBody().flush();
                headersSent.countDown();
            }
            try {
                Thread.sleep(next.delayMs());
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
                return;
            }
            if (next.headersFirst()) {
                exchange.getResponseBody().write(body, 1, body.length - 1);
            } else {
                exchange.sendResponseHeaders(next.status(), contentLength);
                exchange.getResponseBody().write(body);
            }
        }
    }
}
