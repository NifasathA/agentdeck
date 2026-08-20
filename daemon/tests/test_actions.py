"""Focus actions, with the shell calls stubbed out. No windows are harmed."""

import agentdeckd.actions as actions


def stub_run(monkeypatch, result=None, record=None):
    def fake(argv):
        if record is not None:
            record.append(argv)
        return result(argv) if callable(result) else result
    monkeypatch.setattr(actions, "_run", fake)


def test_vscode_raises_a_matching_window(monkeypatch):
    calls = []
    stub_run(monkeypatch, result=lambda argv: "ok" if "agentdeck" in argv[-1] else "notfound",
             record=calls)
    assert actions.focus("vscode", None, "/Users/x/github_projects/agentdeck/daemon") is True
    # deepest component first: "daemon" is tried before "agentdeck"
    assert "daemon" in calls[0][-1]


def test_vscode_never_opens_a_new_window(monkeypatch):
    # `code <folder>` would spawn a window when the folder is not open, so the
    # CLI must not be used at all.
    calls = []
    stub_run(monkeypatch, result="notfound", record=calls)
    actions.focus("vscode", None, "/x/proj")
    assert all(argv[0] == "osascript" for argv in calls)


def test_vscode_falls_back_to_activating_the_app(monkeypatch):
    calls = []
    stub_run(monkeypatch, result=lambda argv: "" if "activate" in argv[-1] else "notfound",
             record=calls)
    assert actions.focus("vscode", None, "/x/proj") is True
    assert "activate" in calls[-1][-1]


def test_iterm_focuses_by_tty(monkeypatch):
    calls = []
    stub_run(monkeypatch, result="ok", record=calls)
    assert actions.focus("iTerm.app", "/dev/ttys004", None) is True
    assert "/dev/ttys004" in calls[0][-1]


def test_apple_terminal_focuses_by_tty(monkeypatch):
    calls = []
    stub_run(monkeypatch, result="ok", record=calls)
    assert actions.focus("Apple_Terminal", "/dev/ttys009", None) is True
    assert "/dev/ttys009" in calls[0][-1]


def test_tty_focus_reports_a_window_that_is_gone(monkeypatch):
    stub_run(monkeypatch, result="notfound")
    assert actions.focus("Apple_Terminal", "/dev/ttys009", None) is False


def test_unknown_terminal_activates_by_app_name(monkeypatch):
    calls = []
    stub_run(monkeypatch, result="", record=calls)
    actions.focus("WarpTerminal", "/dev/ttys004", None)
    assert 'tell application "Warp"' in calls[-1][-1]


def test_no_terminal_info_does_nothing(monkeypatch):
    calls = []
    stub_run(monkeypatch, result="ok", record=calls)
    assert actions.focus(None, None, None) is False
    assert calls == []


def test_subprocess_failures_are_swallowed(monkeypatch):
    # _run is the layer that talks to the OS, so that is where failure stops.
    monkeypatch.setattr(
        actions.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no osascript"))
    )
    assert actions.focus("Apple_Terminal", "/dev/ttys004", None) is False


def test_focus_async_never_propagates(monkeypatch):
    # This is the contract the daemon depends on: it calls focus_async from the
    # serial reader thread, and a focus failure must not touch that thread.
    import threading

    def boom(argv):
        raise RuntimeError("bug in focus")

    monkeypatch.setattr(actions, "_run", boom)
    before = threading.active_count()
    actions.focus_async("Apple_Terminal", "/dev/ttys004", None)
    for t in threading.enumerate():
        if t.name == "focus":
            t.join(timeout=2)
    assert threading.active_count() <= before + 1
