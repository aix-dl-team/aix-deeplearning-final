package com.aix.prmerge.resilience;

import com.aix.prmerge.api.ApiException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.context.event.ContextClosedEvent;
import org.springframework.context.support.GenericApplicationContext;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import tools.jackson.databind.json.JsonMapper;
import static org.junit.jupiter.api.Assertions.*;

class TrafficFilterTests {
    private final JsonMapper json = JsonMapper.builder().build();

    @Test void concurrencyHasNoUnboundedWaitingQueueAndPermitIsReturned() throws Exception {
        var gate = new RequestAdmission(1);
        var held = gate.acquire();
        try (var pool = Executors.newFixedThreadPool(8)) {
            var start = new CountDownLatch(1);
            var tasks = java.util.stream.IntStream.range(0, 16).mapToObj(i -> pool.submit(() -> {
                start.await();
                return assertThrows(ApiException.class, gate::acquire).status();
            })).toList();
            start.countDown();
            for (var task : tasks) assertEquals(429, task.get(2, TimeUnit.SECONDS));
        }
        held.close(); held.close();
        assertEquals(0, gate.active());
        try (var next = gate.acquire()) { assertEquals(1, gate.active()); }
    }

    @Test void drainingRejectsNewWorkButExistingPermitCanFinish() {
        var gate = new RequestAdmission(1);
        var held = gate.acquire();
        gate.onApplicationEvent(new ContextClosedEvent(new GenericApplicationContext()));
        assertFalse(gate.accepting());
        assertEquals(503, assertThrows(ApiException.class, gate::acquire).status());
        held.close();
        assertEquals(0, gate.active());
    }

    @Test void oversizedBodyWithoutContentLengthIsRejectedAndReleasesAdmission() throws Exception {
        var gate = new RequestAdmission(1);
        var filter = new TrafficFilter(gate, json, 10, 1000);
        var request = new MockHttpServletRequest("POST", "/predict") {
            @Override public long getContentLengthLong() { return -1; }
        };
        request.setContent(new byte[11]);
        var response = new MockHttpServletResponse();
        filter.doFilter(request, response, (r, s) -> fail("oversized body reached MVC"));
        assertEquals(413, response.getStatus());
        assertEquals("payload_too_large", json.readTree(response.getContentAsString()).path("error").path("code").stringValue());
        assertEquals(0, gate.active());
    }

    @Test void rejectedOverflowDoesNotReadRequestBodyAndHasRetryAfter() throws Exception {
        var gate = new RequestAdmission(1);
        var filter = new TrafficFilter(gate, json, 10, 1000);
        var request = new MockHttpServletRequest("POST", "/predict") {
            @Override public jakarta.servlet.ServletInputStream getInputStream() { fail("body read despite full admission"); return null; }
        };
        try (var held = gate.acquire()) {
            var response = new MockHttpServletResponse();
            filter.doFilter(request, response, (r, s) -> fail("overflow reached MVC"));
            assertEquals(429, response.getStatus());
            assertEquals("1", response.getHeader("Retry-After"));
        }
    }

    @Test void handlerFailureReleasesSlotAndThreadLocalBudget() throws Exception {
        var gate = new RequestAdmission(1);
        var filter = new TrafficFilter(gate, json, 10, 1000);
        var request = new MockHttpServletRequest("POST", "/predict");
        request.setContent("{}".getBytes());
        filter.doFilter(request, new MockHttpServletResponse(), (r, s) -> {
            throw new ApiException(504, "request_timeout", "timeout");
        });
        assertEquals(0, gate.active());
        assertEquals(10_000, RequestBudget.remainingMillis(10_000));
    }
}
