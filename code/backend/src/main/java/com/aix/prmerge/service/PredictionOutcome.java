package com.aix.prmerge.service;

public record PredictionOutcome(double mergeProbability, String modelVersion, double elapsedMs,
                                String requestId, String cacheStatus, double processingMs) {
}
