package com.emulator.controller;

import org.springframework.core.io.FileSystemResource;
import org.springframework.core.io.Resource;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.io.IOException;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

@RestController
@RequestMapping("/api/v1/logs")
public class LogsController {

    /** Newest-first cap on files returned, so rotated logs can't grow the archive unbounded. */
    private static final int MAX_FILES = 40;

    /**
     * Where the emulator's logs live.
     *
     * The start scripts `cd` into the emulator directory before launching the
     * JVM (start.ps1: D:\emulator, start.sh: /data/emulator), so the process
     * working directory is the primary location: emulator.log,
     * emulator_err.log, rotated emulator_*.log and the JVM gc_*.log files.
     * Previously this was hard-coded to C:\emulator / /opt/emulator, which is
     * not where the emulator is deployed, so downloads came back empty.
     *
     * Also scanned, for emulator*.log only: the parent of the working
     * directory (start.sh writes /data/emulator.log), the legacy fixed paths,
     * and EMULATOR_LOG_DIR if set.
     */
    private static List<Path> primaryDirs() {
        List<Path> dirs = new ArrayList<>();
        String env = System.getenv("EMULATOR_LOG_DIR");
        if (env != null && !env.isBlank()) dirs.add(Paths.get(env));
        dirs.add(Paths.get(System.getProperty("user.dir", ".")));
        return dirs;
    }

    private static List<Path> secondaryDirs() {
        List<Path> dirs = new ArrayList<>();
        Path cwd = Paths.get(System.getProperty("user.dir", ".")).toAbsolutePath();
        if (cwd.getParent() != null) dirs.add(cwd.getParent());
        boolean win = System.getProperty("os.name", "").toLowerCase().contains("win");
        dirs.add(Paths.get(win ? "C:\\emulator" : "/opt/emulator"));
        return dirs;
    }

    private static boolean isLogName(String name) {
        // emulator.log, emulator_err.log, emulator_20261214_103150.log,
        // gc_2026-12-14_10-31-50.log, gc_....log.0 (JVM rotation)
        return name.contains(".log");
    }

    private static void collect(Path dir, boolean emulatorOnly, Map<String, Path> out) {
        if (!Files.isDirectory(dir)) return;
        try (DirectoryStream<Path> stream = Files.newDirectoryStream(dir)) {
            for (Path entry : stream) {
                String name = entry.getFileName().toString();
                if (!Files.isRegularFile(entry) || !isLogName(name)) continue;
                if (emulatorOnly && !name.startsWith("emulator")) continue;
                out.putIfAbsent(name, entry);   // first location wins on name clash
            }
        } catch (IOException ignored) {
            // unreadable dir: skip
        }
    }

    /**
     * GET /api/v1/logs/download
     *
     * Collects the emulator's log files (see primaryDirs/secondaryDirs),
     * newest first, up to MAX_FILES, into a tar.gz and returns it.
     * 204 when there are none.
     */
    @GetMapping("/download")
    public ResponseEntity<Resource> downloadLogs() throws IOException {
        Map<String, Path> found = new LinkedHashMap<>();
        for (Path d : primaryDirs()) collect(d, false, found);
        for (Path d : secondaryDirs()) collect(d, true, found);

        if (found.isEmpty()) {
            return ResponseEntity.noContent().build();
        }

        List<Path> files = new ArrayList<>(found.values());
        files.sort(Comparator.comparingLong((Path p) -> {
            try { return Files.getLastModifiedTime(p).toMillis(); } catch (IOException e) { return 0L; }
        }).reversed());
        if (files.size() > MAX_FILES) files = files.subList(0, MAX_FILES);

        // Stage copies in one directory so tar gets a single -C root even when
        // the files come from several directories.
        Path staging = Files.createTempDirectory("emulator-logs-");
        Path tempTar = Files.createTempFile("emulator-logs-", ".tar.gz");
        List<String> names = new ArrayList<>();
        try {
            for (Path f : files) {
                String name = f.getFileName().toString();
                try {
                    Files.copy(f, staging.resolve(name), StandardCopyOption.REPLACE_EXISTING);
                    names.add(name);
                } catch (IOException ignored) {
                    // locked / vanished: skip that file, keep the rest
                }
            }
            if (names.isEmpty()) {
                return ResponseEntity.noContent().build();
            }

            List<String> cmd = new ArrayList<>();
            cmd.add("tar");
            cmd.add("-czf");
            cmd.add(tempTar.toAbsolutePath().toString());
            cmd.add("-C");
            cmd.add(staging.toAbsolutePath().toString());
            cmd.addAll(names);

            ProcessBuilder pb = new ProcessBuilder(cmd);
            pb.redirectErrorStream(true);
            Process proc = pb.start();
            int exitCode = proc.waitFor();
            if (exitCode != 0) {
                String output = new String(proc.getInputStream().readAllBytes());
                throw new IOException("tar failed (exit " + exitCode + "): " + output);
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IOException("tar interrupted", e);
        } finally {
            for (String n : names) {
                try { Files.deleteIfExists(staging.resolve(n)); } catch (IOException ignored) {}
            }
            try { Files.deleteIfExists(staging); } catch (IOException ignored) {}
        }

        FileSystemResource resource = new FileSystemResource(tempTar.toFile());
        return ResponseEntity.ok()
                .header(HttpHeaders.CONTENT_DISPOSITION,
                        "attachment; filename=emulator-logs.tar.gz")
                .contentType(MediaType.APPLICATION_OCTET_STREAM)
                .contentLength(Files.size(tempTar))
                .body(resource);
    }
}
