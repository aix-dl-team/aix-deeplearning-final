package com.aix.prmerge.resilience;

import com.aix.prmerge.api.ApiException;
import java.util.concurrent.atomic.AtomicBoolean;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.ApplicationListener;
import org.springframework.context.event.ContextClosedEvent;
import org.springframework.stereotype.Component;

/** No application waiting queue: excess work is rejected before reading a JSON body. */
@Component
public class RequestAdmission implements ApplicationListener<ContextClosedEvent> {
    private final int capacity;
    private int active;
    private volatile boolean closing;

    public RequestAdmission(@Value("${app.traffic.max-in-flight:8}") int capacity) {
        if (capacity < 1 || capacity > 256) throw new IllegalArgumentException("invalid admission capacity");
        this.capacity = capacity;
    }

    public synchronized Permit acquire() {
        if (closing) throw new ApiException(503, "shutting_down", "서버가 종료 중입니다. 잠시 후 다시 요청하세요");
        if (active >= capacity) throw new ApiException(429, "too_many_requests", "처리 중인 요청이 많습니다. 잠시 후 다시 요청하세요");
        active++;
        return new Permit();
    }

    public boolean accepting() { return !closing; }
    public synchronized int active() { return active; }
    @Override public void onApplicationEvent(ContextClosedEvent event) { closing = true; }

    public final class Permit implements AutoCloseable {
        private final AtomicBoolean returned = new AtomicBoolean();
        @Override public void close() {
            if (returned.compareAndSet(false, true)) {
                synchronized (RequestAdmission.this) { active--; }
            }
        }
    }
}
