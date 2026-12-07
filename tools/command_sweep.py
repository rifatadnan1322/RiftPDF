#!/usr/bin/env python3
"""Run every engine command against documents it builds itself.

    python tools/command_sweep.py           # all of them
    python tools/command_sweep.py --list    # just say what would run

Exits non-zero if anything fails, so continuous integration can depend on it.

This exists because the engine had 43 commands that worked on the machine they
were written on and had never been run anywhere else. Checking that by hand
finds real problems once and then rots. Checking it on every push does not.

Commands needing a tool this machine lacks are skipped and named, never failed:
a runner without Microsoft Office is not a broken build.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))

import pymupdf                                    # noqa: E402
import riftpdf_engine as engine                   # noqa: E402


def build_fixtures(work: Path) -> dict:
    """Everything the sweep needs, made from nothing."""
    base = work / "base.pdf"
    doc = pymupdf.open()
    for n in range(3):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 100), f"Chapter {n + 1}", fontname="hebo", fontsize=20)
        page.insert_text((72, 140), "Lorem ipsum dolor sit amet, consectetur adipiscing.",
                         fontname="helv", fontsize=12)
        page.insert_text((72, 160), "Contact: alice@example.com, phone 555-0100.",
                         fontname="helv", fontsize=12)
    doc.set_metadata({"title": "Sweep Fixture", "author": "tester"})
    doc.save(str(base))

    picture = work / "pic.png"
    doc[0].get_pixmap(dpi=100).save(str(picture))
    doc.close()

    form = work / "form.pdf"
    formdoc = pymupdf.open()
    page = formdoc.new_page(width=612, height=792)
    widget = pymupdf.Widget()
    widget.field_name = "fullname"
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.rect = pymupdf.Rect(72, 200, 320, 224)
    widget.field_value = ""
    page.add_widget(widget)
    formdoc.save(str(form))
    formdoc.close()

    table = work / "table.pdf"
    tabledoc = pymupdf.open()
    page = tabledoc.new_page(width=612, height=792)
    x0, y0, width, height, rows, cols = 72, 100, 140, 24, 4, 3
    for r in range(rows + 1):
        page.draw_line((x0, y0 + r * height), (x0 + cols * width, y0 + r * height))
    for c in range(cols + 1):
        page.draw_line((x0 + c * width, y0), (x0 + c * width, y0 + rows * height))
    for r in range(rows):
        for c in range(cols):
            page.insert_text((x0 + c * width + 6, y0 + r * height + 16),
                             f"r{r}c{c}", fontname="helv", fontsize=10)
    tabledoc.save(str(table))
    tabledoc.close()

    # A page that is purely an image, which is what OCR exists to handle.
    scan = work / "scan.pdf"
    drawn = pymupdf.open()
    page = drawn.new_page(width=612, height=792)
    page.insert_text((72, 130), "Searchable Document", fontname="hebo", fontsize=26)
    page.insert_text((72, 180), "The quick brown fox jumps over the lazy dog.",
                     fontname="helv", fontsize=14)
    raster = page.get_pixmap(dpi=200)
    drawn.close()
    scandoc = pymupdf.open()
    scandoc.new_page(width=612, height=792).insert_image(
        pymupdf.Rect(0, 0, 612, 792), pixmap=raster)
    scandoc.save(str(scan))
    scandoc.close()

    # RTF, so no library is needed to write an Office input.
    rtf = work / "test.rtf"
    backslash = chr(92)
    rtf.write_text("{" + backslash + "rtf1" + backslash + "ansi "
                   + "RiftPDF sweep." + backslash + "par}", encoding="utf-8")

    # A realistic colour scan, for the size search and greyscale.
    import scan_fixture
    scanned = scan_fixture.make(work / "scanned.pdf", 1)

    # Protected the way the encrypt command protects: an open password, a
    # different owner password, and copying and editing refused.
    locked = work / "locked.pdf"
    lockdoc = pymupdf.open(str(base))
    lockdoc.save(str(locked), encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 user_pw=LOCK_USER, owner_pw=LOCK_OWNER,
                 permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_ACCESSIBILITY)
    lockdoc.close()

    return {"base": base, "pic": picture, "form": form, "table": table,
            "scan": scan, "rtf": rtf, "scanned": scanned, "locked": locked}


def cases(fixtures: dict, work: Path) -> list:
    """Every command, with a payload that is actually valid for it."""
    base = str(fixtures["base"])
    out = lambda name: str(work / f"out_{name}.pdf")

    # A real span to rewrite, and a real word to redact.
    doc = pymupdf.open(base)
    heading = list(doc[0].search_for("Chapter 1")[0])
    email = list(doc[0].search_for("alice@example.com")[0])
    doc.close()

    return [
        ("info", {"input": base}, None),
        ("selftest", {}, None),
        ("audit_space", {"input": base}, None),
        ("metadata_set", {"input": base, "output": out("meta"),
                          "metadata": {"title": "New"}}, None),
        ("metadata_strip", {"input": base, "output": out("nometa")}, None),
        ("sanitize", {"input": base, "output": out("san")}, None),
        ("repair", {"input": base, "output": out("rep")}, None),
        ("linearize", {"input": base, "output": out("lin")}, None),
        ("compress", {"input": base, "output": out("comp"), "preset": "balanced"}, None),
        ("compress_target", {"input": base, "output": out("ct"),
                             "targetBytes": 120_000}, None),
        ("compress_target", {"input": str(fixtures["scanned"]), "output": out("ct_scan"),
                             "targetBytes": SCAN_TARGET}, None),
        ("compress_target", {"input": str(fixtures["scanned"]), "output": out("ct_scan_far"),
                             "targetBytes": SCAN_TARGET, "allowDamage": True}, None),
        ("compress", {"input": str(fixtures["locked"]), "output": out("comp_locked"),
                      "password": LOCK_USER}, None),
        ("compress_target", {"input": str(fixtures["locked"]), "output": out("ct_locked"),
                             "password": LOCK_USER, "targetBytes": 1_000}, None),
        ("compress", {"input": str(fixtures["scanned"]), "output": out("gray"),
                      "preset": "extreme", "grayscale": True}, None),
        ("split", {"input": base, "outputDir": str(work / "split"),
                   "mode": "every", "every": 1}, None),
        ("merge", {"inputs": [base, base], "output": out("merged")}, None),
        ("page_ops", {"input": base, "output": out("rot"),
                      "operations": [{"op": "rotate", "pages": "1", "degrees": 90}]}, None),
        ("encrypt", {"input": base, "output": out("enc"),
                     "userPassword": "pw123"}, None),
        ("decrypt", {"input": out("enc"), "output": out("dec"),
                     "password": "pw123"}, None),
        ("watermark", {"input": base, "output": out("wm"),
                       "kind": "text", "text": "DRAFT"}, None),
        ("page_numbers", {"input": base, "output": out("pn")}, None),
        ("header_footer", {"input": base, "output": out("hf"),
                           "header": {"left": "ACME", "center": "", "right": "{page}"},
                           "footer": {"left": "", "center": "confidential", "right": ""}},
         None),
        ("add_text", {"input": base, "output": out("at"),
                      "items": [{"page": 0, "rect": [100, 300, 400, 340],
                                 "text": "Added by add_text", "size": 14}]}, None),
        ("bookmarks_set", {"input": base, "output": out("bm"),
                           "bookmarks": [{"level": 1, "title": "One", "page": 1}]}, None),
        ("flatten", {"input": base, "output": out("flat")}, None),
        ("pdf_to_text", {"input": base, "output": str(work / "text.txt")}, None),
        ("reading_text", {"input": base}, None),
        ("pdf_to_images", {"input": base, "outputDir": str(work / "imgs"),
                           "dpi": 72}, None),
        ("extract_images", {"input": base, "outputDir": str(work / "exi")}, None),
        ("images_to_pdf", {"inputs": [str(fixtures["pic"])], "output": out("i2p")}, None),
        ("place_images", {"input": base, "output": out("pi"),
                          "items": [{"page": 0, "path": str(fixtures["pic"]),
                                     "rect": [72, 400, 300, 550]}]}, None),
        ("compare", {"inputA": base, "inputB": base}, None),
        ("accessibility_check", {"input": base}, None),
        ("accessibility_fix", {"input": base, "output": out("a11y"),
                               "title": "T", "language": "en"}, None),
        ("form_fields", {"input": str(fixtures["form"])}, None),
        ("form_fill", {"input": str(fixtures["form"]), "output": out("filled"),
                       "values": [{"name": "fullname", "value": "Alice"}]}, None),
        ("redact", {"input": base, "output": out("redacted"),
                    "areas": [{"page": 0, "rect": email}]}, None),
        ("redact_search", {"input": base, "output": out("rs"),
                           "terms": ["alice@example.com"]}, None),
        ("tables_to_excel", {"input": str(fixtures["table"]),
                             "output": str(work / "tables.xlsx")}, None),
        ("pdf_to_word", {"input": base, "output": str(work / "doc.docx")}, None),
        ("text_spans", {"input": base, "text": "Chapter",
                        "bbox": [72, 80, 300, 110], "page": 0}, None),
        ("text_edit", {"input": base, "output": out("te"),
                       "edits": [{"page": 0, "bbox": heading,
                                  "text": "Section One"}]}, None),
        ("ocr_layer", {"input": base, "output": out("ol"),
                       "words": [{"page": 0, "rect": [72, 300, 200, 316],
                                  "text": "welded"}]}, None),
        ("attachments", {"input": base, "output": out("att"), "action": "add",
                         "files": [str(fixtures["pic"])], "outputDir": str(work)}, None),
        ("ocr", {"input": str(fixtures["scan"]), "output": out("ocr")},
         "an OCR recogniser"),
        ("office_to_pdf", {"input": str(fixtures["rtf"]),
                           "output": out("office")}, "Office or LibreOffice"),
    ]


def skip_reason(command: str, caps: dict) -> str | None:
    """Why a command cannot run here, if it cannot. Absence is not failure."""
    if command == "ocr" and not (caps.get("tesseract") or caps.get("windowsocr")):
        return "no OCR recogniser on this machine"
    if command == "office_to_pdf" and not (caps.get("libreoffice") or caps.get("officecom")):
        return "no Office or LibreOffice on this machine"
    return None


SECRET = b"alice@example.com"
CONTROL = b"Lorem ipsum"


def check_redaction(work: Path) -> tuple[bool, str]:
    """Redaction has to remove the bytes, not draw a box over them.

    Two traps here, both of which produce a test that passes while the feature
    is broken. Searching the raw file proves nothing, because the streams are
    deflated and nothing is findable either way -- so read the decompressed
    content. And the fixture has the same text on all three pages while `redact`
    was asked to clear one rectangle on page one, so scanning the whole document
    finds the untouched copies and reports a failure that is not real. Check the
    page that was actually redacted.

    The control string guards the probe itself: if text that was NOT redacted
    has also vanished, the probe is blind and its verdict is worthless.
    """
    doc = pymupdf.open(str(work / "out_redacted.pdf"))
    page_one = doc[0].read_contents() or b""
    doc.close()
    if CONTROL not in page_one:
        return False, "control text missing, so the probe cannot see content at all"
    if SECRET in page_one:
        return False, "REDACTED TEXT IS STILL IN THE FILE"

    # redact_search covers every page, so the whole document must be clean.
    everywhere = pymupdf.open(str(work / "out_rs.pdf"))
    blob = bytearray()
    for number in range(everywhere.page_count):
        blob += everywhere[number].read_contents() or b""
    everywhere.close()
    if SECRET in blob:
        return False, "redact_search left the term on some page"
    return True, "gone from page one, and from every page via redact_search"


SCAN_TARGET = 45_000
LOCK_USER, LOCK_OWNER = "pw123", "owner456"


def check_protection_kept(work: Path, fixtures: dict, plan: list) -> tuple[bool, str]:
    """A protected PDF must never come back unprotected.

    PyMuPDF drops the encryption of a document opened with its password when
    it saves, and Ghostscript never writes any, so compression, watermarking,
    redaction, page edits and nearly every other command once handed back a
    copy anyone could open. Every command that writes a PDF from the base
    fixture runs again here on a protected copy of it, and so does merge. Each
    output has to refuse no password, open with the user password and with the
    owner password, and still refuse copying."""
    import pikepdf
    base, locked = str(fixtures["base"]), str(fixtures["locked"])
    exempt = {"encrypt", "decrypt"}
    outputs = [("compress", work / "out_comp_locked.pdf"),
               ("compress_target", work / "out_ct_locked.pdf")]
    rerun = work / "locked_runs"
    rerun.mkdir(exist_ok=True)
    runs = [(name, payload) for name, payload, _ in plan
            if name not in exempt and payload.get("input") == base
            and (name == "split" or str(payload.get("output", "")).endswith(".pdf"))]
    runs.append(("merge", {"inputs": [{"path": locked, "password": LOCK_USER}, base]}))
    for n, (name, payload) in enumerate(runs):
        payload = dict(payload, input=locked, password=LOCK_USER)
        if name == "split":
            payload["outputDir"] = str(rerun / f"split{n}")
        else:
            payload["output"] = str(rerun / f"{name}{n}.pdf")
        try:
            got = engine.run_command(name, payload)
        except Exception as exc:
            return False, f"{name} failed on a protected file: {str(exc)[:80]}"
        files = got.get("files") if name == "split" else [payload["output"]]
        outputs += [(name, Path(path)) for path in files]

    for name, path in outputs:
        if not path.exists():
            return False, f"{name} wrote nothing"
        doc = pymupdf.open(str(path))
        needs = doc.needs_pass
        doc.close()
        if not needs:
            return False, f"{name} OUTPUT OPENS WITHOUT THE PASSWORD"
        try:
            with pikepdf.open(str(path), password=LOCK_USER) as pdf:
                if len(pdf.pages) == 0:
                    return False, f"{name} output has no pages"
                if pdf.allow.extract or pdf.allow.modify_other:
                    return False, f"{name} lost the copy and edit restrictions"
            with pikepdf.open(str(path), password=LOCK_OWNER) as pdf:
                if not pdf.owner_password_matched:
                    return False, f"{name} no longer takes the owner password"
        except pikepdf.PasswordError:
            return False, f"{name} output does not open with the original passwords"
    commands = sorted({name for name, _ in outputs})
    return True, (f"{len(outputs)} outputs from {len(commands)} commands keep "
                  "both passwords and the restrictions")

def check_safe_floor(work: Path, fixtures: dict) -> tuple[bool, str]:
    """A target too small for the scan must stop where it still looks like the
    original unless the user chose to go further, and going further must then
    actually reach it.

    The 1.2 MB scan cannot get to SCAN_TARGET at 150 dpi, so the default run
    has to stop short, at no less than 150 dpi in colour, and say so with
    stoppedSafe; the allowDamage run has to get under the target."""
    import re
    safe = engine.run_command("compress_target", {
        "input": str(fixtures["scanned"]), "output": str(work / "safe_again.pdf"),
        "targetBytes": SCAN_TARGET})
    if not safe.get("stoppedSafe") or safe.get("hitTarget"):
        return False, f"did not stop at the safe floor: {safe.get('settings')}"
    dpi = int(re.match(r"(\d+) dpi", safe["settings"]).group(1))
    if dpi < 150 or "greyscale" in safe["settings"]:
        return False, f"went below the safe floor without being asked: {safe['settings']}"
    before, after = pymupdf.open(str(fixtures["scanned"])), pymupdf.open(str(work / "out_ct_scan.pdf"))
    same = before[0].get_text() == after[0].get_text()
    before.close()
    after.close()
    if not same:
        return False, "the OCR text layer changed"
    far = (work / "out_ct_scan_far.pdf").stat().st_size
    if far > SCAN_TARGET:
        return False, f"shrink further gave {far:,} bytes, over the {SCAN_TARGET:,} target"
    return True, (f"stopped at {safe['afterHuman']} ({safe['settings']}); "
                  f"shrink further reached {far:,} bytes")


def check_greyscale(work: Path, fixtures: dict) -> tuple[bool, str]:
    """Greyscale compression has to look like the page it came from.

    PyMuPDF's set_to_gray once relabelled colour JPEGs as grey without
    converting them, and every viewer drew the page stretched and striped.
    Nothing raised, so only comparing the pixels catches it."""
    import numpy as np

    def pixels(path):
        pix = pymupdf.open(str(path))[0].get_pixmap(dpi=40, colorspace=pymupdf.csGRAY)
        return np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w).astype(float)

    a, b = pixels(fixtures["scanned"]), pixels(work / "out_gray.pdf")
    h, w = min(a.shape[0], b.shape[0]), min(a.shape[1], b.shape[1])
    likeness = float(np.corrcoef(a[:h, :w].ravel(), b[:h, :w].ravel())[0, 1])
    return likeness > 0.6, f"likeness to the original {likeness:.2f}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="name the commands and stop")
    arguments = parser.parse_args()

    caps = engine.selftest()
    work = Path(tempfile.mkdtemp(prefix="riftpdf-sweep-"))
    try:
        fixtures = build_fixtures(work)
        plan = cases(fixtures, work)

        if arguments.list:
            for name, _, _ in plan:
                print(name)
            return 0

        print(f"\nRiftPDF command sweep  ({len(plan)} commands)")
        print("=" * 62)

        passed, skipped, failed = [], [], []
        for name, payload, _needs in plan:
            reason = skip_reason(name, caps)
            if reason:
                skipped.append((name, reason))
                print(f"  {name:<22} skipped, {reason}")
                continue
            try:
                engine.run_command(name, payload)
                passed.append(name)
                print(f"  {name:<22} ok")
            except Exception as exc:
                failed.append((name, str(exc).splitlines()[0][:100]))
                print(f"  {name:<22} FAILED  {str(exc).splitlines()[0][:100]}")

        # Behaviour, not just absence of an exception.
        print("-" * 62)
        checks = []
        if "redact" in passed:
            checks.append(("redaction removes data",) + check_redaction(work))
        if (work / "out_ct_scan.pdf").exists() and (work / "out_ct_scan_far.pdf").exists():
            checks.append(("size search stops safe",) + check_safe_floor(work, fixtures))
        checks.append(("protection is kept",) + check_protection_kept(work, fixtures, plan))
        if (work / "out_gray.pdf").exists():
            checks.append(("greyscale is not garbled",) + check_greyscale(work, fixtures))
        for label, ok, detail in checks:
            print(f"  {label:<22} {'ok' if ok else 'FAILED'}  {detail}")
            if not ok:
                failed.append((label, detail))

        print("=" * 62)
        print(f"  {len(passed)} passed, {len(skipped)} skipped, {len(failed)} failed")
        if failed:
            print("\n  FAILURES:")
            for name, detail in failed:
                print(f"    {name}: {detail}")
        print()
        return 1 if failed else 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
