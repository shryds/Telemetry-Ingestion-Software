# S = 7402
"""Build submission/: the three files submitted, each beginning with 7402.

    7402_report.pdf   the report; Appendix F is the AI usage log (docs/ai_usage.md, local)
    7402_source.zip   `git archive HEAD`: source, tests, docs, OpenAPI, dataset CSV, results, scripts
    7402_README.md    the README

    .venv/bin/python -m report.build                 # first: report/build/7402_report.pdf
    .venv/bin/python scripts/package_submission.py

Python modules cannot start with a digit, and tools need fixed names (Dockerfile, package.json,
alembic.ini), so the source tree keeps conventional names inside 7402_source.zip, under a
7402_source/ folder. The source archive is `git archive HEAD`, so commit first; the script
refuses to package a dirty tree. The AI usage log is local and uncommitted; it reaches the
submission only through the report's appendix, so build the report after reviewing it.

Checks performed, and the build fails if any fails:
- every file in submission/ begins with 7402;
- every Markdown deliverable starts with "S = 7402";
- every committed text file whose format allows a comment carries S = 7402 near the top
  (exempt: JSON, lockfiles, CSV, images, requirements files, empty files).
"""
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "submission"

COPY = {
    "7402_README.md": "README.md",
    "7402_report.pdf": "report/build/7402_report.pdf",
}
REQUIRED_IN_SOURCE = ["dataset/telemetry_7402.csv", "docs/openapi.json", "docs/check_calculation.md",
                      "costs/results.md", "loadtest/results/comparison.md", "backend/tests", "e2e", "scripts"]
EXEMPT_SUFFIXES = {".json", ".csv", ".png", ".jpg", ".svg", ".ico", ".lock", ".gitkeep"}
EXEMPT_NAMES = {"package-lock.json", "package.json", "requirements.txt", "requirements-dev.txt", ".gitkeep"}


def git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def header_audit() -> tuple[int, list[str]]:
    checked, missing = 0, []
    for rel in git("ls-files").splitlines():
        p = ROOT / rel
        if rel.startswith("loadtest/results/") or p.suffix in EXEMPT_SUFFIXES or p.name in EXEMPT_NAMES or p.stat().st_size == 0:
            continue
        checked += 1
        if "7402" not in p.read_text(errors="replace")[:400]:
            missing.append(rel)
    return checked, missing


def main():
    if git("status", "--porcelain", "--untracked-files=no").strip():
        sys.exit("working tree has uncommitted changes; commit before packaging")
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir()
    for name, src in COPY.items():
        if not (ROOT / src).exists():
            sys.exit(f"missing {src} (build the report first: python -m report.build)")
        shutil.copy2(ROOT / src, OUT / name)
    head = git("rev-parse", "--short", "HEAD").strip()
    subprocess.run(["git", "archive", "--format=zip", "--prefix=7402_source/", "-o", str(OUT / "7402_source.zip"), "HEAD"],
                   cwd=ROOT, check=True)
    with zipfile.ZipFile(OUT / "7402_source.zip") as z:
        names = z.namelist()
    missing_src = [r for r in REQUIRED_IN_SOURCE if not any(n.startswith(f"7402_source/{r}") for n in names)]

    errors = [f.name for f in OUT.iterdir() if not f.name.startswith("7402")]
    errors += [f"not in 7402_source.zip: {m}" for m in missing_src]
    if (ROOT / "docs/ai_usage.md").stat().st_mtime > (ROOT / "report/build/7402_report.pdf").stat().st_mtime:
        errors.append("docs/ai_usage.md is newer than the report: rebuild it (python -m report.build)")
    errors += [f"{f.name}: no 'S = 7402' on line 1" for f in OUT.glob("*.md") if not f.read_text().startswith("S = 7402")]
    checked, missing = header_audit()
    errors += [f"source file without S = 7402 header: {m}" for m in missing]

    print(f"submission/ from commit {head}:")
    for f in sorted(OUT.iterdir()):
        print(f"  {f.name:40s} {f.stat().st_size:>12,} B")
    print(f"filenames starting with 7402: {sum(f.name.startswith('7402') for f in OUT.iterdir())}/{len(list(OUT.iterdir()))}")
    print(f"committed text files checked for S = 7402: {checked}, missing: {len(missing)}")
    if errors:
        sys.exit("FAILED:\n  " + "\n  ".join(errors))
    print("all checks passed")


if __name__ == "__main__":
    main()
