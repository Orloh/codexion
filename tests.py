#!/usr/bin/env python3
"""End-to-end tests for the Codexion binary."""

import os
import re
import shutil
import subprocess
import sys
import time

BINARY = "./codexion"
LINE_RE = re.compile(
    r"^(\d+) (\d+) (has taken a dongle|is compiling|is debugging|"
    r"is refactoring|burned out)$"
)
OVERLAP_SLACK = 5
PASSED = 0
FAILED = 0
FAILURES = []


def check(condition, label, detail=""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print("    PASS  " + label)
    else:
        FAILED += 1
        FAILURES.append(label)
        suffix = " (%s)" % detail if detail else ""
        print("    FAIL  " + label + suffix)


def run(args, timeout=30):
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [BINARY] + [str(arg) for arg in args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr, time.monotonic() - start
    except subprocess.TimeoutExpired:
        return None, "", "timeout", timeout


def log_lines(out):
    return [line for line in out.splitlines() if line]


def count(out, state):
    return sum(1 for line in log_lines(out) if line.endswith(" " + state))


def parse(out):
    events = []
    bad = []
    for line in log_lines(out):
        match = LINE_RE.match(line)
        if match:
            events.append((int(match.group(1)), int(match.group(2)),
                           match.group(3)))
        else:
            bad.append(line)
    return events, bad


def by_coder(events):
    grouped = {}
    for timestamp, coder_id, state in events:
        grouped.setdefault(coder_id, []).append((timestamp, state))
    return grouped


def check_lines(out):
    events, bad = parse(out)
    check(not bad, "all log lines are well formed",
          repr(bad[0]) if bad else "")
    return events


def check_burst(events, coders):
    if coders < 2:
        return
    bad = 0
    for index, (_, coder_id, state) in enumerate(events):
        if state != "is compiling":
            continue
        ok = (
            index >= 2
            and events[index - 1][1] == coder_id
            and events[index - 2][1] == coder_id
            and events[index - 1][2] == "has taken a dongle"
            and events[index - 2][2] == "has taken a dongle"
        )
        if not ok:
            bad += 1
    check(bad == 0, "two takes immediately precede each compile",
          "%d violations" % bad)


def check_cycles(events, coders, required):
    grouped = by_coder(events)
    check(len(grouped) == coders, "all coders appear in the log",
          "saw %d" % len(grouped))
    expected = []
    for _ in range(required):
        expected += ["has taken a dongle", "has taken a dongle"]
        expected += ["is compiling", "is debugging", "is refactoring"]
    ok = all(
        [state for _, state in seq] == expected for seq in grouped.values()
    )
    check(ok, "per-coder state sequences are correct")


def check_duplicates(events, coders):
    intervals = {}
    starts = {}
    for timestamp, coder_id, state in events:
        if state == "is compiling":
            starts[coder_id] = timestamp
        elif state == "is debugging" and coder_id in starts:
            intervals.setdefault(coder_id, []).append(
                (starts.pop(coder_id), timestamp)
            )
    overlaps = 0
    for coder in range(1, coders + 1):
        neighbour = coder % coders + 1
        for start_a, end_a in intervals.get(coder, []):
            for start_b, end_b in intervals.get(neighbour, []):
                overlap = min(end_a, end_b) - max(start_a, start_b)
                if overlap > OVERLAP_SLACK:
                    overlaps += 1
    check(overlaps == 0, "no dongle is held by two coders at once",
          "%d overlaps" % overlaps)


def check_timing(events, compile_ms, debug_ms, refactor_ms, slack=5):
    grouped = by_coder(events)
    durations = {
        "is compiling": compile_ms,
        "is debugging": debug_ms,
        "is refactoring": refactor_ms,
    }
    short = 0
    for seq in grouped.values():
        for index in range(len(seq) - 1):
            want = durations.get(seq[index][1])
            if want is None:
                continue
            if seq[index + 1][0] - seq[index][0] < want - slack:
                short += 1
    check(short == 0, "each phase lasts at least its configured time",
          "%d short phases" % short)


def check_cooldown(events, cooldown, slack=5):
    grouped = by_coder(events)
    early = 0
    for seq in grouped.values():
        for index, (timestamp, state) in enumerate(seq):
            if state != "is debugging":
                continue
            for next_ts, next_state in seq[index + 1:]:
                if next_state == "has taken a dongle":
                    if next_ts - timestamp < cooldown - slack:
                        early += 1
                    break
    check(early == 0, "dongle cooldown is respected",
          "%d early takes" % early)


def check_burnout(events, expected_ts, expected_id=None):
    burned = [
        (timestamp, coder_id)
        for timestamp, coder_id, state in events
        if state == "burned out"
    ]
    check(len(burned) == 1, "exactly one burnout line",
          "saw %d" % len(burned))
    if len(burned) != 1:
        return
    timestamp, coder_id = burned[0]
    if expected_id is not None:
        check(coder_id == expected_id, "burnout has the expected coder id",
              "got %d" % coder_id)
    check(events[-1][2] == "burned out", "burnout is the last line")
    check(abs(timestamp - expected_ts) <= 20,
          "burnout is within 20 ms of the deadline",
          "t=%d expected=%d" % (timestamp, expected_ts))


def heading(number, title, params):
    print("\n[%d] %s" % (number, title))
    print("    params: %s" % params)


def test_one_coder_burnout():
    heading(1, "1 coder cannot compile (burnout)",
            "1 800 200 200 200 10 0 fifo")
    rc, out, _, _ = run([1, 800, 200, 200, 200, 10, 0, "fifo"])
    check(rc == 0, "exits 0", "rc=%r" % rc)
    events = check_lines(out)
    check(count(out, "is compiling") == 0, "never compiles")
    check(count(out, "has taken a dongle") == 0, "takes no dongle")
    check_burnout(events, 800, 1)


def test_four_coders_fifo():
    heading(2, "4 coders, 2 compiles each, FIFO with cooldown",
            "4 3000 20 20 20 2 10 fifo")
    rc, out, _, _ = run([4, 3000, 20, 20, 20, 2, 10, "fifo"])
    check(rc == 0, "exits 0", "rc=%r" % rc)
    events = check_lines(out)
    check(count(out, "is compiling") == 8, "4 coders compile 8 times")
    check(count(out, "burned out") == 0, "no coder burns out")
    check_burst(events, 4)
    check_cycles(events, 4, 2)
    check_duplicates(events, 4)
    check_timing(events, 20, 20, 20)
    check_cooldown(events, 10)


def test_fifty_coders_edf():
    heading(3, "50 coders, 1 compile each, EDF",
            "50 1000 50 50 50 1 10 edf")
    rc, out, _, _ = run([50, 1000, 50, 50, 50, 1, 10, "edf"], timeout=60)
    check(rc == 0, "exits 0", "rc=%r" % rc)
    events = check_lines(out)
    check(count(out, "is compiling") == 50, "50 coders compile once")
    check(count(out, "burned out") == 0, "no coder burns out")
    check_burst(events, 50)
    check_cycles(events, 50, 1)
    check_duplicates(events, 50)
    check_timing(events, 50, 50, 50)


def test_infeasible_burnout():
    heading(4, "infeasible cycle (burnout)",
            "2 60 120 120 120 1 0 edf")
    rc, out, _, _ = run([2, 60, 120, 120, 120, 1, 0, "edf"])
    check(rc == 0, "exits 0", "rc=%r" % rc)
    events = check_lines(out)
    check_burnout(events, 60)


def test_invalid_scheduler():
    heading(5, "invalid scheduler", "1 1000 20 20 20 1 0 invalid")
    rc, out, err, _ = run([1, 1000, 20, 20, 20, 1, 0, "invalid"])
    check(rc == 1, "exits 1", "rc=%r" % rc)
    check(out == "", "writes nothing to stdout")
    check("scheduler must be exactly fifo or edf" in err,
          "reports the scheduler error")


def test_zero_compiles():
    heading(6, "zero required compiles", "3 1000 20 20 20 0 0 fifo")
    rc, out, _, _ = run([3, 1000, 20, 20, 20, 0, 0, "fifo"])
    check(rc == 0, "exits 0", "rc=%r" % rc)
    check(out == "", "produces no log output")


def valgrind_check(label, args, timeout=120):
    if shutil.which("valgrind") is None:
        check(False, label, "valgrind not installed")
        return
    command = [
        "valgrind",
        "--leak-check=full",
        "--show-leak-kinds=all",
        "--errors-for-leak-kinds=all",
        "--error-exitcode=1",
        BINARY,
    ] + [str(arg) for arg in args]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        check(False, label, "timeout")
        return
    output = proc.stderr
    ok = (
        proc.returncode == 0
        and "All heap blocks were freed -- no leaks are possible" in output
        and "ERROR SUMMARY: 0 errors" in output
    )
    check(ok, label, "rc=%r" % proc.returncode)


def main():
    global BINARY
    root = os.path.dirname(os.path.abspath(__file__))
    os.chdir(root)
    if len(sys.argv) > 1:
        BINARY = sys.argv[1]
    build = subprocess.run(["make", "-s"])
    if build.returncode != 0:
        print("Build failed")
        return 1
    if not os.access(BINARY, os.X_OK):
        print("Binary not found: " + BINARY)
        return 1
    print("Codexion tests")
    print("Binary: " + BINARY)
    test_one_coder_burnout()
    test_four_coders_fifo()
    test_fifty_coders_edf()
    test_infeasible_burnout()
    test_invalid_scheduler()
    test_zero_compiles()
    heading(7, "Valgrind clean run", "4 5000 20 20 20 2 0 fifo")
    valgrind_check("clean run has no leaks",
                   [4, 5000, 20, 20, 20, 2, 0, "fifo"])
    heading(8, "Valgrind burnout run", "1 60 120 120 120 1 0 edf")
    valgrind_check("burnout run has no leaks",
                   [1, 60, 120, 120, 120, 1, 0, "edf"])
    print("\nSummary: %d passed, %d failed" % (PASSED, FAILED))
    if FAILED:
        for failure in FAILURES:
            print("  - " + failure)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
