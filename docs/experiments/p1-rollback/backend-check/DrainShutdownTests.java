package com.stock_spoon.river_be.drainlab;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.boot.SpringBootConfiguration;
import org.springframework.boot.SpringBootVersion;
import org.springframework.boot.autoconfigure.EnableAutoConfiguration;
import org.springframework.boot.builder.SpringApplicationBuilder;
import org.springframework.context.annotation.Bean;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

import static org.junit.jupiter.api.Assertions.*;

/** Synthetic endpoint, real pinned Spring Boot/Tomcat runtime and Linux process signals. */
public class DrainShutdownTests {
    @TempDir Path temp;

    @Test void tenSecondStopBudgetInterruptsInFlightResponse() throws Exception {
        runCase(10, false);
    }

    @Test void thirtySecondStopBudgetAllowsInFlightResponse() throws Exception {
        runCase(30, true);
    }

    private void runCase(int budget, boolean expectSuccess) throws Exception {
        Path port = temp.resolve("port"), marker = temp.resolve("started"), log = temp.resolve("node.log");
        String classpath = System.getProperty("drain.runtime.classpath");
        assertNotNull(classpath, "Use drain-test.init.gradle");
        Process node = new ProcessBuilder(
                Path.of(System.getProperty("java.home"), "bin", "java").toString(),
                "-Ddrain.marker=" + marker, "-Ddrain.portfile=" + port,
                "-cp", classpath, DrainNode.class.getName())
                .redirectErrorStream(true).redirectOutput(log.toFile()).start();
        try {
            awaitFile(port, node, 60);
            var client = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1)
                    .connectTimeout(Duration.ofSeconds(5)).build();
            var request = HttpRequest.newBuilder(URI.create("http://127.0.0.1:"
                    + Files.readString(port).trim() + "/__drain/slow"))
                    .timeout(Duration.ofSeconds(40)).build();
            var pending = client.sendAsync(request, HttpResponse.BodyHandlers.ofString());
            awaitFile(marker, node, 10);
            long start = System.nanoTime();
            assertTrue(node.toHandle().destroy(), "could not send SIGTERM");
            boolean forced = !node.waitFor(budget, TimeUnit.SECONDS);
            if (forced) {
                node.destroyForcibly();
                assertTrue(node.waitFor(5, TimeUnit.SECONDS));
            }
            boolean delivered;
            String outcome;
            try {
                var response = pending.get(10, TimeUnit.SECONDS);
                delivered = response.statusCode() == 200 && response.body().equals("done");
                outcome = "HTTP " + response.statusCode() + " body=" + response.body();
            } catch (ExecutionException ex) {
                delivered = false;
                outcome = ex.getCause().getClass().getSimpleName();
            }
            String runtimeLog = Files.readString(log);
            System.out.println("DRAIN_RESULT budget=" + budget + " forced=" + forced
                    + " delivered=" + delivered + " outcome=" + outcome
                    + " elapsed_ms=" + TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - start));
            assertTrue(runtimeLog.contains("DRAIN_RUNTIME"), runtimeLog);
            assertTrue(runtimeLog.contains("Commencing graceful shutdown"), runtimeLog);
            assertEquals(expectSuccess, delivered);
            assertEquals(!expectSuccess, forced);
            runtimeLog.lines().filter(line -> line.contains("DRAIN_RUNTIME")).forEach(System.out::println);
        } finally {
            if (node.isAlive()) {
                node.destroyForcibly();
                node.waitFor(5, TimeUnit.SECONDS);
            }
            if (Files.exists(log)) System.out.println(Files.readString(log));
        }
    }

    private static void awaitFile(Path file, Process node, int seconds) throws Exception {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(seconds);
        while (System.nanoTime() < deadline) {
            if (Files.exists(file) && Files.size(file) > 0) return;
            if (!node.isAlive()) fail("child exited: " + node.exitValue());
            Thread.sleep(20);
        }
        fail("timeout awaiting " + file);
    }

    @SpringBootConfiguration
    @EnableAutoConfiguration
    public static class DrainNode {
        public static void main(String[] args) throws Exception {
            var context = new SpringApplicationBuilder(DrainNode.class).run(
                    "--spring.config.name=drain-fixture",
                    "--server.address=127.0.0.1", "--server.port=0",
                    "--spring.datasource.url=jdbc:h2:mem:drain",
                    "--spring.jpa.hibernate.ddl-auto=none",
                    "--spring.main.banner-mode=off");
            System.out.println("DRAIN_RUNTIME Spring Boot " + SpringBootVersion.getVersion());
            Files.writeString(Path.of(System.getProperty("drain.portfile")),
                    context.getEnvironment().getRequiredProperty("local.server.port"));
        }

        @Bean SlowEndpoint slowEndpoint() { return new SlowEndpoint(); }

        @Bean SecurityFilterChain security(HttpSecurity http) throws Exception {
            return http.authorizeHttpRequests(auth -> auth.anyRequest().permitAll()).build();
        }
    }

    @RestController
    public static class SlowEndpoint {
        @GetMapping("/__drain/slow")
        public String slow() throws Exception {
            Files.writeString(Path.of(System.getProperty("drain.marker")), "started");
            Thread.sleep(15000);
            return "done";
        }
    }
}
