"""Build a deterministic source ZIP using an explicit allowlist. Run from checkout."""

from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
NAME = "checkpoint-runner-1.2.0"
FILES = (
    ".gitattributes", ".github/workflows/ci.yml", ".gitignore",
    "LICENSE", "README.md", "README.zh-CN.md", "VERIFICATION.md",
    "checkpoint_runner.py", "examples/batch.json", "examples/cycle.json",
    "examples/failure.json", "examples/inputs/events.txt", "examples/inputs/times.txt",
    "examples/inputs/trials.csv", "examples/interruption.json", "examples/trials.json",
    "examples/python.json", "examples/scripts/scale.py",
    "tests/test_cli.py", "tests/test_plan.py", "tests/test_python.py", "tools/package.py",
)


def main():
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    target = dist / (NAME + ".zip")
    temporary = target.with_suffix(".part")
    with ZipFile(temporary, "x") as archive:
        for relative in FILES:
            path = ROOT / relative
            if path.is_symlink() or not path.is_file():
                raise SystemExit(f"invalid source: {relative}")
            entry = ZipInfo(f"{NAME}/{relative}", date_time=(2026, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, path.read_bytes())
    with ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise SystemExit("archive integrity check failed")
    temporary.replace(target)
    line = sha256(target.read_bytes()).hexdigest() + "  " + target.name + "\n"
    target.with_suffix(".zip.sha256").write_text(line, encoding="ascii")
    print(line, end="")


if __name__ == "__main__":
    main()
