"""`sandbox up|down <feature-id>`."""
from types import SimpleNamespace

from campaign import charter as fc
from sandbox import __main__ as cli


def test_up_and_down_cover_every_repo_and_profile(tmp_path, monkeypatch, capsys):
    d = tmp_path / "features" / "F1"
    d.mkdir(parents=True)
    (d / "charter.yaml").write_text("x")
    (d / "state.json").write_text('{"loop": {"commits": {"a": "abc"}}}')
    monkeypatch.setattr(fc, "validate", lambda *a: {"repos": {"a": {"sandbox": ["one", "two"]}}})
    ups, downs = [], []
    sb = SimpleNamespace(instance=SimpleNamespace(name="n", results_dir="r"), profile=SimpleNamespace(ports=[]),
                         backend=SimpleNamespace(ssh_command=lambda i: ["ssh"]))
    monkeypatch.setattr(cli, "up", lambda repo, **kw: ups.append((kw["name"], kw["commit"])) or sb)
    monkeypatch.setattr(cli, "down", lambda name: downs.append(name) or True)
    assert cli.main(["up", "F1", "--meta", str(tmp_path)]) == 0
    assert cli.main(["down", "F1", "--meta", str(tmp_path)]) == 0
    assert ups == [("f1-a-one", "abc"), ("f1-a-two", "abc")] and downs == ["f1-a-one", "f1-a-two"]
