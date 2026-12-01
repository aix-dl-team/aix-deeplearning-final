package com.aix.prmerge.cache;

import java.time.Duration;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.ValueOperations;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;

class RedisPredictionCacheTests {
    StringRedisTemplate redis;
    ValueOperations<String, String> values;

    @BeforeEach
    @SuppressWarnings("unchecked")
    void setup() {
        redis = mock(StringRedisTemplate.class);
        values = mock(ValueOperations.class);
        when(redis.opsForValue()).thenReturn(values);
    }

    @Test
    void disabledCacheDoesNotConnect() {
        RedisPredictionCache cache = new RedisPredictionCache(redis, false, 60);
        assertThat(cache.get("key").status()).isEqualTo("BYPASS");
        cache.put("key", 0.9);
        verify(redis, never()).opsForValue();
    }

    @Test
    void hitAndMissAndTtl() {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        when(values.get("hit")).thenReturn("0.9165");
        assertThat(cache.get("hit").probability()).isEqualTo(0.9165);
        assertThat(cache.get("miss").status()).isEqualTo("MISS");
        cache.put("miss", 0.7);
        verify(values).set("miss", "0.7", Duration.ofSeconds(60));
    }

    @Test
    void corruptedCacheIsDeletedAndRecomputed() {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        when(values.get("bad")).thenReturn("NaN");
        assertThat(cache.get("bad").status()).isEqualTo("MISS");
        verify(redis).delete("bad");
    }

    @Test
    void failedRedisBypassesAndDoesNotWaitAgainImmediately() {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        when(values.get("key")).thenThrow(new IllegalStateException("redis down"));
        assertThat(cache.get("key").status()).isEqualTo("BYPASS");
        assertThat(cache.get("key").status()).isEqualTo("BYPASS");
        cache.put("key", 0.9);
        verify(values, times(1)).get("key");
        verify(values, never()).set(anyString(), anyString(), any(Duration.class));
    }
}
