"""
Reopening the app after an update, and closing the update window.

The failures these guard against: after an elevated install the update
window stayed open until closed by hand and the app reopened behind other
windows, because the elevated copy never relaunched (it must not) and the
user-level copy only relaunched once the window was gone; and the user
having no way to keep the app closed after updating.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from qupdatetool import cli, elevate, process
from qupdatetool import config as config_module
from qupdatetool import scope as scope_module
from qupdatetool.errors import ExitCode


def make_config(**sections) -> config_module.Config:
    return config_module.Config(config_module.deep_merge(config_module.DEFAULTS, sections))


class Args:
    check_only = False
    already_elevated = False


def elevated_setup(tmp_path, monkeypatch, child):
    """Make elevate_first elevate, with `child(extra_args, poll)` standing in for the elevated copy."""
    config = make_config(app={"install_dir": str(tmp_path), "process_names": ["App.exe"]})
    monkeypatch.setattr(scope_module, "detect", lambda config, os_family="": "machine")
    monkeypatch.setattr(elevate, "needs_elevation", lambda *a, **k: True)
    monkeypatch.setattr(
        elevate, "relaunch_elevated",
        lambda extra_args=(), log=None, poll=None: child(extra_args, poll),
    )
    monkeypatch.setattr(process, "find_processes", lambda **k: [])
    relaunches = []
    monkeypatch.setattr(
        process, "relaunch",
        lambda config, log=None, wait=True: relaunches.append(wait) or True,
    )
    return config, relaunches


def handoff_path(extra_args) -> str:
    return extra_args[list(extra_args).index("--relaunch-handoff") + 1]


# --- the user-level copy ---


def test_relaunches_as_soon_as_the_elevated_copy_decides(tmp_path, monkeypatch):
    seen = {}

    def child(extra_args, poll):
        process.write_handoff(handoff_path(extra_args), True)
        poll()
        seen["relaunched_while_running"] = list(relaunches)
        poll()  # a second poll must not start a second copy
        return 0

    config, relaunches = elevated_setup(tmp_path, monkeypatch, child)

    assert cli.elevate_first(config, Args()) == ExitCode.SUCCESS
    # Started while the elevated copy (and its window) was still running,
    # without wait_before_relaunch, and only once.
    assert seen["relaunched_while_running"] == [False]
    assert relaunches == [False]


def test_unticked_box_keeps_the_app_closed(tmp_path, monkeypatch):
    def child(extra_args, poll):
        process.write_handoff(handoff_path(extra_args), False)
        return 0

    config, relaunches = elevated_setup(tmp_path, monkeypatch, child)

    assert cli.elevate_first(config, Args()) == ExitCode.SUCCESS
    assert relaunches == []


def test_no_decision_falls_back_to_relaunching_after_exit(tmp_path, monkeypatch):
    config, relaunches = elevated_setup(tmp_path, monkeypatch, lambda extra_args, poll: ExitCode.INSTALL)

    assert cli.elevate_first(config, Args()) == ExitCode.INSTALL
    assert relaunches == [True]


def test_handoff_folder_is_removed(tmp_path, monkeypatch):
    seen = {}

    def child(extra_args, poll):
        seen["path"] = handoff_path(extra_args)
        process.write_handoff(seen["path"], True)
        return 0

    config = elevated_setup(tmp_path, monkeypatch, child)[0]
    cli.elevate_first(config, Args())

    assert not os.path.exists(os.path.dirname(seen["path"]))


def test_no_handoff_when_relaunch_is_off(tmp_path, monkeypatch):
    seen = {}

    def child(extra_args, poll):
        seen["args"] = extra_args
        return 0

    config, relaunches = elevated_setup(tmp_path, monkeypatch, child)
    config.set("process.relaunch", False)

    assert cli.elevate_first(config, Args()) == ExitCode.SUCCESS
    assert "--relaunch-handoff" not in seen["args"]
    assert relaunches == []


# --- the elevated copy ---


@pytest.fixture
def handoff(tmp_path):
    folder = tmp_path / f"{process.HANDOFF_PREFIX}test"
    folder.mkdir()
    return folder / process.HANDOFF_NAME


def test_elevated_copy_hands_over_instead_of_starting(handoff, monkeypatch):
    monkeypatch.setattr(process.subprocess, "Popen", lambda *a, **k: pytest.fail("started the app elevated"))
    config = make_config(process={"relaunch": False, "relaunch_handoff": str(handoff)})

    assert process.relaunch(config) is True
    assert process.read_handoff(handoff) is True


def test_elevated_copy_hands_over_an_unticked_box(handoff):
    config = make_config(process={"relaunch": False, "relaunch_handoff": str(handoff)},
                         ui={"reopen_app": False})

    assert process.relaunch(config) is False
    assert process.read_handoff(handoff) is False


@pytest.mark.parametrize("name", ["relaunch.txt", "settings.ini"])
def test_handoff_refuses_any_other_file(tmp_path, name):
    target = tmp_path / name
    process.write_handoff(target, True)
    assert not target.exists()


def test_config_file_cannot_set_the_handoff_path():
    parser = cli.build_parser()
    args = parser.parse_args([])
    overrides = cli.collect_overrides(args, parser)
    assert overrides["process"]["relaunch_handoff"] == ""


def test_read_handoff_ignores_missing_and_junk(tmp_path):
    assert process.read_handoff(tmp_path / "missing") is None
    junk = tmp_path / "junk"
    junk.write_text("yes", encoding="ascii")
    assert process.read_handoff(junk) is None


# --- a normal (not elevated) relaunch ---


def test_unticked_box_skips_a_normal_relaunch(tmp_path, monkeypatch):
    monkeypatch.setattr(process.subprocess, "Popen", lambda *a, **k: pytest.fail("reopened"))
    exe = tmp_path / "App.exe"
    exe.write_text("", encoding="ascii")
    config = make_config(app={"executable": str(exe)}, ui={"reopen_app": False})

    assert process.relaunch(config) is False


def test_wait_false_skips_the_delay(tmp_path, monkeypatch):
    exe = tmp_path / "App.exe"
    exe.write_text("", encoding="ascii")
    monkeypatch.setattr(process.time, "sleep", lambda seconds: pytest.fail("slept"))
    monkeypatch.setattr(process.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(process, "allow_foreground", lambda log=None: None)
    config = make_config(app={"executable": str(exe)}, process={"wait_before_relaunch": 5})

    assert process.relaunch(config, wait=False) is True


def test_posix_wait_polls_until_exit():
    calls = []

    class Child:
        def __init__(self):
            self.waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits < 3:
                raise elevate.subprocess.TimeoutExpired("updater", timeout)
            return 0

    assert elevate.wait_polling(Child(), lambda: calls.append(1)) == 0
    assert len(calls) == 2


# --- the window ---


@pytest.fixture
def window_class(monkeypatch):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from qupdatetool.ui import window as window_module

    app = QApplication.instance() or QApplication(sys.argv[:1])
    closes = []
    monkeypatch.setattr(
        window_module.QTimer, "singleShot",
        lambda ms, target: closes.append((ms, target)),
    )
    yield window_module.UpdaterWindow, closes
    del app


def installed(relaunched: bool):
    return SimpleNamespace(installed_version="2.0.0", requires_restart=False,
                           relaunched=relaunched, notes=None)


def test_box_is_ticked_and_drives_the_setting(window_class):
    window_cls = window_class[0]
    config = make_config(app={"name": "App"})
    window = window_cls(config)

    assert window.reopen_box.isChecked()
    assert not window.reopen_box.isHidden()
    window.reopen_box.setChecked(False)
    assert config.get("ui.reopen_app") is False


def test_box_hidden_for_a_check(window_class):
    window_cls = window_class[0]
    window = window_cls(make_config(app={"name": "App"}), check_only=True)
    assert window.reopen_box.isHidden()


@pytest.mark.parametrize("relaunched", [True, False])
def test_window_closes_itself_after_an_install(window_class, relaunched):
    window_cls, closes = window_class
    window = window_cls(make_config(app={"name": "App"}, ui={"auto_close_seconds": 3}))
    closes.clear()

    window.on_finished(installed(relaunched))

    assert (3000, window.accept) in closes
    assert "closes in 3 seconds" in window.status_label.text()
    assert not window.reopen_box.isEnabled()


def test_window_stays_open_when_auto_close_is_off(window_class):
    window_cls, closes = window_class
    window = window_cls(make_config(app={"name": "App"}, ui={"auto_close_seconds": 0}))
    closes.clear()

    window.on_finished(installed(True))

    assert not any(target == window.accept for _, target in closes)
