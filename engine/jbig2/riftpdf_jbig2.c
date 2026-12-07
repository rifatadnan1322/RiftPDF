/*
 * Lossless JBIG2 encoding for RiftPDF -- generic region coding only.
 *
 * Compresses a black-and-white image to a JBIG2 stream that a PDF can carry
 * with /JBIG2Decode, typically a third smaller than CCITT Group 4.
 *
 * Deliberately only the generic-region part of the standard (ITU-T T.88,
 * section 6.2, with the MQ arithmetic coder of Annex E). Symbol coding --
 * where similar-looking characters share one stored shape -- is smaller
 * still, but it is what made Xerox copiers swap a 6 for an 8, and RiftPDF
 * is used on bank statements. Every pixel here decodes exactly as given.
 *
 * Part of RiftPDF, GNU AGPL v3.0 or later.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* ---------------------------------------------------------------- output */

typedef struct {
    uint8_t *data;
    size_t len, cap;
    int failed;
} Buffer;

static void put(Buffer *b, uint8_t byte) {
    if (b->failed) return;
    if (b->len == b->cap) {
        size_t cap = b->cap ? b->cap * 2 : 4096;
        uint8_t *grown = realloc(b->data, cap);
        if (!grown) { b->failed = 1; return; }
        b->data = grown;
        b->cap = cap;
    }
    b->data[b->len++] = byte;
}

static void put32(Buffer *b, uint32_t v) {
    put(b, (uint8_t)(v >> 24)); put(b, (uint8_t)(v >> 16));
    put(b, (uint8_t)(v >> 8));  put(b, (uint8_t)v);
}

/* ------------------------------------------------- MQ coder, T.88 Annex E */

static const struct { uint16_t qe; uint8_t nmps, nlps, sw; } QE[47] = {
    {0x5601, 1, 1, 1},  {0x3401, 2, 6, 0},  {0x1801, 3, 9, 0},  {0x0AC1, 4, 12, 0},
    {0x0521, 5, 29, 0}, {0x0221, 38, 33, 0}, {0x5601, 7, 6, 1}, {0x5401, 8, 14, 0},
    {0x4801, 9, 14, 0}, {0x3801, 10, 14, 0}, {0x3001, 11, 17, 0}, {0x2401, 12, 18, 0},
    {0x1C01, 13, 20, 0}, {0x1601, 29, 21, 0}, {0x5601, 15, 14, 1}, {0x5401, 16, 14, 0},
    {0x5101, 17, 15, 0}, {0x4801, 18, 16, 0}, {0x3801, 19, 17, 0}, {0x3401, 20, 18, 0},
    {0x3001, 21, 19, 0}, {0x2801, 22, 19, 0}, {0x2401, 23, 20, 0}, {0x2201, 24, 21, 0},
    {0x1C01, 25, 22, 0}, {0x1801, 26, 23, 0}, {0x1601, 27, 24, 0}, {0x1401, 28, 25, 0},
    {0x1201, 29, 26, 0}, {0x1101, 30, 27, 0}, {0x0AC1, 31, 28, 0}, {0x09C1, 32, 29, 0},
    {0x08A1, 33, 30, 0}, {0x0521, 34, 31, 0}, {0x0441, 35, 32, 0}, {0x02A1, 36, 33, 0},
    {0x0221, 37, 34, 0}, {0x0141, 38, 35, 0}, {0x0111, 39, 36, 0}, {0x0085, 40, 37, 0},
    {0x0049, 41, 38, 0}, {0x0025, 42, 39, 0}, {0x0015, 43, 40, 0}, {0x0009, 44, 41, 0},
    {0x0005, 45, 42, 0}, {0x0001, 45, 43, 0}, {0x5601, 46, 46, 0},
};

typedef struct {
    uint32_t a, c;
    int ct;
    int b;          /* byte waiting to be written; -1 before the first */
    uint8_t b_value;
    Buffer *out;
    uint8_t index[65536];
    uint8_t mps[65536];
} MQ;

static void byteout(MQ *m) {
    /* E.2.8. The pending byte is held back until the next is known, so a
       carry can still reach it. */
    if (m->b >= 0 && m->b_value == 0xFF) {
        put(m->out, m->b_value);
        m->b_value = (uint8_t)(m->c >> 20);
        m->c &= 0xFFFFF;
        m->ct = 7;
        return;
    }
    if (m->c >= 0x8000000) {
        if (m->b >= 0) {
            m->b_value += 1;
            if (m->b_value == 0xFF) {
                m->c &= 0x7FFFFFF;
                put(m->out, m->b_value);
                m->b_value = (uint8_t)(m->c >> 20);
                m->c &= 0xFFFFF;
                m->ct = 7;
                return;
            }
        }
    }
    if (m->b >= 0) put(m->out, m->b_value);
    m->b = 1;
    m->b_value = (uint8_t)(m->c >> 19);
    m->c &= 0x7FFFF;
    m->ct = 8;
}

static void renorm(MQ *m) {
    do {
        m->a <<= 1;
        m->c <<= 1;
        if (--m->ct == 0) byteout(m);
    } while ((m->a & 0x8000) == 0);
}

static void encode(MQ *m, uint32_t cx, int bit) {
    uint8_t i = m->index[cx];
    uint32_t qe = QE[i].qe;
    m->a -= qe;
    if (bit == m->mps[cx]) {
        if ((m->a & 0x8000) == 0) {
            if (m->a < qe) m->a = qe; else m->c += qe;
            m->index[cx] = QE[i].nmps;
            renorm(m);
        } else {
            m->c += qe;
        }
    } else {
        if (m->a < qe) m->c += qe; else m->a = qe;
        if (QE[i].sw) m->mps[cx] ^= 1;
        m->index[cx] = QE[i].nlps;
        renorm(m);
    }
}

static void flush(MQ *m) {
    /* E.2.9 */
    uint32_t tempc = m->c + m->a;
    m->c |= 0xFFFF;
    if (m->c >= tempc) m->c -= 0x8000;
    m->c <<= m->ct;
    byteout(m);
    m->c <<= m->ct;
    byteout(m);
    if (m->b >= 0) {
        put(m->out, m->b_value);
        if (m->b_value != 0xFF) put(m->out, 0xFF);
    } else {
        put(m->out, 0xFF);
    }
    put(m->out, 0xAC);
}

/* --------------------------------------------------- generic region coding */

/* rows are packed 8 pixels to a byte, most significant bit first, 1 = black */
static inline int pixel(const uint8_t *img, int stride, int w, int h, int x, int y) {
    if (x < 0 || y < 0 || x >= w || y >= h) return 0;
    return (img[(size_t)y * stride + (x >> 3)] >> (7 - (x & 7))) & 1;
}

/* Template 0 with the standard adaptive pixels (3,-1) (-3,-1) (2,-2) (-2,-2),
   bit for bit as T.88 6.2.5.3 lays the context out. */
static inline uint32_t context0(const uint8_t *img, int s, int w, int h, int x, int y) {
    uint32_t c = 0;
    c |= (uint32_t)pixel(img, s, w, h, x - 1, y) << 0;
    c |= (uint32_t)pixel(img, s, w, h, x - 2, y) << 1;
    c |= (uint32_t)pixel(img, s, w, h, x - 3, y) << 2;
    c |= (uint32_t)pixel(img, s, w, h, x - 4, y) << 3;
    c |= (uint32_t)pixel(img, s, w, h, x + 3, y - 1) << 4;
    c |= (uint32_t)pixel(img, s, w, h, x + 2, y - 1) << 5;
    c |= (uint32_t)pixel(img, s, w, h, x + 1, y - 1) << 6;
    c |= (uint32_t)pixel(img, s, w, h, x + 0, y - 1) << 7;
    c |= (uint32_t)pixel(img, s, w, h, x - 1, y - 1) << 8;
    c |= (uint32_t)pixel(img, s, w, h, x - 2, y - 1) << 9;
    c |= (uint32_t)pixel(img, s, w, h, x - 3, y - 1) << 10;
    c |= (uint32_t)pixel(img, s, w, h, x + 2, y - 2) << 11;
    c |= (uint32_t)pixel(img, s, w, h, x + 1, y - 2) << 12;
    c |= (uint32_t)pixel(img, s, w, h, x + 0, y - 2) << 13;
    c |= (uint32_t)pixel(img, s, w, h, x - 1, y - 2) << 14;
    c |= (uint32_t)pixel(img, s, w, h, x - 2, y - 2) << 15;
    return c;
}

static int rows_equal(const uint8_t *img, int stride, int y) {
    if (y == 0) {
        for (int i = 0; i < stride; i++) if (img[i]) return 0;
        return 1;
    }
    return memcmp(img + (size_t)y * stride, img + (size_t)(y - 1) * stride, stride) == 0;
}

static void segment_header(Buffer *b, uint32_t number, uint8_t type, uint32_t length) {
    put32(b, number);
    put(b, type);           /* page association in one byte, retain flags clear */
    put(b, 0x00);           /* refers to no other segment */
    put(b, 0x01);           /* page 1 */
    put32(b, length);
}

static PyObject *encode_generic(PyObject *self, PyObject *args) {
    Py_buffer view;
    int w, h;
    if (!PyArg_ParseTuple(args, "y*ii", &view, &w, &h)) return NULL;
    int stride = (w + 7) / 8;
    if (w <= 0 || h <= 0 || view.len < (Py_ssize_t)stride * h) {
        PyBuffer_Release(&view);
        PyErr_SetString(PyExc_ValueError, "buffer is smaller than width x height");
        return NULL;
    }
    const uint8_t *img = view.buf;

    Buffer coded = {0};
    MQ *m = calloc(1, sizeof(MQ));
    if (!m) { PyBuffer_Release(&view); return PyErr_NoMemory(); }
    m->a = 0x8000; m->c = 0; m->ct = 12; m->b = -1; m->out = &coded;

    Py_BEGIN_ALLOW_THREADS
    int ltp = 0;
    for (int y = 0; y < h; y++) {
        /* Typical prediction: a row identical to the one above costs one bit. */
        int same = rows_equal(img, stride, y);
        encode(m, 0x9B25, same ^ ltp);
        ltp = same;
        if (same) continue;
        for (int x = 0; x < w; x++)
            encode(m, context0(img, stride, w, h, x, y), pixel(img, stride, w, h, x, y));
    }
    flush(m);
    Py_END_ALLOW_THREADS
    free(m);
    PyBuffer_Release(&view);

    Buffer out = {0};
    /* page information: size, unknown resolution, eventually lossless */
    segment_header(&out, 0, 48, 19);
    put32(&out, (uint32_t)w); put32(&out, (uint32_t)h);
    put32(&out, 0); put32(&out, 0);
    put(&out, 0x01);
    put(&out, 0x00); put(&out, 0x00);
    /* immediate generic region, template 0, typical prediction on */
    segment_header(&out, 1, 38, (uint32_t)(17 + 1 + 8 + coded.len));
    put32(&out, (uint32_t)w); put32(&out, (uint32_t)h);
    put32(&out, 0); put32(&out, 0);
    put(&out, 0x00);
    put(&out, 0x08);
    const int8_t at[8] = {3, -1, -3, -1, 2, -2, -2, -2};
    for (int i = 0; i < 8; i++) put(&out, (uint8_t)at[i]);
    for (size_t i = 0; i < coded.len; i++) put(&out, coded.data[i]);

    PyObject *result = NULL;
    if (coded.failed || out.failed) PyErr_NoMemory();
    else result = PyBytes_FromStringAndSize((const char *)out.data, (Py_ssize_t)out.len);
    free(coded.data);
    free(out.data);
    return result;
}

static PyMethodDef METHODS[] = {
    {"encode_generic", encode_generic, METH_VARARGS,
     "encode_generic(packed_rows, width, height) -> bytes\n\n"
     "Lossless JBIG2 generic-region stream for /JBIG2Decode. Rows are packed\n"
     "MSB first, 1 = black, each row padded to a whole byte."},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef MODULE = {
    PyModuleDef_HEAD_INIT, "riftpdf_jbig2",
    "Lossless JBIG2 generic-region encoder for RiftPDF.", -1, METHODS,
};

PyMODINIT_FUNC PyInit_riftpdf_jbig2(void) { return PyModule_Create(&MODULE); }
