package com.aix.prmerge.api;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.stream.Stream;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;

import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

import static org.junit.jupiter.api.Assertions.*;

class RequestValidatorTests {
    private final JsonMapper json = JsonMapper.builder().build();
    private final RequestValidator validator = new RequestValidator();

    @ParameterizedTest
    @ValueSource(strings = {"a", "İ"})
    void oversizedNormalizedRepositoryIsRejectedBeforeDatabaseWrite(String unit) {
        ObjectNode raw = json.createObjectNode();
        raw.put("agent", "Claude_Code");
        raw.putArray("files").addObject();
        raw.putObject("repo").put("full_name", unit.repeat(1025));
        ApiException error = assertThrows(ApiException.class, () -> validator.validate(raw));
        assertEquals(400, error.status());
        assertEquals("bad_request", error.code());
    }

    @Test
    void repositoryAtDatabaseBoundaryAndWhitespaceAreAcceptedWithoutChangingRawInput() {
        ObjectNode raw = json.createObjectNode();
        raw.put("agent", "Claude_Code");
        raw.putArray("files").addObject();
        String name = "  " + "A".repeat(1024) + "  ";
        raw.putObject("repo").put("full_name", name);
        assertEquals(name, validator.validate(raw).repoFullName());
        raw.withObject("repo").put("full_name", "İ".repeat(1024));
        assertEquals(400, assertThrows(ApiException.class, () -> validator.validate(raw)).status());
    }

    @Test
    void suppliedExampleIsAcceptedAndRawJsonIsPreserved() throws Exception {
        JsonNode raw = json.readTree(Files.readString(Path.of("../api/example_request.json")));
        assertEquals(raw, json.readTree(ApiExamples.PREDICTION_REQUEST));
        ValidatedRequest request = validator.validate(raw);
        assertEquals(raw, request.raw());
        assertNotSame(raw, request.raw());
        assertEquals("example-org/example-repo", request.repoFullName());
        assertEquals(5L, request.explicitPrior());
        assertNull(request.prNumber());
    }

    @ParameterizedTest
    @ValueSource(strings = {
            "null", "[]", "42", "\"text\"", "{}",
            "{\"files\":[{}]}",
            "{\"agent\":null,\"files\":[{}]}",
            "{\"agent\":[],\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\"}",
            "{\"agent\":\"Claude_Code\",\"commits\":null,\"files\":null}",
            "{\"agent\":\"Claude_Code\",\"title\":1,\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"body\":false,\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"repo\":[],\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"repo\":{\"full_name\":1},\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"files\":\"bad\"}",
            "{\"agent\":\"Claude_Code\",\"files\":[null]}",
            "{\"agent\":\"Claude_Code\",\"files\":[[]]}",
            "{\"agent\":\"Claude_Code\",\"files\":[{\"filename\":4}]}",
            "{\"agent\":\"Claude_Code\",\"commits\":{}}",
            "{\"agent\":\"Claude_Code\",\"commits\":[null]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{\"sha\":1,\"files\":[{}]}]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{\"files\":null}]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{\"files\":{}}]}"
    })
    void malformedStructuresAre400(String body) {
        assertFailure(body, 400, "bad_request");
    }

    static Stream<Arguments> invalidNumbers() {
        return Stream.of(
                Arguments.of("repo_prior_prs", "-1"),
                Arguments.of("repo_prior_prs", "true"),
                Arguments.of("repo_prior_prs", "\"5\""),
                Arguments.of("repo_prior_prs", "5.0"),
                Arguments.of("repo_prior_prs", "9223372036854775808"),
                Arguments.of("pr_number", "0"),
                Arguments.of("pr_number", "-1"),
                Arguments.of("pr_number", "false"),
                Arguments.of("pr_number", "9223372036854775808")
        );
    }

    @ParameterizedTest
    @MethodSource("invalidNumbers")
    void invalidIdentityAndPriorNumbersAre400(String field, String value) {
        assertFailure("{\"agent\":\"Claude_Code\",\"files\":[{}],\"" + field + "\":" + value + "}",
                400, "bad_request");
    }

    @ParameterizedTest
    @ValueSource(strings = {"-1", "true", "\"1\"", "1.5", "9223372036854775808"})
    void invalidFileCountsAre400(String value) {
        assertFailure("{\"agent\":\"Claude_Code\",\"files\":[{\"additions\":" + value + "}]}",
                400, "bad_request");
        assertFailure("{\"agent\":\"Claude_Code\",\"files\":[{\"deletions\":" + value + "}]}",
                400, "bad_request");
        assertFailure("{\"agent\":\"Claude_Code\",\"repo\":{\"stars\":" + value + "},\"files\":[{}]}",
                400, "bad_request");
        assertFailure("{\"agent\":\"Claude_Code\",\"repo\":{\"forks\":" + value + "},\"files\":[{}]}",
                400, "bad_request");
    }

    @ParameterizedTest
    @ValueSource(strings = {
            "{\"agent\":\"new-agent\",\"files\":[{}]}",
            "{\"agent\":\"\",\"files\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"files\":[]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{}]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{\"files\":[]}]}",
            "{\"agent\":\"Claude_Code\",\"commits\":[{\"files\":[]}],\"files\":[{}]}"
    })
    void unsupportedAgentsAndMissingRowsAre422(String body) {
        assertFailure(body, 422, "invalid_pr");
    }

    @ParameterizedTest
    @ValueSource(strings = {"Claude_Code", "Copilot", "OpenAI_Codex", "Cursor", "Devin", "Google_Jules"})
    void allSupportedAgentsAreAccepted(String agent) {
        assertDoesNotThrow(() -> validator.validate(json.readTree("{\"agent\":\"" + agent + "\",\"files\":[{}]}")));
    }

    @Test
    void missingAndNullFileValuesArePreserved() {
        JsonNode raw = json.readTree("""
                {"agent":"Claude_Code","title":null,"body":null,"repo":{"stars":null,"language":null},
                 "files":[{"filename":null,"additions":null,"deletions":null},{}],"extra":{"field":true}}
                """);
        ValidatedRequest request = validator.validate(raw);
        assertEquals(raw, request.raw());
        assertTrue(request.raw().get("files").get(0).get("additions").isNull());
        assertNull(request.raw().get("files").get(1).get("additions"));
        assertTrue(request.raw().get("extra").get("field").booleanValue());
    }

    @ParameterizedTest
    @ValueSource(strings = {"null", "[]"})
    void nullAndEmptyCommitsFallBackToFiles(String commits) {
        assertDoesNotThrow(() -> validator.validate(json.readTree(
                "{\"agent\":\"Claude_Code\",\"commits\":" + commits + ",\"files\":[{}]}")));
    }

    @Test
    void explicitZeroIsRetainedAndTimestampNormalizedWithoutChangingRaw() {
        JsonNode raw = json.readTree("""
                {"agent":"Claude_Code","files":[{}],"repo_prior_prs":0,"pr_number":3,
                 "created_at":"2026-01-01T09:00:00+09:00"}
                """);
        ValidatedRequest result = validator.validate(raw);
        assertEquals(0L, result.explicitPrior());
        assertEquals(3L, result.prNumber());
        assertEquals(Instant.parse("2026-01-01T00:00:00Z"), result.createdAt());
        assertEquals("2026-01-01T09:00:00+09:00", result.raw().get("created_at").stringValue());
    }

    @ParameterizedTest
    @ValueSource(strings = {"1700000000", "\"1700000000\"", "\"2026-01-01\"", "\"2026-01-01T00:00:00\"",
            "\"2026-01-01t00:00:00Z\"", "\"2026-01-01T00:00:00z\"", "\"2026-02-30T00:00:00Z\""})
    void timestampsRequireRealTimezoneIsoStrings(String value) {
        assertFailure("{\"agent\":\"Claude_Code\",\"files\":[{}],\"created_at\":" + value + "}",
                400, "bad_request");
    }

    @Test
    void nonFiniteExtraValuesAreRejected() {
        ObjectNode raw = (ObjectNode) json.readTree("{\"agent\":\"Claude_Code\",\"files\":[{}]}");
        raw.put("extra", Double.NaN);
        ApiException error = assertThrows(ApiException.class, () -> validator.validate(raw));
        assertEquals(400, error.status());
    }

    @ParameterizedTest
    @ValueSource(strings = {"\\ud800", "\\udfff", "x\\ud800y", "\\ud800\\ud800", "\\udc00\\ud800"})
    void unpairedUtf16SurrogatesAre400(String escapedValue) {
        assertFailure("{\"agent\":\"Claude_Code\",\"files\":[{}],\"title\":\"" + escapedValue + "\"}",
                400, "bad_request");
    }

    @ParameterizedTest
    @ValueSource(strings = {
            "\"repo\":{\"language\":\"\\ud800\"}",
            "\"extra\":\"\\ud800\"",
            "\"extra\":{\"nested\":[\"\\udc00\"]}",
            "\"extra\":[[\"\\ud800\"]]",
            "\"\\ud800\":\"key\"",
            "\"extra\":{\"\\udc00\":true}",
            "\"extra\":[{\"\\ud800\":null}]"
    })
    void invalidUnicodeIsRejectedInUnknownValuesArraysAndObjectNames(String extraField) {
        assertFailure("{\"agent\":\"Claude_Code\",\"files\":[{}]," + extraField + "}",
                400, "bad_request");
    }

    @Test
    void koreanAndPairedEmojiArePreservedInValuesAndObjectNames() {
        JsonNode raw = json.readTree("""
                {"agent":"Claude_Code","title":"fix: 한글 설정 😀","body":"정상 문자열 🚀",
                 "files":[{"filename":"src/설정😀.py","additions":1,"deletions":null}],
                 "추가😀":{"배열🚀":["안녕하세요 😀",{"키😀":"값🚀"}]}}
                """);
        ValidatedRequest result = validator.validate(raw);
        assertEquals(raw, result.raw());
        assertEquals("fix: 한글 설정 😀", result.raw().get("title").stringValue());
        // Exercise the same String-to-UTF-8 conversion used by the HTTP client.
        String serialized = json.writeValueAsString(result.raw());
        String utf8 = new String(serialized.getBytes(StandardCharsets.UTF_8), StandardCharsets.UTF_8);
        assertEquals(raw, json.readTree(utf8));
    }

    @Test
    void sharedRecursiveValidationStillRejectsNestedNonFiniteNumbers() {
        ObjectNode raw = (ObjectNode) json.readTree("{\"agent\":\"Claude_Code\",\"files\":[{}]}");
        raw.putArray("extra").addObject().putArray("nested").add(Double.POSITIVE_INFINITY);
        ApiException error = assertThrows(ApiException.class, () -> validator.validate(raw));
        assertEquals(400, error.status());
        assertEquals("bad_request", error.code());
    }

    private void assertFailure(String body, int status, String code) {
        ApiException error = assertThrows(ApiException.class, () -> validator.validate(json.readTree(body)));
        assertEquals(status, error.status(), body);
        assertEquals(code, error.code(), body);
        assertNotNull(error.getMessage());
    }
}
