package com.aix.prmerge.model;

import tools.jackson.databind.JsonNode;

public record PreparedPrediction(String modelVersion, String featureHash,
                                 JsonNode features, double featureElapsedMs) {
    public String cacheKey() {
        return "prmerge:v1:" + modelVersion + ":" + featureHash;
    }
}
