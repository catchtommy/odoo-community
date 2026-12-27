# -*- coding: utf-8 -*-
"""Visually lossless PDF compression for uploaded study materials and
assignment files (tutor attachments and student submissions).

Two steps (pypdf + Pillow, then pikepdf if it is installed):

1. Scanned / photographed pages: picture images that are sharper than
   ``MAX_DPI`` *at full-page size* are scaled down to that and saved as
   JPEG at ``JPEG_QUALITY``. 200 dpi / quality 85 reads and prints the
   same as the original. Text, vector drawings, fonts, links and form
   fields are never touched — only oversized raster images.
2. Lossless repack with pikepdf: internal objects and streams are packed
   tightly. Shrinks designed documents that have no oversized photos.

Never raises and never makes things worse: the original bytes are
returned if the PDF is encrypted or unreadable, if anything fails, if the
result doesn't open with the same number of pages, or if it isn't at
least ``MIN_SAVING`` smaller.
"""
import io
import logging
import math

_logger = logging.getLogger(__name__)

MAX_DPI = 200
JPEG_QUALITY = 85
MIN_SAVING = 0.05           # keep the result only if >= 5% smaller
MIN_IMAGE_BYTES = 150 * 1024  # don't bother re-encoding small images


def _page_max_px(page):
    """Longest side, in pixels, an image needs to fill this page at MAX_DPI."""
    box = page.mediabox
    longest_in = max(abs(float(box.width)), abs(float(box.height))) / 72.0
    return max(1, int(math.ceil(longest_in * MAX_DPI)))


def _shrink_images(writer):
    """Scale down oversized picture images in place. Returns how many."""
    from PIL import Image

    done = set()
    count = 0
    for page in writer.pages:
        max_px = _page_max_px(page)
        try:
            images = list(page.images)
        except Exception:  # noqa: BLE001 — unusual image encodings
            continue
        for img in images:
            ref = img.indirect_reference
            if ref is None or ref.idnum in done:
                continue  # inline image, or shared and already handled
            done.add(ref.idnum)
            try:
                xobj = ref.get_object()
                # Leave alone: transparency, masks, stencils, unusual bit depths.
                if xobj.get('/SMask') or xobj.get('/Mask') or xobj.get('/ImageMask'):
                    continue
                if int(xobj.get('/BitsPerComponent', 8)) != 8:
                    continue
                raw_len = len(xobj._data or b'') if hasattr(xobj, '_data') else 0
                if raw_len and raw_len < MIN_IMAGE_BYTES:
                    continue
                pil = img.image
                if pil is None or pil.mode not in ('RGB', 'L'):
                    continue
                w, h = pil.size
                if max(w, h) <= max_px:
                    continue  # already at or under 200 dpi on this page
                scale = max_px / float(max(w, h))
                pil = pil.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
                img.replace(pil, quality=JPEG_QUALITY)
                count += 1
            except Exception as exc:  # noqa: BLE001 — skip this image only
                _logger.debug('PDF compress: image skipped: %s', exc)
    return count


def _shrink_scans(data):
    """Return (bytes, count): ``data`` with oversized images scaled down, or
    ``data`` itself and 0 when there is nothing to scale down."""
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    count = _shrink_images(writer)
    if not count:
        return data, 0
    for page in writer.pages:
        page.compress_content_streams(level=9)
    writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), count


def _repack(data):
    """Lossless: pack the PDF's internal objects and streams tightly. This is
    what shrinks designed documents (InDesign, Word...) without big photos."""
    import pikepdf

    out = io.BytesIO()
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pdf.save(out, object_stream_mode=pikepdf.ObjectStreamMode.generate,
                 compress_streams=True, recompress_flate=True)
    return out.getvalue()


def compress_pdf(data):
    """Return (bytes, info) — a smaller, visually identical PDF, or the
    original ``data`` unchanged. ``info`` is a short note for the log."""
    if not data or not data.startswith(b'%PDF'):
        return data, 'not a PDF'
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return data, 'encrypted, kept as is'
        pages = len(reader.pages)
        result, shrunk = _shrink_scans(data)
        try:
            repacked = _repack(result)
            if len(repacked) < len(result):
                result = repacked
        except ImportError:
            _logger.warning('pikepdf is not installed: PDFs without large photos '
                            'will not get smaller (pip install pikepdf)')
        except Exception as exc:  # noqa: BLE001 — keep the result of step 1
            _logger.info('PDF repack skipped: %s', exc)

        if len(PdfReader(io.BytesIO(result)).pages) != pages:
            return data, 'page count changed, kept original'
        if len(result) > len(data) * (1 - MIN_SAVING):
            return data, 'no worthwhile saving, kept original'
        return result, '%d image(s) scaled down, %s -> %s bytes' % (shrunk, len(data), len(result))
    except Exception as exc:  # noqa: BLE001 — never block an upload
        _logger.info('PDF compression skipped, keeping the original: %s', exc)
        return data, 'failed, kept original'


def compress_upload(filename, data):
    """Bytes to store for an uploaded assignment file: PDFs are compressed,
    every other file type is returned unchanged."""
    if not data or not data.startswith(b'%PDF'):
        return data
    result, info = compress_pdf(data)
    _logger.info('Assignment file "%s": PDF compression: %s', filename, info)
    return result
