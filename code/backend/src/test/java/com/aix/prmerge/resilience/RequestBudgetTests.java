package com.aix.prmerge.resilience;

import com.aix.prmerge.api.ApiException;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import org.springframework.transaction.support.TransactionTemplate;
import static org.junit.jupiter.api.Assertions.*;

class RequestBudgetTests {
    @Test void deadlineScopeDoesNotLeakIntoNextRequest() throws Exception {
        try (var ignored = RequestBudget.open(1)) {
            Thread.sleep(15);
            assertEquals(504, assertThrows(ApiException.class, RequestBudget::check).status());
        }
        assertDoesNotThrow(RequestBudget::check);
        assertEquals(500, RequestBudget.remainingMillis(500));
    }

    @Test void nestedScopeCannotExtendOuterBudgetAndClosingRestoresIt() throws Exception {
        try (var outer = RequestBudget.open(500)) {
            try (var inner = RequestBudget.open(1)) {
                Thread.sleep(15);
                assertThrows(ApiException.class, RequestBudget::check);
            }
            assertDoesNotThrow(RequestBudget::check);
            assertTrue(RequestBudget.remainingMillis(1000) <= 500);
        }
    }

    @Test void expiredRequestRollsBackBeforeCommitInsteadOfSavingAfterTimeout() {
        var dataSource = new DriverManagerDataSource("jdbc:h2:mem:" + UUID.randomUUID() + ";DB_CLOSE_DELAY=-1", "sa", "");
        var jdbc = new JdbcTemplate(dataSource);
        jdbc.execute("CREATE TABLE budget_test (n INT)");
        var tx = new TransactionTemplate(new DataSourceTransactionManager(dataSource));
        try (var ignored = RequestBudget.open(30)) {
            var error = assertThrows(ApiException.class, () -> tx.executeWithoutResult(status -> {
                RequestBudget.enforceBeforeCommit();
                jdbc.update("INSERT INTO budget_test VALUES (1)");
                try { Thread.sleep(50); } catch (InterruptedException ex) { Thread.currentThread().interrupt(); }
            }));
            assertEquals(504, error.status());
        }
        assertEquals(0, jdbc.queryForObject("SELECT COUNT(*) FROM budget_test", Integer.class));
    }
}
