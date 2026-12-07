#!/usr/bin/env python3
"""
RiftPDF engine — the PDF processing backend.

Speaks a tiny JSON-lines protocol on stdout so the Swift app can show live
progress:

    {"type":"progress","value":0.42,"message":"Recompressing images"}
    {"type":"result","...":"..."}         # exactly one, on success
    {"type":"error","message":"...","detail":"..."}

Usage:  riftpdf_engine.py <command> <json-payload-file>
"""

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback

import pymupdf
import pikepdf

# --------------------------------------------------------------------------
# protocol helpers
# --------------------------------------------------------------------------

# Where emitted messages go. The macOS app spawns this file as a subprocess and
# reads stdout; the Qt app imports it and calls commands on a worker thread, so
# the sink is swappable per thread.
_local = threading.local()


def emit(obj):
    sink = getattr(_local, "sink", None)
    if sink is not None:
        sink(obj)
        return
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def run_command(name, payload, on_progress=None):
    """Run a command in-process and return its result dictionary.

    Raises EngineError with the engine's own message on failure, so callers get
    the same wording users would see from the command line.
    """
    fn = COMMANDS.get(name)
    if fn is None:
        raise EngineError(f"Unknown command '{name}'")

    captured = {}

    def sink(obj):
        kind = obj.get("type")
        if kind == "progress":
            if on_progress:
                on_progress(obj.get("value", 0.0), obj.get("message", ""))
        elif kind == "result":
            captured.update(obj)
        elif kind == "error":
            captured["__error__"] = obj

    previous = getattr(_local, "sink", None)
    _local.sink = sink
    try:
        _dispatch(name, fn, payload)
    except EngineError:
        raise
    except Exception as exc:
        raise EngineError(str(exc)) from exc
    finally:
        _local.sink = previous

    if "__error__" in captured:
        raise EngineError(captured["__error__"].get("message", "Engine error"))
    captured.pop("type", None)
    return captured


def selftest():
    return {
        "ok": True,
        "pymupdf": pymupdf.version[0],
        "pikepdf": pikepdf.__version__,
        "libreoffice": bool(which("soffice") or which("libreoffice")
                            or os.path.exists("/Applications/LibreOffice.app")
                            or os.path.exists(r"C:\Program Files\LibreOffice\program\soffice.exe")),
        "platform": sys.platform,
        "ghostscript": bool(which("gs")),
        "qpdf": bool(which("qpdf")),
        "tesseract": bool(which("tesseract")),
        "windowsocr": windows_ocr_available(),
        "officecom": office_com_available(),
        "layered": mrc_available(),
        "jbig2": jbig2_available(),
    }


def progress(value, message=""):
    emit({"type": "progress", "value": max(0.0, min(1.0, float(value))), "message": message})


def result(**kwargs):
    payload = {"type": "result"}
    payload.update(kwargs)
    emit(payload)


class EngineError(Exception):
    pass


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def open_doc(path, password=None):
    try:
        doc = pymupdf.open(path)
    except Exception as e:
        raise EngineError(f"Could not open {os.path.basename(path)}: {e}")
    if doc.needs_pass:
        if not password or not doc.authenticate(password):
            raise EngineError("This PDF is password protected. Supply the open password.")
    return doc


def parse_pages(spec, page_count):
    """'1-3,7,9-' (1-based, inclusive) -> sorted list of 0-based indices."""
    if not spec or str(spec).strip().lower() in ("all", "*", ""):
        return list(range(page_count))
    out = set()
    for chunk in str(spec).replace(" ", "").split(","):
        if not chunk:
            continue
        if "-" in chunk:
            a, _, b = chunk.partition("-")
            start = int(a) - 1 if a else 0
            end = int(b) - 1 if b else page_count - 1
            for i in range(max(0, start), min(page_count - 1, end) + 1):
                out.add(i)
        else:
            i = int(chunk) - 1
            if 0 <= i < page_count:
                out.add(i)
    return sorted(out)


def save_optimised(doc, out_path, linear=True):
    """Save with every safe space saving switch pymupdf offers."""
    kwargs = dict(garbage=4, deflate=True, deflate_images=True,
                  deflate_fonts=True, clean=True, pretty=False)
    try:
        doc.save(out_path, linear=linear, **kwargs)
    except Exception:
        doc.save(out_path, **kwargs)


def is_protected(path, password=None):
    """True when the file carries encryption: an open password, or only an
    owner password that restricts printing, copying or editing. False for
    anything that is not a PDF at all, such as a Word document."""
    try:
        with pikepdf.open(path, password=password or "") as pdf:
            return bool(pdf.is_encrypted)
    except pikepdf.PasswordError:
        return True
    except Exception:
        pass
    # qpdf could not read it; MuPDF repairs more, so ask it before deciding.
    try:
        doc = pymupdf.open(path)
    except Exception:
        return False
    try:
        return bool(doc.needs_pass or doc.is_encrypted)
    finally:
        doc.close()


def write_with_encryption_of(original, password, plain, out, extra=None):
    """Write plain to out, encrypted exactly as original is.

    PyMuPDF drops the encryption of an authenticated document when it saves
    it, and Ghostscript never writes any. qpdf's copy-encryption carries over
    the original's encryption dictionary and key, so the result opens with the
    same user and owner passwords and keeps the same permissions, even when
    only the user password was supplied. extra adds qpdf job options, such as
    linearisation. Raises rather than leave out unprotected."""
    original, plain, out = os.fspath(original), os.fspath(plain), os.fspath(out)
    try:
        job = pikepdf.Job({
            "inputFile": plain,
            "outputFile": out,
            "copyEncryption": original,
            "encryptionFilePassword": password or "",
            **(extra or {}),
        })
        job.run()
        if job.exit_code not in (0, 3):   # 3: finished with warnings
            raise RuntimeError(f"qpdf exited with {job.exit_code}")
        if not is_protected(out):
            raise RuntimeError("the written file is not encrypted")
        with pikepdf.open(out, password=password or "") as check:
            check.pages[0]                # opens and decrypts with the password
    except Exception as e:
        if os.path.exists(out):
            os.remove(out)
        raise EngineError(
            "Could not keep this PDF's password protection on the new copy, "
            f"so nothing was written: {e}")


# Commands whose purpose is to change the protection itself.
PROTECTION_EXEMPT = {"encrypt", "decrypt"}


def _protection_source(name, payload):
    """(path, password) of the protected PDF this command reads, or None.

    A merge of several files takes the protection of the first protected one."""
    if name in PROTECTION_EXEMPT:
        return None
    if name == "merge":
        for item in payload.get("inputs") or []:
            path = item if isinstance(item, (str, os.PathLike)) else item.get("path")
            pw = None if isinstance(item, (str, os.PathLike)) else item.get("password")
            if path and is_protected(path, pw):
                return path, pw
        return None
    for key, pw in (("input", payload.get("password")), ("base", None)):
        path = payload.get(key)
        if isinstance(path, (str, os.PathLike)) and is_protected(path, pw):
            return path, pw
    return None


def _writes_pdf(name, payload):
    out = payload.get("output")
    return name == "split" or (
        isinstance(out, (str, os.PathLike)) and os.fspath(out).lower().endswith(".pdf"))


def _dispatch(name, fn, payload):
    """Run a command, then give every PDF it wrote the protection of the PDF it
    read.

    Nearly every command saves through PyMuPDF, which drops the encryption of a
    document opened with its password, so a protected file used to come back
    unprotected from watermarking, redaction, page edits and the rest. Fixing
    that here covers every command, including ones written later. The result
    is held back until the protection is on, and a command that cannot keep it
    fails instead of handing back an open copy."""
    source = _protection_source(name, payload) if _writes_pdf(name, payload) else None
    if source is None:
        fn(payload)
        return

    previous = getattr(_local, "sink", None)

    def forward(obj):
        if previous is not None:
            previous(obj)
        else:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    held, failed = [], []

    def hold(obj):
        kind = obj.get("type")
        if kind == "result":
            held.append(obj)
            return
        if kind == "error":
            failed.append(obj)
        forward(obj)

    _local.sink = hold
    try:
        fn(payload)
    finally:
        _local.sink = previous
    if failed:
        for obj in held:
            forward(obj)
        return

    if name == "split":
        outputs = [f for obj in held for f in obj.get("files") or []
                   if os.fspath(f).lower().endswith(".pdf")]
    else:
        outputs = [payload["output"]]
    original, password = source
    extra = {"linearize": "", "objectStreams": "generate"} if name == "linearize" else None
    for out in outputs:
        if not os.path.exists(out) or is_protected(out):
            continue
        plain = os.fspath(out) + ".plain.pdf"
        os.replace(out, plain)
        try:
            write_with_encryption_of(original, password, plain, out, extra)
        finally:
            if os.path.exists(plain):
                os.remove(plain)

    if name == "merge":
        for obj in held:
            obj["note"] = " ".join(filter(None, [
                obj.get("note"),
                f"The merged file is protected like {os.path.basename(os.fspath(original))}: "
                "it opens with that file's password."]))
    for obj in held:
        forward(obj)


# A GUI app inherits a minimal PATH — from launchd on macOS, and on Windows the
# installers below often do not touch PATH at all — so look in the usual places.
WINDOWS = sys.platform == "win32"

EXTRA_TOOL_DIRS = [
    "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin",
] if not WINDOWS else [
    r"C:\Program Files\gs",
    r"C:\Program Files\qpdf\bin",
    r"C:\Program Files\Tesseract-OCR",
    r"C:\Program Files\LibreOffice\program",
    r"C:\Program Files (x86)\LibreOffice\program",
]

# Ghostscript ships as gswin64c.exe on Windows, so plain "gs" never resolves.
TOOL_ALIASES = {
    "gs": ["gswin64c", "gswin32c", "gs"],
    "soffice": ["soffice"],
    "tesseract": ["tesseract"],
    "qpdf": ["qpdf"],
}


def which(name):
    for candidate_name in TOOL_ALIASES.get(name, [name]):
        found = shutil.which(candidate_name)
        if found:
            return found
        for directory in EXTRA_TOOL_DIRS:
            if not os.path.isdir(directory):
                continue
            # Ghostscript installs under a versioned folder: gs\gs10.03.1\bin
            search = [directory]
            if WINDOWS and directory.endswith("gs"):
                search += [os.path.join(directory, entry, "bin")
                           for entry in os.listdir(directory)]
            for folder in search:
                for suffix in ("", ".exe", ".com"):
                    path = os.path.join(folder, candidate_name + suffix)
                    if os.path.isfile(path) and os.access(path, os.X_OK):
                        return path
    return None


# --------------------------------------------------------------------------
# inspect
# --------------------------------------------------------------------------

def cmd_info(p):
    doc = open_doc(p["input"], p.get("password"))
    md = doc.metadata or {}
    images, fonts = set(), set()
    for pno in range(doc.page_count):
        for img in doc.get_page_images(pno, full=True):
            images.add(img[0])
        for f in doc.get_page_fonts(pno, full=True):
            fonts.add((f[3], f[2], bool(f[1] not in ("n/a", "", None))))
    pages = []
    for i, page in enumerate(doc):
        r = page.rect
        pages.append({"index": i, "width": round(r.width, 2), "height": round(r.height, 2),
                      "rotation": page.rotation})
    size = os.path.getsize(p["input"])
    result(
        pageCount=doc.page_count,
        fileSize=size,
        fileSizeHuman=human(size),
        encrypted=bool(doc.needs_pass) or doc.is_encrypted,
        hasForm=bool(doc.is_form_pdf),
        imageCount=len(images),
        fonts=[{"name": n, "type": t, "embedded": e} for (n, t, e) in sorted(fonts)],
        pages=pages,
        metadata={k: (v or "") for k, v in md.items()},
        hasXMP=bool(doc.xref_xml_metadata() if hasattr(doc, "xref_xml_metadata") else 0),
        toc=[{"level": lvl, "title": title, "page": pg} for lvl, title, pg in doc.get_toc()],
    )


# --------------------------------------------------------------------------
# compress
# --------------------------------------------------------------------------

PRESETS = {
    # name:        (target dpi, jpeg quality, ghostscript preset)
    "light":       (200, 85, "/printer"),
    "balanced":    (150, 72, "/ebook"),
    "aggressive":  (110, 58, "/ebook"),
    "extreme":     (72,  42, "/screen"),
}


def _highest_image_dpi(doc):
    """Effective resolution of the highest-resolution image, as placed on the
    page. An image is only worth resampling relative to the size it is drawn."""
    best = 0
    seen = set()
    for pno in range(doc.page_count):
        page = doc[pno]
        for info in doc.get_page_images(pno, full=True):
            xref, width, height = info[0], info[2], info[3]
            if xref in seen or not width or not height:
                continue
            seen.add(xref)
            try:
                rects = page.get_image_rects(xref)
            except Exception:
                rects = []
            for rect in rects:
                if rect.width > 1 and rect.height > 1:
                    best = max(best, width / (rect.width / 72.0),
                               height / (rect.height / 72.0))
    return int(best)


def _recompress_images(doc, target_dpi, quality, grayscale=False, report=None,
                       bitonal=True, lossy=True):
    """Downsample and re-encode the raster images in the document.

    Uses PyMuPDF's own bulk rewriter. Replacing images one at a time by hand
    silently produced blank pages: a replaced image has to stay wired into the
    page resources and content stream, which Page.replace_image handles and a
    naive loop does not.
    """
    if report:
        report(0.15, "Recompressing images")
    target = max(16, int(target_dpi))

    def rewrite(dpi):
        doc.rewrite_images(
            dpi_threshold=dpi + 1,
            dpi_target=dpi,
            quality=int(quality),
            lossy=lossy, lossless=True, bitonal=bitonal, color=True, gray=True,
            set_to_gray=bool(grayscale),
        )

    # An image is only eligible when its resolution exceeds the threshold, so a
    # scan already at the preset's DPI came through untouched and the file
    # barely moved. Cap the target just under the document's own resolution so
    # the pass always runs and the preset's quality setting is what decides the
    # size — rather than stepping the DPI down, which made light presets come
    # out smaller than aggressive ones.
    highest = _highest_image_dpi(doc)
    # -2 not -1: eligibility is a strict "greater than", so the threshold
    # (effective + 1) has to land below the document's own resolution.
    effective = target if highest <= 0 else min(target, max(36, highest - 2))

    try:
        rewrite(effective)
    except Exception as exc:
        # Record it rather than swallowing: without this pass a file with no
        # Ghostscript available will barely shrink at all.
        _recompress_images.last_error = str(exc)
        emit({"type": "progress", "value": 0.5,
              "message": f"Image recompression unavailable: {exc}"})
        return 0
    _recompress_images.last_error = None
    if grayscale:
        _repair_gray_jpegs(doc, quality)
    if report:
        report(0.9, "Recompressing images")
    return 0


_recompress_images.last_error = None


def _jpeg_components(data):
    """Number of colour components a JPEG stream holds, from its frame header."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return data[i + 9]
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def _repair_gray_jpegs(doc, quality):
    """Make every colour JPEG in a greyscale pass really greyscale.

    PyMuPDF's set_to_gray relabels a JPEG as one-channel grey but leaves the
    data three-channel, so every viewer read colour bytes as grey: pages came
    out stretched three times across, in stripes. That was what every
    greyscale rung of "Pick a size" produced. Re-encode them as true grey."""
    from PIL import Image
    for xref in range(1, doc.xref_length()):
        try:
            if doc.xref_get_key(xref, "Subtype")[1] != "/Image":
                continue
            if "DCTDecode" not in doc.xref_get_key(xref, "Filter")[1]:
                continue
            if doc.xref_get_key(xref, "Decode")[0] != "null":
                continue
            raw = doc.xref_stream_raw(xref)
            if _jpeg_components(raw) != 3:
                continue
            buf = io.BytesIO()
            Image.open(io.BytesIO(raw)).convert("L").save(
                buf, "JPEG", quality=int(quality), optimize=True)
            doc.update_stream(xref, buf.getvalue(), compress=False)
            doc.xref_set_key(xref, "Filter", "/DCTDecode")
            doc.xref_set_key(xref, "DecodeParms", "null")
            doc.xref_set_key(xref, "ColorSpace", "/DeviceGray")
        except Exception:
            continue


def _compress_pass(src, out, dpi, quality, grayscale, gs_preset,
                   password=None, subset_fonts=True, strip_metadata=False,
                   flatten=False, use_gs=True, report=None, layered=None):
    """One complete compression attempt. Returns the resulting file size.

    layered, when given, is (prepared scans, rung index): the scanned pages are
    swapped for their layers first, and the ordinary pass then handles every
    other image at the rung's photo settings."""
    def say(frac, msg):
        if report:
            report(frac, msg)

    # Every save below writes an unencrypted file; the original's protection
    # goes back on at the end.
    original = src
    protected = is_protected(src, password)

    stage0 = None
    if layered:
        prepared, rung = layered
        say(0.02, "Rebuilding scanned pages")
        stage0 = out + ".stage0.pdf"
        mrc_apply(src, stage0, prepared, rung, password)
        src = stage0
        # Ghostscript would decode the stencils and store them again, larger.
        use_gs = False

    say(0.04, "Opening document")
    doc = open_doc(src, password)

    # The layers are already encoded at the rung's settings. PyMuPDF's rewriter
    # re-encodes every JPEG it is allowed to touch, resampled or not, so left
    # alone it would compress the photos and paper a second time, and resample
    # the stencils that hold the text.
    _recompress_images(doc, dpi, quality, grayscale,
                       report=lambda f, m: say(0.05 + 0.65 * f, m),
                       bitonal=not layered, lossy=not layered)

    if subset_fonts:
        say(0.74, "Subsetting fonts")
        try:
            doc.subset_fonts(verbose=False)
        except Exception:
            pass

    if strip_metadata:
        doc.set_metadata({})
        try:
            doc.del_xml_metadata()
        except Exception:
            pass

    if flatten:
        say(0.80, "Flattening annotations")
        try:
            doc.bake()
        except Exception:
            pass

    say(0.84, "Rebuilding file")
    stage1 = out + ".stage1.pdf"
    save_optimised(doc, stage1)
    page_count = doc.page_count
    doc.close()

    best, best_size = stage1, os.path.getsize(stage1)

    gs = which("gs")
    if gs and use_gs:
        say(0.90, "Ghostscript optimisation pass")
        gs_out = out + ".stage2.pdf"
        try:
            subprocess.run(
                [gs, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.7",
                 f"-dPDFSETTINGS={gs_preset}", "-dNOPAUSE", "-dQUIET", "-dBATCH",
                 "-dDetectDuplicateImages=true", "-dCompressFonts=true",
                 "-dSubsetFonts=true", f"-dColorImageResolution={dpi}",
                 f"-dGrayImageResolution={dpi}", f"-dMonoImageResolution={max(dpi, 300)}",
                 f"-sOutputFile={gs_out}", stage1],
                check=True, capture_output=True, timeout=600)
            if os.path.exists(gs_out) and 0 < os.path.getsize(gs_out) < best_size:
                chk = pymupdf.open(gs_out)
                ok = chk.page_count == page_count
                chk.close()
                if ok:
                    best, best_size = gs_out, os.path.getsize(gs_out)
        except Exception:
            pass

    say(0.97, "Finishing")
    if os.path.exists(out):
        os.remove(out)
    try:
        if protected:
            write_with_encryption_of(original, password, best, out)
        else:
            shutil.move(best, out)
    finally:
        for leftover in (out + ".stage0.pdf", out + ".stage1.pdf", out + ".stage2.pdf"):
            if os.path.exists(leftover):
                os.remove(leftover)
    return os.path.getsize(out)


# --------------------------------------------------------------------------
# scanned pages: layered compression
# --------------------------------------------------------------------------
#
# A scanned page is one photograph of a sheet of paper, so an ordinary
# compressor can only make the whole photograph blurrier, and a 5 MB scan
# brought down to 100 KB that way is unreadable. Most of a document scan is not
# photographic at all, though: it is paper, plus ink in a few colours. Each
# scanned image is replaced, in place, by a small drawing in three layers:
#
#   1. the paper and anything that is neither ink nor photograph, at very low
#      resolution -- or nothing at all, when the page is plain paper
#   2. photographs, as their own moderate-resolution crops
#   3. the ink, as sharp 1-bit stencils at 150-200 dpi, one per ink colour
#
# The stencils are compressed losslessly with JBIG2 (riftpdf_jbig2, a small C
# extension in engine/jbig2), or with CCITT G4 where that is not installed.
# JBIG2's lossy symbol mode is deliberately not used: it swaps characters that
# look alike, the scanner fault that turned 6s into 8s on building plans.
# Text layers, annotations and links are untouched: only the image changes.
#
# Text below 150 dpi breaks up -- thin strokes go missing and "4.2" starts to
# read as "4,2" -- so no rung goes lower.

MRC_RUNGS = [
    {"mask_dpi": 200, "bg_dpi": 40, "bg_quality": 70, "photo_dpi": 150, "photo_quality": 62},
    {"mask_dpi": 200, "bg_dpi": 30, "bg_quality": 55, "photo_dpi": 120, "photo_quality": 52},
    # text resolution matters most, so it is the last thing given up
    {"mask_dpi": 200, "bg_dpi": 20, "bg_quality": 40, "photo_dpi": 90, "photo_quality": 40},
    {"mask_dpi": 150, "bg_dpi": 30, "bg_quality": 50, "photo_dpi": 100, "photo_quality": 45},
    {"mask_dpi": 150, "bg_dpi": 20, "bg_quality": 40, "photo_dpi": 80, "photo_quality": 36},
]
MRC_MIN_PIXELS = 600_000        # smaller images are not page scans
MRC_MIN_DPI = 120               # below this there is no sharper text to keep
MRC_MIN_COVER = 0.5             # share of the page the image has to cover
MRC_WORK_DPI = 300              # finer scans are analysed at this resolution
MRC_INK_THRESHOLD = 212         # luminance at which a pixel may be ink
MRC_WHITE_POINT = 232           # background lighter than this becomes paper


def mrc_available():
    """Layered compression needs numpy and OpenCV, which pdf2docx already
    brings in. Checked rather than assumed, so a stripped-down build degrades to
    ordinary compression instead of failing."""
    try:
        import numpy  # noqa: F401
        import cv2  # noqa: F401
        return True
    except Exception:
        return False


def jbig2_available():
    try:
        import riftpdf_jbig2  # noqa: F401
        return True
    except Exception:
        return False


def _mrc_mask_bytes(bits):
    """Encode a stencil (bool array, True = ink). Returns (data, kind)."""
    import numpy as np
    h, w = bits.shape
    try:
        import riftpdf_jbig2
        return riftpdf_jbig2.encode_generic(np.packbits(bits, axis=1).tobytes(), w, h), "jbig2"
    except ImportError:
        pass
    from PIL import Image, TiffImagePlugin
    im = Image.fromarray(np.where(bits, 0, 255).astype(np.uint8)).convert("1")
    buf = io.BytesIO()
    previous = TiffImagePlugin.WRITE_LIBTIFF
    TiffImagePlugin.WRITE_LIBTIFF = True
    try:
        im.save(buf, "TIFF", compression="group4", tiffinfo={278: h})    # one strip
    finally:
        TiffImagePlugin.WRITE_LIBTIFF = previous
    buf.seek(0)
    tags = Image.open(buf).tag_v2
    offsets, counts = tags[273], tags[279]
    if len(offsets) != 1:
        raise EngineError("CCITT encoder produced more than one strip")
    return buf.getvalue()[offsets[0]:offsets[0] + counts[0]], "g4"


def _mrc_jpeg(arr, quality, gray):
    from PIL import Image
    im = Image.fromarray(arr)
    im = im.convert("L") if gray else im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=int(quality), optimize=True, subsampling=2)
    return buf.getvalue()


def _mrc_luminance(rgb):
    return 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]


def _mrc_normalise(rgb, dpi):
    """Flatten the paper to white: divide by a smooth estimate of the paper
    colour, so tint, shading and uneven lighting all disappear.

    The estimate only follows the paper. Anything much darker than the page's
    own paper level -- a photo, a filled logo, a shaded table header -- is a
    hole filled from the paper around it; otherwise a photo would be divided by
    itself and come out bleached."""
    import numpy as np
    import cv2
    h, w = rgb.shape[:2]
    f = max(1, int(round(dpi / 25)))                  # ~25 dpi working copy
    small = cv2.resize(rgb, (max(1, w // f), max(1, h // f)), interpolation=cv2.INTER_AREA)
    k = max(3, int(dpi / 25 * 0.25) | 1)
    paper = cv2.dilate(small, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    pl = _mrc_luminance(paper.astype(np.float32))
    level = np.percentile(pl, 90)
    hole = (pl < level * 0.90).astype(np.uint8)
    hole = cv2.dilate(hole, np.ones((3, 3), np.uint8))
    if hole.any() and hole.mean() < 0.9:
        paper = cv2.inpaint(paper, hole, 5, cv2.INPAINT_TELEA)
    paper = cv2.medianBlur(paper, 5)
    paper = cv2.GaussianBlur(paper, (0, 0), 2)
    paper = cv2.resize(paper, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    paper = np.maximum(paper, 40)
    return np.clip(rgb.astype(np.float32) * (255.0 / paper), 0, 255)


def _mrc_find_photos(L, dpi, min_mm=12):
    """Rectangles (x0, y0, x1, y1) in pixels that hold continuous-tone content.
    Text is mostly paper and ink with thin edges; a photo is mostly mid-tones."""
    import numpy as np
    import cv2
    tile = max(8, int(dpi / 12))                      # ~2 mm tiles
    h, w = L.shape
    th, tw = h // tile, w // tile
    if th == 0 or tw == 0:
        return []
    mid = ((L > 45) & (L < 215)).astype(np.float32)
    frac = cv2.resize(mid[:th * tile, :tw * tile], (tw, th), interpolation=cv2.INTER_AREA)
    m = (frac > 0.55).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    rects = []
    min_tiles = max(2, int(min_mm / 25.4 * dpi / tile))
    pad = tile // 2                    # the tile grid can clip a photo's edge
    for i in range(1, n):
        x, y, ww, hh, area = stats[i]
        if ww >= min_tiles and hh >= min_tiles and area >= 0.4 * ww * hh:
            rects.append((max(0, x * tile - pad), max(0, y * tile - pad),
                          min(w, (x + ww) * tile + pad), min(h, (y + hh) * tile + pad)))
    return rects


def _mrc_neutral_levels(levels, sizes):
    """Grey levels the neutral ink actually uses, one vote per stroke.

    Counting pixels lets a page of black body text outvote a single grey
    address line, which then gets painted half black and half pale. Counting
    strokes gives every tone used by more than a handful of letters a level of
    its own."""
    import numpy as np
    import cv2
    idx = np.clip(levels, 0, 255).astype(int)
    hist = np.bincount(idx, minlength=256).astype(np.float32)
    area = np.bincount(idx, weights=sizes, minlength=256)
    smooth = cv2.GaussianBlur(hist.reshape(1, -1), (0, 0), 6).ravel()
    out = []
    for v in np.argsort(-smooth):
        if smooth[v] <= 1e-3:
            break
        if smooth[v] < smooth[max(0, v - 1)] or smooth[v] < smooth[min(255, v + 1)]:
            continue                                   # not a peak
        window = slice(max(0, v - 15), min(256, v + 16))
        if hist[window].sum() < 4 and area[window].sum() < 1500:
            continue                                   # a few specks, not a tone
        if all(abs(int(v) - o) >= 28 for o in out):
            out.append(int(v))
    return sorted(out)


def _mrc_ink_colours(norm, ink, peak, dpi, max_colours=4):
    """Give each ink pixel one of a few flat colours.

    Neutral ink is graded by how dark its stroke is at its darkest, not by the
    pixel itself: the soft edge of a black letter stays black, while a pale
    grey rule gets a grey of its own. Coloured ink is clustered in RGB. Then
    every pixel takes the colour most of its neighbourhood has, so the coloured
    fringe a scanner leaves on the edge of a letter goes with the letter
    instead of becoming a colour of its own."""
    import numpy as np
    import cv2
    ys, xs = np.nonzero(ink)
    if len(ys) == 0:
        return np.full(ink.shape, -1, np.int8), np.zeros((0, 3), np.float32)
    vals = norm[ys, xs]
    cpx = vals.max(1) - vals.min(1)
    level = (255.0 - peak[ys, xs]).astype(np.float32)
    rng = np.random.default_rng(0)

    n, comp = cv2.connectedComponents(ink.astype(np.uint8), connectivity=8)
    cid = comp[ys, xs]
    size = np.bincount(cid, minlength=n).astype(np.float32)
    clevel = np.full(n, 255.0, np.float32)
    np.minimum.at(clevel, cid, level)
    cchroma = np.bincount(cid, weights=cpx, minlength=n) / np.maximum(size, 1)
    neutral = (cchroma < 35) & (size > 0)
    neutral[0] = False

    centres = [np.array([v, v, v], np.float32)
               for v in _mrc_neutral_levels(clevel[neutral], size[neutral])]
    if not centres:
        v = float(np.median(level))
        centres.append(np.array([v, v, v], np.float32))
    n_neutral = len(centres)

    core = cv2.erode(ink.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    cp = norm[core]
    cp = cp[(cp.max(1) - cp.min(1)) >= 40] if len(cp) else cp
    if len(cp) > 200:
        if len(cp) > 60000:
            cp = cp[rng.choice(len(cp), 60000, replace=False)]
        k = min(max_colours, max(1, len(cp) // 2000))
        _, lab, cen = cv2.kmeans(cp.astype(np.float32), k, None,
                                 (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0),
                                 3, cv2.KMEANS_PP_CENTERS)
        for i, c in enumerate(cen):
            if (lab.ravel() == i).sum() < 150:
                continue
            if all(np.linalg.norm(c - d) > 70 for d in centres[n_neutral:]):
                centres.append(c)
    centres = np.array(centres, np.float32)

    which = np.argmin(np.linalg.norm(vals[:, None, :] - centres[None, :, :], axis=2), 1)
    weak = (cpx < 35) | (which < n_neutral)
    which[weak] = np.argmin(np.abs(level[weak, None] - centres[None, :n_neutral, 0]), 1)
    labels = np.full(ink.shape, -1, np.int8)
    labels[ys, xs] = which

    # neighbourhood vote, the inside of a stroke counting three times its edge
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    region = labels[y0:y1, x0:x1]
    weight = np.where(core[y0:y1, x0:x1], 3.0, 1.0).astype(np.float32)
    ksize = max(3, int(dpi / 300 * 9) | 1)
    best = np.zeros(region.shape, np.float32)
    voted = region.copy()
    for k in range(len(centres)):
        score = cv2.boxFilter(np.where(region == k, weight, 0).astype(np.float32), -1,
                              (ksize, ksize), normalize=False)
        better = score > best
        voted[better] = k
        best = np.maximum(best, score)
    voted[region < 0] = -1
    labels[y0:y1, x0:x1] = voted
    return labels, centres


def _mrc_analyse(rgb, dpi, gray, rungs):
    """Split one scanned image into layers, once, and encode them for every
    rung. Returns one layer set per rung; each holds only encoded bytes, so
    trying several rungs costs one analysis."""
    import numpy as np
    import cv2
    h, w = rgb.shape[:2]
    if dpi > MRC_WORK_DPI:
        # nothing is kept above 200 dpi, and a 600 dpi page would need
        # gigabytes of working memory
        f = MRC_WORK_DPI / dpi
        rgb = cv2.resize(rgb, (max(1, int(w * f)), max(1, int(h * f))), interpolation=cv2.INTER_AREA)
        dpi = MRC_WORK_DPI
    ah, aw = rgb.shape[:2]
    norm = _mrc_normalise(rgb, dpi)
    del rgb
    L = _mrc_luminance(norm)
    photos = _mrc_find_photos(L, dpi)

    darkness = cv2.GaussianBlur(255.0 - L, (0, 0), 0.9 * dpi / 300.0)
    del L
    keep = np.ones(darkness.shape, bool)
    for x0, y0, x1, y1 in photos:
        keep[y0:y1, x0:x1] = False

    # Rules first. Table borders and form lines are often fainter than the haze
    # a scanner leaves round letters, so no darkness cut-off can keep one and
    # drop the other. What gives a rule away is its shape: long and straight.
    faint = ((darkness > 22) & keep).astype(np.uint8)
    run = max(15, int(dpi / 25.4 * 5))                             # 5 mm
    rules = cv2.morphologyEx(faint, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (run, 1)))
    rules |= cv2.morphologyEx(faint, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, run)))
    rules = rules.astype(bool)
    rule_peak = cv2.dilate(np.where(rules, darkness, 0).astype(np.float32),
                           cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    near_rule = cv2.dilate(rules.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)

    # Then everything else, each stroke judged against its own darkest point:
    # black text keeps a generous cut-off that keeps its strokes whole, while a
    # pale mark is kept at its own weight instead of vanishing.
    candidate = (darkness > 255.0 - MRC_INK_THRESHOLD) & keep & ~near_rule
    n, comp = cv2.connectedComponents(candidate.astype(np.uint8), connectivity=8)
    strongest = np.zeros(n, np.float32)
    np.maximum.at(strongest, comp[candidate], darkness[candidate])
    strongest[0] = 0
    peak = strongest[comp]
    del comp
    cut = np.minimum(0.5 * peak, 255.0 - 170.0)
    on_rule = near_rule & keep & (rule_peak > 0) & ~candidate
    peak = np.where(on_rule, rule_peak, peak)
    cut = np.where(on_rule, 0.5 * rule_peak, cut)
    candidate |= on_rule
    ink = candidate & (darkness > cut)

    # isolated specks are dust and noise, not ink
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), 8)
    small = np.zeros(n, bool)
    small[1:] = stats[1:, cv2.CC_STAT_AREA] < max(2, int((dpi / 300.0) ** 2 * 4))
    ink[small[lab]] = False
    del lab

    labels, colours = _mrc_ink_colours(norm, ink, peak, dpi)

    # Background at the finest resolution any rung wants; coarser rungs are
    # resampled from it. Ink with the haze round it, and photos, which have
    # layers of their own, are cut out and filled from the paper around them:
    # at 20 dpi anything left in would spread into a pastel halo.
    bg_top = min(dpi, max(r["bg_dpi"] for r in rungs))
    bw, bh = max(1, int(aw * bg_top / dpi)), max(1, int(ah * bg_top / dpi))
    grow = max(5, int(round(dpi / 300 * 9)) | 1)
    grown = cv2.dilate(ink.astype(np.uint8),
                       cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (grow, grow)))
    for x0, y0, x1, y1 in photos:
        grown[y0:y1, x0:x1] = 1
    weight = (1 - grown).astype(np.float32)
    num = cv2.resize(norm * weight[..., None], (bw, bh), interpolation=cv2.INTER_AREA)
    den = cv2.resize(weight, (bw, bh), interpolation=cv2.INTER_AREA)[..., None]
    bg = np.where(den > 0.05, num / np.maximum(den, 1e-6), 255.0)
    hole = (den[..., 0] <= 0.05).astype(np.uint8)
    bg = np.clip(bg, 0, 255).astype(np.uint8)
    if hole.any() and hole.mean() < 0.95:
        bg = cv2.inpaint(bg, hole, 3, cv2.INPAINT_TELEA)
    bl = _mrc_luminance(bg.astype(np.float32))
    bg[bl > MRC_WHITE_POINT] = 255                 # paper noise is not content
    plain = (bl <= MRC_WHITE_POINT).mean() < 0.002

    photo_top = max(r["photo_dpi"] for r in rungs)
    photo_crops = []
    for x0, y0, x1, y1 in photos:
        crop = np.clip(norm[y0:y1, x0:x1], 0, 255).astype(np.uint8)
        f = min(1.0, photo_top / dpi)
        if f < 1:
            crop = cv2.resize(crop, (max(1, int((x1 - x0) * f)), max(1, int((y1 - y0) * f))),
                              interpolation=cv2.INTER_AREA)
        photo_crops.append(((x0, y0, x1, y1), crop))
    del norm

    # Ink stencils, one per colour and text resolution. Each is made from the
    # ink's darkness rather than the yes/no decision, resampled, then
    # thresholded: edges come out clean instead of ragged, which is sharper to
    # look at and much cheaper to encode.
    ratio = np.where(candidate, darkness / np.maximum(2.0 * cut, 1.0), 0.0).astype(np.float32)
    del darkness, cut, peak, candidate
    masks = {}
    for mask_dpi in sorted({r["mask_dpi"] for r in rungs}):
        mf = min(1.0, mask_dpi / dpi)
        out = []
        for i, colour in enumerate(colours):
            member = labels == i
            if not member.any():
                continue
            ys, xs = np.nonzero(member)
            x0, x1 = max(0, xs.min() - 3), min(aw, xs.max() + 4)
            y0, y1 = max(0, ys.min() - 3), min(ah, ys.max() + 4)
            near = cv2.dilate(member[y0:y1, x0:x1].astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            field = np.where(near, ratio[y0:y1, x0:x1], 0).astype(np.float32)
            if mf < 1:
                field = cv2.resize(field, (max(1, int(round((x1 - x0) * mf))),
                                           max(1, int(round((y1 - y0) * mf)))),
                                   interpolation=cv2.INTER_AREA)
            bits = field > 0.5
            if not bits.any():
                continue
            data, kind = _mrc_mask_bytes(bits)
            rgbf = tuple(float(v) / 255 for v in np.clip(colour, 0, 255))
            out.append(((x0, y0, x1, y1), bits.shape[1], bits.shape[0], rgbf, data, kind))
        masks[mask_dpi] = out

    layered = []
    for r in rungs:
        layers = {"size": (aw, ah), "gray": gray, "background": None,
                  "photos": [], "masks": masks[r["mask_dpi"]]}
        if not plain:
            f = min(1.0, r["bg_dpi"] / bg_top)
            small_bg = bg if f >= 1 else cv2.resize(
                bg, (max(1, int(bw * f)), max(1, int(bh * f))), interpolation=cv2.INTER_AREA)
            layers["background"] = (small_bg.shape[1], small_bg.shape[0],
                                    _mrc_jpeg(small_bg, r["bg_quality"], gray))
        for rect, crop in photo_crops:
            f = min(1.0, r["photo_dpi"] / photo_top)
            c = crop if f >= 1 else cv2.resize(
                crop, (max(1, int(crop.shape[1] * f)), max(1, int(crop.shape[0] * f))),
                interpolation=cv2.INTER_AREA)
            layers["photos"].append((rect, c.shape[1], c.shape[0],
                                     _mrc_jpeg(c, r["photo_quality"], gray)))
        layered.append(layers)
    return layered


def _mrc_form(pdf, layers):
    """A Form XObject drawing the layers into the unit square, so it can stand
    in for the image wherever the page already draws it."""
    import zlib
    from pikepdf import Name, Dictionary, Array
    w, h = layers["size"]
    space = Name.DeviceGray if layers["gray"] else Name.DeviceRGB
    res = Dictionary()
    ops = []

    def placement(x0, y0, x1, y1):
        return (f"{(x1 - x0) / w:.6f} 0 0 {(y1 - y0) / h:.6f} "
                f"{x0 / w:.6f} {1 - y1 / h:.6f} cm")

    if layers["background"]:
        bw, bh, data = layers["background"]
        res[Name("/B")] = pdf.make_stream(data, Type=Name.XObject, Subtype=Name.Image,
            Width=bw, Height=bh, ColorSpace=space, BitsPerComponent=8, Filter=Name.DCTDecode)
        ops.append("q /B Do Q")
    for i, (rect, pw, ph, data) in enumerate(layers["photos"]):
        res[Name(f"/P{i}")] = pdf.make_stream(data, Type=Name.XObject, Subtype=Name.Image,
            Width=pw, Height=ph, ColorSpace=space, BitsPerComponent=8, Filter=Name.DCTDecode)
        ops.append(f"q {placement(*rect)} /P{i} Do Q")
    for i, (rect, mw, mh, (r, g, b), data, kind) in enumerate(layers["masks"]):
        if kind == "jbig2":
            # the JBIG2 filter already hands back 0 for ink, which is what an
            # image mask paints with by default
            mask = pdf.make_stream(data, Type=Name.XObject, Subtype=Name.Image,
                Width=mw, Height=mh, ImageMask=True, BitsPerComponent=1,
                Filter=Name.JBIG2Decode)
        else:
            mask = pdf.make_stream(data, Type=Name.XObject, Subtype=Name.Image,
                Width=mw, Height=mh, ImageMask=True, BitsPerComponent=1,
                Decode=Array([1, 0]), Filter=Name.CCITTFaxDecode,
                DecodeParms=Dictionary(K=-1, Columns=mw, Rows=mh, BlackIs1=False))
        res[Name(f"/M{i}")] = mask
        ops.append(f"q {r:.3f} {g:.3f} {b:.3f} rg {placement(*rect)} /M{i} Do Q")
    return pdf.make_stream(zlib.compress("\n".join(ops).encode(), 9),
                           Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 1, 1]),
                           Resources=Dictionary(XObject=res), Filter=Name.FlateDecode)


def _page_xobjects(page_obj):
    """The XObject dictionary a page draws from, inherited resources included."""
    node = page_obj
    for _ in range(64):
        if node is None:
            return None
        res = node.get("/Resources")
        if res is not None:
            return res.get("/XObject")
        node = node.get("/Parent")
    return None


def _mrc_scans(fz, pdf):
    """Yield (page index, objgen, dpi, image) for each scanned page image:
    large, drawn across most of a page, at 120 dpi or more, with no
    transparency of its own."""
    from pikepdf import Name
    seen = set()
    for pno, page in enumerate(pdf.pages):
        xobjs = _page_xobjects(page.obj)
        if xobjs is None:
            continue
        fpage = fz[pno]
        page_area = max(1.0, fpage.rect.width * fpage.rect.height)
        for key in list(xobjs.keys()):
            obj = xobjs[key]
            try:
                if obj.get("/Subtype") != Name.Image or obj.get("/ImageMask", False):
                    continue
                og = obj.objgen
                if og in seen or og[0] == 0:
                    continue
                seen.add(og)
                if "/SMask" in obj or "/Mask" in obj or "/Decode" in obj:
                    continue
                if int(obj.get("/BitsPerComponent", 8)) != 8:
                    continue
                w, h = int(obj.Width), int(obj.Height)
                if w * h < MRC_MIN_PIXELS:
                    continue
                rects = fpage.get_image_rects(og[0])
            except Exception:
                continue
            if not rects:
                continue
            rect = max(rects, key=lambda r: r.width * r.height)
            area = rect.width * rect.height
            if area < MRC_MIN_COVER * page_area:
                continue
            dpi = (w * h / (area / 5184.0)) ** 0.5
            if dpi < MRC_MIN_DPI:
                continue
            yield pno, og, dpi, obj


def mrc_scan_count(src, password=None):
    """How many scanned page images the document holds (0 for born-digital)."""
    try:
        fz = open_doc(src, password)
        with pikepdf.open(src, password=password or "") as pdf:
            return sum(1 for _ in _mrc_scans(fz, pdf))
    except Exception:
        return 0


def mrc_prepare(src, password, rungs, report=None):
    """Analyse every scanned page image once. Returns {objgen: [layers per rung]}."""
    import numpy as np
    fz = open_doc(src, password)
    prepared = {}
    with pikepdf.open(src, password=password or "") as pdf:
        scans = list(_mrc_scans(fz, pdf))
        for done, (pno, og, dpi, _obj) in enumerate(scans):
            if report:
                report(done / max(1, len(scans)), f"Separating text from paper, page {pno + 1}")
            pix = pymupdf.Pixmap(fz, og[0])
            gray = pix.n == 1
            if pix.alpha or pix.n not in (1, 3):
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                gray = False
            arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w * pix.n]
            arr = arr.reshape(pix.h, pix.w, pix.n)
            rgb = np.repeat(arr, 3, axis=2) if pix.n == 1 else arr[..., :3].copy()
            del pix, arr
            prepared[og] = _mrc_analyse(rgb, dpi, gray, rungs)
    fz.close()
    return prepared


def mrc_apply(src, out, prepared, rung, password=None):
    """Write src to out with every prepared scan swapped for its layers."""
    with pikepdf.open(src, password=password or "") as pdf:
        forms = {}
        for page in pdf.pages:
            xobjs = _page_xobjects(page.obj)
            if xobjs is None:
                continue
            for key in list(xobjs.keys()):
                og = xobjs[key].objgen
                if og not in prepared:
                    continue
                if og not in forms:
                    forms[og] = pdf.make_indirect(_mrc_form(pdf, prepared[og][rung]))
                xobjs[key] = forms[og]
        pdf.remove_unreferenced_resources()
        # Keep a protected file protected: pikepdf drops encryption unless
        # told otherwise, and the rest of compression keeps it.
        pdf.save(out, compress_streams=True, encryption=bool(pdf.is_encrypted),
                 object_stream_mode=pikepdf.ObjectStreamMode.generate)
    return len(forms)


# quality ladder walked when hunting for a target size, best first
TARGET_LADDER = [
    (300, 92, "/printer", False), (220, 86, "/printer", False),
    (180, 80, "/ebook", False),   (150, 74, "/ebook", False),
    (130, 66, "/ebook", False),   (110, 58, "/ebook", False),
    (96, 50, "/screen", False),   (84, 44, "/screen", False),
    (72, 38, "/screen", False),   (60, 32, "/screen", False),
    (50, 26, "/screen", False),   (42, 22, "/screen", True),
    (36, 18, "/screen", True),    (30, 14, "/screen", True),
]


def cmd_compress_target(p):
    """Compress until the file lands under a size the user asked for.

    Walks a quality ladder by binary search — each rung is a full compression
    attempt — and keeps the highest quality that still fits."""
    src, out = p["input"], p["output"]
    target = int(p["targetBytes"])
    password = p.get("password")
    allow_gray = bool(p.get("allowGrayscale", True))
    before = os.path.getsize(src)

    if target <= 0:
        raise EngineError("Give a target size larger than zero.")

    # Already small enough? Just do a lossless tidy-up.
    if before <= target:
        progress(0.3, "Already under target — optimising losslessly")
        doc = open_doc(src, password)
        if is_protected(src, password):
            plain = out + ".plain.pdf"
            save_optimised(doc, plain)
            doc.close()
            try:
                write_with_encryption_of(src, password, plain, out)
            finally:
                if os.path.exists(plain):
                    os.remove(plain)
        else:
            save_optimised(doc, out)
            doc.close()
        after = os.path.getsize(out)
        if after > before:
            shutil.copyfile(src, out)
            after = before
        result(before=before, after=after, beforeHuman=human(before),
               afterHuman=human(after), targetBytes=target,
               targetHuman=human(target), hitTarget=True, attempts=0,
               ratio=round(100.0 * (before - after) / before, 1) if before else 0.0,
               settings="lossless", output=out,
               note="The file was already under the target, so nothing was resampled.")
        return

    # A scanned document gets the layered rungs in place of the low JPEG ones:
    # at the same size they keep text sharp where a 60 dpi JPEG has none left.
    # The JPEG rungs that remain still go first, because when one of them fits
    # it keeps the page exactly as scanned, paper texture and all.
    # Off: the owner wants scans reduced, never rebuilt. Kept only until the
    # layered code is taken out.
    scans = 0
    probe = None
    if scans:
        ladder = [rung for rung in TARGET_LADDER if rung[0] >= 150]
        # The lowest JPEG rung goes first: if it does not fit, no JPEG rung
        # will, and the search moves straight on to the layered ones.
        probe = len(ladder) - 1
        ladder += [("layered", i) for i in range(len(MRC_RUNGS))]
    else:
        ladder = [rung for rung in TARGET_LADDER if allow_gray or not rung[3]]
    prepared = None
    attempt_dir = tempfile.mkdtemp(prefix="riftpdf-target-")
    attempts = 0
    best_fit = None          # (size, index, path) — highest quality that fits
    smallest = None          # (size, index, path) — fallback if nothing fits

    # The number of attempts is not known in advance, so the bar fills each
    # step by a share of what is left, and never moves backwards.
    shown = [0.03]

    def step(share, message):
        shown[0] = min(0.95, shown[0] + (0.95 - shown[0]) * share)
        progress(shown[0], message)

    try:
        lo, hi = 0, len(ladder) - 1
        while lo <= hi:
            mid = (lo + hi) // 2 if probe is None else probe
            probe = None
            attempts += 1
            candidate = os.path.join(attempt_dir, f"try{attempts}.pdf")
            layered = None
            if ladder[mid][0] == "layered":
                rung = MRC_RUNGS[ladder[mid][1]]
                if prepared is None:
                    prepared = mrc_prepare(src, password, MRC_RUNGS,
                                           report=lambda f, m: step(0.08, m))
                layered = (prepared, ladder[mid][1])
                dpi, quality, gs_preset, gray = rung["photo_dpi"], rung["photo_quality"], "/ebook", False
                label = f"text at {rung['mask_dpi']} dpi"
            else:
                dpi, quality, gs_preset, gray = ladder[mid]
                label = f"{dpi} dpi"

            def report(frac, msg, _label=label):
                step(0.05, f"Trying {_label} — {msg.lower()}")

            size = _compress_pass(src, candidate, dpi, quality, gray, gs_preset,
                                  password=password,
                                  strip_metadata=bool(p.get("removeMetadata")),
                                  flatten=bool(p.get("flattenAnnotations")),
                                  report=report, layered=layered)

            step(0.05, f"{human(size)} with {label} (target {human(target)})")

            if smallest is None or size < smallest[0]:
                smallest = (size, mid, candidate)

            if size <= target:
                if best_fit is None or mid < best_fit[1]:
                    best_fit = (size, mid, candidate)
                hi = mid - 1          # try for better quality
            else:
                lo = mid + 1          # need to squeeze harder

        chosen = best_fit or smallest
        size, index, path = chosen
        shutil.copyfile(path, out)

        after = os.path.getsize(out)
        hit = after <= target
        note = None
        if ladder[index][0] == "layered":
            rung = MRC_RUNGS[ladder[index][1]]
            stencil = "JBIG2" if jbig2_available() else "CCITT G4"
            settings = (f"scanned pages rebuilt in layers: text {rung['mask_dpi']} dpi "
                        f"({stencil}, lossless), photos {rung['photo_dpi']} dpi, "
                        f"paper {rung['bg_dpi']} dpi")
            if hit:
                note = (f"{human(before)} → {human(after)}. "
                        f"{scans} scanned page{'s' if scans != 1 else ''} rebuilt in layers: "
                        "text kept sharp and lossless, the paper cleaned to white.")
            else:
                note = (f"Could not reach {human(target)} while keeping the text readable. "
                        f"{human(after)} is the smallest this document goes with its text "
                        f"at {rung['mask_dpi']} dpi; below that, strokes start to break up. "
                        "Removing pages would go further.")
        else:
            dpi, quality, _, gray = ladder[index]
            settings = f"{dpi} dpi, quality {quality}" + (", greyscale" if gray else "")
            if not hit:
                note = (f"Could not reach {human(target)} without destroying the pages. "
                        f"{human(after)} is the smallest this document goes while staying readable. "
                        "Removing pages or exporting as images would go further.")

        result(before=before, after=after, beforeHuman=human(before),
               afterHuman=human(after), targetBytes=target, targetHuman=human(target),
               hitTarget=hit, attempts=attempts, settings=settings, output=out,
               ratio=round(100.0 * (before - after) / before, 1) if before else 0.0,
               note=note)
    finally:
        shutil.rmtree(attempt_dir, ignore_errors=True)


def cmd_compress(p):
    src, out = p["input"], p["output"]
    preset = p.get("preset", "balanced")
    dpi, quality, gs_preset = PRESETS.get(preset, PRESETS["balanced"])
    dpi = int(p.get("dpi") or dpi)
    quality = int(p.get("quality") or quality)
    grayscale = bool(p.get("grayscale"))
    before = os.path.getsize(src)

    after = _compress_pass(
        src, out, dpi, quality, grayscale, gs_preset,
        password=p.get("password"),
        subset_fonts=p.get("subsetFonts", True),
        strip_metadata=bool(p.get("removeMetadata")),
        flatten=bool(p.get("flattenAnnotations")),
        use_gs=p.get("useGhostscript", True),
        report=lambda f, m: progress(f, m))
    ratio = round(100.0 * (before - after) / before, 1) if before else 0.0
    note = None
    if ratio < 2.0:
        if _recompress_images.last_error:
            note = ("Image recompression could not run on this machine: "
                    f"{_recompress_images.last_error}")
        else:
            note = ("This document's images are already at or below the "
                    f"resolution this setting targets ({dpi} dpi), so there was "
                    "nothing to resample. Choose a stronger setting, or use "
                    "\u201cPick a size\u201d to say how small it needs to be.")
    result(before=before, after=after, beforeHuman=human(before), afterHuman=human(after),
           ratio=ratio, imageError=_recompress_images.last_error,
           note=note, output=out)


# --------------------------------------------------------------------------
# metadata / sanitising
# --------------------------------------------------------------------------

META_KEYS = ["title", "author", "subject", "keywords", "creator", "producer",
             "creationDate", "modDate"]


def cmd_metadata_set(p):
    doc = open_doc(p["input"], p.get("password"))
    md = dict(doc.metadata or {})
    for k, v in (p.get("metadata") or {}).items():
        md[k] = v
    doc.set_metadata(md)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"])


def cmd_metadata_strip(p):
    """Remove every identifying trace: doc info, XMP, and optionally the
    per-object junk Acrobat leaves behind."""
    src, out = p["input"], p["output"]
    doc = open_doc(src, p.get("password"))
    removed = []

    if doc.metadata and any(doc.metadata.values()):
        removed.append("Document information dictionary")
    doc.set_metadata({})

    try:
        if doc.xref_xml_metadata():
            removed.append("XMP metadata stream")
        doc.del_xml_metadata()
    except Exception:
        pass

    if p.get("removeAnnotationAuthors", True):
        touched = 0
        for page in doc:
            for annot in page.annots() or []:
                inf = annot.info
                if inf.get("title") or inf.get("subject"):
                    inf["title"] = ""
                    inf["subject"] = ""
                    try:
                        annot.set_info(inf)
                        touched += 1
                    except Exception:
                        pass
        if touched:
            removed.append(f"Author names on {touched} annotation(s)")

    if p.get("removeAttachments"):
        n = doc.embfile_count()
        for i in range(n - 1, -1, -1):
            try:
                doc.embfile_del(i)
            except Exception:
                pass
        if n:
            removed.append(f"{n} embedded file(s)")

    doc.save(out, garbage=4, deflate=True, clean=True)
    doc.close()

    # pikepdf handles the trailer bits pymupdf will not touch
    if p.get("resetDocumentID", True):
        try:
            with pikepdf.open(out, allow_overwriting_input=True) as pdf:
                if "/ID" in pdf.trailer:
                    removed.append("Document ID (trailer /ID)")
                meta_removed = False
                with pdf.open_metadata() as meta:
                    for key in list(meta.keys()):
                        del meta[key]
                        meta_removed = True
                if meta_removed and "XMP metadata stream" not in removed:
                    removed.append("Residual XMP properties")
                pdf.save(out, deterministic_id=True, linearize=False)
        except Exception:
            pass

    result(output=out, removed=removed or ["Nothing identifying was found"])


def cmd_sanitize(p):
    """Strip active content — JavaScript, launch actions, embedded files."""
    src, out = p["input"], p["output"]
    findings = []
    with pikepdf.open(src, password=p.get("password") or "") as pdf:
        root = pdf.Root
        if "/Names" in root and "/JavaScript" in root.Names:
            del root.Names["/JavaScript"]
            findings.append("Document-level JavaScript")
        if "/OpenAction" in root:
            del root["/OpenAction"]
            findings.append("Open action")
        if "/AA" in root:
            del root["/AA"]
            findings.append("Additional actions")
        if "/Names" in root and "/EmbeddedFiles" in root.Names:
            del root.Names["/EmbeddedFiles"]
            findings.append("Embedded files")
        for page in pdf.pages:
            if "/AA" in page:
                del page["/AA"]
                findings.append("Page-level actions")
            for annot in page.get("/Annots", []):
                try:
                    if "/A" in annot and annot.A.get("/S") in ("/JavaScript", "/Launch"):
                        del annot["/A"]
                        findings.append("Annotation script/launch action")
                except Exception:
                    pass
        pdf.save(out)
    result(output=out, removed=sorted(set(findings)) or ["No active content found"])


# --------------------------------------------------------------------------
# assembly: merge / split / images
# --------------------------------------------------------------------------

def cmd_merge(p):
    out = pymupdf.open()
    files = p["inputs"]
    toc = []
    for i, item in enumerate(files):
        path = item if isinstance(item, str) else item["path"]
        pw = None if isinstance(item, str) else item.get("password")
        progress(i / max(1, len(files)), f"Adding {os.path.basename(path)}")
        src = open_doc(path, pw)
        if p.get("bookmarkPerFile", True):
            toc.append([1, os.path.splitext(os.path.basename(path))[0], out.page_count + 1])
        out.insert_pdf(src)
        src.close()
    if toc:
        out.set_toc(toc)
    progress(0.95, "Writing")
    save_optimised(out, p["output"])
    result(output=p["output"], pageCount=out.page_count)


def cmd_split(p):
    doc = open_doc(p["input"], p.get("password"))
    mode = p.get("mode", "ranges")
    outdir = p["outputDir"]
    os.makedirs(outdir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(p["input"]))[0]
    written = []

    if mode == "every":
        n = int(p.get("every", 1))
        groups = [list(range(i, min(i + n, doc.page_count)))
                  for i in range(0, doc.page_count, n)]
    elif mode == "ranges":
        groups = [parse_pages(r, doc.page_count) for r in p.get("ranges", [])]
    else:  # "each"
        groups = [[i] for i in range(doc.page_count)]

    for i, grp in enumerate(groups):
        if not grp:
            continue
        progress(i / max(1, len(groups)), f"Writing part {i + 1}")
        part = pymupdf.open()
        for pno in grp:
            part.insert_pdf(doc, from_page=pno, to_page=pno)
        label = f"{grp[0] + 1}" if len(grp) == 1 else f"{grp[0] + 1}-{grp[-1] + 1}"
        path = os.path.join(outdir, f"{stem} {label}.pdf")
        save_optimised(part, path, linear=False)
        part.close()
        written.append(path)
    result(files=written, outputDir=outdir)


PAGE_SIZES = {
    "letter": (612, 792), "legal": (612, 1008), "a4": (595, 842),
    "a3": (842, 1191), "tabloid": (792, 1224),
}


def cmd_images_to_pdf(p):
    from PIL import Image, ImageOps

    files = p["inputs"]
    fit = p.get("fit", "fit")            # fit | fill-page | actual
    size_name = (p.get("pageSize") or "auto").lower()
    margin = float(p.get("margin", 0))
    landscape_auto = p.get("autoOrient", True)
    out = pymupdf.open()

    for i, path in enumerate(files):
        progress(i / max(1, len(files)), f"Placing {os.path.basename(path)}")
        try:
            im = Image.open(path)
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", im.size, "white")
                im = im.convert("RGBA")
                bg.paste(im, mask=im.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
        except Exception as e:
            raise EngineError(f"{os.path.basename(path)} is not a readable image: {e}")

        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=int(p.get("quality", 88)), optimize=True)
        data = buf.getvalue()

        iw, ih = im.size
        if size_name == "auto":
            # one page exactly the size of the image at 72dpi-equivalent
            dpi = float(p.get("imageDPI", 150)) or 150
            pw, ph = iw / dpi * 72, ih / dpi * 72
        else:
            pw, ph = PAGE_SIZES.get(size_name, PAGE_SIZES["letter"])
            if landscape_auto and iw > ih:
                pw, ph = ph, pw

        page = out.new_page(width=pw + 2 * margin, height=ph + 2 * margin)
        box = pymupdf.Rect(margin, margin, pw + margin, ph + margin)
        if fit == "actual":
            page.insert_image(box, stream=data, keep_proportion=True)
        else:
            page.insert_image(box, stream=data, keep_proportion=(fit != "fill-page"))

    progress(0.95, "Writing")
    save_optimised(out, p["output"])
    result(output=p["output"], pageCount=out.page_count)


def cmd_pdf_to_images(p):
    doc = open_doc(p["input"], p.get("password"))
    outdir = p["outputDir"]
    os.makedirs(outdir, exist_ok=True)
    dpi = int(p.get("dpi", 200))
    fmt = p.get("format", "png").lower()
    stem = os.path.splitext(os.path.basename(p["input"]))[0]
    pages = parse_pages(p.get("pages"), doc.page_count)
    written = []
    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Rendering page {pno + 1}")
        pix = doc[pno].get_pixmap(dpi=dpi, alpha=False)
        path = os.path.join(outdir, f"{stem} page {pno + 1}.{ 'jpg' if fmt in ('jpg','jpeg') else fmt }")
        if fmt in ("jpg", "jpeg"):
            pix.pil_save(path, format="JPEG", quality=int(p.get("quality", 90)))
        else:
            pix.save(path)
        written.append(path)
    result(files=written, outputDir=outdir)


def cmd_extract_images(p):
    doc = open_doc(p["input"], p.get("password"))
    outdir = p["outputDir"]
    os.makedirs(outdir, exist_ok=True)
    seen, written = set(), []
    minpx = int(p.get("minPixels", 64))
    for pno in range(doc.page_count):
        progress(pno / max(1, doc.page_count), f"Scanning page {pno + 1}")
        for info in doc.get_page_images(pno, full=True):
            xref = info[0]
            if xref in seen:
                continue
            seen.add(xref)
            try:
                raw = doc.extract_image(xref)
            except Exception:
                continue
            if not raw:
                continue
            if raw.get("width", 0) < minpx or raw.get("height", 0) < minpx:
                continue
            path = os.path.join(outdir, f"image {len(written) + 1}.{raw['ext']}")
            with open(path, "wb") as fh:
                fh.write(raw["image"])
            written.append(path)
    result(files=written, outputDir=outdir, count=len(written))


# --------------------------------------------------------------------------
# conversion
# --------------------------------------------------------------------------

def cmd_pdf_to_word(p):
    from pdf2docx import Converter
    progress(0.05, "Analysing layout")
    cv = Converter(p["input"], password=p.get("password") or None)
    try:
        pages = p.get("pages")
        kwargs = {}
        if pages:
            idx = parse_pages(pages, 10 ** 6)
            kwargs["pages"] = idx
        cv.convert(p["output"], **kwargs)
    finally:
        cv.close()
    progress(1.0, "Done")
    result(output=p["output"], size=os.path.getsize(p["output"]))


def cmd_pdf_to_text(p):
    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    mode = p.get("mode", "text")     # text | markdownish
    chunks = []
    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Extracting page {pno + 1}")
        chunks.append(doc[pno].get_text("text"))
    body = ("\n\n" + "-" * 40 + "\n\n").join(chunks) if p.get("pageBreaks", True) else "\n".join(chunks)
    with open(p["output"], "w", encoding="utf-8") as fh:
        fh.write(body)
    result(output=p["output"], characters=len(body))


# Office is driven through PowerShell rather than a COM binding, so nothing
# has to be added to requirements and nothing extra has to survive PyInstaller.
# Windows always has PowerShell; a frozen bundle spawning it is fine, unlike
# spawning itself.
_OFFICE_COM_SCRIPT = r"""
param([string]$In, [string]$Out, [string]$Kind)
$ErrorActionPreference = "Stop"
switch ($Kind) {
  "word" {
    $app = New-Object -ComObject Word.Application
    $app.Visible = $false
    $app.DisplayAlerts = 0
    $before = $app.Documents.Count
    $doc = $null
    try {
      $doc = $app.Documents.Open($In, $false, $true)
      $doc.SaveAs([string]$Out, 17)
    } finally {
      if ($doc -ne $null) { $doc.Close(0) }
      if ($before -eq 0) { $app.Quit() }
    }
  }
  "excel" {
    $app = New-Object -ComObject Excel.Application
    $app.Visible = $false
    $app.DisplayAlerts = $false
    $before = $app.Workbooks.Count
    $wb = $null
    try {
      $wb = $app.Workbooks.Open($In, 0, $true)
      $wb.ExportAsFixedFormat(0, $Out)
    } finally {
      if ($wb -ne $null) { $wb.Close($false) }
      if ($before -eq 0) { $app.Quit() }
    }
  }
  "powerpoint" {
    $app = New-Object -ComObject PowerPoint.Application
    $before = $app.Presentations.Count
    $pres = $null
    try {
      $pres = $app.Presentations.Open($In, $true, $false, $false)
      $pres.SaveAs($Out, 32)
    } finally {
      if ($pres -ne $null) { $pres.Close() }
      if ($before -eq 0) { $app.Quit() }
    }
  }
  default { throw "unsupported kind" }
}
"""

_OFFICE_COM_KINDS = {
    "word": (".doc", ".docx", ".docm", ".rtf", ".odt", ".txt", ".htm", ".html"),
    "excel": (".xls", ".xlsx", ".xlsm", ".csv", ".ods"),
    "powerpoint": (".ppt", ".pptx", ".pptm", ".odp"),
}


def office_com_kind(path):
    suffix = os.path.splitext(path)[1].lower()
    for kind, suffixes in _OFFICE_COM_KINDS.items():
        if suffix in suffixes:
            return kind
    return None


def office_com_available(kind=None):
    """Whether Microsoft Office is here to be driven over COM.

    Where Office is already installed this costs nothing and needs nothing
    fetched, which is the whole reason to prefer it over telling someone to go
    and install a second office suite.
    """
    if not WINDOWS:
        return False
    wanted = {"word": "Word.Application", "excel": "Excel.Application",
              "powerpoint": "PowerPoint.Application"}
    progids = [wanted[kind]] if kind in wanted else list(wanted.values())
    try:
        import winreg
    except Exception:
        return False
    for progid in progids:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid))
            return True
        except OSError:
            continue
    return False


def office_com_convert(source, target):
    """Convert through Office itself. Returns nothing; raises on failure."""
    kind = office_com_kind(source)
    if not kind:
        raise EngineError(f"Office cannot convert {os.path.splitext(source)[1]} files.")
    if not office_com_available(kind):
        raise EngineError("LIBREOFFICE_UNAVAILABLE")

    with tempfile.TemporaryDirectory() as tmp:
        script = os.path.join(tmp, "convert.ps1")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(_OFFICE_COM_SCRIPT)
        finished = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", script, "-In", os.path.abspath(source),
             "-Out", os.path.abspath(target), "-Kind", kind],
            capture_output=True, timeout=600, text=True)

    if finished.returncode != 0 or not os.path.exists(target):
        detail = (finished.stderr or finished.stdout or "").strip().splitlines()
        raise EngineError(f"{kind.title()} could not convert this file"
                          + (f": {detail[-1][:200]}" if detail else "."))


def cmd_office_to_pdf(p):
    """High fidelity path — only available when LibreOffice is installed.
    The app falls back to its native converter when this reports unavailable."""
    soffice = which("soffice") or which("libreoffice")
    for candidate in ("/Applications/LibreOffice.app/Contents/MacOS/soffice",
                      r"C:\Program Files\LibreOffice\program\soffice.exe",
                      r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
        if not soffice and os.path.exists(candidate):
            soffice = candidate
    if not soffice:
        # No LibreOffice. On Windows, Office itself will do it if it is here,
        # which saves telling someone to install a whole second office suite.
        if WINDOWS and office_com_available(office_com_kind(p["input"])):
            progress(0.2, "Converting with Microsoft Office")
            office_com_convert(p["input"], p["output"])
            result(output=p["output"], converter="office")
            return
        raise EngineError("LIBREOFFICE_UNAVAILABLE")
    outdir = os.path.dirname(p["output"]) or "."
    progress(0.2, "Converting with LibreOffice")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([soffice, "--headless", "--norestore", "--convert-to", "pdf",
                        "--outdir", tmp, p["input"]],
                       check=True, capture_output=True, timeout=300)
        produced = [f for f in os.listdir(tmp) if f.lower().endswith(".pdf")]
        if not produced:
            raise EngineError("LibreOffice produced no output")
        shutil.move(os.path.join(tmp, produced[0]), p["output"])
    result(output=p["output"])


# --------------------------------------------------------------------------
# stamping: watermark, page numbers, headers
# --------------------------------------------------------------------------

def _anchor_point(rect, position, margin, w, h):
    x0, y0, x1, y1 = rect.x0, rect.y0, rect.x1, rect.y1
    horiz = {"left": x0 + margin, "center": (x0 + x1 - w) / 2, "right": x1 - margin - w}
    vert = {"top": y0 + margin, "middle": (y0 + y1 - h) / 2, "bottom": y1 - margin - h}
    v, _, hgt = position.partition("-")
    return horiz.get(hgt or "center", horiz["center"]), vert.get(v, vert["bottom"])


FONT_MAP = {
    ("helvetica", False, False): "helv", ("helvetica", True, False): "hebo",
    ("helvetica", False, True): "heit", ("helvetica", True, True): "hebi",
    ("times", False, False): "tiro", ("times", True, False): "tibo",
    ("times", False, True): "tiit", ("times", True, True): "tibi",
    ("courier", False, False): "cour", ("courier", True, False): "cobo",
    ("courier", False, True): "coit", ("courier", True, True): "cobi",
}


def pick_font(family="helvetica", bold=False, italic=False):
    fam = (family or "helvetica").lower()
    for key in ("times", "courier", "helvetica"):
        if key in fam:
            fam = key
            break
    else:
        fam = "helvetica"
    return FONT_MAP.get((fam, bool(bold), bool(italic)), "helv")


def cmd_watermark(p):
    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    opacity = float(p.get("opacity", 0.18))
    rotate = float(p.get("rotate", 45))
    color = p.get("color", [0.55, 0.55, 0.6])
    on_top = bool(p.get("onTop", True))
    kind = p.get("kind", "text")

    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Stamping page {pno + 1}")
        page = doc[pno]
        rect = page.rect
        if kind == "image":
            scale = float(p.get("scale", 0.5))
            w = rect.width * scale
            h = w
            box = pymupdf.Rect(0, 0, w, h)
            box = box + ((rect.width - w) / 2, (rect.height - h) / 2,
                         (rect.width - w) / 2, (rect.height - h) / 2)
            page.insert_image(box, filename=p["imagePath"], overlay=on_top,
                              rotate=int(rotate) // 90 * 90, keep_proportion=True)
        else:
            text = p.get("text", "DRAFT")
            size = float(p.get("fontSize", 0) or max(18, rect.width / max(6, len(text)) * 1.6))
            font = pick_font(p.get("font"), p.get("bold", True), p.get("italic", False))
            tw = pymupdf.get_text_length(text, fontname=font, fontsize=size)
            center = pymupdf.Point(rect.width / 2, rect.height / 2)
            box = pymupdf.Rect(center.x - tw / 2 - 8, center.y - size,
                               center.x + tw / 2 + 8, center.y + size)
            page.insert_textbox(box, text, fontname=font, fontsize=size,
                                color=color, align=pymupdf.TEXT_ALIGN_CENTER,
                                rotate=int(rotate) % 360 // 90 * 90,
                                fill_opacity=opacity, stroke_opacity=opacity,
                                overlay=on_top)
    progress(0.95, "Writing")
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], pagesStamped=len(pages))


def cmd_page_numbers(p):
    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    fmt = p.get("format", "{n}")
    start = int(p.get("startAt", 1))
    size = float(p.get("fontSize", 10))
    margin = float(p.get("margin", 32))
    position = p.get("position", "bottom-center")
    color = p.get("color", [0.25, 0.25, 0.28])
    font = pick_font(p.get("font"), p.get("bold"), p.get("italic"))
    total = len(pages)

    for i, pno in enumerate(pages):
        n = start + i
        label = (fmt.replace("{n}", str(n))
                    .replace("{total}", str(total))
                    .replace("{page}", str(pno + 1))
                    .replace("{filename}", os.path.splitext(os.path.basename(p["input"]))[0]))
        page = doc[pno]
        w = pymupdf.get_text_length(label, fontname=font, fontsize=size)
        x, y = _anchor_point(page.rect, position, margin, w, size * 1.3)
        page.insert_textbox(pymupdf.Rect(x, y, x + w + 2, y + size * 1.4), label,
                            fontname=font, fontsize=size, color=color, overlay=True)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], pagesNumbered=len(pages))


# --------------------------------------------------------------------------
# redaction — genuine removal, not a black rectangle
# --------------------------------------------------------------------------

def cmd_redact(p):
    doc = open_doc(p["input"], p.get("password"))
    by_page = {}
    for item in p["areas"]:
        by_page.setdefault(int(item["page"]), []).append(item)
    fill = p.get("fill", [0, 0, 0])

    for i, (pno, items) in enumerate(sorted(by_page.items())):
        progress(i / max(1, len(by_page)), f"Redacting page {pno + 1}")
        page = doc[pno]
        for item in items:
            r = pymupdf.Rect(*item["rect"])
            page.add_redact_annot(r, fill=fill if fill else None,
                                  text=item.get("overlayText") or None,
                                  fontsize=float(item.get("fontSize", 9)))
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_PIXELS
                              if p.get("scrubImages", True) else pymupdf.PDF_REDACT_IMAGE_NONE)
    if p.get("stripMetadata", True):
        doc.set_metadata({})
        try:
            doc.del_xml_metadata()
        except Exception:
            pass
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], areas=len(p["areas"]))


def cmd_redact_search(p):
    """Find every occurrence of the given terms and redact them outright."""
    doc = open_doc(p["input"], p.get("password"))
    terms = p["terms"]
    hits = 0
    for pno in range(doc.page_count):
        progress(pno / max(1, doc.page_count), f"Searching page {pno + 1}")
        page = doc[pno]
        found = False
        for term in terms:
            for rect in page.search_for(term, quads=False):
                page.add_redact_annot(rect, fill=p.get("fill", [0, 0, 0]))
                hits += 1
                found = True
        if found:
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], occurrences=hits)


# --------------------------------------------------------------------------
# real text editing
# --------------------------------------------------------------------------

def cmd_text_spans(p):
    """Report every editable text run on a page with position and styling."""
    doc = open_doc(p["input"], p.get("password"))
    pno = int(p.get("page", 0))
    page = doc[pno]
    data = page.get_text("dict")
    blocks = []
    for b in data.get("blocks", []):
        if b.get("type") != 0:
            continue
        lines = []
        for ln in b.get("lines", []):
            spans = []
            for sp in ln.get("spans", []):
                if not sp.get("text", "").strip():
                    continue
                col = sp.get("color", 0)
                spans.append({
                    "text": sp["text"],
                    "bbox": [round(v, 2) for v in sp["bbox"]],
                    "font": sp.get("font", ""),
                    "size": round(sp.get("size", 11), 2),
                    "color": [((col >> 16) & 255) / 255.0, ((col >> 8) & 255) / 255.0, (col & 255) / 255.0],
                    "bold": bool(sp.get("flags", 0) & 2 ** 4),
                    "italic": bool(sp.get("flags", 0) & 2 ** 1),
                })
            if spans:
                lines.append({"bbox": [round(v, 2) for v in ln["bbox"]], "spans": spans})
        if lines:
            blocks.append({"bbox": [round(v, 2) for v in b["bbox"]], "lines": lines})
    result(page=pno, blocks=blocks,
           pageWidth=round(page.rect.width, 2), pageHeight=round(page.rect.height, 2))


def cmd_text_edit(p):
    """Replace text in place: erase the original glyphs, lay the new run down
    with matching styling."""
    doc = open_doc(p["input"], p.get("password"))
    edits = p["edits"]
    by_page = {}
    for e in edits:
        by_page.setdefault(int(e["page"]), []).append(e)

    for i, (pno, items) in enumerate(sorted(by_page.items())):
        progress(i / max(1, len(by_page)), f"Rewriting page {pno + 1}")
        page = doc[pno]
        # 1. erase originals without disturbing artwork underneath
        for e in items:
            page.add_redact_annot(pymupdf.Rect(*e["bbox"]), fill=None)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        # 2. lay down replacements
        for e in items:
            text = e.get("text", "")
            if not text:
                continue
            x0, y0, x1, y1 = e["bbox"]
            size = float(e.get("size", 11))
            font = pick_font(e.get("font", ""), e.get("bold"), e.get("italic"))
            color = e.get("color", [0, 0, 0])
            align = {"left": 0, "center": 1, "right": 2, "justify": 3}.get(e.get("align", "left"), 0)
            box = pymupdf.Rect(x0 - 1, y0 - 1, max(x1 + 2, x0 + 12), y1 + max(3, size * 0.4))
            # shrink to fit rather than silently dropping the overflow
            for attempt in range(14):
                rc = page.insert_textbox(box, text, fontname=font, fontsize=size,
                                         color=color, align=align, overlay=True)
                if rc >= 0:
                    break
                size *= 0.94
                if size < 3:
                    box.y1 += 6
                    size = float(e.get("size", 11))
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], edits=len(edits))


def cmd_add_text(p):
    """Drop brand new text onto a page (the 'add content' tool)."""
    doc = open_doc(p["input"], p.get("password"))
    for item in p["items"]:
        page = doc[int(item["page"])]
        font = pick_font(item.get("font"), item.get("bold"), item.get("italic"))
        align = {"left": 0, "center": 1, "right": 2, "justify": 3}.get(item.get("align", "left"), 0)
        page.insert_textbox(pymupdf.Rect(*item["rect"]), item["text"],
                            fontname=font, fontsize=float(item.get("size", 12)),
                            color=item.get("color", [0, 0, 0]), align=align,
                            fill_opacity=float(item.get("opacity", 1)), overlay=True)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"])


def cmd_place_images(p):
    """Stamp images (signatures, logos, photos) into the page content itself so
    they survive in every other reader."""
    doc = open_doc(p["input"], p.get("password"))
    for item in p["items"]:
        page = doc[int(item["page"])]
        rect = pymupdf.Rect(*item["rect"])
        kwargs = dict(keep_proportion=bool(item.get("keepProportion", True)), overlay=True)
        if item.get("rotate"):
            kwargs["rotate"] = int(item["rotate"]) // 90 * 90
        if item.get("data"):
            page.insert_image(rect, stream=base64.b64decode(item["data"]), **kwargs)
        else:
            page.insert_image(rect, filename=item["path"], **kwargs)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], placed=len(p["items"]))


def cmd_ocr_layer(p):
    """Take word boxes recognised by the app's Vision pass and weld them into
    the PDF as a selectable, searchable, invisible text layer."""
    doc = open_doc(p["input"], p.get("password"))
    by_page = {}
    for w in p["words"]:
        by_page.setdefault(int(w["page"]), []).append(w)
    for i, (pno, words) in enumerate(sorted(by_page.items())):
        progress(i / max(1, len(by_page)), f"Adding text layer to page {pno + 1}")
        page = doc[pno]
        for w in words:
            x0, y0, x1, y1 = w["rect"]
            h = max(1.0, y1 - y0)
            size = h * 0.86
            length = pymupdf.get_text_length(w["text"], fontname="helv", fontsize=size) or 1
            width = max(1.0, x1 - x0)
            page.insert_text(pymupdf.Point(x0, y1 - h * 0.18), w["text"],
                             fontname="helv", fontsize=size,
                             render_mode=3,                    # invisible
                             morph=(pymupdf.Point(x0, y1 - h * 0.18),
                                    pymupdf.Matrix(width / length, 0, 0, 1, 0, 0)))
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], words=len(p["words"]))


# --------------------------------------------------------------------------
# security
# --------------------------------------------------------------------------

def cmd_encrypt(p):
    doc = open_doc(p["input"], p.get("password"))
    perms = p.get("permissions", {})
    bits = 0
    table = {
        "print": pymupdf.PDF_PERM_PRINT,
        "modify": pymupdf.PDF_PERM_MODIFY,
        "copy": pymupdf.PDF_PERM_COPY,
        "annotate": pymupdf.PDF_PERM_ANNOTATE,
        "fillForms": pymupdf.PDF_PERM_FORM,
        "accessibility": pymupdf.PDF_PERM_ACCESSIBILITY,
        "assemble": pymupdf.PDF_PERM_ASSEMBLE,
        "printHighRes": pymupdf.PDF_PERM_PRINT_HQ,
    }
    for key, flag in table.items():
        if perms.get(key, True):
            bits |= flag
    doc.save(p["output"], encryption=pymupdf.PDF_ENCRYPT_AES_256,
             owner_pw=p.get("ownerPassword") or p.get("userPassword") or None,
             user_pw=p.get("userPassword") or None,
             permissions=bits, garbage=3, deflate=True)
    result(output=p["output"], encryption="AES-256")


def cmd_decrypt(p):
    doc = open_doc(p["input"], p.get("password"))
    doc.save(p["output"], encryption=pymupdf.PDF_ENCRYPT_NONE, garbage=3, deflate=True)
    result(output=p["output"])


# --------------------------------------------------------------------------
# structure: pages, bookmarks, attachments, forms
# --------------------------------------------------------------------------

def cmd_page_ops(p):
    """Batch page surgery in one pass: reorder, delete, rotate, crop, scale."""
    doc = open_doc(p["input"], p.get("password"))

    for op in p.get("operations", []):
        kind = op.get("op")
        if kind == "delete":
            for pno in sorted(parse_pages(op.get("pages"), doc.page_count), reverse=True):
                doc.delete_page(pno)
        elif kind == "reorder":
            doc.select(op["order"])
        elif kind == "rotate":
            for pno in parse_pages(op.get("pages"), doc.page_count):
                page = doc[pno]
                page.set_rotation((page.rotation + int(op.get("degrees", 90))) % 360)
        elif kind == "crop":
            box = op["rect"]
            for pno in parse_pages(op.get("pages"), doc.page_count):
                page = doc[pno]
                r = page.rect
                doc[pno].set_cropbox(pymupdf.Rect(
                    r.x0 + box[0], r.y0 + box[1], r.x1 - box[2], r.y1 - box[3]))
        elif kind == "resize":
            target = PAGE_SIZES.get((op.get("pageSize") or "letter").lower(), PAGE_SIZES["letter"])
            new = pymupdf.open()
            for pno in range(doc.page_count):
                src = doc[pno]
                w, h = target
                if src.rect.width > src.rect.height:
                    w, h = h, w
                page = new.new_page(width=w, height=h)
                page.show_pdf_page(page.rect, doc, pno)
            doc.close()
            doc = new
        elif kind == "insertBlank":
            at = int(op.get("at", doc.page_count))
            w, h = PAGE_SIZES.get((op.get("pageSize") or "letter").lower(), PAGE_SIZES["letter"])
            if doc.page_count and op.get("matchPrevious", True):
                ref = doc[max(0, min(at, doc.page_count) - 1)].rect
                w, h = ref.width, ref.height
            doc.new_page(pno=at, width=w, height=h)
        elif kind == "insertPDF":
            other = open_doc(op["path"], op.get("password"))
            doc.insert_pdf(other, start_at=int(op.get("at", doc.page_count)))
            other.close()

    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], pageCount=doc.page_count)


def cmd_bookmarks_set(p):
    doc = open_doc(p["input"], p.get("password"))
    doc.set_toc([[int(b["level"]), b["title"], int(b["page"])] for b in p["bookmarks"]])
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], count=len(p["bookmarks"]))


def cmd_attachments(p):
    doc = open_doc(p["input"], p.get("password"))
    action = p.get("action", "list")
    if action == "list":
        items = []
        for i in range(doc.embfile_count()):
            info = doc.embfile_info(i)
            items.append({"index": i, "name": info.get("filename", ""),
                          "size": info.get("size", 0), "description": info.get("desc", "")})
        result(attachments=items)
        return
    if action == "add":
        for path in p["files"]:
            with open(path, "rb") as fh:
                doc.embfile_add(os.path.basename(path), fh.read(),
                                filename=os.path.basename(path))
    elif action == "extract":
        outdir = p["outputDir"]
        os.makedirs(outdir, exist_ok=True)
        written = []
        for i in range(doc.embfile_count()):
            info = doc.embfile_info(i)
            dest = os.path.join(outdir, info.get("filename") or f"attachment {i + 1}")
            with open(dest, "wb") as fh:
                fh.write(doc.embfile_get(i))
            written.append(dest)
        result(files=written, outputDir=outdir)
        return
    elif action == "remove":
        for i in sorted(p.get("indices", []), reverse=True):
            doc.embfile_del(i)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"])


def cmd_form_fields(p):
    doc = open_doc(p["input"], p.get("password"))
    fields = []
    for pno in range(doc.page_count):
        for w in doc[pno].widgets():
            fields.append({
                "page": pno, "name": w.field_name or "", "value": str(w.field_value or ""),
                "type": w.field_type_string, "rect": [round(v, 2) for v in w.rect],
                "options": list(w.choice_values or []) if w.choice_values else [],
                "readOnly": bool(w.field_flags & 1),
            })
    result(fields=fields, hasForm=bool(doc.is_form_pdf))


def cmd_form_fill(p):
    doc = open_doc(p["input"], p.get("password"))
    values = {v["name"]: v["value"] for v in p["values"]}
    filled = 0
    for pno in range(doc.page_count):
        for w in doc[pno].widgets():
            if w.field_name in values:
                val = values[w.field_name]
                if w.field_type == pymupdf.PDF_WIDGET_TYPE_CHECKBOX:
                    w.field_value = bool(val) and str(val).lower() not in ("false", "0", "off", "")
                else:
                    w.field_value = str(val)
                w.update()
                filled += 1
    if p.get("flatten"):
        doc.bake(annots=False, widgets=True)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], filled=filled)


def cmd_flatten(p):
    doc = open_doc(p["input"], p.get("password"))
    doc.bake(annots=bool(p.get("annotations", True)), widgets=bool(p.get("widgets", True)))
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"])


def cmd_repair(p):
    """Rebuild a damaged file — cross reference tables, broken streams, the lot."""
    src, out = p["input"], p["output"]
    notes = []
    try:
        with pikepdf.open(src, password=p.get("password") or "", allow_overwriting_input=False) as pdf:
            pdf.save(out, fix_metadata_version=True, recompress_flate=True)
        notes.append("Rebuilt cross-reference table")
    except Exception as e:
        notes.append(f"pikepdf could not open it ({e}); falling back to MuPDF")
        doc = pymupdf.open(src)
        doc.save(out, garbage=4, clean=True, deflate=True)
        notes.append("Reconstructed with MuPDF")
    chk = pymupdf.open(out)
    result(output=out, pageCount=chk.page_count, notes=notes)


def cmd_linearize(p):
    """Optimise for fast web view — first page streams before the rest."""
    q = which("qpdf")
    if q:
        subprocess.run([q, "--linearize", "--object-streams=generate",
                        p["input"], p["output"]], check=False, capture_output=True)
        if os.path.exists(p["output"]) and os.path.getsize(p["output"]) > 0:
            result(output=p["output"], method="qpdf")
            return
    doc = open_doc(p["input"], p.get("password"))
    save_optimised(doc, p["output"], linear=True)
    result(output=p["output"], method="mupdf")


def cmd_compare(p):
    """Word-level diff between two PDFs, page by page."""
    import difflib
    a = open_doc(p["inputA"], p.get("passwordA"))
    b = open_doc(p["inputB"], p.get("passwordB"))
    pages = []
    for i in range(max(a.page_count, b.page_count)):
        ta = a[i].get_text("text").split() if i < a.page_count else []
        tb = b[i].get_text("text").split() if i < b.page_count else []
        sm = difflib.SequenceMatcher(None, ta, tb)
        changes = []
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            changes.append({"kind": tag,
                            "before": " ".join(ta[i1:i2])[:400],
                            "after": " ".join(tb[j1:j2])[:400]})
        pages.append({"page": i, "similarity": round(sm.ratio(), 3), "changes": changes})
    result(pages=pages,
           identical=all(pg["similarity"] == 1.0 and not pg["changes"] for pg in pages))


# --------------------------------------------------------------------------
# accessibility
# --------------------------------------------------------------------------

def cmd_accessibility_check(p):
    """Audit the document the way Acrobat's accessibility checker does, and say
    plainly which problems RiftPDF can fix on its own."""
    src = p["input"]
    doc = open_doc(src, p.get("password"))
    issues = []

    def add(severity, title, detail, fixable, rule):
        issues.append({"severity": severity, "title": title, "detail": detail,
                       "fixable": fixable, "rule": rule})

    md = doc.metadata or {}

    # --- document level -------------------------------------------------
    if not (md.get("title") or "").strip():
        add("error", "No document title",
            "Screen readers announce the file name instead of a real title.",
            True, "title")

    lang = None
    try:
        with pikepdf.open(src, password=p.get("password") or "") as pdf:
            lang = str(pdf.Root.get("/Lang", "")) or None
            has_struct = "/StructTreeRoot" in pdf.Root
            marked = False
            if "/MarkInfo" in pdf.Root:
                marked = bool(pdf.Root.MarkInfo.get("/Marked", False))
            shows_title = False
            if "/ViewerPreferences" in pdf.Root:
                shows_title = bool(pdf.Root.ViewerPreferences.get("/DisplayDocTitle", False))
    except Exception:
        has_struct, marked, shows_title = False, False, False

    if not lang:
        add("error", "No document language",
            "Without a language, a screen reader may read the text with the wrong pronunciation.",
            True, "lang")

    if not has_struct:
        add("error", "Not tagged",
            "The document has no structure tree, so assistive technology cannot tell "
            "headings from body text, or follow the reading order. This needs a real "
            "tagging pass — RiftPDF cannot invent structure that was never authored.",
            False, "tagged")
    elif not marked:
        add("warning", "Structure present but not marked as tagged",
            "A structure tree exists but /MarkInfo does not declare the file tagged.",
            True, "marked")

    if not shows_title:
        add("warning", "Window shows the file name, not the title",
            "Turning on DisplayDocTitle makes readers announce the real title.",
            True, "displayTitle")

    if doc.is_encrypted:
        try:
            perms = doc.permissions
            if not (perms & pymupdf.PDF_PERM_ACCESSIBILITY):
                add("error", "Screen reader access is blocked by permissions",
                    "The security settings forbid content extraction for accessibility.",
                    True, "permissions")
        except Exception:
            pass

    # --- page level -----------------------------------------------------
    scanned_pages, image_count, alt_missing, tiny_text = [], 0, 0, 0
    for pno in range(doc.page_count):
        progress(pno / max(1, doc.page_count), f"Checking page {pno + 1}")
        page = doc[pno]
        text = page.get_text("text").strip()
        images = doc.get_page_images(pno, full=True)
        image_count += len(images)
        if images and len(text) < 24:
            scanned_pages.append(pno + 1)
        # every image needs a description; without a struct tree none have one
        if not has_struct:
            alt_missing += len(images)
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    if span.get("size", 12) < 6 and span.get("text", "").strip():
                        tiny_text += 1

    if scanned_pages:
        shown = ", ".join(str(n) for n in scanned_pages[:8])
        more = "" if len(scanned_pages) <= 8 else f" and {len(scanned_pages) - 8} more"
        add("error", f"{len(scanned_pages)} page(s) are images with no text",
            f"Pages {shown}{more} look like scans. Nothing on them can be read aloud, "
            "searched or selected until text is recognised.",
            True, "ocr")

    if alt_missing:
        add("error", f"{alt_missing} image(s) have no alternative text",
            "Images need descriptions for screen reader users. This requires a tag "
            "tree, so it goes hand in hand with tagging the document.",
            False, "alt")

    if tiny_text:
        add("warning", f"{tiny_text} run(s) of text below 6 pt",
            "Very small text is hard to read and often unreadable when printed.",
            False, "tinyText")

    if doc.is_form_pdf:
        unlabelled = 0
        for pno in range(doc.page_count):
            for w in doc[pno].widgets():
                if not (w.field_name or "").strip():
                    unlabelled += 1
        if unlabelled:
            add("error", f"{unlabelled} form field(s) have no name",
                "Screen readers read the field name as its label.", False, "fieldNames")

    score = 100
    for issue in issues:
        score -= 18 if issue["severity"] == "error" else 7
    score = max(0, score)

    result(issues=issues, score=score,
           errors=sum(1 for i in issues if i["severity"] == "error"),
           warnings=sum(1 for i in issues if i["severity"] == "warning"),
           pageCount=doc.page_count, imageCount=image_count,
           fixable=[i["rule"] for i in issues if i["fixable"]],
           tagged=has_struct)


def cmd_accessibility_fix(p):
    """Apply the repairs that can be made honestly, and report exactly which."""
    src, out = p["input"], p["output"]
    rules = set(p.get("rules") or [])
    applied, skipped = [], []

    doc = open_doc(src, p.get("password"))
    md = dict(doc.metadata or {})

    if "title" in rules:
        title = (p.get("title") or "").strip()
        if title:
            md["title"] = title
            doc.set_metadata(md)
            applied.append(f"Set document title to “{title}”")
        else:
            skipped.append("No title was supplied")

    doc.save(out, garbage=3, deflate=True, clean=True)
    doc.close()

    try:
        with pikepdf.open(out, allow_overwriting_input=True) as pdf:
            if "lang" in rules:
                lang = p.get("language") or "en-US"
                pdf.Root["/Lang"] = pikepdf.String(lang)
                applied.append(f"Set document language to {lang}")

            if "displayTitle" in rules:
                prefs = pdf.Root.get("/ViewerPreferences")
                if prefs is None:
                    pdf.Root["/ViewerPreferences"] = pdf.make_indirect(pikepdf.Dictionary())
                    prefs = pdf.Root["/ViewerPreferences"]
                prefs["/DisplayDocTitle"] = True
                applied.append("Readers will now show the title instead of the file name")

            if "marked" in rules:
                if "/StructTreeRoot" in pdf.Root:
                    mark = pdf.Root.get("/MarkInfo")
                    if mark is None:
                        pdf.Root["/MarkInfo"] = pdf.make_indirect(pikepdf.Dictionary())
                        mark = pdf.Root["/MarkInfo"]
                    mark["/Marked"] = True
                    applied.append("Declared the document tagged")
                else:
                    skipped.append("Cannot declare the file tagged — it has no structure tree")

            pdf.save(out, linearize=False)
    except Exception as e:
        skipped.append(f"Structural edits failed: {e}")

    result(output=out, applied=applied, skipped=skipped)


def cmd_reading_text(p):
    """Flow the document out as clean reading text, in reading order, for the
    reflow view and read-aloud."""
    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    out = []
    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Reading page {pno + 1}")
        page = doc[pno]
        blocks = []
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            sizes, text = [], []
            for line in b.get("lines", []):
                parts = [sp.get("text", "") for sp in line.get("spans", [])]
                for sp in line.get("spans", []):
                    sizes.append(sp.get("size", 11))
                text.append("".join(parts))
            body = " ".join(t.strip() for t in text if t.strip())
            if not body:
                continue
            avg = sum(sizes) / len(sizes) if sizes else 11
            blocks.append({"text": body, "size": round(avg, 1),
                           "bbox": [round(v, 1) for v in b["bbox"]]})
        # sort roughly into reading order: top to bottom, then left to right
        blocks.sort(key=lambda b: (round(b["bbox"][1] / 8), b["bbox"][0]))
        body_size = 11.0
        if blocks:
            counts = {}
            for b in blocks:
                counts[b["size"]] = counts.get(b["size"], 0) + len(b["text"])
            body_size = max(counts, key=counts.get)
        for b in blocks:
            b["heading"] = b["size"] >= body_size * 1.25
        out.append({"page": pno, "blocks": blocks})
    result(pages=out)


# --------------------------------------------------------------------------
# Acrobat-style extras
# --------------------------------------------------------------------------

def cmd_header_footer(p):
    """Headers and footers with left/centre/right fields, plus Bates numbering."""
    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    size = float(p.get("fontSize", 9))
    margin = float(p.get("margin", 28))
    color = p.get("color", [0.25, 0.25, 0.28])
    font = pick_font(p.get("font"), p.get("bold"), p.get("italic"))
    start = int(p.get("startAt", 1))
    bates_prefix = p.get("batesPrefix", "")
    bates_digits = int(p.get("batesDigits", 6))
    bates_start = int(p.get("batesStart", 1))
    stamp_date = p.get("date") or ""
    stamp_time = p.get("time") or ""
    name = os.path.splitext(os.path.basename(p["input"]))[0]

    slots = [("header", "left"), ("header", "center"), ("header", "right"),
             ("footer", "left"), ("footer", "center"), ("footer", "right")]

    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Stamping page {pno + 1}")
        page = doc[pno]
        rect = page.rect
        n = start + i
        bates = f"{bates_prefix}{str(bates_start + i).zfill(bates_digits)}"
        for band, align in slots:
            template = (p.get(band) or {}).get(align, "")
            if not template:
                continue
            label = (template.replace("{n}", str(n))
                             .replace("{total}", str(len(pages)))
                             .replace("{page}", str(pno + 1))
                             .replace("{bates}", bates)
                             .replace("{filename}", name)
                             .replace("{date}", stamp_date)
                             .replace("{time}", stamp_time))
            width = pymupdf.get_text_length(label, fontname=font, fontsize=size)
            if align == "left":
                x = margin
            elif align == "right":
                x = rect.width - margin - width
            else:
                x = (rect.width - width) / 2
            y = margin if band == "header" else rect.height - margin - size
            page.insert_textbox(pymupdf.Rect(x, y, x + width + 2, y + size * 1.5),
                                label, fontname=font, fontsize=size,
                                color=color, overlay=True)
    save_optimised(doc, p["output"], linear=False)
    result(output=p["output"], pagesStamped=len(pages))


def cmd_tables_to_excel(p):
    """Pull tables out into a real spreadsheet, one sheet per page."""
    import openpyxl
    from openpyxl.styles import Font as XLFont, PatternFill

    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    book = openpyxl.Workbook()
    book.remove(book.active)
    found = 0

    def usable(rows, strict):
        """Reject the noise the whitespace strategy invents out of prose."""
        if len(rows) < 2 or max((len(r) for r in rows), default=0) < 2:
            return False
        cells = [str(c).strip() for r in rows for c in r if c and str(c).strip()]
        if len(cells) < max(4, len(rows)):
            return False
        if not strict:
            return True
        # A real unruled table has short, consistently shaped cells. Running
        # prose chopped into columns does not.
        if len(rows) < 3:
            return False
        lengths = sorted(len(c) for c in cells)
        median = lengths[len(lengths) // 2]
        if median > 22 or max(lengths) > 90:
            return False
        counts = [sum(1 for c in r if c and str(c).strip()) for r in rows]
        common = max(set(counts), key=counts.count)
        if common < 2 or counts.count(common) < len(counts) * 0.6:
            return False
        # cells that read like sentences are a giveaway
        sentences = sum(1 for c in cells if c.count(" ") >= 4)
        return sentences <= len(cells) * 0.25

    # Unruled detection is opt-in: it is guesswork, and on prose it guesses badly.
    strategies = ["lines", "lines_strict"]
    if p.get("includeUnruled"):
        strategies.append("text")

    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Looking for tables on page {pno + 1}")
        page = doc[pno]
        found_here = []
        # ruled tables first; fall back to whitespace alignment only if needed
        for strategy in strategies:
            try:
                located = page.find_tables(strategy=strategy)
            except Exception:
                continue
            candidates = located.tables if hasattr(located, "tables") else list(located)
            good = []
            for table in candidates:
                try:
                    rows = table.extract()
                except Exception:
                    continue
                if usable(rows, strict=(strategy == "text")):
                    good.append(rows)
            if good:
                found_here = good
                break

        for t_index, rows in enumerate(found_here):
            if not rows:
                continue
            found += 1
            title = f"Page {pno + 1}" + (f" ({t_index + 1})" if t_index else "")
            sheet = book.create_sheet(title[:31])
            for r, row in enumerate(rows, start=1):
                for c, value in enumerate(row, start=1):
                    sheet.cell(row=r, column=c,
                               value=("" if value is None else str(value).replace("\n", " ")))
            for cell in sheet[1]:
                cell.font = XLFont(bold=True)
                cell.fill = PatternFill("solid", fgColor="EFEFF4")
            for column in sheet.columns:
                longest = max((len(str(c.value or "")) for c in column), default=8)
                sheet.column_dimensions[column[0].column_letter].width = min(60, max(9, longest + 2))

    if not found:
        raise EngineError(
            "No tables were detected. RiftPDF looks for tables with ruled lines; "
            "turn on “Include tables without borders” to also guess at "
            "whitespace-aligned ones.")

    book.save(p["output"])
    result(output=p["output"], tables=found, sheets=len(book.sheetnames))


def cmd_audit_space(p):
    """Where the bytes actually went — Acrobat's 'audit space usage'."""
    src = p["input"]
    total = os.path.getsize(src)
    buckets = {"Images": 0, "Fonts": 0, "Content streams": 0,
               "Embedded files": 0, "Metadata": 0, "Other": 0}
    with pikepdf.open(src, password=p.get("password") or "") as pdf:
        count = len(pdf.objects)
        for i, obj in enumerate(pdf.objects):
            if i % 500 == 0:
                progress(i / max(1, count), "Measuring objects")
            try:
                if not isinstance(obj, pikepdf.Stream):
                    continue
                raw = obj.read_raw_bytes()
                size = len(raw)
                subtype = str(obj.get("/Subtype", ""))
                otype = str(obj.get("/Type", ""))
                if subtype == "/Image":
                    buckets["Images"] += size
                elif "/FontFile" in obj.keys() or otype == "/Font" or subtype in ("/Type1C", "/CIDFontType0C", "/OpenType"):
                    buckets["Fonts"] += size
                elif subtype == "/XML" or otype == "/Metadata":
                    buckets["Metadata"] += size
                elif otype == "/EmbeddedFile":
                    buckets["Embedded files"] += size
                elif otype == "/XObject" or obj.get("/Length") is not None:
                    buckets["Content streams"] += size
                else:
                    buckets["Other"] += size
            except Exception:
                continue

    accounted = sum(buckets.values())
    buckets["Structure and overhead"] = max(0, total - accounted)
    rows = [{"category": k, "bytes": v, "human": human(v),
             "percent": round(100.0 * v / total, 1) if total else 0}
            for k, v in sorted(buckets.items(), key=lambda kv: -kv[1]) if v > 0]
    result(total=total, totalHuman=human(total), categories=rows)


def _tessdata_dir():
    """Tesseract keeps its language data outside the binary; find it."""
    env = os.environ.get("TESSDATA_PREFIX")
    if env and os.path.isdir(env):
        return env
    for candidate in ("/opt/homebrew/share/tessdata", "/usr/local/share/tessdata",
                      "/usr/share/tesseract-ocr/5/tessdata",
                      "/usr/share/tesseract-ocr/4.00/tessdata",
                      "/usr/share/tessdata",
                      r"C:\\Program Files\\Tesseract-OCR\\tessdata",
                      r"C:\\Program Files (x86)\\Tesseract-OCR\\tessdata"):
        if os.path.isdir(candidate):
            return candidate
    exe = which("tesseract")
    if exe:
        guess = os.path.join(os.path.dirname(os.path.dirname(exe)), "share", "tessdata")
        if os.path.isdir(guess):
            return guess
    return None


# Tesseract names languages in ISO 639-2 ("eng"); Windows wants BCP-47
# ("en-US"). Translate the ones a person is likely to ask for, and otherwise
# pass the tag through so an explicit "pt-BR" still works.
_WINDOWS_LANGUAGE_TAGS = {
    "eng": "en-US", "fra": "fr-FR", "deu": "de-DE", "spa": "es-ES",
    "ita": "it-IT", "por": "pt-PT", "nld": "nl-NL", "swe": "sv-SE",
    "dan": "da-DK", "nor": "nb-NO", "fin": "fi-FI", "pol": "pl-PL",
    "rus": "ru-RU", "jpn": "ja-JP", "kor": "ko-KR", "ces": "cs-CZ",
    "tur": "tr-TR", "ell": "el-GR", "chi_sim": "zh-Hans", "chi_tra": "zh-Hant",
}

# Windows will not recognise an image larger than this on a side.
_WINDOWS_OCR_MAX_DIMENSION = 10000


def windows_ocr_engine(language=None):
    """The recogniser that Windows 10 and 11 already have, via winsdk.

    Nothing needs installing: the language models are part of the OS. This is
    the difference between OCR working and not working on a stock Windows
    machine, where Tesseract is absent and there is no reason to make someone
    go and fetch it.
    """
    if not WINDOWS:
        return None
    try:
        from winsdk.windows.globalization import Language
        from winsdk.windows.media.ocr import OcrEngine
    except Exception:
        return None
    try:
        if language:
            tag = _WINDOWS_LANGUAGE_TAGS.get(language, language)
            engine = OcrEngine.try_create_from_language(Language(tag))
            if engine is not None:
                return engine
            # An unavailable language is worth saying out loud rather than
            # silently recognising in the wrong one.
            installed = [l.language_tag for l in OcrEngine.available_recognizer_languages]
            raise EngineError(
                f"Windows has no OCR language pack for '{tag}'. Installed: "
                f"{', '.join(installed) or 'none'}. Add one under Settings > "
                f"Time & language > Language & region.")
        return OcrEngine.try_create_from_user_profile_languages()
    except EngineError:
        raise
    except Exception:
        return None


def windows_ocr_available():
    try:
        return windows_ocr_engine() is not None
    except Exception:
        return False


def windows_ocr_words(png_bytes, engine):
    """Recognise words, and where each one sits in the image's own pixels."""
    import asyncio

    from winsdk.windows.graphics.imaging import BitmapDecoder
    from winsdk.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    async def run():
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream.get_output_stream_at(0))
        writer.write_bytes(png_bytes)
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        return await engine.recognize_async(bitmap)

    # The Qt app runs engine commands on a worker thread, which has no event
    # loop of its own; asyncio.run makes one and tears it down again.
    recognised = asyncio.run(run())

    words = []
    for line in recognised.lines:
        for word in line.words:
            if not word.text.strip():
                continue
            box = word.bounding_rect
            words.append((word.text, box.x, box.y, box.width, box.height))
    return words


def weld_text_layer(page, words, scale):
    """Lay recognised words onto a page as text that draws nothing.

    Render mode 3 is invisible but selectable, searchable and copyable, which
    is the whole point of OCR. The page's own appearance is left exactly as it
    was -- unlike the Tesseract path, which rasterises each page into a fresh
    PDF and so throws away whatever quality the original had.

    Each word is scaled horizontally to the width the recogniser measured, the
    same way cmd_ocr_layer does it: a morph matrix stretches the glyphs
    sideways without touching their height, so selecting a word highlights
    that word and not half of its neighbour.
    """
    rotation = page.rotation
    derotate = page.derotation_matrix
    added = 0
    for text, x, y, width, height in words:
        box_width = max(1.0, width * scale)
        box_height = max(1.0, height * scale)
        size = box_height * 0.86
        length = pymupdf.get_text_length(text, fontname="helv", fontsize=size) or 1

        # Pixels are in the page as displayed; insert_text works in the page's
        # own unrotated space, so send the point back through the rotation.
        origin = pymupdf.Point(x * scale, (y + height) * scale - box_height * 0.18)
        if rotation:
            origin = origin * derotate
        try:
            page.insert_text(origin, text, fontname="helv", fontsize=size,
                             render_mode=3,                    # invisible
                             rotate=rotation,
                             morph=(origin, pymupdf.Matrix(box_width / length, 0, 0, 1, 0, 0)))
            added += 1
        except Exception:
            # One unrenderable glyph must not cost the rest of the page.
            continue
    return added


def cmd_ocr(p):
    """Recognise text on scanned pages and weld in a searchable text layer.

    Two recognisers, preferred in this order: Tesseract when it is installed,
    because its accuracy is still the better of the two; otherwise the one
    built into Windows, which needs nothing fetched or paid for. Pages that
    already carry real text are copied through untouched, so a mixed document
    does not get flattened into images.
    """
    backend = (p.get("backend") or "auto").lower()
    have_tesseract = bool(which("tesseract"))

    if backend == "tesseract" and not have_tesseract:
        raise EngineError(
            "Tesseract is not installed. On Windows install it from "
            "https://github.com/UB-Mannheim/tesseract/wiki, on macOS run "
            "'brew install tesseract'.")
    if backend == "auto":
        backend = "tesseract" if have_tesseract else ("windows" if WINDOWS else "")

    if backend == "windows":
        return _ocr_windows(p)
    if backend != "tesseract":
        raise EngineError(
            "No OCR engine is available. Install Tesseract — on Windows from "
            "https://github.com/UB-Mannheim/tesseract/wiki, on macOS with "
            "'brew install tesseract'.")

    tessdata = _tessdata_dir()
    if not tessdata:
        raise EngineError("Tesseract is installed but its language data was not found. "
                          "Set TESSDATA_PREFIX to the tessdata folder.")
    os.environ["TESSDATA_PREFIX"] = tessdata

    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    language = p.get("language", "eng")
    dpi = int(p.get("dpi", 300))
    force = bool(p.get("force"))

    out = pymupdf.open()
    recognised = 0
    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Reading page {pno + 1} of {len(pages)}")
        page = doc[pno]
        existing = page.get_text("text").strip()
        if len(existing) > 20 and not force:
            out.insert_pdf(doc, from_page=pno, to_page=pno)
            continue
        pix = page.get_pixmap(dpi=dpi)
        try:
            data = pix.pdfocr_tobytes(language=language, tessdata=tessdata)
        except Exception as exc:
            raise EngineError(f"Tesseract failed on page {pno + 1}: {exc}")
        piece = pymupdf.open("pdf", data)
        out.insert_pdf(piece)
        piece.close()
        recognised += 1

    progress(0.95, "Writing")
    save_optimised(out, p["output"], linear=False)
    characters = 0
    check = pymupdf.open(p["output"])
    for page in check:
        characters += len(page.get_text("text").strip())
    check.close()
    result(output=p["output"], engine="tesseract", pagesRecognised=recognised,
           pagesCopied=len(pages) - recognised, characters=characters)


def _ocr_windows(p):
    """OCR through the recogniser Windows already ships.

    The original page is kept and an invisible text layer is laid over it, so
    a scan becomes searchable without being re-rendered and losing quality.
    """
    language = p.get("language") or None
    engine = windows_ocr_engine(language)
    if engine is None:
        raise EngineError(
            "Windows OCR is unavailable. It needs Windows 10 or later and the "
            "'winsdk' package; run setup_windows.ps1 to install it.")

    doc = open_doc(p["input"], p.get("password"))
    pages = parse_pages(p.get("pages"), doc.page_count)
    dpi = int(p.get("dpi", 300))
    force = bool(p.get("force"))

    out = pymupdf.open()
    recognised = 0
    words_found = 0
    for i, pno in enumerate(pages):
        progress(i / max(1, len(pages)), f"Reading page {pno + 1} of {len(pages)}")
        page = doc[pno]
        existing = page.get_text("text").strip()
        out.insert_pdf(doc, from_page=pno, to_page=pno)
        if len(existing) > 20 and not force:
            continue

        target = out[-1]
        # Keep the render inside the recogniser's size limit, or it refuses.
        box = target.rect
        longest = max(box.width, box.height) or 1
        page_dpi = min(dpi, int(_WINDOWS_OCR_MAX_DIMENSION * 72 / longest))
        page_dpi = max(72, page_dpi)

        pix = target.get_pixmap(dpi=page_dpi)
        words = windows_ocr_words(pix.tobytes("png"), engine)
        words_found += weld_text_layer(target, words, 72.0 / page_dpi)
        recognised += 1

    progress(0.95, "Writing")
    save_optimised(out, p["output"], linear=False)
    characters = 0
    check = pymupdf.open(p["output"])
    for page in check:
        characters += len(page.get_text("text").strip())
    check.close()

    note = None
    if recognised and not words_found:
        note = ("No text was recognised. The pages may be blank, or the text "
                "may be in a language Windows has no OCR pack for.")
    result(output=p["output"], engine="windows", pagesRecognised=recognised,
           pagesCopied=len(pages) - recognised, characters=characters,
           words=words_found, note=note)


def cmd_selftest(p):
    """What this machine can do, over the same channel as every other command.

    Reachable as a command so a packaged build can be asked directly, without
    a Python interpreter to import the engine with.
    """
    result(**selftest())


def cmd_merge_annotations(p):
    """Put the markup from one file onto the well-compressed bytes of another.

    PDFKit re-encodes images when it writes a document, which can more than
    double a scanned page. So the app keeps the engine's output and, on save,
    transplants only the annotations onto it rather than accepting PDFKit's
    whole rewrite.
    """
    base, overlay, out = p["base"], p["overlay"], p["output"]

    with pikepdf.open(overlay) as source:
        if len(source.pages) == 0:
            raise EngineError("The overlay document has no pages.")
        # Form fields live in both the page annotations and the AcroForm field
        # tree; splitting them across two files would break the form, so leave
        # these documents to PDFKit.
        if "/AcroForm" in source.Root:
            raise EngineError("ACROFORM_PRESENT")
        page_count = len(source.pages)

    with pikepdf.open(base) as target:
        if len(target.pages) != page_count:
            raise EngineError("PAGE_COUNT_MISMATCH")

    with pikepdf.open(base) as target, pikepdf.open(overlay) as source:
        moved = 0
        for tpage, spage in zip(target.pages, source.pages):
            annots = spage.get("/Annots")
            if annots is None or len(annots) == 0:
                if "/Annots" in tpage:
                    del tpage["/Annots"]
                continue
            copied = [target.copy_foreign(a) for a in annots]
            tpage["/Annots"] = target.make_indirect(pikepdf.Array(copied))
            moved += len(copied)
        target.save(out, linearize=False)

    # never hand back something that lost markup
    check = pymupdf.open(out)
    found = sum(len(list(page.annots())) for page in check)
    pages = check.page_count
    check.close()
    if found != moved:
        raise EngineError("Annotations did not survive the transplant.")

    result(output=out, annotations=moved, pageCount=pages,
           size=os.path.getsize(out))


# --------------------------------------------------------------------------
# dispatch
# --------------------------------------------------------------------------

COMMANDS = {
    "info": cmd_info,
    "compress": cmd_compress,
    "compress_target": cmd_compress_target,
    "metadata_set": cmd_metadata_set,
    "metadata_strip": cmd_metadata_strip,
    "sanitize": cmd_sanitize,
    "merge": cmd_merge,
    "split": cmd_split,
    "images_to_pdf": cmd_images_to_pdf,
    "pdf_to_images": cmd_pdf_to_images,
    "extract_images": cmd_extract_images,
    "pdf_to_word": cmd_pdf_to_word,
    "pdf_to_text": cmd_pdf_to_text,
    "office_to_pdf": cmd_office_to_pdf,
    "watermark": cmd_watermark,
    "page_numbers": cmd_page_numbers,
    "redact": cmd_redact,
    "redact_search": cmd_redact_search,
    "text_spans": cmd_text_spans,
    "text_edit": cmd_text_edit,
    "add_text": cmd_add_text,
    "place_images": cmd_place_images,
    "ocr_layer": cmd_ocr_layer,
    "encrypt": cmd_encrypt,
    "decrypt": cmd_decrypt,
    "page_ops": cmd_page_ops,
    "bookmarks_set": cmd_bookmarks_set,
    "attachments": cmd_attachments,
    "form_fields": cmd_form_fields,
    "form_fill": cmd_form_fill,
    "flatten": cmd_flatten,
    "repair": cmd_repair,
    "linearize": cmd_linearize,
    "compare": cmd_compare,
    "accessibility_check": cmd_accessibility_check,
    "accessibility_fix": cmd_accessibility_fix,
    "reading_text": cmd_reading_text,
    "header_footer": cmd_header_footer,
    "tables_to_excel": cmd_tables_to_excel,
    "audit_space": cmd_audit_space,
    "merge_annotations": cmd_merge_annotations,
    "ocr": cmd_ocr,
    "selftest": cmd_selftest,
}


def main():
    if len(sys.argv) < 2:
        emit({"type": "error", "message": "No command given",
              "detail": "commands: " + ", ".join(sorted(COMMANDS))})
        return 2
    name = sys.argv[1]
    if name == "--selftest":
        payload = {"type": "result"}
        payload.update(selftest())
        emit(payload)
        return 0
    fn = COMMANDS.get(name)
    if not fn:
        emit({"type": "error", "message": f"Unknown command '{name}'"})
        return 2
    try:
        if len(sys.argv) > 2 and os.path.exists(sys.argv[2]):
            with open(sys.argv[2], "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        else:
            payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    except Exception as e:
        emit({"type": "error", "message": f"Bad payload: {e}"})
        return 2
    try:
        _dispatch(name, fn, payload)
        return 0
    except EngineError as e:
        emit({"type": "error", "message": str(e)})
        return 1
    except Exception as e:
        emit({"type": "error", "message": str(e), "detail": traceback.format_exc()})
        return 1


if __name__ == "__main__":
    sys.exit(main())
