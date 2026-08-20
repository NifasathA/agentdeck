"""Project identity: a session is named for its project, not its cwd."""

from agentdeckd import project


def make_repo(tmp_path, name="agentdeck", marker=".git"):
    root = tmp_path / name
    (root / "daemon" / "agentdeckd").mkdir(parents=True)
    (root / marker).mkdir() if marker == ".git" else (root / marker).write_text("")
    return root


def test_a_subdirectory_still_names_the_project(tmp_path):
    root = make_repo(tmp_path)
    assert project.project_label(str(root / "daemon" / "agentdeckd")) == "agentdeck"


def test_the_project_root_itself_works(tmp_path):
    root = make_repo(tmp_path)
    assert project.project_label(str(root)) == "agentdeck"


def test_a_checkout_outranks_a_subpackages_build_file(tmp_path):
    # daemon/ has its own pyproject.toml, but it is part of agentdeck.
    root = make_repo(tmp_path)
    (root / "daemon" / "pyproject.toml").write_text("")
    assert project.project_label(str(root / "daemon")) == "agentdeck"


def test_other_project_markers_count(tmp_path):
    root = make_repo(tmp_path, name="webapp", marker="package.json")
    assert project.project_label(str(root / "daemon")) == "webapp"


def test_a_directory_outside_any_project_uses_its_own_name(tmp_path):
    loose = tmp_path / "scratch"
    loose.mkdir()
    assert project.project_label(str(loose)) == "scratch"


def test_no_cwd_gives_no_label():
    assert project.project_label(None) is None
    assert project.project_label("") is None


def test_the_answer_is_cached(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    deep = str(root / "daemon" / "agentdeckd")
    assert project.project_label(deep) == "agentdeck"
    # A second call must not walk the filesystem again.
    monkeypatch.setattr(project.os.path, "exists", lambda p: (_ for _ in ()).throw(
        AssertionError("walked the filesystem twice")))
    assert project.project_label(deep) == "agentdeck"
