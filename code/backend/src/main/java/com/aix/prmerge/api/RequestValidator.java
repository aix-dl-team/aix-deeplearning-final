package com.aix.prmerge.api;

import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.util.Locale;
import java.util.Set;
import java.util.regex.Pattern;

import org.springframework.stereotype.Component;

import tools.jackson.databind.JsonNode;

/**
 * Java는 요청 형태만 검사한다. 피처 계산은 Python의 공통 함수가 담당한다.
 * JsonNode를 사용하는 이유는 숫자/문자열을 임의 변환하지 않고 null과 원문을 보존하기 위해서다.
 */
@Component
public class RequestValidator {
    private static final Set<String> AGENTS = Set.of(
            "Claude_Code", "Copilot", "OpenAI_Codex", "Cursor", "Devin", "Google_Jules");
    private static final Pattern ISO_TIMESTAMP = Pattern.compile(
            "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d{1,9})?(?:Z|[+-]\\d{2}:\\d{2})$");

    public ValidatedRequest validate(JsonNode raw) {
        if (raw == null || !raw.isObject()) {
            throw bad("요청 본문은 JSON 객체여야 합니다");
        }
        validateJsonTree(raw);
        String agent = optionalString(raw, "agent", "agent");
        if (agent == null) {
            throw bad("agent는 필수 문자열입니다");
        }
        optionalString(raw, "title", "title");
        optionalString(raw, "body", "body");

        JsonNode repo = raw.get("repo");
        String repoFullName = null;
        if (present(repo)) {
            requireObject(repo, "repo");
            repoFullName = optionalString(repo, "full_name", "repo.full_name");
            // Match the stored key after normalization; reject client data before SQL can fail.
            if (repoFullName != null && repoFullName.strip().toLowerCase(Locale.ROOT).length() > 1024) {
                throw bad("repo.full_name은 앞뒤 공백 제거와 소문자 변환 후 1024자 이하여야 합니다");
            }
            optionalString(repo, "language", "repo.language");
            optionalLong(repo, "stars", "repo.stars", false);
            optionalLong(repo, "forks", "repo.forks", false);
        }
        Long prior = optionalLong(raw, "repo_prior_prs", "repo_prior_prs", false);
        Long number = optionalLong(raw, "pr_number", "pr_number", true);
        Instant createdAt = optionalTimestamp(raw.get("created_at"));

        JsonNode commits = raw.get("commits");
        JsonNode files = raw.get("files");
        if (!present(commits) && !present(files)) {
            throw bad("commits 또는 files 중 하나는 필수입니다");
        }
        boolean commitRows = validateCommits(commits);
        boolean fileRows = validateFiles(files, "files", true);

        if (!AGENTS.contains(agent)) {
            throw new ApiException(422, "invalid_pr", "학습하지 않은 에이전트입니다: " + agent);
        }
        // 원본 Python 함수처럼 non-empty commits가 있으면 files를 무시한다.
        boolean hasRows = present(commits) && !commits.isEmpty() ? commitRows : fileRows;
        if (!hasRows) {
            throw new ApiException(422, "invalid_pr", "파일 변경 정보가 없는 PR은 예측할 수 없습니다");
        }
        return new ValidatedRequest(raw.deepCopy(), repoFullName, number, createdAt, prior);
    }

    private boolean validateCommits(JsonNode commits) {
        if (!present(commits)) {
            return false;
        }
        if (!commits.isArray()) {
            throw bad("commits는 배열이어야 합니다");
        }
        boolean hasRows = false;
        for (int index = 0; index < commits.size(); index++) {
            JsonNode commit = commits.get(index);
            String path = "commits[" + index + "]";
            requireObject(commit, path);
            optionalString(commit, "sha", path + ".sha");
            // files 누락은 빈 목록과 같다. 명시적 null은 배열 타입 오류다.
            JsonNode files = commit.get("files");
            if (files != null && files.isNull()) {
                throw bad(path + ".files는 배열이어야 합니다");
            }
            hasRows |= validateFiles(files, path + ".files", false);
        }
        return hasRows;
    }

    private boolean validateFiles(JsonNode files, String path, boolean nullable) {
        if (files == null || (nullable && files.isNull())) {
            return false;
        }
        if (!files.isArray()) {
            throw bad(path + "는 배열이어야 합니다");
        }
        for (int index = 0; index < files.size(); index++) {
            JsonNode file = files.get(index);
            String filePath = path + "[" + index + "]";
            requireObject(file, filePath);
            optionalString(file, "filename", filePath + ".filename");
            optionalLong(file, "additions", filePath + ".additions", false);
            optionalLong(file, "deletions", filePath + ".deletions", false);
        }
        // filename/줄 수가 null인 기록도 학습 데이터의 한 행으로 처리한다.
        return !files.isEmpty();
    }

    private static String optionalString(JsonNode object, String key, String path) {
        JsonNode value = object.get(key);
        if (!present(value)) {
            return null;
        }
        if (!value.isString()) {
            throw bad(path + "는 문자열이어야 합니다");
        }
        return value.stringValue();
    }

    private static Long optionalLong(JsonNode object, String key, String path, boolean positive) {
        JsonNode value = object.get(key);
        if (!present(value)) {
            return null;
        }
        if (!value.isIntegralNumber() || !value.canConvertToLong()) {
            throw bad(path + "는 64비트 정수여야 합니다");
        }
        long number = value.longValue();
        if (number < 0 || (positive && number == 0)) {
            throw bad(path + (positive ? "는 양의 정수여야 합니다" : "는 0 이상이어야 합니다"));
        }
        return number;
    }

    private static Instant optionalTimestamp(JsonNode value) {
        if (!present(value)) {
            return null;
        }
        if (!value.isString() || !ISO_TIMESTAMP.matcher(value.stringValue()).matches()) {
            throw bad("created_at은 타임존이 있는 ISO 8601 문자열이어야 합니다");
        }
        try {
            return OffsetDateTime.parse(value.stringValue()).toInstant();
        } catch (DateTimeParseException ex) {
            throw bad("created_at의 날짜 또는 시각이 올바르지 않습니다");
        }
    }

    private static void validateJsonTree(JsonNode node) {
        if (node.isString()) {
            requireValidUnicode(node.stringValue());
        }
        if (node.isFloatingPointNumber() && !Double.isFinite(node.doubleValue())) {
            throw bad("NaN과 Infinity는 JSON 값으로 사용할 수 없습니다");
        }
        if (node.isObject()) {
            node.forEachEntry((name, value) -> {
                requireValidUnicode(name);
                validateJsonTree(value);
            });
        } else if (node.isArray()) {
            node.forEach(RequestValidator::validateJsonTree);
        }
    }

    private static void requireValidUnicode(String value) {
        for (int i = 0; i < value.length(); i++) {
            char current = value.charAt(i);
            if (Character.isHighSurrogate(current)) {
                if (i + 1 >= value.length() || !Character.isLowSurrogate(value.charAt(i + 1))) {
                    throw bad("문자열과 필드 이름에는 올바른 유니코드 문자만 사용할 수 있습니다");
                }
                i++; // A valid UTF-16 pair represents one supplementary character.
            } else if (Character.isLowSurrogate(current)) {
                throw bad("문자열과 필드 이름에는 올바른 유니코드 문자만 사용할 수 있습니다");
            }
        }
    }

    private static void requireObject(JsonNode value, String path) {
        if (value == null || !value.isObject()) {
            throw bad(path + "는 JSON 객체여야 합니다");
        }
    }

    private static boolean present(JsonNode node) {
        return node != null && !node.isNull();
    }

    private static ApiException bad(String message) {
        return new ApiException(400, "bad_request", message);
    }
}
