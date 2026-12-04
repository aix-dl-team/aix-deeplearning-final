package com.aix.prmerge.health;

import com.aix.prmerge.resilience.RequestAdmission;
import com.aix.prmerge.model.InferenceClient;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Map;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.ConnectionCallback;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

/** Liveness is /health; readiness checks dependencies with bounded waits, without doing inference. */
@RestController
public class ReadinessController {
    private final RequestAdmission admission;
    private final JdbcTemplate jdbc;
    private final InferenceClient model;
    private final HttpClient client = HttpClient.newBuilder().connectTimeout(Duration.ofMillis(200)).build();
    private final URI modelHealth;
    private final Semaphore probe = new Semaphore(1);

    public ReadinessController(RequestAdmission admission, JdbcTemplate jdbc, InferenceClient model,
                               @Value("${app.model.base-url}") String baseUrl) {
        this.admission = admission; this.jdbc = jdbc; this.model = model;
        this.modelHealth = URI.create(baseUrl.replaceAll("/+$", "") + "/health");
    }

    @GetMapping("/ready")
    public ResponseEntity<Map<String, String>> ready() {
        if (!admission.accepting() || !model.canAttempt() || !probe.tryAcquire()) return unavailable();
        try {
            var request = HttpRequest.newBuilder(modelHealth).timeout(Duration.ofMillis(250)).GET().build();
            var pending = client.sendAsync(request, HttpResponse.BodyHandlers.discarding());
            try {
                if (pending.get(250, TimeUnit.MILLISECONDS).statusCode() != 200) return unavailable();
            } finally { pending.cancel(true); }
            Boolean valid = jdbc.execute((ConnectionCallback<Boolean>) connection -> connection.isValid(1));
            return Boolean.TRUE.equals(valid) && admission.accepting()
                    ? ResponseEntity.ok(Map.of("status", "READY")) : unavailable();
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            return unavailable();
        } catch (Exception ex) {
            return unavailable();
        } finally { probe.release(); }
    }

    private static ResponseEntity<Map<String, String>> unavailable() {
        return ResponseEntity.status(503).header("Retry-After", "1").body(Map.of("status", "NOT_READY"));
    }
}
