# S = 7402
"""Build submission/: every deliverable as a top-level file whose name begins with 7402.

    .venv/bin/python -m report.build                 # first: report/build/7402_report.pdf
    .venv/bin/python scripts/package_submission.py

Python modules cannot start with a digit, and tools need fixed names (Dockerfile, package.json,
alembic.ini), so the source tree keeps conventional names inside 7402_source.zip, under a
7402_source/ folder. The source archive is `git archive HEAD`, so commit first; the script
refuses to package a dirty tree. The AI usage log is local and uncommitted, so it is copied
from docs/ai_usage.md.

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
    "7402_openapi.json": "docs/openapi.json",
    "7402_api.md": "docs/api.md",
    "7402_assumptions.md": "docs/assumptions.md",
    "7402_interface_note.md": "docs/interface_note.md",
    "7402_check_calculation.md": "docs/check_calculation.md",
    "7402_cut_list.md": "docs/cut_list.md",
    "7402_architecture.md": "docs/architecture.md",
    "7402_cost_analysis.md": "docs/costs.md",
    "7402_cost_model.md": "costs/results.md",
    "7402_loadtest.md": "docs/loadtest.md",
    "7402_benchmark_comparison.md": "loadtest/results/comparison.md",
    "7402_dataset_findings.md": "docs/dataset_findings.md",
    "7402_ai_usage.md": "docs/ai_usage.md",
    "7402_submission_checklist.md": "docs/submission_checklist.md",
}
ZIPS = {
    "7402_dataset_analysis_outputs.zip": ["analysis/output"],
    "7402_benchmark_raw_results.zip": ["loadtest/results"],
    "7402_benchmark_plots.zip": ["loadtest/results/plots"],
}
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
    for name, dirs in ZIPS.items():
        with zipfile.ZipFile(OUT / name, "w", zipfile.ZIP_DEFLATED) as z:
            for d in dirs:
                for f in sorted((ROOT / d).rglob("*")):
                    if f.is_file():
                        z.write(f, f"{name[:-4]}/{f.relative_to(ROOT / d)}")

    errors = [f.name for f in OUT.iterdir() if not f.name.startswith("7402")]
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
