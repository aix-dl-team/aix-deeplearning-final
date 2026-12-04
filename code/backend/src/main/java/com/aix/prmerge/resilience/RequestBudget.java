package com.aix.prmerge.resilience;

import com.aix.prmerge.api.ApiException;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

/** A synchronous request budget; never returns a timeout while detached work commits later. */
public final class RequestBudget {
    private static final ThreadLocal<Long> DEADLINE = new ThreadLocal<>();
    private RequestBudget() {}

    public static Scope open(long milliseconds) {
        if (milliseconds < 1 || milliseconds > 120_000) throw new IllegalArgumentException("invalid request budget");
        Long previous = DEADLINE.get();
        long deadline = System.nanoTime() + milliseconds * 1_000_000;
        DEADLINE.set(previous == null ? deadline : Math.min(previous, deadline));
        return new Scope(previous);
    }

    public static void check() {
        Long deadline = DEADLINE.get();
        if (deadline != null && deadline - System.nanoTime() <= 0) throw timeout();
    }

    public static long remainingMillis(long ceiling) {
        if (ceiling < 1) throw new IllegalArgumentException("timeout must be positive");
        Long deadline = DEADLINE.get();
        if (deadline == null) return ceiling;
        long remaining = deadline - System.nanoTime();
        if (remaining <= 0) throw timeout();
        return Math.min(ceiling, Math.max(1, (remaining + 999_999) / 1_000_000));
    }

    public static void enforceBeforeCommit() {
        check();
        if (DEADLINE.get() != null && TransactionSynchronizationManager.isSynchronizationActive()) {
            TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                @Override public void beforeCommit(boolean readOnly) { check(); }
            });
        }
    }

    private static ApiException timeout() {
        return new ApiException(504, "request_timeout", "요청 처리 시간이 초과되었습니다. 같은 요청 키로 다시 확인하세요");
    }

    public static final class Scope implements AutoCloseable {
        private final Long previous;
        private Scope(Long previous) { this.previous = previous; }
        @Override public void close() {
            if (previous == null) DEADLINE.remove(); else DEADLINE.set(previous);
        }
    }
}
