"""Read capture and filesystem dates for media organization."""

from datetime import date, datetime
import os
import re

from photo_image import capture_timestamp, open_photo_image


def capture_day(*dates):
    for value in dates:
        if isinstance(value, str) and (match := re.match(r"\s*(\d{4})[:-](\d{2})[:-](\d{2})(?:\D|$)", value)):
            try:
                return date(*map(int, match.groups()))
            except ValueError:
                continue
    return None


def capture_year(*dates):
    day = capture_day(*dates)
    return day.year if day else None


def photo_capture_year(data):
    return capture_year(photo_capture_date(data))


def photo_capture_date(data):
    try:
        with open_photo_image(data) as image:
            taken, _, _ = capture_timestamp(image.getexif())
        if capture_year(taken):
            return taken
    except (OSError, SyntaxError, TypeError, ValueError):
        pass
    try:
        from pyexiv2 import ImageData

        with ImageData(data) as image:
            xmp = image.read_xmp()
        for field in ("Xmp.exif.DateTimeOriginal", "Xmp.photoshop.DateCreated"):
            if capture_year(xmp.get(field)):
                return xmp[field]
    except (ImportError, RuntimeError, OSError, ValueError):
        return None


def file_creation_date(stat):
    fallback = stat.st_ctime if os.name == "nt" else stat.st_mtime
    return datetime.fromtimestamp(getattr(stat, "st_birthtime", fallback)).date()


def file_creation_year(stat):
    return file_creation_date(stat).year


def file_modified_date(stat):
    return datetime.fromtimestamp(stat.st_mtime).date()
