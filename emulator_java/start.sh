#!/bin/bash
# Java Emulator startup script for Linux
#
# Usage:
#   bash start.sh           # Auto-calculate heap (RAM - 2GB) — for targets
#   bash start.sh 512       # Use 512 MB heap — for loadgens
#   bash start.sh 0         # No -Xmx flag (JVM default) — fallback

EMULATOR_DIR="/data/emulator"
LOG_FILE="/data/emulator.log"

cd "$EMULATOR_DIR" || { echo "ERROR: $EMULATOR_DIR not found"; exit 1; }

# Create required directories
mkdir -p /data/output /data/stats 2>/dev/null || true
mkdir -p "$EMULATOR_DIR/output" "$EMULATOR_DIR/stats" 2>/dev/null || true

# Firewall - open port 8080 (needs sudo)
if command -v firewall-cmd &>/dev/null; then
    sudo firewall-cmd --add-port=8080/tcp --permanent 2>/dev/null
    sudo firewall-cmd --reload 2>/dev/null
elif command -v ufw &>/dev/null; then
    sudo ufw allow 8080/tcp 2>/dev/null
fi

# Kill existing process on port 8080
fuser -k 8080/tcp 2>/dev/null || true
sleep 1

# Find Java (prefer 17+)
JAVA_CMD="java"
if [ -d "$EMULATOR_DIR/jre" ]; then
    JAVA_CMD="$EMULATOR_DIR/jre/bin/java"
elif ! command -v java &>/dev/null; then
    echo "ERROR: Java not found. Install OpenJDK 17: dnf install -y java-17-openjdk-headless"
    exit 1
fi

# Verify Java version
JAVA_VERSION=$($JAVA_CMD -version 2>&1 | head -1)
echo "Using Java: $JAVA_CMD ($JAVA_VERSION)"

# Determine heap size
HEAP_ARG=""
if [ -n "$1" ]; then
    # Explicit heap from argument
    if [ "$1" -gt 0 ] 2>/dev/null; then
        HEAP_ARG="-Xmx${1}m"
        echo "Heap: ${1} MB (from argument)"
    else
        echo "Heap: JVM default (argument=$1)"
    fi
else
    # Auto-calculate: total RAM minus 2 GB for OS, minimum 1 GB
    TOTAL_RAM_MB=$(awk '/MemTotal/ {printf "%d", $2/1024}' /proc/meminfo)
    RESERVE_MB=2048
    HEAP_MB=$((TOTAL_RAM_MB - RESERVE_MB))
    if [ "$HEAP_MB" -lt 1024 ]; then
        HEAP_MB=1024
    fi
    HEAP_ARG="-Xmx${HEAP_MB}m"
    echo "System RAM: ${TOTAL_RAM_MB} MB, JVM heap: ${HEAP_MB} MB (reserving ${RESERVE_MB} MB for OS)"
fi

# Keep the previous start's log (">" below truncates it); newest 10 kept.
LOG_DIR=$(dirname "$LOG_FILE")
if [ -s "$LOG_FILE" ]; then
    TS=$(date -r "$LOG_FILE" +%Y%m%d_%H%M%S 2>/dev/null || date +%Y%m%d_%H%M%S)
    mv -f "$LOG_FILE" "$LOG_DIR/emulator_prev_${TS}.log" 2>/dev/null || true
fi
ls -1t "$LOG_DIR"/emulator_prev_*.log 2>/dev/null | tail -n +11 | xargs -r rm -f
ls -1t "$EMULATOR_DIR"/gc_*.log* 2>/dev/null | tail -n +31 | xargs -r rm -f

# JVM diagnostics: GC + safepoint log per start (%t = start time), and a heap
# dump on OOM only if the disk can hold a heap-sized dump + 5 GB.
JVM_DIAG="-Xlog:gc*,safepoint:file=$EMULATOR_DIR/gc_%t.log:time,uptime,level,tags:filecount=5,filesize=20m"
FREE_MB=$(df -Pm "$EMULATOR_DIR" 2>/dev/null | awk 'NR==2 {print $4}')
NEED_MB=$(( ${HEAP_MB:-${1:-4096}} + 5120 ))
if [ -n "$FREE_MB" ] && [ "$FREE_MB" -gt "$NEED_MB" ] 2>/dev/null; then
    mkdir -p "$EMULATOR_DIR/dumps"
    JVM_DIAG="$JVM_DIAG -XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=$EMULATOR_DIR/dumps"
    echo "JVM diagnostics: GC log + heap dump on OOM (free ${FREE_MB} MB)"
else
    echo "JVM diagnostics: GC log only (free ${FREE_MB:-?} MB, need ${NEED_MB} MB for a dump)"
fi

# Start the emulator
echo "Starting Java emulator (log: $LOG_FILE)..."
nohup $JAVA_CMD $HEAP_ARG $JVM_DIAG -jar "$EMULATOR_DIR/emulator.jar" \
    --server.port=8080 \
    > "$LOG_FILE" 2>&1 &

EMULATOR_PID=$!
echo "Emulator PID: $EMULATOR_PID"

# Health check (Spring Boot takes ~10-20s to start)
echo "Waiting for emulator to start..."
for i in $(seq 1 30); do
    if curl -sf http://localhost:8080/health > /dev/null 2>&1; then
        echo "Emulator started successfully (took ${i}s)"
        exit 0
    fi
    sleep 1
done

echo "WARNING: Health check failed after 30s. Check $LOG_FILE"
exit 1
