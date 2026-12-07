# RiftPDF

Two applications sharing one engine. A native macOS app in Swift, and a
Qt application for Windows and Linux, both driving the same Python engine.

```
engine/riftpdf_engine.py   the engine — 40 commands, all the PDF work
engine/jbig2/              RiftPDF's own lossless JBIG2 encoder, a C extension
Sources/RiftPDF/           macOS app (SwiftUI + PDFKit), ~7,000 lines
qt/riftpdf_qt/             Windows and Linux app (PySide6)
tools/selfcheck.py         proves compression and OCR work on this machine
```

The engine runs two ways: the macOS app spawns it as a subprocess and reads
JSON lines from stdout; the Qt app imports it and calls `run_command()` on a
worker thread, because a PyInstaller bundle cannot spawn itself.

## Running and building

```bash
# macOS
./setup.sh && ./build.sh            # installs to /Applications/RiftPDF.app
# Windows
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
# either
python tools/selfcheck.py           # capability report + compression and OCR proof
python qt/main.py                   # the Qt app
python qt/main.py --command selftest            # no window, prints JSON to stderr
python qt/main.py --command ocr --input a.pdf --output b.pdf
```

Verify an interface without a person watching — both apps photograph their
own windows, which needs no screen-recording permission:

```bash
RIFTPDF_SNAPSHOT=/tmp/a.png RIFTPDF_OPEN=/some.pdf /Applications/RiftPDF.app/Contents/MacOS/RiftPDF
RIFTPDF_QT_SNAPSHOT=/tmp/b.png python qt/main.py some.pdf
```

macOS caveat: `PDFView` draws through a `CATiledLayer`, so the page area comes
out blank in that self-snapshot even when it renders correctly. Use real
`screencapture` to check the macOS canvas. The Qt snapshot has no such problem.

## Things that cost real time to learn

**Compression depended entirely on Ghostscript, silently.** `rewrite_images`
requires `dpi_target` to be strictly less than `dpi_threshold`; both were the
same, so every call raised into an `except` whose message went to a progress
channel nobody read. Image recompression had never run. Ghostscript was doing
100% of the work — and a GUI app launched from Finder inherits a bare PATH with
no `/opt/homebrew/bin`, so the app never found it. It worked in every terminal
test and had never worked in the app. **Test with the external tools absent**:
`tools/selfcheck.py` does this.

**Ghostscript is `gswin64c.exe` on Windows.** `which("gs")` can never find it.
See `TOOL_ALIASES` and `EXTRA_TOOL_DIRS` in the engine.

**A preset that finds nothing to resample must say so.** Compression results
carry `note` and `imageError` for exactly this; a silent 0% reduction reads as
a broken app.

**PDFKit's writer inflates files** — it re-encodes images and duplicates
objects shared between pages, more than doubling a compressed scan. `PDFDoc`
therefore tracks a *backing file* whose bytes are the current content, and
saving copies those bytes rather than re-serialising. Any in-memory edit clears
it, because saving stale bytes would lose the user's markup.
`merge_annotations` transplants markup onto the engine's bytes when PDFKit has
to write. macOS only; the Qt app writes engine output directly.

**Size shown must be the size the user will get.** In-place compression does
not touch the file until save, so the status bar shows `367 KB → 138 KB` while
smaller bytes are pending. A correct backend plus an honest message still read
as failure when the number on screen was the stale one.

**The macOS app must live in `/Applications`.** macOS gates anything under
`~/Desktop` behind the Desktop-access prompt, which blocks the app from reading
its own bundled engine — the symptom is "Engine starting…" forever.

**OCR needs nothing installed on Windows.** Windows 10 and 11 ship
`Windows.Media.Ocr`, reached through the `winsdk` package, so the OCR button
works on a stock machine with no Tesseract. `cmd_ocr` picks Tesseract when it
is there and Windows otherwise. The Windows path keeps the original page and
lays an invisible text layer over it, rather than rasterising the page the way
Tesseract's writer does, so nothing is re-rendered. PyInstaller needs
`--collect-all winsdk`: those namespaces are extension modules loaded at run
time, so nothing static points at them and they would be dropped, silently
taking OCR with them.

**Word to PDF needs no LibreOffice where Office exists.** `cmd_office_to_pdf`
falls back to Microsoft Office over COM, driven through a PowerShell script
rather than a COM binding, so nothing joins requirements and nothing extra has
to survive PyInstaller. It only quits the Office application when it had no
documents open beforehand: Word is effectively single-instance, and quitting it
underneath a person would take their unsaved work with it.

**PyInstaller collects Qt as binaries, not as modules.** `--exclude-module
PySide6.QtQuick` changes nothing: the PySide6 hook copies the DLLs directly, so
the only way to drop them is to delete them after the build, which
`prune_unused_qt` does. Worth checking rather than reasoning about, too -- Qt
PDF ships a QML module next to the widget one, so "a Widgets app cannot need
Quick" is a guess until the packaged app has actually rendered a document
without it.

**The macOS download never worked on anyone else's Mac.** `setup.sh` made a
virtual environment and `build.sh` copied it into the app. A venv's `python` is
a symlink to the interpreter that created it — `/opt/homebrew/opt/python@3.15`
on the CI runner — so on any other Mac the link dangled and every engine
command failed, while the window still opened and looked fine. It passed every
check because every check ran on the machine that built it. The app now carries
a relocatable CPython (python-build-standalone, pinned and checksummed in
`setup.sh`) at `Contents/Resources/engine/python`, and the release workflow
unzips its own package somewhere fresh, deletes the copy it was built from, and
runs the command sweep with the packaged Python under `env -i`. Look for
absolute symlinks and paths in anything that ships.

**Unpinned requirements change the product without a commit.** Between
September and November the same source built a Windows installer 29 MB larger,
because `pymupdf>=1.24` had resolved to a new major version that pulls in
onnxruntime. Both requirements files are pinned to what 1.1.0 was verified
with; move them on purpose and re-run `tools/command_sweep.py`.

**The macOS app shipped pip.** `build.sh` copied the environment wholesale, which
included 10.8 MB of pip inside the bundle, vendored Windows `.exe` launchers and
all. Found only by looking at what the package contained rather than at what it
was supposed to contain. `setuptools` is left in on purpose: some libraries
still import `pkg_resources` at run time.

**PowerShell breaks two obvious things about a windowed .exe.** It strips the
quotes out of an inline JSON argument before the program sees it, so
`--command` takes plain flags instead. And it does not wait for a GUI-subsystem
program, so `& $exe` returns before any work is done and reads as a silent
failure — `Start-Process -Wait` is required. Both were found by running them,
which is the only way they get found.

**Scans are compressed in layers, and the layers are easy to damage.**
`compress_target` rebuilds a scanned page as paper + photos + 1-bit ink
stencils (the `mrc_*` functions). Four things each cost a round of debugging:

- PyMuPDF's `rewrite_images` re-encodes every JPEG it is allowed to touch,
  resampled or not. Run after the layers are in, it silently compressed the
  photo and paper layers a second time, which also made the rungs come out of
  size order. The final pass runs with `lossy=False, bitonal=False`.
- Mask polarity differs by filter. A CCITT stencil (BlackIs1 false) needs
  `Decode [1 0]`; a JBIG2 one needs no Decode at all, because the JBIG2 filter
  already hands back 0 for ink. Getting either wrong paints the paper and
  leaves the text blank, and only a render shows it.
- Grey levels must be voted per stroke, not per pixel. By pixels, a page of
  black text outvoted a grey address line, which came out half black and half
  missing. Colour is then smoothed over a neighbourhood, or a scanner's colour
  fringe on navy letters becomes a teal ink of its own.
- Anything left in the low-resolution paper layer spreads: photos and the haze
  round ink are cut out of it and filled from the paper around them.

Never use JBIG2's lossy symbol mode: it substitutes look-alike characters.
The encoder only writes lossless generic regions. Text below 150 dpi breaks
up, so no rung goes lower. Check renders in PDFKit too, not just MuPDF.

**Greyscale compression garbled every colour JPEG.** PyMuPDF's
`set_to_gray` relabels a JPEG as one-channel grey and leaves the data
three-channel, so each page rendered stretched three times across, in stripes.
Every greyscale rung of "Pick a size" did this and nothing raised.
`_repair_gray_jpegs` re-encodes them, and the sweep compares pixels. It was
found only by looking at a rendered page, which is the lesson.

**PyInstaller cannot see the engine's imports.** The engine is added to the
Windows bundle as a data file, so every module it needs -- numpy, cv2,
riftpdf_jbig2 -- has to be a `--hidden-import`. CI makes the packaged .exe
compress a scan, because that is the only place a missing one would show.

## State

macOS: complete and installed. Windows: verified on the machine itself. The
`.exe` launches, renders and resolves its bundled engine; 42 of the 43 engine
commands were run there and all worked, the 43rd being macOS-only. Compression
works without Ghostscript, OCR without Tesseract, Word and Excel conversion
without LibreOffice, and Read Out Loud reaches Windows voices.
`docs/WINDOWS.md` records what was actually run.

Never claim a feature works without having run it in the configuration the user
has. Three rounds of "it works for me" on the compression bug were three rounds
of testing the wrong machine.
