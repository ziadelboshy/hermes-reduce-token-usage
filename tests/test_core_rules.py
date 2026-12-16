"""Pure rules: fixed summary exactness, big-read targets, chat-length levels."""

import json
import re
import time

from conftest import rules, settings

CFG = {"min_chars": 50, "max_line_chars": 20, "head_lines": 2, "tail_lines": 2, "match_lines": 2,
       "mode": "enforce"}
LONG = "y" * 200


def _sample():
    raw_lines = ["start", "header line", "ok 1 " + LONG, "\x1b[31mERROR: boom\x1b[0m", "ok 2 " + LONG,
                 "warning: " + "z" * 30, "ok 3 " + LONG, "fail here", "ok 4 " + LONG, "tail-a", "tail-b"]
    clean_lines = ["start", "header line", "ok 1 " + LONG, "ERROR: boom", "ok 2 " + LONG,
                   "warning: " + "z" * 30, "ok 3 " + LONG, "fail here", "ok 4 " + LONG, "tail-a", "tail-b"]
    return "\r\n".join(raw_lines) + "\r\n", "\n".join(clean_lines) + "\n"


def test_summary_exact_format():
    raw, clean = _sample()
    s = rules.summarize(raw, "make test", CFG, "/p/x.txt")
    assert s.triggered and s.orig_lines == 11 and s.orig_chars == len(clean)
    expected = "\n".join([
        f"[reduce-token-usage: output was 11 lines / {len(clean)} chars; summary below; full output: /p/x.txt]",
        "start",
        "header line",
        "… [1 lines omitted] …",
        "ERROR: boom",
        "… [1 lines omitted] …",
        "warning: zzzzzzzzzzz…[+19 chars]",
        "… [3 lines omitted] …",
        "tail-a",
        "tail-b",
        '[reduce-token-usage: add "# full-output" to the command to get the whole output]',
    ])
    assert s.text == expected


def test_ansi_strip_and_crlf():
    assert rules.clean_output("\x1b[1;32mok\x1b[0m\r\nnext\x1b]0;title\x07!\r\n") == "ok\nnext!\n"
    assert rules.clean_output("a\x1b]8;;http://x\x1b\\link") == "alink"


def test_hot_path_regexes_are_linear_on_hostile_input():
    """Raw terminal output reaches clean_output in observe mode: ~420 KB of unterminated escape sequences
    must stay fast (the old OSC pattern took ~14 s at 100 KB, quadratic)."""
    hostile = [
        "\x1b]a" * 140_000,                 # unterminated OSC starts
        "\x1b]" + "a" * 400_000,             # one unterminated OSC
        "\x1b[" * 200_000,                   # unterminated CSI starts
        "\x1b[" + ";" * 400_000,             # one CSI without a final byte
        "\x1b[1;" + " " * 400_000,           # CSI intermediates without a final byte
    ]
    for text in hostile:
        t0 = time.perf_counter()
        rules.clean_output(text)
        rules.DEFAULT_MATCH_RE.search(text)
        assert time.perf_counter() - t0 < 1.0, repr(text[:8])
    cmd = "cd " * 100_000 + "x; " + "A=" * 100_000
    t0 = time.perf_counter()
    rules.cmd_family(cmd)
    rules.focus_regex("# focus: " + "a|" * 100_000)
    assert time.perf_counter() - t0 < 1.0


def test_not_triggered_at_or_below_min_chars():
    s = rules.summarize("x" * 50, "ls", CFG, "/p")
    assert not s.triggered and s.text == "" and s.orig_chars == 50
    assert rules.summarize(None, "ls", CFG, "/p") is None


def test_full_output_tag_skips():
    raw, _ = _sample()
    s = rules.summarize(raw, "make test  # full-output", CFG, "/p")
    assert not s.triggered and s.skipped_full_output


def test_focus_regex_replaces_default_matches():
    raw, _ = _sample()
    s = rules.summarize(raw, "make test # focus: OK 3|ok 4", CFG, "/p")
    body = s.text.split("\n")[1:-1]
    assert "ok 3 yyyyyyyyyyyyyyy…[+185 chars]" in body and "ok 4 yyyyyyyyyyyyyyy…[+185 chars]" in body
    assert "ERROR: boom" not in body


def test_focus_is_literal_text_not_a_regex():
    raw, _ = _sample()
    s = rules.summarize(raw, "make # focus: ([", CFG, "/p")
    assert "ERROR: boom" not in s.text.split("\n")  # literal "([" matches no line
    assert rules.focus_regex("x # focus: ([").pattern == re.escape("([")
    assert rules.focus_regex("x # FOCUS: abc").pattern == "abc"
    assert rules.focus_regex("x # focus: a.c").search("abc") is None
    assert rules.focus_regex("x # focus:   ") is None and rules.focus_regex("x") is None


def test_focus_cannot_backtrack_catastrophically():
    lines = ["head"] * 20 + ["a" * 40 + "!"] + ["x" * 100] * 120
    t0 = time.perf_counter()
    rules.summarize("\n".join(lines), "make test # focus: (a+)+$", dict(CFG, min_chars=10), "/p")
    assert time.perf_counter() - t0 < 1.0


def test_focus_length_and_part_caps():
    long = "q" * 500
    assert rules.focus_regex("x # focus: " + long).pattern == "q" * rules.FOCUS_MAX_CHARS
    many = "|".join(f"w{i}" for i in range(50))
    assert rules.focus_regex("x # focus: " + many).pattern.count("|") == rules.FOCUS_MAX_PARTS - 1


def test_match_line_cap_and_short_output_all_kept():
    cfg = dict(CFG, head_lines=1, tail_lines=1, match_lines=3)
    lines = ["h"] + [f"error {i} " + LONG for i in range(10)] + ["t"]
    s = rules.summarize("\n".join(lines), "x", cfg, "/p")
    kept = [ln for ln in s.text.split("\n")[1:-1] if ln.startswith("error")]
    assert len(kept) == 3 and kept[0].startswith("error 0")
    assert s.text.split("\n")[-2] == "t"
    # fewer lines than head+tail: every line kept, only cut
    cfg2 = dict(CFG, head_lines=5, tail_lines=5)
    s2 = rules.summarize("\n".join(["a" * 400, "b" * 400]), "x", cfg2, "/p")
    assert s2.text.split("\n")[1:-1] == ["a" * 20 + "…[+380 chars]", "b" * 20 + "…[+380 chars]"]


def test_summary_never_longer_than_input():
    s = rules.summarize("a\n" * 40, "x", dict(CFG, min_chars=10, head_lines=100), "/p")
    assert not s.triggered


def test_default_thresholds_trigger_on_chars_not_lines():
    cfg = settings.defaults()["rules"]["big_output"]
    few_long_lines = "\n".join(["q" * 3000] * 4)  # 4 lines, 12k chars
    s = rules.summarize(few_long_lines, "x", cfg, "/p")
    assert s.triggered and len(s.text) < 2000


def test_cmd_family():
    assert rules.cmd_family("FOO=1 BAR=2 git status --short") == "git"
    assert rules.cmd_family("/usr/bin/python3 -m x") == "python3"
    assert rules.cmd_family("$(curl evil)") == "other"
    assert rules.cmd_family(None) == ""


def test_cmd_family_never_logs_part_of_a_quoted_secret():
    assert rules.cmd_family('PASSWORD="correct horse battery" ./deploy.sh') == "deploy.sh"
    assert rules.cmd_family("API_KEY='abc def' curl x") == "curl"
    assert rules.cmd_family('PASSWORD="correct horse battery ./deploy.sh') == "other"  # unbalanced quote
    assert rules.cmd_family("TOKEN='a b") == "other"
    assert rules.cmd_family('"C:\\Program Files\\Git\\bin\\git.exe" log') == "git.exe"
    assert rules.cmd_family("TOKEN=abc npm test") == "npm" and rules.cmd_family("A=1") == ""


def test_read_file_target():
    assert rules.read_file_target({"path": "a.txt"}) == "a.txt"
    assert rules.read_file_target({"path": "a.txt", "offset": 1}) == "a.txt"
    assert rules.read_file_target({"path": "a.txt", "offset": "1"}) == "a.txt"
    assert rules.read_file_target({"path": "a.txt", "offset": None, "limit": None}) == "a.txt"
    for args in ({"path": "a", "offset": 5}, {"path": "a", "limit": 10}, {"path": "a", "offset": 1, "limit": 2000},
                 {"path": "a", "offset": -50}, {"path": ""}, {"path": 3}, "a", None):
        assert rules.read_file_target(args) is None


def test_cat_target_parse_and_fail_open():
    assert rules.cat_target("cat file.txt") == "file.txt"
    assert rules.cat_target("  cat   'my file.txt' ") == "my file.txt"
    assert rules.cat_target("cat -- x.log") == "x.log"
    assert rules.cat_target("cat ~/notes.md") == "~/notes.md"
    for cmd in ("cat -n x", "cat a b", "cat x | head", "cat *.txt", "cat 'unbalanced", "cat x > y", "cat",
                "cat x # full-output", "type x", "cat x && ls", "cat $HOME/x", "cat x; rm y", "less x", "",
                None, 5, "cat x\ncat y", "cd sub && cat README.md", "cd sub; cat x"):
        assert rules.cat_target(cmd) is None, cmd


def test_resolve_path():
    assert rules.resolve_path("/c/Users/x/a.txt", None, windows=True) == "C:\\Users\\x\\a.txt"
    assert rules.resolve_path("sub/a.txt", "D:\\w", windows=True) == "D:\\w\\sub\\a.txt"
    assert rules.resolve_path("a.txt", None, windows=True) is None
    assert rules.resolve_path("a/../b.txt", "/home/u", windows=False) == "/home/u/b.txt"
    assert rules.resolve_path("/etc/x", None, windows=False) == "/etc/x"


def test_allow_globs_and_non_text():
    globs = ["*.lock", "*/vendor/*"]
    assert rules.is_allowed("C:\\repo\\Cargo.LOCK", globs)
    assert rules.is_allowed("/r/vendor/lib.js", globs)
    assert not rules.is_allowed("/r/src/lib.js", globs)
    assert not rules.is_allowed("/r/x.lock", "*.lock")
    assert rules.is_non_text("/a/b.PDF") and not rules.is_non_text("/a/b.py")


def test_big_read_messages():
    cfg = settings.defaults()["rules"]["big_read"]
    assert rules.clamp_note(200, 1000, 5) == ("[reduce-token-usage: showed first 200 of 1000 lines; read more "
                                              "with offset/limit or search first]")
    assert "too big to count (99 bytes)" in rules.clamp_note(200, None, 99)
    msg = rules.block_message("/w/big.txt", 1000, 5, cfg)
    assert msg.startswith(rules.MARK) and "1000 lines" in msg and "search_files" in msg and "offset/limit" in msg
    assert rules.head_command("my file.txt", 200) == "head -n 200 -- 'my file.txt'"
    assert rules.is_big(None, cfg) and rules.is_big(801, cfg) and not rules.is_big(800, cfg)


def test_add_note_to_result_keeps_json():
    r = rules.add_note_to_result(json.dumps({"content": "a\n", "total_lines": 9}), "NOTE")
    assert json.loads(r)["content"] == "a\n\nNOTE"
    r = rules.add_note_to_result(json.dumps({"output": "x", "exit_code": 0}), "NOTE")
    assert json.loads(r)["output"] == "x\n\nNOTE"
    assert rules.add_note_to_result("plain", "NOTE") == "plain\n\nNOTE"
    # JSON without a text field: a separate key, still valid JSON (Hermes parses results afterwards)
    r = rules.add_note_to_result(json.dumps({"error": "denied"}), "NOTE")
    assert json.loads(r) == {"error": "denied", rules.NOTE_KEY: "NOTE"}
    assert rules.add_note_to_result("[1, 2]", "NOTE") is None  # nowhere safe: caller waits
    assert rules.add_note_to_result("", "NOTE") == "NOTE"


def test_clamp_note_only_into_a_json_body_with_enough_lines():
    body = "".join(f"{i}|x\n" for i in range(1, 201))
    r = rules.add_clamp_note(json.dumps({"content": body, "total_lines": 900}), "NOTE", 200)
    assert json.loads(r)["content"].endswith("NOTE") and json.loads(r)["total_lines"] == 900
    r = rules.add_clamp_note(json.dumps({"output": body.rstrip("\n"), "exit_code": 0}), "NOTE", 200)
    assert json.loads(r)["output"].endswith("NOTE")
    assert rules.add_clamp_note(json.dumps({"content": "1|x\n"}), "NOTE", 200) is None  # too few lines
    assert rules.add_clamp_note(json.dumps({"error": "Permission denied"}), "NOTE", 200) is None
    assert rules.add_clamp_note(body, "NOTE", 200) is None  # plain text: never appended after it
    assert rules.add_clamp_note("{broken", "NOTE", 1) is None


CL = settings.defaults()["rules"]["chat_length"]


def test_chat_length_parent_levels():
    assert rules.chat_length_note(119, False, CL) is None
    lvl, text, covered = rules.chat_length_note(120, False, CL)
    assert lvl == "warn" and covered == ["warn"] and text.startswith("[reduce-token-usage: chat-length warn]")
    assert rules.chat_length_note(130, False, CL, {"warn"}) is None
    lvl, text, covered = rules.chat_length_note(150, False, CL, {"warn"})
    assert lvl == "cutoff" and "fresh chat" in text and "resume" in text
    assert rules.chat_length_note(155, False, CL)[2] == ["warn", "cutoff"]  # jump: one note, both marked
    assert rules.chat_length_note(400, False, CL, {"warn", "cutoff"}) is None


def test_chat_length_subagent_never_stop():
    assert rules.chat_length_note(199, True, CL) is None
    assert rules.chat_length_note(200, True, CL)[0] == "subagent_warn"
    assert rules.chat_length_note(300, True, CL, {"subagent_warn"})[0] == "subagent_warn2"
    seen = 0
    for n in range(200, 1000, 7):
        for done in ((), ("subagent_warn",)):
            note = rules.chat_length_note(n, True, CL, done)
            if note:
                seen += 1
                low = note[1].lower()
                assert note[0].startswith("subagent_")
                for banned in ("stop", "wrap", "return", "as soon as", "early", "fresh chat"):
                    assert banned not in low, (banned, note[1])
                assert "keep going" in low and "finish the task" in low and "small" in low
    assert seen
    # the token threshold reaching the top level is still only a warning for children
    note = rules.chat_length_note(5, True, dict(CL, prompt_token_threshold=10), prompt_tokens=50)
    assert note[0] == "subagent_warn2" and "stop" not in note[1].lower()


def test_chat_length_prompt_threshold():
    cfg = dict(CL, prompt_token_threshold=100000)
    assert rules.chat_length_note(10, False, cfg, prompt_tokens=99999) is None
    note = rules.chat_length_note(10, False, cfg, prompt_tokens=150000)
    assert note[0] == "cutoff" and "150000-token prompt" in note[1]
    assert rules.chat_length_note(10, False, CL, prompt_tokens=10**9) is None  # threshold off by default


def test_history_levels_scan():
    hist = [{"role": "user", "content": "hi"},
            {"role": "user", "content": [{"type": "text", "text": "x " + rules.level_marker("warn")}]},
            {"role": "assistant", "content": None}, "junk",
            {"role": "user", "content": rules.level_marker("subagent_warn2") + " y"}]
    assert rules.history_levels(hist) == {"warn", "subagent_warn2"}
    assert rules.history_levels("x") == set()


def test_history_levels_scan_api_content_sidecar():
    # Hermes keeps injected pre_llm_call context only in the api_content sidecar (agent/turn_context.py
    # compose_user_api_content); content stays what the user typed
    hist = [{"role": "user", "content": "m1", "api_content": "m1\n\n" + rules.level_marker("cutoff") + " x"}]
    assert rules.history_levels(hist) == {"cutoff"}
