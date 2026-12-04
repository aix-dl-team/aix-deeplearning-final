package com.aix.prmerge.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.nio.file.Path;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicBoolean;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.core.io.ClassPathResource;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import org.springframework.jdbc.datasource.init.ResourceDatabasePopulator;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

import com.aix.prmerge.api.ApiException;
import com.aix.prmerge.persistence.PredictionStore;
import com.aix.prmerge.resilience.RequestBudget;

class IdempotencyCoordinatorTests {
    private final JsonMapper json = JsonMapper.builder().build();
    private Database database;
    private JsonNode raw;

    @BeforeEach
    void setup() {
        database = open("jdbc:h2:mem:idempotency-" + UUID.randomUUID() + ";DB_CLOSE_DELAY=-1;LOCK_TIMEOUT=5000");
        raw = json.readTree("""
                {"agent":"Claude_Code","files":[{}],"extra":{"b":2,"a":[{"y":2,"x":1},null]}}
                """);
    }

    @Test
    void recursivelyReorderedObjectFieldsReplayTheExactCommittedResult() {
        AtomicInteger predictions = new AtomicInteger();
        PredictionOutcome first = database.coordinator().execute("same-key", raw, () -> {
            predictions.incrementAndGet();
            return persist(database, "org/replay", 1L);
        });
        JsonNode reordered = json.readTree("""
                {"extra":{"a":[{"x":1,"y":2},null],"b":2},"files":[{}],"agent":"Claude_Code"}
                """);
        PredictionOutcome replay = database.coordinator().execute("same-key", reordered, () -> {
            predictions.incrementAndGet();
            return persist(database, "org/replay", 1L);
        });

        assertThat(replay).isEqualTo(first);
        assertThat(predictions).hasValue(1);
        assertThat(count("prediction_log")).isEqualTo(1);
        assertThat(count("observed_prs")).isEqualTo(1);
        assertThat(count("idempotency_results")).isEqualTo(1);
    }

    @Test
    void differentJsonWithTheSameKeyConflictsWithoutOverwritingTheResult() {
        PredictionOutcome first = database.coordinator().execute("conflict-key", raw,
                () -> persist(database, "org/conflict", 1L));
        JsonNode different = raw.deepCopy();
        ((tools.jackson.databind.node.ObjectNode) different).put("title", "a different request");
        AtomicInteger unwanted = new AtomicInteger();

        assertThatThrownBy(() -> database.coordinator().execute("conflict-key", different, () -> {
            unwanted.incrementAndGet();
            return persist(database, "org/conflict", 2L);
        })).isInstanceOfSatisfying(ApiException.class, error -> {
            assertThat(error.status()).isEqualTo(409);
            assertThat(error.code()).isEqualTo("idempotency_conflict");
        });

        assertThat(unwanted).hasValue(0);
        assertThat(database.coordinator().execute("conflict-key", raw, () -> {
            throw new AssertionError("a committed result must be replayed");
        })).isEqualTo(first);
        assertThat(count("prediction_log")).isEqualTo(1);
    }

    @Test
    void arrayOrderIsPartOfTheRequestFingerprint() {
        database.coordinator().execute("array-order", raw, () -> persist(database, "org/array", 1L));
        JsonNode changed = json.readTree("""
                {"agent":"Claude_Code","files":[{}],"extra":{"b":2,"a":[null,{"x":1,"y":2}]}}
                """);
        assertThatThrownBy(() -> database.coordinator().execute("array-order", changed, () -> {
            throw new AssertionError("changed array order must conflict");
        })).isInstanceOfSatisfying(ApiException.class, error -> assertThat(error.status()).isEqualTo(409));
    }

    @ParameterizedTest
    @ValueSource(strings = {"", "has space", "comma,key", "line\nbreak", "한글", "emoji😀"})
    void unsafeKeysAreRejectedBeforeTheDatabaseOrPrediction(String key) {
        assertThatThrownBy(() -> database.coordinator().execute(key, raw, () -> {
            throw new AssertionError("an invalid key cannot start prediction");
        })).isInstanceOfSatisfying(ApiException.class, error -> {
            assertThat(error.status()).isEqualTo(400);
            assertThat(error.code()).isEqualTo("bad_request");
        });
        assertThat(count("idempotency_locks")).isZero();
        assertThat(count("idempotency_results")).isZero();
    }

    @Test
    void accepts128AsciiCharactersAndRejects129() {
        database.coordinator().execute("a".repeat(128), raw, () -> persist(database, "org/length", 1L));
        assertThatThrownBy(() -> database.coordinator().execute("a".repeat(129), raw, () -> {
            throw new AssertionError("an overlong key cannot start prediction");
        })).isInstanceOfSatisfying(ApiException.class, error -> assertThat(error.status()).isEqualTo(400));
        assertThat(count("prediction_log")).isEqualTo(1);
    }

    @Test
    void simultaneousDuplicatesRunPredictionOnceAndReturnTheSameId() throws Exception {
        AtomicInteger predictions = new AtomicInteger();
        CyclicBarrier ready = new CyclicBarrier(6);
        List<PredictionOutcome> results = new ArrayList<>();
        try (ExecutorService workers = Executors.newFixedThreadPool(6)) {
            List<Future<PredictionOutcome>> futures = new ArrayList<>();
            for (int i = 0; i < 6; i++) {
                futures.add(workers.submit(() -> {
                    ready.await(5, TimeUnit.SECONDS);
                    return database.coordinator().execute("concurrent-key", raw, () -> {
                        predictions.incrementAndGet();
                        return persist(database, "org/concurrent-idempotency", 1L);
                    });
                }));
            }
            for (Future<PredictionOutcome> future : futures) results.add(future.get(10, TimeUnit.SECONDS));
        }
        assertThat(predictions).hasValue(1);
        assertThat(results).hasSize(6).allMatch(results.getFirst()::equals);
        assertThat(count("prediction_log")).isEqualTo(1);
        assertThat(count("observed_prs")).isEqualTo(1);
        assertThat(count("idempotency_results")).isEqualTo(1);
    }

    @Test
    void failingActionRollsBackLogObservationAndKeySoItCanBeRetried() {
        assertThatThrownBy(() -> database.coordinator().execute("rollback-key", raw, () -> {
            persist(database, "org/rollback-idempotency", 1L);
            throw new IllegalStateException("failed before commit");
        })).isInstanceOf(IllegalStateException.class);
        assertThat(count("prediction_log")).isZero();
        assertThat(count("observed_prs")).isZero();
        assertThat(count("idempotency_results")).isZero();

        PredictionOutcome recovered = database.coordinator().execute("rollback-key", raw,
                () -> persist(database, "org/rollback-idempotency", 1L));
        assertThat(database.store().findById(recovered.requestId()).orElseThrow().repoPriorPrs()).isZero();
        assertThat(count("prediction_log")).isEqualTo(1);
    }

    @Test
    void resultInsertFailureCannotCommitTheEarlierPredictionLog() {
        database.jdbc().execute("ALTER TABLE idempotency_results ADD CONSTRAINT reject_test_key CHECK (idempotency_key <> 'rejected-key')");
        try {
            assertThatThrownBy(() -> database.coordinator().execute("rejected-key", raw,
                    () -> persist(database, "org/result-failure", 1L)))
                    .isInstanceOf(DataIntegrityViolationException.class);
            assertThat(count("prediction_log")).isZero();
            assertThat(count("observed_prs")).isZero();
            assertThat(count("idempotency_results")).isZero();
        } finally {
            database.jdbc().execute("ALTER TABLE idempotency_results DROP CONSTRAINT reject_test_key");
        }
        database.coordinator().execute("rejected-key", raw, () -> persist(database, "org/result-failure", 1L));
        assertThat(count("prediction_log")).isEqualTo(1);
    }

    @Test
    void committedResultSurvivesClosingAndReopeningTheFileDatabase(@TempDir Path directory) {
        String url = "jdbc:h2:file:" + directory.resolve("replay").toAbsolutePath()
                + ";DB_CLOSE_ON_EXIT=FALSE;WRITE_DELAY=0;LOCK_TIMEOUT=5000";
        Database firstProcess = open(url);
        PredictionOutcome original = firstProcess.coordinator().execute("restart-key", raw,
                () -> persist(firstProcess, "org/restart", 1L));

        // DriverManagerDataSource does not pool connections. All connections from
        // the first transaction are closed, and the next instance reopens H2.
        Database restarted = open(url);
        PredictionOutcome replay = restarted.coordinator().execute("restart-key", raw, () -> {
            throw new AssertionError("a committed key must survive reopening H2");
        });
        assertThat(replay).isEqualTo(original);
        assertThat(restarted.jdbc().queryForObject("SELECT count(*) FROM prediction_log", Long.class)).isEqualTo(1);
        assertThat(restarted.jdbc().queryForObject("SELECT count(*) FROM observed_prs", Long.class)).isEqualTo(1);
    }

    @Test
    void expiredWorkCannotCommitAnIdempotencyResultOrPredictionLog() {
        try (RequestBudget.Scope ignored = RequestBudget.open(40)) {
            assertThatThrownBy(() -> database.coordinator().execute("late-work", raw, () -> {
                PredictionOutcome result = persist(database, "org/late-work", 1L);
                pause(70);
                return result;
            })).isInstanceOfSatisfying(ApiException.class, error -> {
                assertThat(error.status()).isEqualTo(504);
                assertThat(error.code()).isEqualTo("request_timeout");
            });
        }
        assertThat(count("prediction_log")).isZero();
        assertThat(count("observed_prs")).isZero();
        assertThat(count("idempotency_results")).isZero();
        database.coordinator().execute("late-work", raw, () -> persist(database, "org/late-work", 1L));
        assertThat(count("prediction_log")).isEqualTo(1);
    }

    @Test
    void deadlineIsCheckedAtCommitAfterOtherSynchronizationWork() {
        AtomicBoolean commitWorkRan = new AtomicBoolean();
        try (RequestBudget.Scope ignored = RequestBudget.open(200)) {
            assertThatThrownBy(() -> database.coordinator().execute("late-commit", raw, () -> {
                PredictionOutcome result = persist(database, "org/late-commit", 1L);
                TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                    @Override public void beforeCommit(boolean readOnly) {
                        commitWorkRan.set(true);
                        pause(250);
                    }
                });
                return result;
            })).isInstanceOfSatisfying(ApiException.class, error -> assertThat(error.status()).isEqualTo(504));
        }
        assertThat(commitWorkRan.get()).isTrue();
        assertThat(count("prediction_log")).isZero();
        assertThat(count("observed_prs")).isZero();
        assertThat(count("idempotency_results")).isZero();
    }

    @Test
    void shortBudgetBoundsAWaitingKeyLockInsteadOfWaitingForTheDatabaseDefault() throws Exception {
        CountDownLatch locked = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        try (ExecutorService workers = Executors.newFixedThreadPool(2)) {
            Future<PredictionOutcome> holder = workers.submit(() -> database.coordinator().execute("held-key", raw, () -> {
                locked.countDown();
                try {
                    assertThat(release.await(3, TimeUnit.SECONDS)).isTrue();
                } catch (InterruptedException exception) {
                    Thread.currentThread().interrupt();
                    throw new IllegalStateException(exception);
                }
                return persist(database, "org/held", 1L);
            }));
            try {
                assertThat(locked.await(2, TimeUnit.SECONDS)).isTrue();
                Future<Long> waiting = workers.submit(() -> {
                    long start = System.nanoTime();
                    try (RequestBudget.Scope ignored = RequestBudget.open(80)) {
                        assertThatThrownBy(() -> database.coordinator().execute("held-key", raw, () -> {
                            throw new AssertionError("the lock holder has not committed yet");
                        })).isInstanceOfSatisfying(ApiException.class, error -> assertThat(error.status()).isEqualTo(504));
                    }
                    return (System.nanoTime() - start) / 1_000_000;
                });
                assertThat(waiting.get(2, TimeUnit.SECONDS)).isLessThan(1500);
            } finally {
                release.countDown();
            }
            assertThat(holder.get(3, TimeUnit.SECONDS)).isNotNull();
        }
        assertThat(count("prediction_log")).isEqualTo(1);
        assertThat(count("idempotency_results")).isEqualTo(1);
    }

    @Test
    void temporaryKeyAndRepositoryLockTimeoutsAreRestoredWithinTheTransaction() {
        try (RequestBudget.Scope ignored = RequestBudget.open(1000)) {
            database.coordinator().execute("restore-timeout", raw, () -> {
                assertThat(database.jdbc().queryForObject("CALL LOCK_TIMEOUT()", Integer.class)).isEqualTo(5000);
                PredictionOutcome result = persist(database, "org/restore-timeout", 1L);
                assertThat(database.jdbc().queryForObject("CALL LOCK_TIMEOUT()", Integer.class)).isEqualTo(5000);
                return result;
            });
        }
    }

    @Test
    void shortBudgetAlsoBoundsRepositoryLockWaitsWithDifferentKeys() throws Exception {
        CountDownLatch locked = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        try (ExecutorService workers = Executors.newFixedThreadPool(2)) {
            Future<PredictionOutcome> holder = workers.submit(() -> database.coordinator().execute("repo-holder", raw, () -> {
                PredictionOutcome result = persist(database, "org/shared-repo", 1L);
                locked.countDown();
                try {
                    assertThat(release.await(3, TimeUnit.SECONDS)).isTrue();
                } catch (InterruptedException exception) {
                    Thread.currentThread().interrupt();
                    throw new IllegalStateException(exception);
                }
                return result;
            }));
            try {
                assertThat(locked.await(2, TimeUnit.SECONDS)).isTrue();
                Future<Long> waiting = workers.submit(() -> {
                    long start = System.nanoTime();
                    try (RequestBudget.Scope ignored = RequestBudget.open(80)) {
                        assertThatThrownBy(() -> database.coordinator().execute("repo-waiter", raw,
                                () -> persist(database, "org/shared-repo", 2L)))
                                .isInstanceOfSatisfying(ApiException.class, error -> assertThat(error.status()).isEqualTo(504));
                    }
                    return (System.nanoTime() - start) / 1_000_000;
                });
                assertThat(waiting.get(2, TimeUnit.SECONDS)).isLessThan(1500);
            } finally {
                release.countDown();
            }
            holder.get(3, TimeUnit.SECONDS);
        }
        assertThat(count("prediction_log")).isEqualTo(1);
        assertThat(count("observed_prs")).isEqualTo(1);
        assertThat(count("idempotency_results")).isEqualTo(1);
        database.coordinator().execute("repo-waiter", raw, () -> persist(database, "org/shared-repo", 2L));
        assertThat(count("prediction_log")).isEqualTo(2);
    }

    private Database open(String url) {
        DriverManagerDataSource source = new DriverManagerDataSource(url, "sa", "");
        new ResourceDatabasePopulator(new ClassPathResource("schema.sql")).execute(source);
        JdbcTemplate jdbc = new JdbcTemplate(source);
        PlatformTransactionManager transactions = new DataSourceTransactionManager(source);
        return new Database(jdbc, new PredictionStore(jdbc, transactions),
                new IdempotencyCoordinator(jdbc, transactions, json));
    }

    private PredictionOutcome persist(Database db, String repository, Long number) {
        return db.store().inTransaction(new PredictionStore.Identity(repository, number, null, null), prior -> {
            PredictionOutcome result = new PredictionOutcome(0.9165, "r1-test", 2.5,
                    UUID.randomUUID().toString(), "MISS", 3.0);
            db.store().save(new PredictionStore.LogEntry(result.requestId(), Instant.now(), repository, number,
                    null, json.writeValueAsString(raw), "{}", prior.value(), prior.source(), prior.basis(),
                    result.mergeProbability(), result.modelVersion(), result.elapsedMs(), result.processingMs(),
                    result.cacheStatus(), "test-key"));
            return result;
        });
    }

    private long count(String table) {
        return database.jdbc().queryForObject("SELECT count(*) FROM " + table, Long.class);
    }

    private static void pause(long milliseconds) {
        try {
            Thread.sleep(milliseconds);
        } catch (InterruptedException exception) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException(exception);
        }
    }

    private record Database(JdbcTemplate jdbc, PredictionStore store, IdempotencyCoordinator coordinator) {}
}
