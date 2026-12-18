"""Create a fresh pair of offline demo repositories, leaving older runs untouched."""

from pathlib import Path
import shutil
import subprocess

SOURCE = Path(__file__).resolve().parent
DEST = SOURCE.parents[1] / "work" / "面试演示"
CASES = {
    "voice-replay": ["README.md", "engine.py", "events.jsonl", "expected.json", "replay.py", "test_engine.py"],
    "order-audit": ["README.md", "audit.py", "expected.csv", "ledger.sql", "report.sql", "test_report.py"],
}


def prepare(case, files):
    number = 1
    while True:
        path = DEST / f"{case}-{number:02d}"
        try:
            path.mkdir(parents=True)
            break
        except FileExistsError:
            number += 1

    for name in files:
        shutil.copyfile(SOURCE / case / name, path / name)
    (path / ".gitignore").write_text("__pycache__/\n*.pyc\n.DS_Store\n", encoding="utf-8")

    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                        "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid", *args],
                       cwd=path, check=True)

    git("init", "--quiet", "--template=", "-b", "main")
    git("add", "--", ".gitignore", *files)
    git("commit", "--quiet", "-m", "准备离线演示的初始代码和合成数据")
    return path


if __name__ == "__main__":
    for case, files in CASES.items():
        print(prepare(case, files))
