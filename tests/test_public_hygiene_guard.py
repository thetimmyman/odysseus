"""The public-hygiene guard flags internal ids and private hosts, and only those."""
import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_public_hygiene", ROOT / "scripts" / "check-public-hygiene.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

# Built from parts so this file never contains a literal match itself.
WORK_ID = "P" + "S-123"
HOST = "mini" + "pc"


def _repo(tmp_path, files):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)


def test_positive_control_flags_work_item_ids_and_private_hosts(tmp_path, capsys):
    _repo(tmp_path, {"a.md": f"see {WORK_ID} for details\n", "b.py": f'HOST = "{HOST}"\n'})
    assert guard.main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert f"a.md:1: work-item id: {WORK_ID}" in out
    assert f"b.py:1: private host: {HOST}" in out


def test_negative_control_clean_repo_and_lookalikes_pass(tmp_path, capsys):
    _repo(tmp_path, {
        "ok.md": "UTF-8, GPT-4, RFC-1234, DEPS-12, and a framework are fine.\n",
        "bin.dat": "x\0" + WORK_ID,
    })
    assert guard.main(["--root", str(tmp_path)]) == 0
    assert "clean" in capsys.readouterr().out


def test_allowlisted_path_is_skipped(tmp_path):
    _repo(tmp_path, {"docs/pr-blocker-audit.md": WORK_ID + "\n"})
    assert guard.main(["--root", str(tmp_path)]) == 0


def test_this_repository_is_clean():
    assert guard.main(["--root", str(ROOT)]) == 0
