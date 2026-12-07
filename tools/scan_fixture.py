#!/usr/bin/env python3
"""Make a realistic scanned document to test compression with.

    python tools/scan_fixture.py scan.pdf [pages]

A 300 dpi colour scan of a made-up business statement -- letterhead, small
print, a table of amounts, a blue signature, a red stamp and a photo, with
paper tint, noise, softness and a slight skew on top, the way a real scanner
leaves a page -- plus an invisible text layer like OCR leaves, so a test can
check that it survives. Everything in it is invented.
"""

import io
import math
import random
import sys

import cv2
import numpy as np
import pymupdf
from PIL import Image

FILLER = ("The parties agree that the amounts set out below are payable within thirty days "
          "of the invoice date. Any amount outstanding after that period accrues interest at "
          "the rate stated in clause 4.2. Goods remain the property of the supplier until paid "
          "in full. Questions about this statement should be raised within fourteen days. ")
HIDDEN_TEXT = "Northfield Trading Company statement of account"


def _draw(doc, n, rng):
    a4 = pymupdf.paper_rect("a4")
    p = doc.new_page(width=a4.width, height=a4.height)
    p.draw_circle((70, 62), 22, color=None, fill=(0.80, 0.22, 0.20))
    p.draw_circle((70, 62), 11, color=None, fill=(1, 0.85, 0.3))
    p.insert_text((102, 58), "Northfield Trading Company", fontname="hebo", fontsize=17,
                  color=(0.15, 0.2, 0.45))
    p.insert_text((102, 74), "14 Harbour Road, Riverside  -  +00 000 000 000", fontname="helv",
                  fontsize=8.5, color=(0.35, 0.35, 0.35))
    p.draw_line((40, 95), (555, 95), color=(0.15, 0.2, 0.45), width=1.2)
    p.insert_text((40, 125), f"STATEMENT OF ACCOUNT - PAGE {n}", fontname="hebo", fontsize=12)
    y = 145
    for _ in range(3):
        p.insert_textbox(pymupdf.Rect(40, y, 555, y + 70), FILLER, fontname="tiro",
                         fontsize=9.5, align=3)
        y += 72
    rows = [("Ref", "Description", "Qty", "Unit", "Amount")]
    for i in range(12):
        q, u = rng.randint(1, 40), rng.randint(120, 9800) / 10
        rows.append((f"INV-{4180 + i + n * 20}", f"Item {chr(65 + i)} supply and delivery",
                     str(q), f"{u:,.2f}", f"{q * u:,.2f}"))
    xs = [40, 115, 360, 400, 470, 555]
    for r, row in enumerate(rows):
        top = y + r * 17
        if r == 0:
            p.draw_rect((40, top, 555, top + 17), color=None, fill=(0.88, 0.9, 0.95))
        for c, cell in enumerate(row):
            p.insert_text((xs[c] + 4, top + 12), cell, fontname="hebo" if r == 0 else "helv",
                          fontsize=8.5)
        p.draw_line((40, top + 17), (555, top + 17), color=(0.6, 0.6, 0.6), width=0.5)
    for x in xs:
        p.draw_line((x, y), (x, y + 17 * len(rows)), color=(0.6, 0.6, 0.6), width=0.5)
    y += 17 * len(rows) + 25
    p.insert_textbox(pymupdf.Rect(40, y, 340, y + 120), FILLER * 2, fontname="tiro",
                     fontsize=8, align=3)
    return p, y


def make(path, pages=2):
    rng = random.Random(7)
    noise = np.random.default_rng(7)
    drawn = pymupdf.open()
    for n in range(1, pages + 1):
        p, y = _draw(drawn, n, rng)
        if n == 1:
            h, w = 260, 360
            yy, xx = np.mgrid[0:h, 0:w]
            img = np.stack([120 + 80 * np.sin(xx / 40), 140 + 60 * np.cos(yy / 35),
                            90 + 70 * np.sin((xx + yy) / 60)], -1)
            img = np.clip(img + noise.normal(0, 6, img.shape), 0, 255).astype(np.uint8)
            buf = io.BytesIO()
            Image.fromarray(img).save(buf, "PNG")
            p.insert_image(pymupdf.Rect(360, y, 555, y + 140), stream=buf.getvalue())

    out = pymupdf.open()
    for n, p in enumerate(drawn):
        pix = p.get_pixmap(dpi=300)
        a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[:, :, :3].astype(np.float32)
        hgt, wid = a.shape[:2]
        if n == 0:
            # blue ballpoint signature and a red rubber stamp, as real ink is
            sig = np.zeros((hgt, wid), np.uint8)
            pts = [(int(1650 + t * 3.2 + 60 * math.sin(t / 9)),
                    int(3050 + 45 * math.sin(t / 6) + 20 * math.cos(t / 3.3))) for t in range(220)]
            cv2.polylines(sig, [np.array(pts)], False, 255, 5, cv2.LINE_AA)
            sig = cv2.GaussianBlur(sig, (3, 3), 0) / 255.0
            a = a * (1 - sig[..., None]) + np.array([40, 60, 160], np.float32) * sig[..., None]
            stamp = np.zeros((hgt, wid), np.uint8)
            cv2.circle(stamp, (520, 3020), 190, 255, 12)
            cv2.circle(stamp, (520, 3020), 150, 255, 5)
            cv2.putText(stamp, "PAID", (400, 3055), cv2.FONT_HERSHEY_DUPLEX, 3.2, 255, 9, cv2.LINE_AA)
            stamp = (stamp / 255.0) * np.clip(noise.normal(0.85, 0.15, (hgt, wid)), 0, 1)
            a = a * (1 - stamp[..., None]) + np.array([200, 40, 50], np.float32) * stamp[..., None]
        # paper tint, uneven light, sensor noise, softness and a slight skew
        yy = np.linspace(0, 1, hgt)[:, None]
        a = a * (np.array([246, 242, 230], np.float32) * (0.97 + 0.03 * yy)[..., None] / 255.0)
        a += noise.normal(0, 4.0, a.shape)
        a = cv2.GaussianBlur(np.clip(a, 0, 255).astype(np.uint8), (0, 0), 0.7)
        m = cv2.getRotationMatrix2D((wid / 2, hgt / 2), 0.35 if n == 0 else -0.25, 1.0)
        a = cv2.warpAffine(a, m, (wid, hgt), borderValue=(240, 236, 224))
        buf = io.BytesIO()
        Image.fromarray(a).save(buf, "JPEG", quality=92, dpi=(300, 300))
        q = out.new_page(width=p.rect.width, height=p.rect.height)
        q.insert_image(q.rect, stream=buf.getvalue())
        # an invisible text layer, the way OCR leaves one
        q.insert_text((102, 58), HIDDEN_TEXT, fontsize=10, render_mode=3)
    out.save(str(path), garbage=4, deflate=True)
    out.close()
    drawn.close()
    return path


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "scan.pdf"
    make(target, int(sys.argv[2]) if len(sys.argv) > 2 else 2)
    print(target)
