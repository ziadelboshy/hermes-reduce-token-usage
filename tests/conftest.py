"""Shared fixtures for the core tests (pytest or the stdlib mini_pytest stand-in).

The plugin folder name has hyphens, so the package is loaded under the import name
``reduce_token_usage`` exactly as Hermes would load a package plugin (relative imports inside).
Nothing here touches the real Hermes home: every path points into ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


def load_package():
    name = "reduce_token_usage"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py",
                                                  submodule_search_locations=[str(ROOT)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


PKG = load_package()
from reduce_token_usage.rtu import events, hooks, rules, settings  # noqa: E402


class FakeCtx:
    """The ctx surface the core uses: register_hook, session_cwd, redact_text."""

    def __init__(self, cwd: str = "") -> None:
        self.cwd = cwd
        self.hooks: dict = {}
        self.redact_calls: list = []

    def register_hook(self, name, callback, **_kw):
        self.hooks.setdefault(name, []).append(callback)

    def session_cwd(self) -> str:
        return self.cwd

    def redact_text(self, text, *, force=False):
        self.redact_calls.append(force)
        return text.replace("sk-SECRET123", "«redacted»")


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list = []

    def emit(self, record):
        self.records.append(record)


class Env:
    """A plugin instance wired to tmp dirs, plus helpers."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.settings_path = tmp / "root" / "plugin-data" / "reduce-token-usage" / "settings.json"
        self.events_dir = tmp / "profile" / "plugin-data" / "reduce-token-usage" / "events"
        self.spill_dir = tmp / "profile" / "cache" / "scratch" / "reduce-token-usage"
        self.work = tmp / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.ctx = FakeCtx(cwd=str(self.work))
        self.child = False
        self.clock_value = 1000.0
        self.plugin = hooks.Plugin(self.ctx, settings_path=self.settings_path, events_dir=self.events_dir,
                                   spill_dir=self.spill_dir, profile="default", in_child=lambda: self.child,
                                   clock=lambda: self.clock_value)
        self.cb = self.plugin.callbacks()

    def set_rules(self, **rule_overrides):
        data = settings.defaults()
        for rule, values in rule_overrides.items():
            data["rules"][rule].update(values)
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        self.plugin.store._key = object()  # same-second rewrites: force a reload in tests
        return data

    def rows(self, row_type=None):
        out = list(events.read_events(self.events_dir))
        return [r for r in out if row_type is None or r["type"] == row_type]

    def big_file(self, name="big.txt", lines=1000, width=40):
        p = self.work / name
        p.write_text("".join(f"line {i:05d} " + "x" * width + "\n" for i in range(lines)), encoding="utf-8")
        return p


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def logcap():
    cap = LogCapture()
    root = logging.getLogger()
    old = root.level
    root.addHandler(cap)
    root.setLevel(logging.DEBUG)
    yield cap
    root.removeHandler(cap)
    root.setLevel(old)
