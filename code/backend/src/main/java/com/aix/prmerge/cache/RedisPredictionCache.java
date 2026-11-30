package com.aix.prmerge.cache;

import java.time.Duration;
import java.util.concurrent.atomic.AtomicLong;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;

@Component
public class RedisPredictionCache implements PredictionCache {
    private static final Logger log = LoggerFactory.getLogger(RedisPredictionCache.class);
    private final StringRedisTemplate redis;
    private final boolean enabled;
    private final Duration ttl;
    private final AtomicLong bypassUntil = new AtomicLong();

    public RedisPredictionCache(StringRedisTemplate redis,
                                @Value("${app.cache.enabled:false}") boolean enabled,
                                @Value("${app.cache.ttl-seconds:60}") long ttlSeconds) {
        if (ttlSeconds < 1) throw new IllegalArgumentException("cache TTL must be positive");
        this.redis = redis;
        this.enabled = enabled;
        this.ttl = Duration.ofSeconds(ttlSeconds);
    }

    @Override
    public Lookup get(String key) {
        if (!enabled || System.nanoTime() < bypassUntil.get()) return Lookup.bypass();
        try {
            String value = redis.opsForValue().get(key);
            if (value == null) return Lookup.miss();
            try {
                double probability = Double.parseDouble(value);
                if (Double.isFinite(probability) && probability >= 0 && probability <= 1) {
                    return Lookup.hit(probability);
                }
            } catch (NumberFormatException ignored) {
                // 손상된 캐시 값은 모델 추론으로 다시 만든다.
            }
            redis.delete(key);
            return Lookup.miss();
        } catch (RuntimeException exc) {
            unavailable(exc);
            return Lookup.bypass();
        }
    }

    @Override
    public void put(String key, double probability) {
        if (!enabled || System.nanoTime() < bypassUntil.get()) return;
        try {
            redis.opsForValue().set(key, Double.toString(probability), ttl);
        } catch (RuntimeException exc) {
            unavailable(exc);
        }
    }

    private void unavailable(RuntimeException exc) {
        // 장애 중 매요청마다 연결 대기하지 않고 짧게 우회한 뒤 다시 시도한다.
        bypassUntil.set(System.nanoTime() + Duration.ofSeconds(2).toNanos());
        log.warn("Redis unavailable; using model inference: {}", exc.getClass().getSimpleName());
    }
}
