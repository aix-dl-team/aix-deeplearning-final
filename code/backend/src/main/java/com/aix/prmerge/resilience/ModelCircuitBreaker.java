package com.aix.prmerge.resilience;

import java.time.Duration;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.LongSupplier;

import com.aix.prmerge.api.ApiException;

/** A process-local breaker; one upstream call probes recovery after the open interval. */
public final class ModelCircuitBreaker {
    private enum State { CLOSED, OPEN, HALF_OPEN }

    private final boolean enabled;
    private final int failureThreshold;
    private final long openNanos;
    private final LongSupplier clock;
    private State state = State.CLOSED;
    private int consecutiveFailures;
    private long openedAt;
    private long generation;

    public ModelCircuitBreaker(boolean enabled, int failureThreshold, long openMillis) {
        this(enabled, failureThreshold, openMillis, System::nanoTime);
    }

    ModelCircuitBreaker(boolean enabled, int failureThreshold, long openMillis, LongSupplier clock) {
        if (failureThreshold < 1 || openMillis < 1) {
            throw new IllegalArgumentException("Circuit failure threshold and open interval must be positive");
        }
        this.enabled = enabled;
        this.failureThreshold = failureThreshold;
        this.openNanos = Duration.ofMillis(openMillis).toNanos();
        this.clock = clock;
    }

    public synchronized Permit acquire() {
        if (!enabled) return new Permit(this, generation);
        if (state == State.OPEN && clock.getAsLong() - openedAt >= openNanos) {
            state = State.HALF_OPEN;
            return new Permit(this, generation);
        }
        if (state != State.CLOSED) {
            throw new ApiException(503, "dependency_unavailable", "모델 서버 복구를 기다리고 있습니다. 잠시 후 다시 요청하세요");
        }
        return new Permit(this, generation);
    }

    /** Readiness checks must not consume the single recovery probe. */
    public synchronized boolean canAttempt() {
        return !enabled || state == State.CLOSED
                || (state == State.OPEN && clock.getAsLong() - openedAt >= openNanos);
    }

    private synchronized void complete(long permitGeneration, Outcome outcome) {
        if (!enabled || permitGeneration != generation) return;
        if (state == State.HALF_OPEN) {
            if (outcome == Outcome.SUCCESS) {
                state = State.CLOSED;
                consecutiveFailures = 0;
                generation++;
            } else {
                open();
            }
        } else if (state == State.CLOSED) {
            if (outcome == Outcome.SUCCESS) consecutiveFailures = 0;
            if (outcome == Outcome.FAILURE && ++consecutiveFailures >= failureThreshold) open();
        }
    }

    private void open() {
        state = State.OPEN;
        openedAt = clock.getAsLong();
        generation++;
    }

    private enum Outcome { SUCCESS, FAILURE, IGNORED }

    public static final class Permit implements AutoCloseable {
        private final ModelCircuitBreaker owner;
        private final long generation;
        private final AtomicBoolean completed = new AtomicBoolean();

        private Permit(ModelCircuitBreaker owner, long generation) {
            this.owner = owner;
            this.generation = generation;
        }

        public void success() { complete(Outcome.SUCCESS); }
        public void failure() { complete(Outcome.FAILURE); }

        private void complete(Outcome outcome) {
            if (completed.compareAndSet(false, true)) owner.complete(generation, outcome);
        }

        /** Cancellation or a local request deadline must not strand the half-open probe. */
        @Override
        public void close() { complete(Outcome.IGNORED); }
    }
}
