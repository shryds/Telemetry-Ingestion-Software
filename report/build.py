# S = 7402
"""Build the final PDF report: report/report.md → HTML → PDF with headless Chrome.

    .venv/bin/pip install -r report/requirements.txt
    .venv/bin/python -m report.build          # writes report/build/7402_report.pdf

The main body and the appendices are printed separately so the main body's page count can be
checked against the 12-page limit; the build fails if it is exceeded. `<!-- include: path -->`
lines pull in a repository file (its S = 7402 line removed and headings demoted), so the
appendices always match the committed evidence. Appendix F reads the local, uncommitted
docs/ai_usage.md.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from markdown_it import MarkdownIt
from pypdf import PdfReader, PdfWriter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "build"
MAX_MAIN_PAGES = 12
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

md = MarkdownIt("commonmark", {"html": True}).enable("table")


def include(m: re.Match) -> str:
    text = (ROOT / m.group(1)).read_text()
    text = re.sub(r"\AS = 7402\s*\n", "", text)
    # Demote headings so an included document nests under its appendix heading.
    return re.sub(r"^(#{1,4}) ", lambda h: "#" * min(6, len(h.group(1)) + 2) + " ", text, flags=re.M)


def image(m: re.Match) -> str:
    alt, src, width = m.group(1), (HERE / m.group(2)).resolve(), m.group(3)
    return f'<img src="{src.as_uri()}" alt="{alt}" style="width:{width}">'


def html(body_md: str, title: str, footer: str) -> str:
    body_md = re.sub(r"<!-- include: (\S+) -->", include, body_md)
    body_md = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)\{width=([\d.]+%)\}", image, body_md)
    css = (HERE / "style.css").read_text() + f'@page {{ @bottom-right {{ content: "{footer} " counter(page); }} }}'
    return f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title><style>{css}</style></head><body>{md.render(body_md)}</body></html>"


def to_pdf(page_html: str, name: str) -> Path:
    src, pdf = OUT / f"{name}.html", OUT / f"{name}.pdf"
    src.write_text(page_html)
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={pdf}", src.as_uri()], check=True, capture_output=True, timeout=180)
    return pdf


def main():
    if not (ROOT / "docs/ai_usage.md").exists():
        sys.exit("docs/ai_usage.md (local, uncommitted) is required for Appendix F")
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir()
    main_md, appendix_md = (HERE / "report.md").read_text().split("<!-- APPENDICES -->")
    main_pdf = to_pdf(html(main_md, "7402 report", "7402 ·"), "main")
    appendix_pdf = to_pdf(html(appendix_md, "7402 report appendices", "7402 · Appendix page"), "appendices")
    pages = len(PdfReader(main_pdf).pages)
    writer = PdfWriter()
    for f in (main_pdf, appendix_pdf):
        writer.append(str(f))
    final = OUT / "7402_report.pdf"
    writer.write(final)
    total = len(PdfReader(final).pages)
    print(f"main body: {pages} pages (limit {MAX_MAIN_PAGES}); appendices: {total - pages}; total {total} → {final}")
    if pages > MAX_MAIN_PAGES:
        sys.exit(f"main body is {pages} pages, over the {MAX_MAIN_PAGES}-page limit")


if __name__ == "__main__":
    main()
