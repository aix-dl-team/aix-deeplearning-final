package com.aix.prmerge.api;

/** 명세에 정의한 HTTP 상태와 오류 코드를 함께 전달한다. */
public class ApiException extends RuntimeException {
    private final int status;
    private final String code;

    public ApiException(int status, String code, String message) {
        super(message);
        this.status = status;
        this.code = code;
    }

    public int status() {
        return status;
    }

    public String code() {
        return code;
    }
}
