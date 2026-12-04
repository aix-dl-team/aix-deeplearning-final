package com.aix.prmerge.service;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.HexFormat;
import java.util.List;
import java.util.TreeMap;
import java.util.function.Supplier;
import java.util.regex.Pattern;

import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.ObjectNode;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.resilience.RequestBudget;

/** A committed result and its prediction log share one REQUIRED transaction. */
@Component
public class IdempotencyCoordinator {
    private static final Pattern SAFE_KEY = Pattern.compile("[A-Za-z0-9._:-]{1,128}");
    private final JdbcTemplate jdbc;
    private final TransactionTemplate transactions;
    private final ObjectMapper mapper;

    public IdempotencyCoordinator(JdbcTemplate jdbc, PlatformTransactionManager transactionManager,
                                  ObjectMapper mapper) {
        this.jdbc = jdbc;
        this.transactions = new TransactionTemplate(transactionManager);
        this.mapper = mapper;
    }

    public PredictionOutcome execute(String key, JsonNode raw, Supplier<PredictionOutcome> action) {
        if (key == null || !SAFE_KEY.matcher(key).matches()) {
            throw new ApiException(400, "bad_request",
                    "Idempotency-Key는 영문·숫자·._:-로 이루어진 1~128자여야 합니다");
        }
        RequestBudget.check();
        String requestHash = fingerprint(raw);
        RequestBudget.check();
        return transactions.execute(status -> {
            RequestBudget.check();
            lockKey(key);
            List<Saved> saved = jdbc.query("""
                    SELECT request_hash, request_id, merge_probability, model_version,
                           elapsed_ms, cache_status, processing_ms
                    FROM idempotency_results WHERE idempotency_key=?
                    """, (rs, row) -> new Saved(rs.getString("request_hash"),
                    new PredictionOutcome(rs.getDouble("merge_probability"), rs.getString("model_version"),
                            rs.getDouble("elapsed_ms"), rs.getString("request_id"),
                            rs.getString("cache_status"), rs.getDouble("processing_ms"))), key);
            RequestBudget.check();
            if (!saved.isEmpty()) {
                Saved existing = saved.getFirst();
                if (!existing.requestHash().equals(requestHash)) {
                    throw new ApiException(409, "idempotency_conflict",
                            "같은 Idempotency-Key를 다른 JSON 요청에 사용할 수 없습니다");
                }
                RequestBudget.enforceBeforeCommit();
                return existing.outcome();
            }

            // The caller acquires its repository lock after this key lock.
            // Its TransactionTemplate joins this transaction; no early commit.
            PredictionOutcome result = action.get();
            RequestBudget.check();
            jdbc.update("""
                    INSERT INTO idempotency_results
                        (idempotency_key, request_hash, request_id, merge_probability,
                         model_version, elapsed_ms, cache_status, processing_ms, completed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, key, requestHash, result.requestId(), result.mergeProbability(), result.modelVersion(),
                    result.elapsedMs(), result.cacheStatus(), result.processingMs(), OffsetDateTime.now(ZoneOffset.UTC));
            RequestBudget.enforceBeforeCommit();
            return result;
        });
    }

    private void lockKey(String key) {
        Integer original = jdbc.queryForObject("CALL LOCK_TIMEOUT()", Integer.class);
        long ceiling = original != null && original > 0 ? original : Integer.MAX_VALUE;
        int bounded = (int) Math.max(1, Math.min(Integer.MAX_VALUE, RequestBudget.remainingMillis(ceiling)));
        boolean changed = original != null && bounded != original;
        if (changed) jdbc.execute("SET LOCK_TIMEOUT " + bounded);
        try {
            RequestBudget.check();
            // MERGE touches only the lock row, never a previously saved result.
            jdbc.update("MERGE INTO idempotency_locks (idempotency_key) KEY (idempotency_key) VALUES (?)", key);
            jdbc.queryForObject("SELECT idempotency_key FROM idempotency_locks WHERE idempotency_key=? FOR UPDATE",
                    String.class, key);
            RequestBudget.check();
        } catch (RuntimeException exception) {
            RequestBudget.check();
            throw exception;
        } finally {
            if (changed) jdbc.execute("SET LOCK_TIMEOUT " + original);
        }
    }

    private String fingerprint(JsonNode raw) {
        try {
            byte[] serialized = mapper.writeValueAsString(canonical(raw)).getBytes(StandardCharsets.UTF_8);
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(serialized));
        } catch (NoSuchAlgorithmException exception) {
            throw new IllegalStateException("SHA-256 is unavailable", exception);
        }
    }

    private JsonNode canonical(JsonNode node) {
        if (node.isObject()) {
            TreeMap<String, JsonNode> sorted = new TreeMap<>();
            node.forEachEntry((name, value) -> sorted.put(name, canonical(value)));
            ObjectNode result = mapper.createObjectNode();
            sorted.forEach(result::set);
            return result;
        }
        if (node.isArray()) {
            ArrayNode result = mapper.createArrayNode();
            node.forEach(value -> result.add(canonical(value)));
            return result;
        }
        return node;
    }

    private record Saved(String requestHash, PredictionOutcome outcome) {}
}
