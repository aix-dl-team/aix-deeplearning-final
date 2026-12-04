package com.aix.prmerge.cache;

import java.time.Duration;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.data.redis.RedisConnectionFailureException;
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

    @ParameterizedTest
    @ValueSource(strings = {"NaN", "Infinity", "-Infinity", "-0.01", "1.01", "not-a-number", ""})
    void corruptedCacheIsDeletedAndRecomputed(String corruptValue) {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        when(values.get("bad")).thenReturn(corruptValue);
        assertThat(cache.get("bad")).isEqualTo(PredictionCache.Lookup.miss());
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

    @Test
    void failureDeletingCorruptValueBypassesInsteadOfReturningThatValue() {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        when(values.get("bad")).thenReturn("not-a-probability");
        when(redis.delete("bad")).thenThrow(new RedisConnectionFailureException("delete failed"));

        assertThat(cache.get("bad")).isEqualTo(PredictionCache.Lookup.bypass());
        assertThat(cache.get("bad")).isEqualTo(PredictionCache.Lookup.bypass());
        cache.put("bad", 0.7);
        verify(values, times(1)).get("bad");
        verify(values, never()).set(anyString(), anyString(), any(Duration.class));
    }

    @Test
    void writeFailureDoesNotEscapeAndStartsTheBypassWindow() {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        doThrow(new RedisConnectionFailureException("write failed"))
                .when(values).set("key", "0.7", Duration.ofSeconds(60));

        assertThatCode(() -> cache.put("key", 0.7)).doesNotThrowAnyException();
        assertThat(cache.get("key")).isEqualTo(PredictionCache.Lookup.bypass());
        cache.put("key", 0.7);
        verify(values, times(1)).set("key", "0.7", Duration.ofSeconds(60));
        verify(values, never()).get(anyString());
    }

    @ParameterizedTest
    @ValueSource(doubles = {0.0, 1.0})
    void probabilityBoundsRemainValidCacheHits(double probability) {
        RedisPredictionCache cache = new RedisPredictionCache(redis, true, 60);
        when(values.get("bound")).thenReturn(Double.toString(probability));
        assertThat(cache.get("bound")).isEqualTo(PredictionCache.Lookup.hit(probability));
        verify(redis, never()).delete(anyString());
    }

    @ParameterizedTest
    @ValueSource(longs = {0, -1})
    void invalidTtlFailsBeforeAccessingRedis(long ttl) {
        assertThatThrownBy(() -> new RedisPredictionCache(redis, true, ttl))
                .isInstanceOf(IllegalArgumentException.class);
        verify(redis, never()).opsForValue();
    }
}
