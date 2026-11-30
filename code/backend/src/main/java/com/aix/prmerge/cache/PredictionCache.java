package com.aix.prmerge.cache;

public interface PredictionCache {
    record Lookup(String status, Double probability) {
        public static Lookup hit(double probability) { return new Lookup("HIT", probability); }
        public static Lookup miss() { return new Lookup("MISS", null); }
        public static Lookup bypass() { return new Lookup("BYPASS", null); }
    }

    Lookup get(String key);
    void put(String key, double probability);
}
