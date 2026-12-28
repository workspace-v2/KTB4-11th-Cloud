package com.stock_spoon.river_be.execution.service;

import com.stock_spoon.river_be.account.entity.Account;
import com.stock_spoon.river_be.account.repository.AccountRepository;
import com.stock_spoon.river_be.execution.repository.ExecutionRepository;
import com.stock_spoon.river_be.holding.repository.HoldingRepository;
import com.stock_spoon.river_be.order.entity.Order;
import com.stock_spoon.river_be.order.repository.OrderRepository;
import com.stock_spoon.river_be.user.entity.User;
import com.stock_spoon.river_be.user.repository.UserRepository;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import static org.assertj.core.api.Assertions.assertThat;

/**
 * Two independently committed transactions invoking the same pinned backend
 * implementation. This does not run the historical V1 and V2 images.
 */
@SpringBootTest(properties = {"kiwoom.stream.enabled=false", "competition.start.enabled=false",
        "competition.completion.enabled=false"})
class MigrationOrderConcurrencyTests {
    @Autowired UserRepository users;
    @Autowired AccountRepository accounts;
    @Autowired OrderRepository orders;
    @Autowired HoldingRepository holdings;
    @Autowired ExecutionRepository executions;
    @Autowired PlatformTransactionManager manager;

    @Test
    void samePendingOrderTwoConcurrentTransactionsExecutesExactlyOnce() throws Exception {
        var tx = new TransactionTemplate(manager);
        var now = Instant.parse("2026-10-01T01:00:00Z");
        var ids = tx.execute(status -> {
            var account = accounts.save(new Account(users.save(new User("동시 체결 검증")), "AI 계좌", 1000000));
            var order = orders.save(Order.pendingLimit(account, "005930", Order.Side.BUY,
                    2, 70000, Order.Source.AI, null, now));
            return new long[]{account.getId(), order.getId()};
        });
        long beforeExecutions = executions.count();
        var barrier = new CyclicBarrier(2);
        Callable<Boolean> execute = () -> {
            var service = new OrderExecutionService(accounts, orders, holdings, executions,
                    Clock.fixed(now, ZoneOffset.UTC));
            return tx.execute(status -> {
                try {
                    barrier.await(10, TimeUnit.SECONDS);
                } catch (Exception e) {
                    throw new IllegalStateException("concurrent start failed", e);
                }
                return service.executeLimit(ids[0], ids[1], 69000);
            });
        };
        try (var executor = Executors.newFixedThreadPool(2)) {
            var first = executor.submit(execute);
            var second = executor.submit(execute);
            assertThat(List.of(first.get(20, TimeUnit.SECONDS), second.get(20, TimeUnit.SECONDS)))
                    .containsExactlyInAnyOrder(true, false);
        }
        tx.executeWithoutResult(status -> {
            var account = accounts.findById(ids[0]).orElseThrow();
            var order = orders.findById(ids[1]).orElseThrow();
            var holding = holdings.findByAccountIdAndStockCode(ids[0], "005930").orElseThrow();
            assertThat(account.getCashBalance()).isEqualTo(862000);
            assertThat(order.getStatus()).isEqualTo(Order.Status.EXECUTED);
            assertThat(holding.getQuantity()).isEqualTo(2);
            assertThat(executions.count() - beforeExecutions).isEqualTo(1);
        });
        System.out.println("CONCURRENT_ORDER: 2 transactions, 1 committed execution, 1 rejected; cash=862000, holding=2");
    }
}
