"""R5: experiment runs."""

from __future__ import annotations

import io
import sys

import pytest

from prov import cli, install, runs
from prov.reports import private

from .conftest import git

SCRIPT = """
import os, random, sys, pathlib
seed = int(sys.argv[sys.argv.index("--seed") + 1])
random.seed(seed)
pathlib.Path("results").mkdir(exist_ok=True)
pathlib.Path("results/out.txt").write_text(str([random.random() for _ in range(3)]))
pathlib.Path("results/run_id.txt").write_text(os.environ["PROV_RUN_ID"])
"""


@pytest.fixture
def project(store, repo, monkeypatch):
    (repo / "exp.py").write_text(SCRIPT)
    (repo / "config.toml").write_text("n = 3\n")
    (repo / ".gitignore").write_text("results/\n")
    install.init_project(store, str(repo), "proj", claude_md=False)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "exp")
    monkeypatch.chdir(repo)
    return repo


def do_run(store, repo, *extra, seed="5"):
    err = io.StringIO()
    entry, code = runs.run(
        store, "proj", str(repo), [sys.executable, "exp.py", "--seed", seed, *extra],
        configs=["config.toml"], outs=["results/out.txt"], tags=["paper"], err=err,
    )  # fmt: skip
    return entry, code, err.getvalue()


def test_run_records_everything_and_is_reproducible(store, project):
    a, code, err = do_run(store, project)
    b, _, _ = do_run(store, project)
    c, _, _ = do_run(store, project, seed="6")
    body = a["body"]
    assert code == 0 and body["exit_code"] == 0
    assert body["commit"] == git(project, "rev-parse", "HEAD") and body["dirty"] is False
    assert body["seeds"] == {"seed": "5"}
    assert body["configs"][0]["path"] == "config.toml"
    assert store.get_object(body["configs"][0]["content_obj"]) == b"n = 3\n"
    assert body["env"]["platform"] and body["env"]["prov_python"]
    assert body["duration_s"] >= 0 and body["tags"] == ["paper"]
    out_a = {o["path"]: o["sha256"] for o in body["outputs"]}
    out_b = {o["path"]: o["sha256"] for o in b["body"]["outputs"]}
    out_c = {o["path"]: o["sha256"] for o in c["body"]["outputs"]}
    assert out_a["results/out.txt"] == out_b["results/out.txt"] != out_c["results/out.txt"]
    assert (project / "results" / "run_id.txt").read_text() == c["id"]
    assert f"git checkout {body['commit']}" in body["repro"] and "exp.py --seed 5" in body["repro"]
    assert "reproduce with:" in err and "UNCOMMITTED" not in err


def test_dirty_tree_warns_loudly_and_stores_the_diff(store, project):
    (project / "exp.py").write_text(SCRIPT + "\n# tweak\n")
    entry, _, err = do_run(store, project)
    assert "UNCOMMITTED CHANGES" in err and "!!!!" in err
    assert entry["body"]["dirty"] is True
    assert b"# tweak" in store.get_object(entry["body"]["dirty_patch_obj"])
    assert "prov cat" in err


def test_exit_code_and_missing_seed(store, project, capsys):
    rc = cli.main(["run", "--", sys.executable, "-c", "import sys; sys.exit(3)"])
    assert rc == 3
    assert "no seed found" in capsys.readouterr().err
    entry = store.effective({"run"})[-1]
    assert entry["body"]["exit_code"] == 3


def test_seed_detection():
    seeds = runs.detect_seeds(
        ["python", "x.py", "--seed=1", "--np-seed", "2", "model.seed=3", "--other", "4"],
        {"PYTHONHASHSEED": "0", "PATH": "/bin"},
        ["9", "torch=8"],
    )
    assert seeds == {"env:PYTHONHASHSEED": "0", "seed": "1", "np-seed": "2", "model.seed": "3",
                     "declared:seed": "9", "declared:torch": "8"}  # fmt: skip
    assert runs.seed_conflicts(seeds) == ["--seed says seed=9 but the command uses seed=1"]


def test_run_report(store, project):
    do_run(store, project)
    text = private.run_report(store, "latest")
    assert "## Reproduce" in text and "results/out.txt" in text and "seed=5" in text


# ---- cases found by the independent review ----


def test_untracked_script_is_in_the_stored_diff_and_repro_applies_it_first(store, project):
    (project / "new_exp.py").write_text("print('new')\n")
    err = io.StringIO()
    entry, _ = runs.run(
        store, "proj", str(project), [sys.executable, "new_exp.py", "--seed", "5"],
        seeds=["3"], err=err,
    )  # fmt: skip
    body = entry["body"]
    patch = store.get_object(body["dirty_patch_obj"])
    assert b"new_exp.py" in patch and b"print('new')" in patch
    assert body["seeds"]["seed"] == "5" and body["seeds"]["declared:seed"] == "3"
    assert "--seed says seed=3 but the command uses seed=5" in err.getvalue()
    repro = body["repro"]
    assert repro.index("git checkout") < repro.index("git apply") < repro.index("new_exp.py")


def test_stored_diff_recreates_the_tree(store, project, tmp_path):
    import subprocess

    (project / "exp.py").write_text(SCRIPT + "\n# tweak\n")
    (project / "extra.txt").write_text("untracked\n")
    entry, _, _ = do_run(store, project)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project), str(clone)], check=True)
    patch = store.get_object(entry["body"]["dirty_patch_obj"])
    subprocess.run(["git", "-C", str(clone), "apply"], input=patch, check=True)
    assert (clone / "exp.py").read_text().endswith("# tweak\n")
    assert (clone / "extra.txt").read_text() == "untracked\n"


def test_env_seeds_are_part_of_the_reproduce_command(store, project, monkeypatch):
    monkeypatch.setenv("NUMPY_SEED", "11")
    entry, _, _ = do_run(store, project)
    assert "NUMPY_SEED=11 " in entry["body"]["repro"]
