package com.aix.prmerge.persistence;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.autoconfigure.EnableAutoConfiguration;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Import;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;

import com.aix.prmerge.persistence.PredictionStore.Identity;
import com.aix.prmerge.persistence.PredictionStore.LogEntry;
import com.aix.prmerge.persistence.PredictionStore.Prior;

@SpringBootTest(classes = PredictionStoreTests.DatabaseConfiguration.class,
        properties = "spring.sql.init.mode=always")
class PredictionStoreTests {

    @Configuration(proxyBeanMethods = false)
    @EnableAutoConfiguration
    @Import(PredictionStore.class)
    static class DatabaseConfiguration {}

    private static final String DATABASE = "jdbc:h2:mem:store-" + UUID.randomUUID()
            + ";DB_CLOSE_DELAY=-1;LOCK_TIMEOUT=15000";

    @DynamicPropertySource
    static void databaseProperties(DynamicPropertyRegistry registry) {
        registry.add("spring.datasource.url", () -> DATABASE);
        registry.add("spring.datasource.username", () -> "sa");
        registry.add("spring.datasource.password", () -> "");
    }

    @Autowired PredictionStore store;
    @Autowired JdbcTemplate jdbc;

    @BeforeEach
    void clearTables() {
        jdbc.update("DELETE FROM prediction_log");
        jdbc.update("DELETE FROM observed_prs");
        jdbc.update("DELETE FROM repo_locks");
    }

    @Test
    void roundTripsRawFeaturesAndNanosecondTimes() {
        Instant requestedAt = Instant.parse("2026-11-29T01:02:03.123456789Z");
        Instant createdAt = Instant.parse("2026-01-01T02:03:04.987654321Z");
        LogEntry entry = new LogEntry("roundtrip", requestedAt, " Org/Repo ", 8L, createdAt,
                "{\"title\":\"설정 수정\"}", "{\"additions\":null}", 5L, "explicit", "client",
                0.9165, "r1-xgb-20260331", 4.2, 8.1, "miss", "cache-key");
        store.inTransaction(new Identity(entry.repoFullName(), 8L, createdAt, 5L), prior -> {
            store.save(entry);
            return null;
        });
        LogEntry actual = store.findById("roundtrip").orElseThrow();
        assertThat(actual.repoFullName()).isEqualTo("org/repo");
        assertThat(actual.requestedAt()).isEqualTo(requestedAt);
        assertThat(actual.createdAt()).isEqualTo(createdAt);
        assertThat(actual.requestJson()).isEqualTo(entry.requestJson());
        assertThat(actual.featuresJson()).isEqualTo(entry.featuresJson());
        assertThat(actual.probability()).isEqualTo(entry.probability());
        assertThat(actual.cacheStatus()).isEqualTo("miss");
        assertThat(actual.processingMs()).isEqualTo(8.1);
        assertThat(store.findById("absent")).isEmpty();
        assertThat(store.recent(10)).containsExactly(actual);
    }

    @Test
    void explicitZeroWinsAndMissingIdentityDefaultsToZero() {
        predict("org/repo", 1L, null, null);
        assertThat(predict("org/repo", 2L, null, 0L)).isEqualTo(new Prior(0, "explicit", "client"));
        assertThat(predict("org/repo", 3L, null, 7L)).isEqualTo(new Prior(7, "explicit", "client"));
        assertThat(predict("org/repo", null, null, null)).isEqualTo(new Prior(0, "default", "unknown"));
        assertThat(predict(" ", 4L, null, null)).isEqualTo(new Prior(0, "default", "unknown"));
    }

    @Test
    void countsDistinctPrsAcrossNormalizedRepositoryNamesAndExcludesCurrentPr() {
        assertThat(predict("Org/Repo", 11L, null, null).value()).isZero();
        assertThat(predict("org/repo", 11L, null, null).value()).isZero();
        assertThat(predict(" ORG/REPO ", 12L, null, null).value()).isOne();
        assertThat(predict("org/repo", 12L, null, null).value()).isOne();
        assertThat(predict("other/repo", 13L, null, null).value()).isZero();
        assertThat(predict("org/repo", 14L, null, null)).isEqualTo(new Prior(2, "history", "observed_requests"));
        assertThat(count("observed_prs")).isEqualTo(4);
        assertThat(count("prediction_log")).isEqualTo(6);
    }

    @Test
    void timeHistoryExcludesUnknownEqualFutureAndSelfAndPreservesFirstKnownTime() {
        Instant earlier = OffsetDateTime.parse("2026-01-01T09:00:00+09:00").toInstant();
        Instant cutoff = Instant.parse("2026-01-02T00:00:00Z");
        predict("org/time", 1L, null, null);
        predict("org/time", 1L, earlier, null);
        predict("org/time", 1L, Instant.parse("2028-01-01T00:00:00Z"), null);
        predict("org/time", 2L, cutoff, null);
        predict("org/time", 3L, Instant.parse("2026-01-03T00:00:00Z"), null);
        predict("org/time", 4L, null, null);
        assertThat(predict("org/time", 9L, cutoff, null)).isEqualTo(new Prior(1, "history", "created_at"));
        assertThat(predict("org/time", 1L, cutoff, null).value()).isZero();
        OffsetDateTime stored = jdbc.queryForObject(
                "SELECT created_at FROM observed_prs WHERE repo_full_name=? AND pr_number=?",
                OffsetDateTime.class, "org/time", 1L);
        assertThat(stored.toInstant()).isEqualTo(earlier);
    }

    @Test
    void databaseFailureRollsBackBothPredictionAndObservation() {
        Identity identity = new Identity("org/rollback", 1L, null, null);
        assertThatThrownBy(() -> store.inTransaction(identity, prior -> {
            LogEntry entry = entry("duplicate-id", identity, prior, Instant.now());
            store.save(entry);
            store.save(entry);
            return null;
        })).isInstanceOf(DataIntegrityViolationException.class);
        assertThat(count("prediction_log")).isZero();
        assertThat(count("observed_prs")).isZero();
        assertThat(predict("org/rollback", 2L, null, null).value()).isZero();
    }

    @Test
    void actionFailureRollsBackBothWrites() {
        Identity identity = new Identity("org/failure", 1L, null, null);
        assertThatThrownBy(() -> store.inTransaction(identity, prior -> {
            store.save(entry(UUID.randomUUID().toString(), identity, prior, Instant.now()));
            throw new IllegalStateException("injected action failure");
        })).isInstanceOf(IllegalStateException.class);
        assertThat(count("prediction_log")).isZero();
        assertThat(count("observed_prs")).isZero();
    }

    @Test
    void concurrentUniquePrsSeeSerializedPriorCounts() throws Exception {
        List<Long> values = concurrentPredictions(List.of(1L, 2L, 3L, 4L, 5L, 6L));
        assertThat(values).containsExactlyInAnyOrder(0L, 1L, 2L, 3L, 4L, 5L);
        assertThat(count("prediction_log")).isEqualTo(6);
        assertThat(count("observed_prs")).isEqualTo(6);
    }

    @Test
    void concurrentDuplicatePrsCreateOneObservationPerIdentity() throws Exception {
        concurrentPredictions(List.of(1L, 1L, 2L, 2L, 3L, 3L));
        assertThat(count("prediction_log")).isEqualTo(6);
        assertThat(count("observed_prs")).isEqualTo(3);
        assertThat(predict("org/concurrent", 4L, null, null).value()).isEqualTo(3);
    }

    @Test
    void unrelatedRepositoriesCanRunTheirActionsConcurrently() throws Exception {
        CountDownLatch entered = new CountDownLatch(2);
        try (ExecutorService pool = Executors.newFixedThreadPool(2)) {
            List<Future<Void>> futures = new ArrayList<>();
            for (String repo : List.of("org/a", "org/b")) {
                futures.add(pool.submit(() -> store.inTransaction(new Identity(repo, 1L, null, null), prior -> {
                    entered.countDown();
                    try {
                        assertThat(entered.await(5, TimeUnit.SECONDS)).isTrue();
                    } catch (InterruptedException ex) {
                        Thread.currentThread().interrupt();
                        throw new IllegalStateException(ex);
                    }
                    return null;
                })));
            }
            for (Future<Void> future : futures) {
                future.get(10, TimeUnit.SECONDS);
            }
        }
    }

    @Test
    void recentIsNewestFirstAndNeverReturnsMoreThanOneHundred() {
        Instant base = Instant.parse("2026-11-29T00:00:00Z");
        Identity identity = new Identity(null, null, null, null);
        store.inTransaction(identity, prior -> {
            for (int i = 0; i < 105; i++) {
                store.save(entry("entry-" + i, identity, prior, base.plusNanos(i)));
            }
            return null;
        });
        assertThat(store.recent(1000)).hasSize(100);
        assertThat(store.recent(2)).extracting(LogEntry::requestId).containsExactly("entry-104", "entry-103");
        assertThat(store.recent(0)).isEmpty();
    }

    @Test
    void standaloneSaveRollsBackLogWhenTheFollowingObservationInsertFails() {
        Identity identity = new Identity("org/observation-failure", 77L, null, null);
        String id = UUID.randomUUID().toString();
        jdbc.execute("ALTER TABLE observed_prs ADD CONSTRAINT store_test_observation_failure CHECK (pr_number <> 77)");
        try {
            assertThatThrownBy(() -> store.save(entry(id, identity,
                    new Prior(0, "history", "observed_requests"), Instant.now())))
                    .isInstanceOf(DataIntegrityViolationException.class);
            assertThat(store.findById(id)).isEmpty();
            assertThat(count("prediction_log")).isZero();
            assertThat(count("observed_prs")).isZero();
        } finally {
            jdbc.execute("ALTER TABLE observed_prs DROP CONSTRAINT store_test_observation_failure");
        }
        assertThat(predict("org/observation-failure", 78L, null, null).value()).isZero();
    }

    @Test
    void failedRetryCannotFillAnExistingObservationsUnknownCreationTime() {
        predict("org/time-failure", 1L, null, null);
        Identity retry = new Identity("org/time-failure", 1L,
                Instant.parse("2026-01-01T00:00:00Z"), null);

        assertThatThrownBy(() -> store.inTransaction(retry, prior -> {
            store.save(entry(UUID.randomUUID().toString(), retry, prior, Instant.now()));
            throw new IllegalStateException("failed after timestamp update");
        })).isInstanceOf(IllegalStateException.class);

        assertThat(count("prediction_log")).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT created_at FROM observed_prs WHERE repo_full_name=? AND pr_number=?",
                OffsetDateTime.class, "org/time-failure", 1L)).isNull();
        assertThat(predict("org/time-failure", 2L, Instant.parse("2026-01-02T00:00:00Z"), null).value()).isZero();
    }

    @Test
    void failingFirstRequestReleasesRepositoryLockWithoutCreatingPhantomPrior() throws Exception {
        CountDownLatch firstSaved = new CountDownLatch(1);
        CountDownLatch secondStarted = new CountDownLatch(1);
        CountDownLatch allowFailure = new CountDownLatch(1);
        String failedId = UUID.randomUUID().toString();
        Identity first = new Identity("org/concurrent-failure", 1L, null, null);

        try (ExecutorService pool = Executors.newFixedThreadPool(2)) {
            Future<?> failed = pool.submit(() -> assertThatThrownBy(() -> store.inTransaction(first, prior -> {
                store.save(entry(failedId, first, prior, Instant.now()));
                firstSaved.countDown();
                try {
                    assertThat(allowFailure.await(5, TimeUnit.SECONDS)).isTrue();
                } catch (InterruptedException ex) {
                    Thread.currentThread().interrupt();
                    throw new IllegalStateException(ex);
                }
                throw new IllegalStateException("injected first request failure");
            })).isInstanceOf(IllegalStateException.class).hasMessage("injected first request failure"));
            try {
                assertThat(firstSaved.await(5, TimeUnit.SECONDS)).isTrue();
                Future<Prior> successful = pool.submit(() -> {
                    secondStarted.countDown();
                    return predict("org/concurrent-failure", 2L, null, null);
                });
                assertThat(secondStarted.await(5, TimeUnit.SECONDS)).isTrue();
                allowFailure.countDown();

                failed.get(10, TimeUnit.SECONDS);
                assertThat(successful.get(10, TimeUnit.SECONDS).value()).isZero();
            } finally {
                allowFailure.countDown();
            }
        }
        assertThat(store.findById(failedId)).isEmpty();
        assertThat(count("prediction_log")).isEqualTo(1);
        assertThat(count("observed_prs")).isEqualTo(1);
        assertThat(predict("org/concurrent-failure", 3L, null, null).value()).isEqualTo(1);
    }

    private Prior predict(String repo, Long number, Instant created, Long explicit) {
        Identity identity = new Identity(repo, number, created, explicit);
        return store.inTransaction(identity, prior -> {
            store.save(entry(UUID.randomUUID().toString(), identity, prior, Instant.now()));
            return prior;
        });
    }

    private List<Long> concurrentPredictions(List<Long> numbers) throws Exception {
        CyclicBarrier ready = new CyclicBarrier(numbers.size());
        try (ExecutorService pool = Executors.newFixedThreadPool(numbers.size())) {
            List<Future<Long>> futures = new ArrayList<>();
            for (Long number : numbers) {
                futures.add(pool.submit(() -> {
                    ready.await(10, TimeUnit.SECONDS);
                    return predict("org/concurrent", number, null, null).value();
                }));
            }
            List<Long> result = new ArrayList<>();
            for (Future<Long> future : futures) {
                result.add(future.get(20, TimeUnit.SECONDS));
            }
            return result;
        }
    }

    private long count(String table) {
        return jdbc.queryForObject("SELECT COUNT(*) FROM " + table, Long.class);
    }

    private static LogEntry entry(String id, Identity identity, Prior prior, Instant requestedAt) {
        return new LogEntry(id, requestedAt, identity.repoFullName(), identity.prNumber(), identity.createdAt(),
                "{\"agent\":\"Claude_Code\"}", "{\"additions\":null}", prior.value(), prior.source(), prior.basis(),
                0.9165, "r1-xgb-20260331", 2.1, 4.2, "miss", "test-key");
    }
}
