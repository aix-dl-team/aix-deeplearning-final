package com.aix.prmerge.api;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.ResponseEntity;
import org.springframework.http.converter.HttpMessageNotReadableException;
import org.springframework.web.HttpMediaTypeNotSupportedException;
import org.springframework.web.HttpRequestMethodNotSupportedException;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.method.annotation.MethodArgumentTypeMismatchException;
import org.springframework.web.servlet.resource.NoResourceFoundException;

@RestControllerAdvice
public class ApiExceptionHandler {
    private static final Logger log = LoggerFactory.getLogger(ApiExceptionHandler.class);

    @ExceptionHandler(ApiException.class)
    public ResponseEntity<ApiErrorResponse> apiError(ApiException exception) {
        return error(exception.status(), exception.code(), exception.getMessage());
    }

    @ExceptionHandler({HttpMessageNotReadableException.class, HttpMediaTypeNotSupportedException.class})
    public ResponseEntity<ApiErrorResponse> invalidJson(Exception exception) {
        return error(400, "bad_request", "Content-Type과 JSON 본문 형식을 확인하세요");
    }

    @ExceptionHandler(MethodArgumentTypeMismatchException.class)
    public ResponseEntity<ApiErrorResponse> invalidParameter(MethodArgumentTypeMismatchException exception) {
        return error(400, "bad_request", "요청 경로 또는 매개변수 형식을 확인하세요: " + exception.getName());
    }

    @ExceptionHandler(NoResourceFoundException.class)
    public ResponseEntity<ApiErrorResponse> missingResource(NoResourceFoundException exception) {
        return error(404, "not_found", "요청한 경로를 찾을 수 없습니다");
    }

    @ExceptionHandler(HttpRequestMethodNotSupportedException.class)
    public ResponseEntity<ApiErrorResponse> unsupportedMethod(HttpRequestMethodNotSupportedException exception) {
        return error(405, "method_not_allowed", "이 경로에서 지원하지 않는 HTTP 메서드입니다");
    }

    @ExceptionHandler(Exception.class)
    public ResponseEntity<ApiErrorResponse> unexpectedError(Exception exception) {
        log.error("Prediction request failed", exception);
        return error(500, "model_error", "예측 또는 결과 저장 중 오류가 발생했습니다");
    }

    private static ResponseEntity<ApiErrorResponse> error(int status, String code, String message) {
        return ResponseEntity.status(status)
                .body(new ApiErrorResponse(new ApiErrorResponse.ErrorDetail(code, message)));
    }
}
