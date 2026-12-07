# Builds the riftpdf_jbig2 extension into whichever Python runs this:
#     python -m pip install ./engine/jbig2
# Optional. Without it the engine falls back to CCITT Group 4, which is also
# lossless, just about a third larger.
from setuptools import Extension, setup

setup(
    name="riftpdf-jbig2",
    version="1.0.0",
    description="Lossless JBIG2 generic-region encoder for RiftPDF",
    license="AGPL-3.0-or-later",
    ext_modules=[Extension("riftpdf_jbig2", ["riftpdf_jbig2.c"],
                           extra_compile_args=["-O2"] if __import__("os").name != "nt" else ["/O2"])],
)
