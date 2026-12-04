package com.aix.prmerge.resilience;

import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;

import com.aix.prmerge.api.ApiException;
import org.junit.jupiter.api.Test;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

class ModelCircuitBreakerTests {
    private final AtomicLong clock = new AtomicLong();
    private final ModelCircuitBreaker circuit = new ModelCircuitBreaker(true, 3, 2000, clock::get);

    @Test
    void threeConsecutiveFailuresOpenAndSuccessfulCallsResetTheStreak() {
        fail(2);
        circuit.acquire().success();
        fail(2);
        circuit.acquire().failure();
        assertOpen();
    }

    @Test
    void onlyOneConcurrentProbeIsAdmittedAndSuccessClosesTheCircuit() throws Exception {
        fail(3);
        clock.set(2_000_000_000L);
        try (var pool = Executors.newFixedThreadPool(8)) {
            List<Callable<ModelCircuitBreaker.Permit>> attempts = new ArrayList<>();
            for (int index = 0; index < 12; index++) {
                attempts.add(() -> {
                    try { return circuit.acquire(); }
                    catch (ApiException open) {
                        assertThat(open.code()).isEqualTo("dependency_unavailable");
                        return null;
                    }
                });
            }
            List<ModelCircuitBreaker.Permit> admitted = new ArrayList<>();
            for (var result : pool.invokeAll(attempts)) {
                if (result.get() != null) admitted.add(result.get());
            }
            assertThat(admitted).hasSize(1);
            admitted.getFirst().success();
        }
        circuit.acquire().success();
    }

    @Test
    void failedOrAbandonedProbeReopensForTheFullCooldown() {
        fail(3);
        clock.set(2_000_000_000L);
        circuit.acquire().failure();
        clock.set(3_999_999_999L);
        assertOpen();
        clock.set(4_000_000_000L);
        circuit.acquire().close();
        assertOpen();
        clock.set(6_000_000_000L);
        circuit.acquire().success();
        circuit.acquire().success();
    }

    @Test
    void readinessDoesNotChangeStateOrConsumeTheRecoveryProbe() {
        assertThat(circuit.canAttempt()).isTrue();
        fail(3);
        assertThat(circuit.canAttempt()).isFalse();
        clock.set(2_000_000_000L);
        assertThat(circuit.canAttempt()).isTrue();
        assertThat(circuit.canAttempt()).isTrue();
        var probe = circuit.acquire();
        assertThat(circuit.canAttempt()).isFalse();
        probe.success();
        assertThat(circuit.canAttempt()).isTrue();
    }

    @Test
    void anOldInflightSuccessCannotCloseANewerOpenCircuit() {
        var old = circuit.acquire();
        fail(3);
        old.success();
        assertOpen();
    }

    @Test
    void staleFailuresCannotReopenTheCircuitAfterAHealthyProbe() {
        var old = circuit.acquire();
        fail(3);
        clock.set(2_000_000_000L);
        circuit.acquire().success();
        old.failure();
        fail(2);
        circuit.acquire().success();
    }

    @Test
    void cancelledClosedCallsDoNotCountAndPermitsCompleteOnlyOnce() {
        var cancelled = circuit.acquire();
        cancelled.close();
        cancelled.failure();
        var failed = circuit.acquire();
        failed.failure();
        failed.failure();
        fail(1);
        circuit.acquire().success();
    }

    @Test
    void disabledCircuitNeverRejectsRepeatedFailures() {
        var disabled = new ModelCircuitBreaker(false, 1, 1, clock::get);
        for (int index = 0; index < 10; index++) disabled.acquire().failure();
        disabled.acquire().success();
    }

    @Test
    void invalidConfigurationFailsBeforeAcceptingTraffic() {
        assertThatThrownBy(() -> new ModelCircuitBreaker(true, 0, 2)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new ModelCircuitBreaker(true, 1, 0)).isInstanceOf(IllegalArgumentException.class);
    }

    private void fail(int count) {
        for (int index = 0; index < count; index++) circuit.acquire().failure();
    }

    private void assertOpen() {
        assertThatThrownBy(circuit::acquire).isInstanceOfSatisfying(ApiException.class, error -> {
            assertThat(error.status()).isEqualTo(503);
            assertThat(error.code()).isEqualTo("dependency_unavailable");
        });
    }
}
