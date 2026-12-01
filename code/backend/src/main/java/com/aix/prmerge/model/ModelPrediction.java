package com.aix.prmerge.model;

public record ModelPrediction(double probability, String modelVersion, double inferenceElapsedMs) {
}
