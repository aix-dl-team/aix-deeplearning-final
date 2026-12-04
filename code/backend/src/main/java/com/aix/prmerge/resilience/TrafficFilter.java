package com.aix.prmerge.resilience;

import com.aix.prmerge.api.ApiErrorResponse;
import com.aix.prmerge.api.ApiException;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ReadListener;
import jakarta.servlet.ServletException;
import jakarta.servlet.ServletInputStream;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletRequestWrapper;
import jakarta.servlet.http.HttpServletResponse;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;
import tools.jackson.databind.ObjectMapper;

@Component
@Order(Ordered.HIGHEST_PRECEDENCE + 20)
public class TrafficFilter extends OncePerRequestFilter {
    private final RequestAdmission admission;
    private final ObjectMapper json;
    private final int maxBytes;
    private final long budgetMs;

    public TrafficFilter(RequestAdmission admission, ObjectMapper json,
                         @Value("${app.traffic.max-request-bytes:1048576}") int maxBytes,
                         @Value("${app.traffic.request-budget-ms:8000}") long budgetMs) {
        if (maxBytes < 1 || maxBytes > 16 * 1024 * 1024 || budgetMs < 1 || budgetMs > 120_000)
            throw new IllegalArgumentException("invalid traffic bounds");
        this.admission = admission; this.json = json; this.maxBytes = maxBytes; this.budgetMs = budgetMs;
    }

    @Override protected boolean shouldNotFilter(HttpServletRequest request) {
        String path = request.getRequestURI().substring(request.getContextPath().length());
        return !path.equals("/predict") && !path.equals("/predictions") && !path.startsWith("/predictions/");
    }

    @Override protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response,
                                              FilterChain chain) throws ServletException, IOException {
        try (var permit = admission.acquire(); var ignored = RequestBudget.open(budgetMs)) {
            HttpServletRequest bounded = request;
            if (request.getMethod().equals("POST")) {
                if (request.getContentLengthLong() > maxBytes) throw oversized();
                var bytes = new ByteArrayOutputStream();
                byte[] buffer = new byte[Math.min(maxBytes + 1, 8192)];
                int count;
                try {
                    while ((count = request.getInputStream().read(buffer)) != -1) {
                        RequestBudget.check();
                        if (bytes.size() + count > maxBytes) throw oversized();
                        bytes.write(buffer, 0, count);
                    }
                } catch (IOException ex) {
                    RequestBudget.check();
                    throw new ApiException(400, "bad_request", "요청 본문을 끝까지 읽을 수 없습니다");
                }
                bounded = buffered(request, bytes.toByteArray());
            }
            RequestBudget.check();
            chain.doFilter(bounded, response);
        } catch (ApiException ex) {
            if (response.isCommitted()) throw ex;
            response.setStatus(ex.status());
            if (ex.status() == 429 || ex.status() == 503) response.setHeader("Retry-After", "1");
            response.setContentType("application/json");
            response.setCharacterEncoding("UTF-8");
            response.getOutputStream().write(json.writeValueAsBytes(
                    new ApiErrorResponse(new ApiErrorResponse.ErrorDetail(ex.code(), ex.getMessage()))));
        }
    }

    private static ApiException oversized() {
        return new ApiException(413, "payload_too_large", "요청 본문이 허용 크기를 초과했습니다");
    }

    private static HttpServletRequest buffered(HttpServletRequest original, byte[] body) {
        return new HttpServletRequestWrapper(original) {
            @Override public ServletInputStream getInputStream() {
                var stream = new ByteArrayInputStream(body);
                return new ServletInputStream() {
                    @Override public int read() { return stream.read(); }
                    @Override public int read(byte[] b, int off, int len) { return stream.read(b, off, len); }
                    @Override public boolean isFinished() { return stream.available() == 0; }
                    @Override public boolean isReady() { return true; }
                    @Override public void setReadListener(ReadListener listener) {
                        throw new UnsupportedOperationException("synchronous JSON API");
                    }
                };
            }
        };
    }
}
