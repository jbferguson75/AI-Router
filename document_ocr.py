"""Read a bounded sample from image-only PDFs using local English OCR."""

from contextlib import closing
import hashlib
import math
from urllib.request import urlopen

import agent_store
from photo_faces import atomic_write


MODEL_URL = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/eng.traineddata"
MODEL_SHA256 = "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2"
MAX_MODEL_BYTES = 5 * 1024 * 1024
MAX_PAGES = 3
MAX_IMAGE_SIDE = 2400


class OcrUnavailable(Exception):
    """The local OCR runtime or data needs setup."""


def model_path():
    return agent_store.DATA_DIR / "ocr" / "eng.traineddata"


def install_english_data():
    target = model_path()
    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == MODEL_SHA256:
        return target
    with urlopen(MODEL_URL, timeout=30) as response:
        data = response.read(MAX_MODEL_BYTES + 1)
    if len(data) > MAX_MODEL_BYTES or hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise ValueError("Tesseract English data failed checksum verification.")
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, data)
    return target


def read_scanned_pdf(path, limit):
    try:
        import pypdfium2 as pdfium
        from tesserocr import OEM, PyTessBaseAPI
    except ImportError as error:
        raise OcrUnavailable("Install requirements-ocr.txt to read scanned PDFs.") from error
    data = model_path()
    if not data.is_file():
        raise OcrUnavailable("Run python document_ocr.py to install local English OCR data.")

    result = ""
    with closing(pdfium.PdfDocument(path)) as pdf, PyTessBaseAPI(
        path=str(data.parent), lang="eng", oem=OEM.LSTM_ONLY,
    ) as ocr:
        for index in range(min(MAX_PAGES, len(pdf))):
            with closing(pdf[index]) as page:
                longest = max(page.get_size())
                if not math.isfinite(longest) or longest <= 0:
                    continue
                scale = min(3, MAX_IMAGE_SIDE / longest)
                with closing(page.render(scale=scale, grayscale=True)) as bitmap:
                    with bitmap.to_pil() as image:
                        ocr.SetImage(image)
                        text = (ocr.GetUTF8Text() or "").strip()
                if text:
                    result = (result + "\n" + text).lstrip()[:limit]
                    if len(result) >= limit:
                        break
    return result


if __name__ == "__main__":
    print(f"English OCR data is ready in {install_english_data().parent}.")
