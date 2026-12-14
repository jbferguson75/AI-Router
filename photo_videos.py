"""Read GPS and write location keywords on staged videos with ExifTool."""

import json
import os
import re
import shutil
import subprocess

from agent_store import DATA_DIR
from media_dates import capture_year
from photo_locations import location_keywords, nearest_city, normalize_location_name


VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".wmv", ".webm", ".mts", ".m2ts", ".mpg", ".mpeg", ".3gp", ".3g2", ".dv",
}
VIDEO_XMP_EXTENSIONS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}
NUMBERS = re.compile(r"[+-]?\d+(?:\.\d+)?")


def exiftool_path():
    bundled = DATA_DIR / "tools" / "exiftool" / "exiftool.exe"
    if os.name == "nt" and bundled.is_file():
        return str(bundled)
    return shutil.which("exiftool")


def run_exiftool(executable, arguments):
    arguments = ["-api", "LargeFileSupport=1", *arguments]
    if os.name == "nt":
        # Pass Unicode paths through ExifTool's UTF-8 argument file reader.
        command = [executable, "-charset", "filename=UTF8", "-@", "-"]
        options = {"input": "\n".join(arguments) + "\n", "creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        command = [executable, *arguments]
        options = {}
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=300, **options)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "ExifTool could not process the video.")
    return result.stdout


def video_metadata(executable, path):
    records = json.loads(run_exiftool(executable, [
        "-j", "-n", "-G1", "-GPSCoordinates", "-GPSLatitude", "-GPSLongitude", "-XMP-dc:Subject",
        "-DateTimeOriginal", "-CreationDate", "-DateCreated", "-CreateDate", str(path),
    ]))
    if not records or records[0].get("ExifTool:Error"):
        raise ValueError("ExifTool could not read the video's metadata.")
    return records[0]


def video_capture_year(metadata):
    return capture_year(*(
        value for tag in ("DateTimeOriginal", "CreationDate", "DateCreated", "CreateDate")
        for key, value in metadata.items() if key.rpartition(":")[2] == tag
    ))


def video_coordinates(metadata):
    pairs = []
    for key, value in metadata.items():
        if key.endswith(":GPSCoordinates"):
            pairs.append(NUMBERS.findall(str(value))[:2])
    pairs.append((metadata.get("Composite:GPSLatitude"), metadata.get("Composite:GPSLongitude")))
    for key in metadata:
        prefix, separator, tag = key.rpartition(":")
        if separator and tag == "GPSLatitude":
            pairs.append((metadata[key], metadata.get(f"{prefix}:GPSLongitude")))
    for pair in pairs:
        try:
            latitude, longitude = map(float, pair)
        except (ValueError, TypeError):
            continue
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return latitude, longitude
    return None


def subjects(metadata):
    value = metadata.get("XMP-dc:Subject", [])
    return [value] if isinstance(value, str) else value


def tag_video(executable, metadata, staged, tagged):
    executable = exiftool_path()
    if not executable:
        return staged, None, [], "Video GPS lookup unavailable. Install ExifTool to add location tags."
    coordinates = video_coordinates(metadata)
    city = normalize_location_name(nearest_city(*coordinates) or "") if coordinates else None
    if not city:
        return staged, None, [], None
    if staged.suffix.lower() not in VIDEO_XMP_EXTENSIONS:
        return staged, city, [], "This video format was copied as-is. Embedded location tags are unavailable for it."

    tags = list(dict.fromkeys(location_keywords(city)))
    existing = {tag.casefold() for tag in subjects(metadata)}
    missing = [tag for tag in tags if tag.casefold() not in existing]
    if not missing:
        return staged, city, tags, None
    run_exiftool(executable, ["-o", str(tagged), *(f"-XMP-dc:Subject+={tag}" for tag in missing), str(staged)])
    saved = {tag.casefold() for tag in subjects(video_metadata(executable, tagged))}
    if not existing.union(tag.casefold() for tag in tags) <= saved:
        raise ValueError("ExifTool could not verify the video’s embedded location keywords.")
    return tagged, city, tags, None
