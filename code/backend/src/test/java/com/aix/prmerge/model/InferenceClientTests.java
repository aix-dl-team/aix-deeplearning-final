package com.aix.prmerge.model;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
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

/** Real loopback HTTP verifies the Java/model boundary without Redis or a model. */
class InferenceClientTests {
    private final JsonMapper mapper = JsonMapper.builder().build();
    private final AtomicReference<Reply> reply = new AtomicReference<>();
    private final AtomicReference<Received> received = new AtomicReference<>();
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
        reply.set(new Reply(status, """
                {"error":{"code":"from-model","message":"파일 정보를 확인하세요"}}
                """, 0));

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
            received.set(new Received(exchange.getRequestMethod(), exchange.getRequestURI().getPath(),
                    exchange.getRequestHeaders().getFirst("Content-Type"),
                    new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8)));
            requestReceived.countDown();
            Reply next = reply.get();
            byte[] body = next.body().getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
            if (next.headersFirst()) {
                exchange.sendResponseHeaders(next.status(), body.length);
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
                exchange.sendResponseHeaders(next.status(), body.length);
                exchange.getResponseBody().write(body);
            }
        }
    }
}
