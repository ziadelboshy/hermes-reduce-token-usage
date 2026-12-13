"""Event log v2: shape, allow-list (no content fields), rotation, concurrent appends, reader."""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from conftest import ROOT, events


def _row(i=0, **extra):
    return events.build_row("tool_result", {"session_id": "s", "tool_call_id": f"c{i}", "tool": "terminal",
                                            "chars": i, "lines": 1, **extra}, profile="default")


def test_row_shape_common_fields():
    r = _row(3)
    assert r["v"] == 2 and r["type"] == "tool_result" and r["profile"] == "default"
    assert r["ts"].endswith("Z") and "T" in r["ts"]
    assert set(r) == {"v", "ts", "type", "session_id", "tool_call_id", "profile", "tool", "chars", "lines"}
    assert events.build_row("nope", {}) is None


def test_no_content_fields_ever():
    r = events.build_row("rule_event", {"rule": "big_output", "mode": "observe", "action": "observed",
                                        "command": "cat secret.txt", "output": "sk-live", "content": "x",
                                        "text": "y", "cmd_family": "cat", "path": "/a/b", "orig_chars": 5,
                                        "args": {"k": 1}}, profile="p")
    assert not {"command", "output", "content", "text", "args"} & set(r)
    assert r["cmd_family"] == "cat" and r["path"] == "/a/b"
    r2 = events.build_row("api_call", {"model": ["list"], "input": {"x": 1}, "session_id": 5})
    assert r2["model"] is None and r2["input"] is None and r2["session_id"] == ""


def test_line_under_4kb_with_long_path(tmp_path):
    r = events.build_row("rule_event", {"rule": "big_read", "path": "/" + "d/" * 3000 + "f.txt",
                                        "session_id": "s" * 5000})
    data = events.encode_row(r)
    assert len(data) <= events.MAX_LINE_BYTES and data.endswith(b"\n") and data.count(b"\n") == 1
    back = json.loads(data)
    assert back["path"].endswith("f.txt") and len(back["session_id"]) == 200


def test_append_and_read(tmp_path):
    for i in range(5):
        assert events.append(tmp_path, _row(i))
    (tmp_path / "events.jsonl").open("a", encoding="utf-8").write("garbage\n{\"v\":1}\n")
    rows = list(events.read_events(tmp_path))
    assert [r["chars"] for r in rows] == [0, 1, 2, 3, 4]
    assert list(events.read_events(tmp_path, types={"api_call"})) == []
    assert len(list(events.read_events(tmp_path, since="2000-01-01T00:00:00Z"))) == 5
    assert list(events.read_events(tmp_path, since="2999-01-01T00:00:00Z")) == []


def test_rotation_keeps_n_files(tmp_path):
    for i in range(400):
        events.append(tmp_path, _row(i), max_file_bytes=10000, keep_files=2)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["events.1.jsonl", "events.2.jsonl", "events.jsonl"]
    for p in tmp_path.iterdir():
        assert p.stat().st_size < 10000 + events.MAX_LINE_BYTES
    rows = list(events.read_events(tmp_path))
    chars = [r["chars"] for r in rows]
    assert chars == sorted(chars) and chars[-1] == 399  # oldest first, newest kept
    assert len(chars) < 400  # the oldest file was dropped


def test_concurrent_thread_appends_keep_lines_whole(tmp_path):
    pad = "p" * 150

    def worker(t):
        for i in range(200):
            events.append(tmp_path, _row(t * 1000 + i, tool=pad))

    ts = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1600
    assert all(json.loads(line)["tool"] == pad for line in lines)


def test_concurrent_process_appends_keep_lines_whole(tmp_path):
    script = (
        "import sys, importlib.util\n"
        f"sys.path.insert(0, {str(ROOT / 'rtu')!r})\n"
        "import events\n"
        "from pathlib import Path\n"
        "d = Path(sys.argv[1]); w = int(sys.argv[2])\n"
        "for i in range(300):\n"
        "    r = events.build_row('tool_result', {'tool': 'x' * 300, 'chars': w * 10000 + i, 'lines': 1})\n"
        "    events.append(d, r)\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(w)]) for w in range(4)]
    for p in procs:
        assert p.wait(timeout=120) == 0
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1200
    parsed = [json.loads(line) for line in lines]
    assert len({r["chars"] for r in parsed}) == 1200


def test_append_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert events.append(blocker / "sub", _row()) is False


def _sessions(path):
    return {json.loads(line)["session_id"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _fill(d, tag, n):
    for i in range(n):
        events.append(d, events.build_row("tool_result", {"session_id": tag, "tool": "x", "chars": i, "lines": 1}),
                      max_file_bytes=10000, keep_files=5)


def test_rotation_with_a_reader_holding_a_middle_file_drops_one_generation_only(tmp_path):
    # A report reader (plain open(): no FILE_SHARE_DELETE on Windows) holds events.3.jsonl while appends
    # keep asking for a rotation. Only the file beyond keep_files may go, and only once.
    for gen in range(6):
        _fill(tmp_path, f"g{gen}", 62)
    while (tmp_path / "events.jsonl").stat().st_size < 10000:
        _fill(tmp_path, "g6", 1)
    before = set().union(*(_sessions(f) for f in tmp_path.glob("events*.jsonl")))
    oldest = _sessions(tmp_path / "events.5.jsonl")
    second = _sessions(tmp_path / "events.4.jsonl")
    held = open(tmp_path / "events.3.jsonl", "r", encoding="utf-8")
    held.readline()
    try:
        _fill(tmp_path, "new", 3)
    finally:
        held.close()
    _fill(tmp_path, "new", 3)
    after = set().union(*(_sessions(f) for f in tmp_path.glob("events*.jsonl")))
    lost = before - after
    assert lost <= oldest, (lost, oldest)            # nothing newer than the oldest file was deleted
    assert second <= after, (second, after)          # the second-oldest file survived


_PROC_WRITER = (
    "import sys\n"
    "sys.path.insert(0, {rtu!r})\n"
    "import events\n"
    "from pathlib import Path\n"
    "d = Path(sys.argv[1]); w = int(sys.argv[2]); n = int(sys.argv[3])\n"
    "for i in range(n):\n"
    "    r = events.build_row('tool_result', {{'session_id': 'w%d' % w, 'tool': 't' * 60, 'chars': w * 100000 + i, 'lines': 1}})\n"
    "    assert events.append(d, r, max_file_bytes=20000, keep_files=100)\n"
)


def test_concurrent_process_rotation_keeps_every_row_and_the_file_count(tmp_path):
    n, procs, max_bytes = 600, 4, 20000
    script = _PROC_WRITER.format(rtu=str(ROOT / "rtu"))
    ps = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(w), str(n)]) for w in range(procs)]
    for p in ps:
        assert p.wait(timeout=180) == 0
    files = sorted(tmp_path.iterdir())
    assert all(f.name.startswith("events") for f in files), [f.name for f in files]  # no stray lock files
    total = sum(f.stat().st_size for f in files)
    good, bad = [], 0
    for f in files:
        for line in f.read_bytes().split(b"\n"):
            if line.strip():
                try:
                    good.append(json.loads(line)["chars"])
                except ValueError:
                    bad += 1
    assert bad == 0
    assert sorted(good) == sorted(w * 100000 + i for w in range(procs) for i in range(n))  # zero lost rows
    rotated = [f for f in files if f.name != "events.jsonl"]
    assert all(f.stat().st_size >= max_bytes for f in rotated), [f.stat().st_size for f in rotated]
    assert len(files) <= total // max_bytes + 1


_LOCK_HOLDER = (
    "import sys, time\n"
    "sys.path.insert(0, {rtu!r})\n"
    "import events\n"
    "from pathlib import Path\n"
    "with events.rotation_lock(Path(sys.argv[1]), timeout=5) as got:\n"
    "    print('locked' if got else 'nolock', flush=True)\n"
    "    time.sleep(float(sys.argv[2]))\n"
)


def test_rotation_is_skipped_while_another_process_holds_the_lock(tmp_path):
    for i in range(80):
        events.append(tmp_path, _row(i), max_file_bytes=10 ** 9)
    script = _LOCK_HOLDER.format(rtu=str(ROOT / "rtu"))
    holder = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), "3"], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        t = time.monotonic()
        assert events.append(tmp_path, _row(999), max_file_bytes=1000, keep_files=3)
        assert time.monotonic() - t < 2.0                     # short wait, then append without rotating
        assert sorted(p.name for p in tmp_path.iterdir()) == ["events.jsonl"]
        assert [r["chars"] for r in events.read_events(tmp_path)][-1] == 999
    finally:
        holder.wait(timeout=30)
    events.append(tmp_path, _row(1000), max_file_bytes=1000, keep_files=3)   # lock free again: rotates
    assert sorted(p.name for p in tmp_path.iterdir()) == ["events.1.jsonl", "events.jsonl"]
