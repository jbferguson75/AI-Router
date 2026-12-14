"""Open photo inputs and make metadata-preserving JPEGs from HEIF originals."""

from functools import cache
from io import BytesIO

from PIL import ExifTags, Image, ImageOps


HEIF_EXTENSIONS = {".heic", ".heif"}
CAPTURE_TAGS = (36867, 36881, 37521)  # DateTimeOriginal, OffsetTimeOriginal, SubSecTimeOriginal


@cache
def register_heif():
    try:
        from pillow_heif import register_heif_opener
    except ImportError as error:
        raise ValueError("Install requirements-photo.txt to open HEIC and HEIF photos.") from error
    register_heif_opener(thumbnails=False)


def open_photo_image(data, *, heif_only=False):
    # HEIF uses the ISO media file-type box. Other photo inputs need no optional decoder.
    if heif_only or data[4:8] == b"ftyp":
        register_heif()
    return Image.open(BytesIO(data), formats=["HEIF"] if heif_only else None)


def heif_to_jpeg(data):
    with open_photo_image(data, heif_only=True) as original:
        image = ImageOps.exif_transpose(original)
        metadata = {field: image.info[field] for field in ("exif", "xmp", "icc_profile") if image.info.get(field)}
        output = BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=95, subsampling=0, **metadata)
    return output.getvalue()


def capture_exif(data):
    with open_photo_image(data) as image:
        exif = image.getexif()
        return capture_timestamp(exif), exif.get_ifd(ExifTags.IFD.GPSInfo)


def capture_timestamp(exif):
    dates = exif.get_ifd(ExifTags.IFD.Exif)
    return tuple(dates.get(tag, exif.get(tag)) for tag in CAPTURE_TAGS)
