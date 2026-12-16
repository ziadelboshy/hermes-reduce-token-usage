"""Settings: defaults, invalid values, unknown keys, mtime reload, atomic save, dotted changes."""

import json
import os
from pathlib import Path

import pytest

from conftest import settings


def _store(tmp_path):
    return settings.Store(tmp_path / "plugin-data" / "reduce-token-usage" / "settings.json")


def test_missing_file_gives_defaults(tmp_path):
    s = _store(tmp_path).get()
    assert s == settings.DEFAULTS
    assert s["rules"]["big_read"]["enforce_action"] == "clamp"  # owner Q2
    assert all(s["rules"][r]["mode"] == "observe" for r in ("big_output", "big_read", "chat_length"))


def test_defaults_match_contract_keys():
    d = settings.DEFAULTS
    assert set(d) == {"version", "scope", "rules", "rates", "events"}
    assert d["scope"] == "profile"  # per profile by default; sharing is an explicit opt-in
    assert set(d["rules"]["big_output"]) == {"mode", "min_chars", "max_line_chars", "head_lines", "tail_lines",
                                             "match_lines"}
    assert set(d["rules"]["big_read"]) == {"mode", "min_lines", "enforce_action", "clamp_lines",
                                           "max_count_bytes", "allow_globs"}
    assert set(d["rules"]["chat_length"]) == {"mode", "warn_messages", "cutoff_messages", "prompt_token_threshold",
                                              "subagent_mode", "subagent_warn_messages",
                                              "subagent_second_warn_messages"}
    # owner decision (d): subagents have their own mode and higher limits
    cl = d["rules"]["chat_length"]
    assert (cl["subagent_mode"], cl["subagent_warn_messages"], cl["subagent_second_warn_messages"]) == (
        "observe", 200, 300)
    assert d["rates"] == {"cache_read": 0.1, "cache_write": 1.25, "tokens_per_char": 0.25, "followup_rate": 0.38}
    assert d["events"] == {"max_file_bytes": 5000000, "keep_files": 5}


def test_invalid_values_fall_back_per_key(tmp_path):
    st = _store(tmp_path)
    st.path.parent.mkdir(parents=True)
    st.path.write_text(json.dumps({"rules": {
        "big_output": {"mode": "loud", "min_chars": -5, "head_lines": "10", "tail_lines": 7},
        "big_read": {"enforce_action": "delete", "allow_globs": "*.md", "clamp_lines": True, "min_lines": 900},
        "chat_length": {"prompt_token_threshold": 0, "warn_messages": 50},
    }, "rates": {"cache_read": "x", "cache_write": 2.0, "followup_rate": 1.5}, "events": "nope"}), encoding="utf-8")
    s = st.get()
    bo, br, cl = s["rules"]["big_output"], s["rules"]["big_read"], s["rules"]["chat_length"]
    assert bo["mode"] == "observe" and bo["min_chars"] == 8000 and bo["head_lines"] == 15
    assert bo["tail_lines"] == 7
    assert br["enforce_action"] == "clamp" and br["allow_globs"] == [] and br["clamp_lines"] == 200
    assert br["min_lines"] == 900
    assert cl["prompt_token_threshold"] is None and cl["warn_messages"] == 50
    assert s["rates"]["cache_read"] == 0.1 and s["rates"]["cache_write"] == 2.0
    assert s["rates"]["followup_rate"] == 0.38
    assert s["events"] == settings.DEFAULTS["events"]
    assert len(st.problems) >= 8


def test_corrupt_json_gives_defaults(tmp_path):
    st = _store(tmp_path)
    st.path.parent.mkdir(parents=True)
    st.path.write_text("{not json", encoding="utf-8")
    assert st.get() == settings.DEFAULTS


def test_corrupt_json_is_reported_and_backed_up_before_save(tmp_path):
    st = _store(tmp_path)
    st.path.parent.mkdir(parents=True)
    st.path.write_text("{not json", encoding="utf-8")
    st.get()
    assert any("not valid JSON" in p for p in st.problems)
    data = settings.defaults()
    data["rules"]["big_read"]["mode"] = "enforce"
    st.save(data)
    backups = [p for p in st.path.parent.iterdir() if p.name.startswith("settings.json.broken-")]
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "{not json"
    assert json.loads(st.path.read_text(encoding="utf-8"))["rules"]["big_read"]["mode"] == "enforce"
    # a valid file is never backed up
    st.save(data)
    assert len([p for p in st.path.parent.iterdir() if ".broken-" in p.name]) == 1
    # valid JSON that is not an object counts as broken too
    st.path.write_text("[1, 2]", encoding="utf-8")
    st.save(data)
    assert len([p for p in st.path.parent.iterdir() if ".broken-" in p.name]) == 2


def test_read_error_is_not_cached_as_defaults(tmp_path):
    st = _store(tmp_path)
    st.path.parent.mkdir(parents=True)
    st.path.write_text(json.dumps({"rules": {"big_read": {"min_lines": 900}}}), encoding="utf-8")
    real = settings.Path.read_text

    def locked(self, *a, **k):
        raise PermissionError("locked by another writer")
    settings.Path.read_text = locked
    try:
        assert st.get()["rules"]["big_read"]["min_lines"] == 800  # nothing loaded yet: defaults
    finally:
        settings.Path.read_text = real
    assert st.get()["rules"]["big_read"]["min_lines"] == 900  # same mtime, retried
    settings.Path.read_text = locked
    try:
        st.path.write_text(json.dumps({"rules": {"big_read": {"min_lines": 950}}}), encoding="utf-8")
        t = os.stat(st.path).st_mtime + 5
        os.utime(st.path, (t, t))
        assert st.get()["rules"]["big_read"]["min_lines"] == 900  # last good value, not defaults
    finally:
        settings.Path.read_text = real
    assert st.get()["rules"]["big_read"]["min_lines"] == 950


def test_unknown_keys_preserved_on_load_and_save(tmp_path):
    st = _store(tmp_path)
    st.path.parent.mkdir(parents=True)
    st.path.write_text(json.dumps({"future": {"a": 1}, "rules": {"big_read": {"mode": "enforce", "x_new": [1]},
                                                                  "new_rule": {"mode": "off"}}}), encoding="utf-8")
    s = st.get()
    assert s["future"] == {"a": 1} and s["rules"]["new_rule"] == {"mode": "off"}
    assert s["rules"]["big_read"]["x_new"] == [1] and s["rules"]["big_read"]["mode"] == "enforce"
    st.save(s)
    raw = json.loads(st.path.read_text(encoding="utf-8"))
    assert raw["future"] == {"a": 1} and raw["rules"]["big_read"]["x_new"] == [1]
    assert raw["rules"]["big_output"]["min_chars"] == 8000  # defaults written out in full


def test_mtime_reload(tmp_path):
    st = _store(tmp_path)
    st.path.parent.mkdir(parents=True)
    st.path.write_text(json.dumps({"rules": {"big_read": {"min_lines": 900}}}), encoding="utf-8")
    assert st.get()["rules"]["big_read"]["min_lines"] == 900
    first = st.get()
    assert st.get() is first  # cached while the file is unchanged
    st.path.write_text(json.dumps({"rules": {"big_read": {"min_lines": 1234}}}), encoding="utf-8")
    t = os.stat(st.path).st_mtime + 5
    os.utime(st.path, (t, t))
    assert st.get()["rules"]["big_read"]["min_lines"] == 1234
    st.path.unlink()
    assert st.get() == settings.DEFAULTS


def test_save_is_atomic_and_normalized(tmp_path):
    st = _store(tmp_path)
    data = settings.defaults()
    data["rules"]["chat_length"]["mode"] = "enforce"
    data["rules"]["big_output"]["min_chars"] = "bad"
    written = st.save(data)
    assert written["rules"]["big_output"]["min_chars"] == 8000
    assert json.loads(st.path.read_text(encoding="utf-8"))["rules"]["chat_length"]["mode"] == "enforce"
    assert st.get()["rules"]["chat_length"]["mode"] == "enforce"
    leftovers = [p.name for p in st.path.parent.iterdir() if p.name != "settings.json"]
    assert leftovers == []


def test_apply_changes_diff_and_errors():
    cur = settings.defaults()
    new, diff, errors = settings.apply_changes(cur, {"rules.big_read.mode": "enforce",
                                                     "rules": {"chat_length": {"warn_messages": 100}},
                                                     "rules.big_output.mode": "observe",  # unchanged
                                                     "rules.big_read.min_lines": -1, "nope.x": 1, "version": 9})
    assert diff == ['rules.big_read.mode: "observe" -> "enforce"', "rules.chat_length.warn_messages: 120 -> 100"]
    assert new["rules"]["big_read"]["mode"] == "enforce" and cur["rules"]["big_read"]["mode"] == "observe"
    assert len(errors) == 3
    assert settings.apply_changes(cur, None)[2] == ["no changes given"]


def test_parse_changes_matches_hermes_object_coercion():
    # tools/arg_coercion.py _coerce_json: json.loads; kept only when it decodes to an object
    assert settings.parse_changes('{"rules.big_read.mode": "enforce"}') == {"rules.big_read.mode": "enforce"}
    assert settings.parse_changes(' {"a": 1} ') == {"a": 1}
    for raw in ("x", "[1]", "1", "", '{"a": '):
        assert settings.parse_changes(raw) == raw
    assert settings.parse_changes(None) is None and settings.parse_changes({"a": 1}) == {"a": 1}
    new, diff, errors = settings.apply_changes(settings.defaults(), '{"rules.big_read.mode": "enforce"}')
    assert diff == ['rules.big_read.mode: "observe" -> "enforce"'] and errors == []


def test_change_digest_is_over_the_normalised_change_set():
    d = settings.change_digest
    assert d({"rules.big_read.mode": "enforce"}) == d({"rules": {"big_read": {"mode": "enforce"}}})
    assert d('{"rules.big_read.mode": "enforce"}') == d({"rules.big_read.mode": "enforce"})
    assert d({"rules.big_read.mode": "enforce"}) != d({"rules.big_read.mode": "off"})
    assert d({"a": 1, "b": 2}) == d({"b": 2, "a": 1})


def test_approvals_are_one_shot_per_session_with_ttl():
    now = [100.0]
    a = settings.Approvals(clock=lambda: now[0])
    a.record("s1", "d1")
    assert not a.consume("s2", "d1") and not a.consume("s1", "d2")
    assert a.consume("s1", "d1") and not a.consume("s1", "d1")
    a.record("s1", "d1")
    now[0] += settings.Approvals.TTL_S + 1
    assert not a.consume("s1", "d1")
    a.record(None, "d3")
    assert a.consume("", "d3")
    a.record("s1", "old")
    a.record("s1", "new")  # one pending approval per session: the newer replaces the older
    assert not a.consume("s1", "old") and a.consume("s1", "new")
    a.record("s1", "x")
    a.discard("s1")
    assert not a.consume("s1", "x")


def test_items_digest_is_over_the_diff_shown():
    d = settings.items_digest
    a = [("rules.big_read.mode", "observe", "enforce"), ("rules.big_output.mode", "observe", "off")]
    assert d(a) == d(list(reversed(a)))
    assert d(a) != d(a[:1])  # an extra key the prompt did not show changes the digest
    assert d([("p", "observe", "enforce")]) != d([("p", "off", "enforce")])  # same target, different start


def test_load_for_write_raises_on_read_error_instead_of_defaults(tmp_path, monkeypatch):
    st = settings.Store(tmp_path / "settings.json")
    data = settings.defaults()
    data["rules"]["big_read"]["mode"] = "enforce"
    st.save(data)
    assert st.load_for_write()["rules"]["big_read"]["mode"] == "enforce"
    real = Path.read_text

    def locked(self, *a, **k):
        if self.name == "settings.json":
            raise PermissionError("locked")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", locked)
    with pytest.raises(OSError):
        st.load_for_write()


def test_is_apply():
    for v in (True, "true", "TRUE", "1", "yes", 1):
        assert settings.is_apply(v)
    for v in (False, None, "false", "0", "", 0, [], {}):
        assert not settings.is_apply(v)
