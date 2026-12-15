import subprocess

import pytest

from personal_agent.review import diff_size, review_tier


def test_docs_only_diffs_skip_review():
    assert review_tier(["README.md", "docs/guide.MDX"], 500, 40) == "skip"


def test_small_diffs_get_a_light_review_and_big_ones_a_full_one():
    assert review_tier(["src/a.py", "README.md"], 40, 40) == "light"
    assert review_tier(["src/a.py"], 41, 40) == "full"
    assert review_tier(["a.py", "b.py", "c.py", "d.py"], 4, 40) == "full"


def test_tiering_off():
    assert review_tier(["README.md"], 1, 0) == "full"
    assert review_tier([], 0, 40) == "full"


@pytest.mark.asyncio
async def test_diff_size_counts_commits_edits_and_new_files(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    git("add", "a.py")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "a")
    (tmp_path / "a.py").write_text("x = 1\ny = 3\n")
    (tmp_path / "new.md").write_text("one\ntwo\nthree")
    paths, lines = await diff_size(tmp_path, base)
    assert sorted(paths) == ["a.py", "new.md"]
    assert lines == 2 + 3
