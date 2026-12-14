"""Create and validate the organizer's relative Windows and OneDrive shortcuts."""

import os
from pathlib import Path
import re
import struct
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from photo_faces import atomic_write


SHORTCUT_EXTENSIONS = {".lnk", ".url"}
LINK_HEADER = struct.pack("<I16s", 76, UUID("00021401-0000-0000-c000-000000000046").bytes_le)
LINK_DESCRIPTION = "AI Router People shortcut"
URL_HEADER = "[InternetShortcut]\r\nURL="
LOCAL_TARGET_MARKER = "; AI Router target="


def relative_target(primary, directory):
    return os.path.relpath(primary, directory).replace("/", "\\")


def local_shortcut(primary, directory):
    import pythoncom
    from win32com.shell import shell

    with NamedTemporaryFile(dir=directory, prefix=".ai-router-", suffix=".lnk", delete=False) as temporary:
        path = Path(temporary.name)
    pythoncom.CoInitialize()
    try:
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        link.SetPath(str(primary))
        link.SetDescription(LINK_DESCRIPTION)
        # Saving alongside the final shortcut lets Shell encode its real relative target.
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(path), True)
        return path.read_bytes()
    finally:
        pythoncom.CoUninitialize()
        path.unlink(missing_ok=True)


def read_relative_link(data):
    flags, = struct.unpack_from("<I", data, 20)
    if not data.startswith(LINK_HEADER) or flags & 0x8c != 0x8c or flags & ~0x8f:
        return None
    offset = 76
    if flags & 1:
        offset += 2 + struct.unpack_from("<H", data, offset)[0]
    if flags & 2:
        offset += struct.unpack_from("<I", data, offset)[0]
    size = struct.unpack_from("<H", data, offset)[0] * 2
    offset += 2
    if data[offset:offset + size].decode("utf-16-le") != LINK_DESCRIPTION:
        return None
    offset += size
    size = struct.unpack_from("<H", data, offset)[0] * 2
    if offset + 2 + size > len(data):
        return None
    return data[offset + 2:offset + 2 + size].decode("utf-16-le")


def onedrive_url(value):
    if not isinstance(value, str) or not value or any(character.isspace() for character in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = parts.hostname or ""
    if (parts.scheme == "https" and not parts.username and not parts.password
            and (host in {"onedrive.live.com", "1drv.ms"} or host.endswith(".sharepoint.com"))):
        return value
    return None


def cloud_shortcut(primary, directory, url):
    if not onedrive_url(url):
        raise ValueError("OneDrive did not return a secure photo URL.")
    return (URL_HEADER + url + "\r\n" + LOCAL_TARGET_MARKER
            + quote(relative_target(primary, directory), safe="") + "\r\n").encode("utf-8")


def shortcut_relative(shortcut):
    """Read only the small, non-executable shortcut formats written by AI Router."""
    if shortcut.resolve() != shortcut or shortcut.is_symlink() or not shortcut.is_file():
        return None
    if shortcut.stat().st_size > 64 * 1024:
        return None
    data = shortcut.read_bytes()
    try:
        if shortcut.suffix.lower() == ".lnk":
            relative = read_relative_link(data)
            if relative is None:
                return None
        elif shortcut.suffix.lower() == ".url":
            text = data.decode("utf-8")
            url, sep, marker = text.removeprefix(URL_HEADER).partition("\r\n" + LOCAL_TARGET_MARKER)
            if not text.startswith(URL_HEADER) or not sep or not onedrive_url(url) or not marker.endswith("\r\n"):
                return None
            relative = unquote(marker[:-2])
        else:
            return None
    except (UnicodeError, struct.error):
        return None
    return relative


def shortcut_target(shortcut):
    relative = shortcut_relative(shortcut)
    if relative is None or len(shortcut.parents) < 3:
        return None
    parts = relative.split("\\")
    if len(parts) != 5 or parts[:3] != ["..", "..", "Locations"] or any(
        not part or part in {".", ".."} or ":" in part or "/" in part or "\x00" in part for part in parts[3:]
    ):
        return None
    year = shortcut.parents[2]
    if shortcut.parents[1].name != "People" or not re.fullmatch(r"[0-9]{4}", year.name):
        return None
    target = year.joinpath(*parts[2:])
    return target if target.resolve() == target and target.is_file() else None


def write_shortcuts(primary, person_dir, url=None):
    if person_dir.resolve() != person_dir or primary.resolve() != primary or not primary.is_file():
        raise ValueError("A shortcut destination points outside the photo library.")
    person_dir.mkdir(parents=True, exist_ok=True)
    local, cloud = shortcut_paths(primary, person_dir)
    entries = [(local, None)]
    if url:
        entries.append((cloud, cloud_shortcut(primary, person_dir, url)))
    for path, data in entries:
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"A shortcut points elsewhere: {path.name}")
        if path.exists():
            if shortcut_target(path) != primary:
                raise ValueError(f"A different file already uses the name {path.name}.")
            if data is None or path.read_bytes() == data:
                continue
        if data is None:
            data = local_shortcut(primary, person_dir)
        atomic_write(path, data)
        if path.read_bytes() != data or shortcut_target(path) != primary:
            raise ValueError(f"Could not verify the shortcut {path.name}.")
    return [path for path, _ in entries]


def shortcut_paths(primary, person_dir):
    return person_dir / f"{primary.name}.lnk", person_dir / f"{primary.name} (OneDrive).url"


def onedrive_root(path):
    if os.name != "nt":
        return None
    roots = [Path(os.environ[name]).resolve() for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
             if os.environ.get(name)]
    return max((root for root in roots if path.is_relative_to(root)), key=lambda root: len(root.parts), default=None)


def windows_web_url(path):
    if os.name != "nt":
        return None
    import pythoncom
    from pywintypes import IID, com_error
    from win32com.propsys import propsys

    pythoncom.CoInitialize()
    try:
        key = (IID("{FCEFF153-E839-4CF3-A9E7-EA22832094B8}"), 112)
        store = propsys.SHGetPropertyStoreFromParsingName(str(path), None, 0, propsys.IID_IPropertyStore)
        return onedrive_url(store.GetValue(key).GetValue())
    except com_error:
        return None
    finally:
        pythoncom.CoUninitialize()


def web_photo_url(path):
    if url := windows_web_url(path):
        return url
    from onedrive_access import credential_path, session_for

    if root := onedrive_root(path):
        credentials = credential_path(root)
        if credentials.is_file():
            return onedrive_url(session_for(credentials).photo_url(root, path))
    return None
