package com.aix.prmerge.persistence;

import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.List;
import java.util.Locale;
import java.util.Objects;
import java.util.Optional;
import java.util.function.Function;

import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.stereotype.Repository;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

/** Prediction results and distinct observed PRs, committed in one transaction. */
@Repository
public class PredictionStore {

    public record Identity(String repoFullName, Long prNumber, Instant createdAt, Long explicitPrior) {}

    public record Prior(long value, String source, String basis) {}

    public record LogEntry(
            String requestId,
            Instant requestedAt,
            String repoFullName,
            Long prNumber,
            Instant createdAt,
            String requestJson,
            String featuresJson,
            long repoPriorPrs,
            String priorSource,
            String priorBasis,
            double probability,
            String modelVersion,
            double elapsedMs,
            double processingMs,
            String cacheStatus,
            String cacheKey) {}

    private static final String LOG_COLUMNS = """
            request_id, requested_at, repo_full_name, pr_number, created_at,
            request_json, features_json, repo_prior_prs, prior_source, prior_basis,
            merge_probability, model_version, elapsed_ms, processing_ms, cache_status, cache_key
            """;

    private static final RowMapper<LogEntry> LOG_MAPPER = (rs, rowNumber) -> new LogEntry(
            rs.getString("request_id"), instant(rs, "requested_at"),
            rs.getString("repo_full_name"), rs.getObject("pr_number", Long.class),
            instant(rs, "created_at"), rs.getString("request_json"), rs.getString("features_json"),
            rs.getLong("repo_prior_prs"), rs.getString("prior_source"), rs.getString("prior_basis"),
            rs.getDouble("merge_probability"), rs.getString("model_version"),
            rs.getDouble("elapsed_ms"), rs.getDouble("processing_ms"),
            rs.getString("cache_status"), rs.getString("cache_key"));

    private final JdbcTemplate jdbc;
    private final TransactionTemplate transactions;

    public PredictionStore(JdbcTemplate jdbc, PlatformTransactionManager transactionManager) {
        this.jdbc = jdbc;
        this.transactions = new TransactionTemplate(transactionManager);
    }

    /** The row lock covers prior lookup, the caller's prediction, and its save. */
    public <T> T inTransaction(Identity identity, Function<Prior, T> action) {
        Objects.requireNonNull(identity, "identity");
        Objects.requireNonNull(action, "action");
        String repo = normalizeRepository(identity.repoFullName());
        return transactions.execute(status -> {
            lockRepository(repo);
            return action.apply(resolvePrior(repo, identity));
        });
    }

    /** Joins inTransaction; also keeps both writes atomic if called independently. */
    public void save(LogEntry log) {
        Objects.requireNonNull(log, "log");
        String repo = normalizeRepository(log.repoFullName());
        transactions.executeWithoutResult(status -> {
            lockRepository(repo);
            jdbc.update("INSERT INTO prediction_log (" + LOG_COLUMNS + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    log.requestId(), offset(log.requestedAt()), repo, log.prNumber(), offset(log.createdAt()),
                    log.requestJson(), log.featuresJson(), log.repoPriorPrs(), log.priorSource(), log.priorBasis(),
                    log.probability(), log.modelVersion(), log.elapsedMs(), log.processingMs(), log.cacheStatus(), log.cacheKey());
            if (repo != null && log.prNumber() != null) {
                int updated = jdbc.update("""
                        UPDATE observed_prs SET created_at=COALESCE(created_at, ?)
                        WHERE repo_full_name=? AND pr_number=?
                        """, offset(log.createdAt()), repo, log.prNumber());
                if (updated == 0) {
                    jdbc.update("""
                            INSERT INTO observed_prs (repo_full_name, pr_number, created_at, first_seen_at)
                            VALUES (?, ?, ?, ?)
                            """, repo, log.prNumber(), offset(log.createdAt()), offset(log.requestedAt()));
                }
            }
        });
    }

    public Optional<LogEntry> findById(String id) {
        return jdbc.query("SELECT " + LOG_COLUMNS + " FROM prediction_log WHERE request_id=?", LOG_MAPPER, id)
                .stream().findFirst();
    }

    public List<LogEntry> recent(int limit) {
        int boundedLimit = Math.min(100, Math.max(0, limit));
        if (boundedLimit == 0) {
            return List.of();
        }
        return jdbc.query("SELECT " + LOG_COLUMNS + " FROM prediction_log ORDER BY requested_at DESC, request_id DESC LIMIT ?",
                LOG_MAPPER, boundedLimit);
    }

    private Prior resolvePrior(String repo, Identity identity) {
        if (identity.explicitPrior() != null) {
            if (identity.explicitPrior() < 0) {
                throw new IllegalArgumentException("explicitPrior must be nonnegative");
            }
            return new Prior(identity.explicitPrior(), "explicit", "client");
        }
        if (repo == null || identity.prNumber() == null) {
            return new Prior(0, "default", "unknown");
        }
        Long count;
        if (identity.createdAt() == null) {
            count = jdbc.queryForObject("""
                    SELECT COUNT(*) FROM observed_prs WHERE repo_full_name=? AND pr_number<>?
                    """, Long.class, repo, identity.prNumber());
        } else {
            // NULL timestamps and equal/future instants cannot establish precedence.
            count = jdbc.queryForObject("""
                    SELECT COUNT(*) FROM observed_prs
                    WHERE repo_full_name=? AND pr_number<>? AND created_at<?
                    """, Long.class, repo, identity.prNumber(), offset(identity.createdAt()));
        }
        return new Prior(count == null ? 0 : count, "history",
                identity.createdAt() == null ? "observed_requests" : "created_at");
    }

    private void lockRepository(String repo) {
        if (repo == null) {
            return;
        }
        // MERGE handles the first request too, when no lock row exists yet.
        jdbc.update("MERGE INTO repo_locks (repo_full_name) KEY (repo_full_name) VALUES (?)", repo);
        jdbc.queryForObject("SELECT repo_full_name FROM repo_locks WHERE repo_full_name=? FOR UPDATE", String.class, repo);
    }

    private static String normalizeRepository(String raw) {
        if (raw == null || raw.isBlank()) {
            return null;
        }
        return raw.strip().toLowerCase(Locale.ROOT);
    }

    private static OffsetDateTime offset(Instant instant) {
        return instant == null ? null : instant.atOffset(ZoneOffset.UTC);
    }

    private static Instant instant(ResultSet rs, String column) throws SQLException {
        OffsetDateTime value = rs.getObject(column, OffsetDateTime.class);
        return value == null ? null : value.toInstant();
    }
}
