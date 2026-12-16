"""Settings scope: per profile by default, sharing across profiles as an explicit per-profile opt-in."""

import json
import sys
import types
from pathlib import Path

import pytest

from conftest import hooks, settings
from reduce_token_usage.rtu import rpc, tools
from test_tools_agent import approve

NAME = "reduce-token-usage"


def own_file(home):
    return Path(home) / "plugin-data" / NAME / "settings.json"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def make_root(tmp_path):
    """A Hermes root with two live named profiles, a ghost dir (no identity) and a deleted profile."""
    root = tmp_path / "hermes"
    for name in ("alpha", "beta", "gone"):
        (root / "profiles" / name).mkdir(parents=True)
        (root / "profiles" / name / "config.yaml").write_text("{}", encoding="utf-8")
    (root / "profiles" / "ghost").mkdir()
    (root / "profiles" / ".deleted").mkdir()
    (root / "profiles" / ".deleted" / "gone").write_text("deleted\n", encoding="utf-8")
    return root


def fake_constants(monkeypatch, root):
    """Stand-in for the public ``hermes_constants`` names the store uses; ``state["home"]`` = active profile."""
    state = {"home": root}
    mod = types.ModuleType("hermes_constants")
    mod.get_hermes_home = lambda: state["home"]

    def tombstoned(home):
        return (home.parent / ".deleted" / home.name).exists()

    def is_live(home):
        home = Path(home)
        return home.is_dir() and (home / "config.yaml").exists() and not tombstoned(home)

    def assert_live(path):
        for c in (Path(path), *Path(path).parents):
            if c.parent.name == "profiles" and c.parent.parent == root:
                if tombstoned(c) or not c.exists():
                    raise FileNotFoundError(f"Named profile home does not exist: {c}")
                return c
        return None

    def mkdir_under(path):
        assert_live(path)
        Path(path).mkdir(parents=True, exist_ok=True)
        return Path(path)

    root_calls = state.setdefault("root_calls", [])

    def default_root(home=None):
        root_calls.append(home)
        return root

    mod.get_default_hermes_root = default_root
    mod.named_profile_is_live = is_live
    mod.assert_named_profile_home_live = assert_live
    mod.mkdir_under_hermes_home = mkdir_under
    monkeypatch.setitem(sys.modules, "hermes_constants", mod)
    return state


def explicit_store(root, home):
    """A store wired like production but with explicit paths (no hermes_constants needed)."""
    names = [("default", own_file(root))] + [(n, own_file(root / "profiles" / n)) for n in ("alpha", "beta")]
    return settings.Store(own_file(home), shared_path=root / "plugin-data" / NAME / "shared-settings.json",
                          profiles=lambda: list(names))


# ---------------------------------------------------------------- paths and defaults

def test_default_paths_follow_the_active_profile(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    state = fake_constants(monkeypatch, root)
    st = settings.Store()
    shared = root / "plugin-data" / NAME / "shared-settings.json"
    assert st.path == own_file(root)  # the default profile keeps 0.1.0's file
    assert st.shared_path == shared
    state["home"] = root / "profiles" / "alpha"
    assert st.path == own_file(root / "profiles" / "alpha")
    assert st.shared_path == shared
    # live profiles only: the ghost dir (no identity) and the tombstoned profile are left out
    assert [n for n, _ in st.profiles()] == ["default", "alpha", "beta"]


def test_profiles_are_separate_by_default(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    state = fake_constants(monkeypatch, root)
    st = settings.Store()
    state["home"] = root / "profiles" / "alpha"
    out = tools.apply_settings(st, {"rules.big_read.mode": "enforce"})
    assert out["ok"] and out["written"] and out["applies_to"] is None
    assert st.get()["rules"]["big_read"]["mode"] == "enforce"
    for home in (root / "profiles" / "beta", root):
        state["home"] = home
        assert st.get()["rules"]["big_read"]["mode"] == "observe"
    assert not (root / "plugin-data" / NAME / "shared-settings.json").exists()
    assert not own_file(root).exists() and not own_file(root / "profiles" / "beta").exists()


def test_0_1_0_settings_file_stays_with_the_default_profile(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    state = fake_constants(monkeypatch, root)
    old = settings.defaults()
    del old["scope"]  # 0.1.0 files have no scope key
    old["rules"]["chat_length"]["mode"] = "enforce"
    write(own_file(root), old)
    st = settings.Store()
    s = st.get()
    assert s["rules"]["chat_length"]["mode"] == "enforce" and s["scope"] == "profile"
    state["home"] = root / "profiles" / "beta"
    assert st.get()["rules"]["chat_length"]["mode"] == "observe"


def test_read_error_never_returns_another_profiles_settings(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    state = fake_constants(monkeypatch, root)
    st = settings.Store()
    state["home"] = root / "profiles" / "alpha"
    tools.apply_settings(st, {"rules.big_read.mode": "enforce"})
    assert st.get()["rules"]["big_read"]["mode"] == "enforce"  # cached for alpha
    beta = own_file(root / "profiles" / "beta")
    write(beta, settings.defaults())
    real = Path.read_text

    def locked(self, *a, **k):
        if Path(self) == beta:
            raise PermissionError("locked")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", locked)
    state["home"] = root / "profiles" / "beta"
    assert st.get()["rules"]["big_read"]["mode"] == "observe"  # defaults, never alpha's cached enforce


def test_deleted_profile_home_is_never_recreated(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    state = fake_constants(monkeypatch, root)
    st = settings.Store()
    state["home"] = root / "profiles" / "gone"
    with pytest.raises(OSError):
        st.save(settings.defaults())
    assert not (root / "profiles" / "gone" / "plugin-data").exists()


# ---------------------------------------------------------------- opting in and out

def test_first_profile_to_share_seeds_the_shared_file(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    tools.apply_settings(alpha, {"rules.big_read.mode": "enforce"})
    p = tools.preview_settings(alpha, {"scope": "shared"})
    assert p["ok"] and p["diff"] == ['scope: "profile" -> "shared"']  # same values: nothing else changes
    assert p["applies_to"] == ["alpha"]
    out = tools.apply_settings(alpha, {"scope": "shared"})
    assert out["ok"] and out["written"] and out["applies_to"] == ["alpha"]
    shared = read(alpha.shared_path)
    assert "scope" not in shared and shared["rules"]["big_read"]["mode"] == "enforce"
    own = read(alpha.path)
    assert own["scope"] == "shared" and own["rules"]["big_read"]["mode"] == "enforce"
    s = alpha.get()
    assert s["scope"] == "shared" and s["rules"]["big_read"]["mode"] == "enforce"


def test_second_profile_adopts_shared_values_keeps_its_own_and_can_leave(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    beta = explicit_store(root, root / "profiles" / "beta")
    default = explicit_store(root, root)
    tools.apply_settings(alpha, {"rules.big_read.mode": "enforce"})
    tools.apply_settings(alpha, {"scope": "shared"})
    tools.apply_settings(beta, {"rules.big_output.min_chars": 9000})

    p = tools.preview_settings(beta, {"scope": "shared"})
    assert p["diff"] == ['scope: "profile" -> "shared"', 'rules.big_output.min_chars: 9000 -> 8000',
                         'rules.big_read.mode: "observe" -> "enforce"']
    assert p["applies_to"] == ["alpha", "beta"]
    assert tools.apply_settings(beta, {"scope": "shared"})["written"]
    assert beta.get()["rules"]["big_read"]["mode"] == "enforce"
    assert read(beta.path)["rules"]["big_output"]["min_chars"] == 9000  # its own value is kept

    # an edit from either sharing profile reaches both, never a profile that did not opt in
    out = tools.apply_settings(beta, {"rules.chat_length.mode": "off"})
    assert out["written"] and out["applies_to"] == ["alpha", "beta"]
    assert alpha.get()["rules"]["chat_length"]["mode"] == "off"
    assert default.get()["rules"]["chat_length"]["mode"] == "observe"
    assert read(beta.path)["rules"]["chat_length"]["mode"] == "observe"

    # leaving: beta gets its own values back; the shared file and alpha are untouched
    p = tools.preview_settings(beta, {"scope": "profile"})
    assert p["applies_to"] is None
    assert p["diff"] == ['scope: "shared" -> "profile"', 'rules.big_output.min_chars: 8000 -> 9000',
                         'rules.big_read.mode: "enforce" -> "observe"', 'rules.chat_length.mode: "off" -> "observe"']
    before = beta.shared_path.read_text(encoding="utf-8")
    assert tools.apply_settings(beta, {"scope": "profile"})["written"]
    s = beta.get()
    assert s["scope"] == "profile" and s["rules"]["big_output"]["min_chars"] == 9000
    assert beta.shared_path.read_text(encoding="utf-8") == before
    assert alpha.get()["rules"]["chat_length"]["mode"] == "off"
    assert alpha.sharers() == ["alpha"]


def test_scope_changes_on_its_own_and_only_to_known_values(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    for changes in ({"scope": "shared", "rules.big_read.mode": "observe"},
                    {"scope": "shared", "rules": {"big_read": {"mode": "enforce"}}}):
        out = tools.apply_settings(alpha, changes)
        assert out["ok"] is False and "on its own" in out["error"]
    out = tools.apply_settings(alpha, {"scope": "everyone"})
    assert out["ok"] is False and "scope" in out["error"]
    assert not alpha.path.exists() and not alpha.shared_path.exists()


def test_shared_file_scope_key_is_ignored_and_problems_name_the_file(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    write(alpha.path, {"scope": "shared"})
    write(alpha.shared_path, {"scope": "profile", "rules": {"big_read": {"mode": "loud", "min_lines": 900}}})
    s = alpha.get()
    assert s["scope"] == "shared" and s["rules"]["big_read"]["min_lines"] == 900
    assert s["rules"]["big_read"]["mode"] == "observe"
    assert any(p.startswith("shared-settings.json: rules.big_read.mode") for p in alpha.problems)


def test_shared_edit_writes_only_the_shared_file(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    write(alpha.path, {"scope": "shared", "rules": {"big_output": {"min_chars": 1234}}})
    write(alpha.shared_path, {})
    own_before = alpha.path.read_text(encoding="utf-8")
    assert tools.apply_settings(alpha, {"rules.big_output.min_chars": 4321})["written"]
    assert alpha.path.read_text(encoding="utf-8") == own_before
    assert read(alpha.shared_path)["rules"]["big_output"]["min_chars"] == 4321
    assert "scope" not in read(alpha.shared_path)


# ---------------------------------------------------------------- agent tool approval

def test_shared_edit_prompt_names_the_profiles_and_the_write_needs_the_same_list(tmp_path):
    root = make_root(tmp_path)
    names = [("alpha", own_file(root / "profiles" / "alpha")), ("beta", own_file(root / "profiles" / "beta"))]
    st = settings.Store(names[0][1], shared_path=root / "plugin-data" / NAME / "shared-settings.json",
                        profiles=lambda: list(names))
    for _, path in names:
        write(path, {"scope": "shared"})
    write(st.shared_path, {})
    t = tools.Tools(st, lambda: tmp_path / "ev")
    args = {"changes": {"rules.big_read.mode": "enforce"}, "apply": True}
    d = approve(st, args)
    assert d["action"] == "approve"
    assert d["message"] == ('Reduce Token Usage wants 1 settings change (shared settings, applies to 2 profiles: '
                            'alpha, beta): rules.big_read.mode: "observe" -> "enforce"')
    # a third profile opts in between the prompt and the write: the approved list no longer matches
    write(own_file(root / "profiles" / "gamma"), {"scope": "shared"})
    names.append(("gamma", own_file(root / "profiles" / "gamma")))
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] is False and "approved" in out["error"]
    assert st.get()["rules"]["big_read"]["mode"] == "observe"
    d = approve(st, args)
    assert "applies to 3 profiles: alpha, beta, gamma" in d["message"]
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] and out["written"] and out["applies_to"] == ["alpha", "beta", "gamma"]


def test_scope_switch_prompt_lists_what_changes(tmp_path):
    root = make_root(tmp_path)
    st = explicit_store(root, root / "profiles" / "alpha")
    write(st.shared_path, {"rules": {"big_read": {"mode": "enforce"}}})
    t = tools.Tools(st, lambda: tmp_path / "ev")
    args = {"changes": {"scope": "shared"}, "apply": True}
    d = approve(st, args)
    assert d["action"] == "approve"
    assert d["message"] == ('Reduce Token Usage wants 2 settings changes (shared settings, applies to 1 profile: '
                            'alpha): scope: "profile" -> "shared"; rules.big_read.mode: "observe" -> "enforce"')
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] and out["written"] and st.get()["scope"] == "shared"


def test_scope_switch_with_too_many_changes_points_to_the_settings_page(tmp_path):
    root = make_root(tmp_path)
    st = explicit_store(root, root / "profiles" / "alpha")
    write(st.shared_path, {"rules": {"big_read": {"mode": "enforce", "min_lines": 900, "clamp_lines": 150},
                                     "big_output": {"mode": "enforce", "min_chars": 9000}}})
    d = approve(st, {"changes": {"scope": "shared"}, "apply": True})
    assert d["action"] == "block" and "settings page" in d["message"] and "5 effective values" in d["message"]
    assert not st.path.exists()


def test_profile_scope_prompt_has_no_profile_list(tmp_path):
    root = make_root(tmp_path)
    st = explicit_store(root, root / "profiles" / "alpha")
    d = approve(st, {"changes": {"rules.big_read.mode": "enforce"}, "apply": True})
    assert d["message"] == 'Reduce Token Usage wants 1 settings change: rules.big_read.mode: "observe" -> "enforce"'


def test_applies_text_always_shows_the_count():
    assert hooks.applies_text(None) == ""
    assert hooks.applies_text(["solo"]) == " (shared settings, applies to 1 profile: solo)"
    many = hooks.applies_text([f"profile-{i:02d}" for i in range(30)])
    assert many.startswith(" (shared settings, applies to 30 profiles: profile-00, ")
    assert many.endswith(" more)")
    listed = many.split(": ", 1)[1][:-1]
    assert len(listed) <= hooks.APPLIES_MAX_CHARS


# ---------------------------------------------------------------- Desktop RPC

def test_rpc_settings_get_reports_scope_and_sharers(tmp_path):
    root = make_root(tmp_path)
    st = explicit_store(root, root / "profiles" / "alpha")
    h = rpc.Rpc(st, lambda: tmp_path / "ev").handlers()
    g = h["settings.get"]({}, session_id=None)
    assert g["scope"] == "profile" and g["applies_to"] is None and g["shared_by"] is None
    p = h["settings.preview"]({"changes": {"scope": "shared"}}, session_id=None)
    assert p["ok"] and p["applies_to"] == ["alpha"] and not st.path.exists()
    a = h["settings.apply"]({"changes": {"scope": "shared"}, "expect": p["digest"]}, session_id=None)
    assert a["ok"] and a["written"] and a["applies_to"] == ["alpha"]
    g = h["settings.get"]({}, session_id=None)
    assert g["scope"] == "shared" and g["applies_to"] == ["alpha"] and g["shared_by"] == ["alpha"]
    json.dumps(g)


def test_explicit_path_store_without_profile_list_says_so(tmp_path):
    st = settings.Store(tmp_path / "settings.json")
    assert st.shared_path == tmp_path / "shared-settings.json" and st.sharers() is None
    write(st.path, {"scope": "shared"})
    assert st.applies_to(st.get()) == [settings.UNKNOWN_SHARERS]


# ---------------------------------------------------------------- review findings (regressions)

def test_desktop_apply_refuses_when_a_profile_joined_after_the_review(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    write(alpha.path, {"scope": "shared"})
    write(alpha.shared_path, {})
    h = rpc.Rpc(alpha, lambda: tmp_path / "ev").handlers()
    p = h["settings.preview"]({"changes": {"rules.big_read.mode": "enforce"}}, session_id=None)
    assert p["applies_to"] == ["alpha"] and p["digest"]
    write(own_file(root / "profiles" / "beta"), {"scope": "shared"})  # beta joins while the review is open
    a = h["settings.apply"]({"changes": {"rules.big_read.mode": "enforce"}, "expect": p["digest"]}, session_id=None)
    assert a["ok"] is False and "since the review" in a["error"]
    assert read(alpha.shared_path) == {}
    p = h["settings.preview"]({"changes": {"rules.big_read.mode": "enforce"}}, session_id=None)
    assert p["applies_to"] == ["alpha", "beta"]
    assert h["settings.apply"]({"changes": {"rules.big_read.mode": "enforce"}, "expect": p["digest"]},
                               session_id=None)["written"]


def test_joining_never_seeds_over_a_profile_that_already_shares(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    beta = explicit_store(root, root / "profiles" / "beta")
    write(alpha.path, {"scope": "shared"})  # alpha shares, but the shared file is missing: alpha runs on defaults
    tools.apply_settings(beta, {"rules.big_read.mode": "enforce"})
    p = tools.preview_settings(beta, {"scope": "shared"})
    assert p["diff"] == ['scope: "profile" -> "shared"', 'rules.big_read.mode: "enforce" -> "observe"']
    assert tools.apply_settings(beta, {"scope": "shared"})["written"]
    assert not beta.shared_path.exists()  # not seeded: alpha's values did not change
    assert alpha.get()["rules"]["big_read"]["mode"] == "observe"
    assert beta.get()["rules"]["big_read"]["mode"] == "observe"


def test_non_utf8_settings_files_count_as_broken_never_crash(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    beta_file = own_file(root / "profiles" / "beta")
    beta_file.parent.mkdir(parents=True)
    beta_file.write_text(json.dumps({"scope": "shared"}), encoding="utf-16")  # Notepad "Unicode"
    h = rpc.Rpc(alpha, lambda: tmp_path / "ev").handlers()
    g = h["settings.get"]({}, session_id=None)
    assert g["ok"] and g["shared_by"] is None  # profile scope: other profiles are not read
    assert alpha.sharers() == []  # beta's unreadable file does not break other profiles
    # this profile's own file in UTF-16: reported, and a save backs it up and repairs it
    alpha.path.parent.mkdir(parents=True)
    alpha.path.write_text(json.dumps({"rules": {"big_read": {"mode": "enforce"}}}), encoding="utf-16")
    s = alpha.get()
    assert s["rules"]["big_read"]["mode"] == "observe" and any("not UTF-8" in p for p in alpha.problems)
    out = tools.apply_settings(alpha, {"rules.big_read.mode": "enforce"})
    assert out["ok"] and out["written"]
    assert read(alpha.path)["rules"]["big_read"]["mode"] == "enforce"
    assert [p.name for p in alpha.path.parent.iterdir() if ".broken-" in p.name]


def test_shared_file_created_between_plan_and_save_refuses(tmp_path):
    root = make_root(tmp_path)
    beta = explicit_store(root, root / "profiles" / "beta")
    current = beta.load_for_write()
    new, items, errors = beta.plan(current, {"scope": "shared"})
    assert items == [("scope", "profile", "shared")] and not errors  # would seed
    write(beta.shared_path, {"rules": {"big_read": {"mode": "off"}}})  # another process seeds first
    with pytest.raises(settings.StaleSettings):
        beta.save(new)
    assert normalize_scope(beta.path) == "profile" and read(beta.shared_path)["rules"]["big_read"]["mode"] == "off"
    # exclusive create never overwrites
    with pytest.raises(settings.StaleSettings):
        settings._create_exclusive(beta.shared_path, {"x": 1})
    assert "x" not in read(beta.shared_path)
    # through the tool path the same race is a clean "nothing written"
    beta.shared_path.unlink()
    real = settings.Store.save

    def racing_save(self, data, base=None):
        write(self.shared_path, {"rules": {"big_read": {"mode": "off"}}})
        return real(self, data, base=base)
    settings.Store.save = racing_save
    try:
        out = tools.apply_settings(beta, {"scope": "shared"})
    finally:
        settings.Store.save = real
    assert out["ok"] is False and "nothing written" in out["error"]


def normalize_scope(path):
    return settings.normalize(read(path) if path.exists() else None)[0]["scope"]


def test_unknown_profile_list_blocks_the_agent_tool(tmp_path):
    st = settings.Store(tmp_path / "settings.json")
    write(st.path, {"scope": "shared"})
    write(st.shared_path, {})
    d = approve(st, {"changes": {"rules.big_read.mode": "enforce"}, "apply": True})
    assert d["action"] == "block" and "cannot be listed" in d["message"]
    out = json.loads(tools.Tools(st, lambda: tmp_path / "ev").change_settings(
        {"changes": {"rules.big_read.mode": "enforce"}, "apply": True}, session_id="sess-1"))
    assert out["ok"] is False and read(st.shared_path) == {}
    assert hooks.applies_text([settings.UNKNOWN_SHARERS]) == " (shared settings, applies to every profile set to shared)"


def test_hermes_root_is_resolved_once_per_profile_home(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    state = fake_constants(monkeypatch, root)
    st = settings.Store()
    state["home"] = root / "profiles" / "alpha"
    for _ in range(5):
        st.get()
    assert state["root_calls"] == []  # profile scope: the shared file (in the root) is never looked at
    for name in ("alpha", "beta"):
        write(own_file(root / "profiles" / name), {"scope": "shared"})
    for _ in range(5):
        st.get()
    state["home"] = root / "profiles" / "beta"
    for _ in range(5):
        st.get()
    assert len(state["root_calls"]) == 2


def test_profile_scope_never_reads_other_profiles_or_the_shared_file(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    touched = []
    real_stat, real_read = settings._stat_key, settings.Store._read
    orig_read = settings.Store.__dict__["_read"]  # the staticmethod object itself (restored as is)
    monkeypatch.setattr(settings, "_stat_key", lambda p: (touched.append(Path(p)), real_stat(p))[1])
    settings.Store._read = staticmethod(lambda p: (touched.append(Path(p)), real_read(p))[1])
    try:
        h = rpc.Rpc(alpha, lambda: tmp_path / "ev").handlers()
        g = h["settings.get"]({}, session_id=None)
        alpha.get()
    finally:
        settings.Store._read = orig_read
    assert g["ok"] and g["shared_by"] is None and touched
    assert set(touched) == {alpha.path}  # only this profile's own file: no shared file, no other profile
    # a switch preview may list the profiles that share (that is what it shows)
    p = h["settings.preview"]({"changes": {"scope": "shared"}}, session_id=None)
    assert p["ok"] and p["applies_to"] == ["alpha"]


# ---------------------------------------------------------------- 0.2.0 final review fixes

def test_approval_rule_key_is_per_change_for_shared_writes_and_scope_switches(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    own = approve(alpha, {"changes": {"rules.big_read.mode": "enforce"}, "apply": True})
    assert own["action"] == "approve" and own["rule_key"] == hooks.APPROVAL_RULE_KEY  # "always" may cover these
    switch = approve(alpha, {"changes": {"scope": "shared"}, "apply": True})
    assert switch["action"] == "approve" and switch["rule_key"].startswith(hooks.SHARED_RULE_KEY_PREFIX)
    write(alpha.path, {"scope": "shared"})
    write(alpha.shared_path, {})
    s1 = approve(alpha, {"changes": {"rules.big_read.mode": "enforce"}, "apply": True})
    s2 = approve(alpha, {"changes": {"rules.big_read.mode": "off"}, "apply": True})
    assert s1["rule_key"].startswith(hooks.SHARED_RULE_KEY_PREFIX) and s2["rule_key"].startswith(hooks.SHARED_RULE_KEY_PREFIX)
    assert len({own["rule_key"], switch["rule_key"], s1["rule_key"], s2["rule_key"]}) == 4
    write(own_file(root / "profiles" / "beta"), {"scope": "shared"})  # same change, more profiles: new key
    s3 = approve(alpha, {"changes": {"rules.big_read.mode": "enforce"}, "apply": True})
    assert s3["rule_key"] != s1["rule_key"] and "2 profiles: alpha, beta" in s3["message"]
    assert hooks.approve_directive("x", "")["rule_key"] == hooks.APPROVAL_RULE_KEY  # never empty


def test_review_digest_names_the_target_profile(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    beta = explicit_store(root, root / "profiles" / "beta")
    change = {"rules.big_read.mode": "enforce"}
    p = rpc.Rpc(alpha, lambda: tmp_path / "ev").handlers()["settings.preview"]({"changes": change}, session_id=None)
    a = rpc.Rpc(beta, lambda: tmp_path / "ev").handlers()["settings.apply"](
        {"changes": change, "expect": p["digest"]}, session_id=None)
    assert a["ok"] is False and "since the review" in a["error"] and not beta.path.exists()
    a = rpc.Rpc(alpha, lambda: tmp_path / "ev").handlers()["settings.apply"](
        {"changes": change, "expect": p["digest"]}, session_id=None)
    assert a["ok"] and a["written"]


def test_rpc_refuses_a_request_for_another_profile(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    h = rpc.Rpc(alpha, lambda: tmp_path / "ev", profile=lambda: "alpha").handlers()
    g = h["settings.get"]({"profile": "alpha"}, session_id=None)
    assert g["ok"] and g["profile"] == "alpha"
    for method, params in (("settings.get", {}), ("report", {}), ("events.summary", {}),
                           ("settings.preview", {"changes": {"rules.big_read.mode": "enforce"}}),
                           ("settings.apply", {"changes": {"rules.big_read.mode": "enforce"}, "expect": "x"})):
        out = h[method]({**params, "profile": "beta"}, session_id=None)
        assert out["ok"] is False and "reached profile 'alpha', not 'beta'" in out["error"], method
    assert not alpha.path.exists()
    p = h["settings.preview"]({"changes": {"rules.big_read.mode": "enforce"}, "profile": "alpha"}, session_id=None)
    assert p["profile"] == "alpha" and p["items"] == [{"key": "rules.big_read.mode", "from": "observe", "to": "enforce"}]


def test_structured_items_keep_values_with_arrows(tmp_path):
    st = settings.Store(tmp_path / "settings.json")
    p = rpc.Rpc(st, lambda: tmp_path / "ev").handlers()["settings.preview"](
        {"changes": {"rules.big_read.allow_globs": ["a -> b", "x"]}}, session_id=None)
    assert p["items"] == [{"key": "rules.big_read.allow_globs", "from": [], "to": ["a -> b", "x"]}]
    assert "items" not in tools.preview_settings(st, {"rules.big_read.mode": "off"})  # agent output stays lean


def test_deeply_nested_json_is_broken_never_a_crash(tmp_path):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    beta_file = own_file(root / "profiles" / "beta")
    beta_file.parent.mkdir(parents=True)
    deep = '{"scope": "shared", "x": ' + "[" * 100_000 + "]" * 100_000 + "}"
    beta_file.write_text(deep, encoding="utf-8")
    assert alpha.sharers() == []  # beta's file counts as broken (not shared), alpha's page still works
    mid = '{"scope": "shared", "x": ' + "[" * 400 + "]" * 400 + "}"  # json.loads accepts it, deepcopy would not
    beta_file.write_text(mid, encoding="utf-8")
    assert alpha.sharers() == []
    write(alpha.path, {"scope": "shared"})
    write(alpha.shared_path, {})
    g = rpc.Rpc(alpha, lambda: tmp_path / "ev").handlers()["settings.get"]({}, session_id=None)
    assert g["ok"] and g["shared_by"] == ["alpha"]
    alpha.path.write_text(mid, encoding="utf-8")  # this profile's own file: defaults + problem, save backs it up
    assert alpha.get()["scope"] == "profile" and any("not valid JSON" in p for p in alpha.problems)
    assert tools.apply_settings(alpha, {"rules.big_read.mode": "enforce"})["written"]
    assert [p.name for p in alpha.path.parent.iterdir() if ".broken-" in p.name]


def test_other_process_write_between_plan_and_save_refuses(tmp_path, monkeypatch):
    st = settings.Store(tmp_path / "settings.json")
    tools.apply_settings(st, {"rules.big_read.mode": "enforce"})
    real_plan = settings.Store.plan

    def racing_plan(self, current, changes):
        out = real_plan(self, current, changes)
        data = read(self.path)
        data["rules"]["big_output"]["min_chars"] = 12345  # another Hermes process saves meanwhile
        write(self.path, data)
        return out
    monkeypatch.setattr(settings.Store, "plan", racing_plan)
    out = tools.apply_settings(st, {"rules.chat_length.mode": "off"})
    assert out["ok"] is False and "changed since the review" in out["error"]
    monkeypatch.setattr(settings.Store, "plan", real_plan)
    assert read(st.path)["rules"]["big_output"]["min_chars"] == 12345  # the other write is kept
    assert read(st.path)["rules"]["chat_length"]["mode"] == "observe"
    assert tools.apply_settings(st, {"rules.chat_length.mode": "off"})["written"]


def test_profile_scope_apply_never_reads_the_shared_file(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    alpha = explicit_store(root, root / "profiles" / "alpha")
    alpha.shared_path.mkdir(parents=True)  # unreadable "file" (a directory): any read of it raises OSError
    out = tools.apply_settings(alpha, {"rules.big_read.mode": "enforce"})
    assert out["ok"] and out["written"]
    assert alpha.files_token()[1] == settings.NOT_READ
    alpha.shared_path.rmdir()
    write(alpha.shared_path, {})
    sw = tools.apply_settings(alpha, {"scope": "shared"})  # switching still checks the shared values
    assert sw["ok"] and sw["written"] and alpha.get()["scope"] == "shared"
    assert alpha.files_token()[1] not in (None, settings.NOT_READ)  # sharing: the shared file is in the token


def test_deep_json_line_in_the_event_log_is_skipped(tmp_path):
    from reduce_token_usage.rtu import events
    d = tmp_path / "ev"
    d.mkdir()
    good = json.dumps({"v": events.VERSION, "type": "x", "ts": "2026-12-16T00:00:00Z"})
    (d / "events.jsonl").write_text("[" * 100_000 + "]" * 100_000 + "\n" + good + "\n", encoding="utf-8")
    assert [r["type"] for r in events.read_events(d)] == ["x"]
    assert settings.parse_changes("[" * 100_000 + "]" * 100_000).startswith("[")


def test_profile_list_skips_odd_names_and_symlinks(tmp_path, monkeypatch):
    import os
    root = make_root(tmp_path)
    fake_constants(monkeypatch, root)
    odd = root / "profiles" / "Bad\u202eName"
    odd.mkdir()
    (odd / "config.yaml").write_text("{}", encoding="utf-8")
    try:
        os.symlink(root / "profiles" / "alpha", root / "profiles" / "alias", target_is_directory=True)
    except (OSError, NotImplementedError):
        pass  # no symlink privilege on this machine: the name filter is still tested
    assert [n for n, _ in settings.default_profiles()] == ["default", "alpha", "beta"]
    assert hooks.applies_text(["a\u202eb"]) == " (shared settings, applies to 1 profile: a\\u202eb)"
