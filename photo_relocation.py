"""Apply a reviewed location and retarget verified People entries."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree

from photo_agent import EMBEDDED_KEYWORDS, XMP_SUBJECT, keyword_sidecar, location_keywords
from photo_deletion import identity, preview_photo, recycle_links
from photo_faces import atomic_write
from photo_image import capture_exif
from photo_locations import city_folder_name
from photo_people import safe_path
from photo_shortcuts import cloud_shortcut, local_shortcut, shortcut_paths, shortcut_target, web_photo_url


RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
DC = "http://purl.org/dc/elements/1.1/"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked(path):
    if not safe_path(path):
        raise ValueError(f"The path points outside the photo library: {path.name}")
    return path


def file_digest(path):
    checked(path)
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def update_keywords(existing, previous, name, protected):
    old = {word.casefold() for label in previous for word in (*location_keywords(label), label)}
    kept = [tag for tag in existing if tag.casefold() not in old or tag.casefold() in protected]
    visited = {tag.casefold() for tag in kept}
    return kept + [tag for tag in location_keywords(name) if tag.casefold() not in visited]


def revised_metadata(data, path, previous, name, protected, sidecar):
    if path.suffix.lower() not in EMBEDDED_KEYWORDS:
        markup = ElementTree.fromstring(sidecar or keyword_sidecar([]))
        bag = markup.find(f".//{{{DC}}}subject/{{{RDF}}}Bag")
        if bag is None:
            description = markup.find(f".//{{{RDF}}}Description")
            if description is None:
                raise ValueError("The existing XMP sidecar has no metadata description.")
            bag = ElementTree.SubElement(ElementTree.SubElement(description, f"{{{DC}}}subject"), f"{{{RDF}}}Bag")
        tags = update_keywords([node.text for node in bag if node.text], previous, name, protected)
        bag.clear()
        for value in tags:
            ElementTree.SubElement(bag, f"{{{RDF}}}li").text = value
        return data, ElementTree.tostring(markup, encoding="utf-8", xml_declaration=True)

    from geonamescache import GeonamesCache
    from pyexiv2 import ImageData

    city, _, region = name.partition(",")
    region = region.strip()
    countries = {entry["name"].casefold() for entry in GeonamesCache().get_countries().values()}
    is_country = region.casefold() in countries
    city_fields = (city.strip(), region if not is_country else "", region if is_country else "")
    xmp_keys = ("Xmp.photoshop.City", "Xmp.photoshop.State", "Xmp.photoshop.Country")
    iptc_keys = ("Iptc.Application2.City", "Iptc.Application2.ProvinceState", "Iptc.Application2.CountryName")
    with ImageData(data) as image:
        xmp = image.read_xmp()
        iptc = image.read_iptc()
        existing = xmp.get(XMP_SUBJECT, [])
        if isinstance(existing, str):
            existing = [existing]
        tags = update_keywords(existing, previous, name, protected)
        image.modify_xmp(dict(zip(xmp_keys, city_fields)) | {XMP_SUBJECT: tags})
        if any(key in iptc for key in iptc_keys):
            image.modify_iptc(dict(zip(iptc_keys, city_fields)))
        output = image.get_bytes()
    with ImageData(output) as image:
        if image.read_xmp().get(XMP_SUBJECT) != tags or any(
            (image.read_xmp().get(key) or "") != value for key, value in zip(xmp_keys, city_fields)
        ):
            raise ValueError("The corrected location tags could not be verified.")
    if capture_exif(data) != capture_exif(output):
        raise ValueError("The photo's capture date or GPS metadata could not be preserved.")
    if sidecar:
        _, sidecar = revised_metadata(data, path.with_suffix(".bmp"), previous, name, protected, sidecar)
    return output, sidecar


def publish(path, data, *, replace=False):
    checked(path)
    if replace:
        atomic_write(path, data)
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary.write(data)
        source = Path(temporary.name)
    try:
        if os.name == "nt":
            source.rename(path)
        else:
            path.hardlink_to(source)
    finally:
        source.unlink(missing_ok=True)


def linked_path(link, old, new):
    if old.name == new.name:
        return link
    if link.suffix.lower() in (".lnk", ".url"):
        return shortcut_paths(new, link.parent)[link.suffix.lower() == ".url"]
    if link.suffix.lower() == ".xmp":
        return link.with_name(new.with_suffix(".xmp").name)
    return link.with_name(new.name)


def live_links(old, file_id):
    links = recycle_links(old, file_id)
    sidecar = checked(old.with_suffix(".xmp"))
    if sidecar.is_file():
        for link in list(links):
            path = Path(link["path"])
            alias = path.with_suffix(".xmp")
            if path.suffix.lower() == ".bmp" and checked(alias).is_file() and alias.samefile(sidecar):
                links.append({"path": str(alias), "identity": identity(alias.stat()), "sidecar": True})
    return links


def plan_link(link, old, target):
    source = Path(link["path"])
    destination = checked(linked_path(source, old, target))
    if source != destination and destination.exists():
        raise ValueError(f"A People entry already uses the corrected filename: {destination.name}")
    return link | {"destination": str(destination)}


def refresh_links(result):
    plan = result["relocation"]
    old, target = Path(result["path"]), Path(plan["target"])
    if target == old or not old.exists() or not result["organized"]:
        return plan["links"]
    links = [link for link in plan["links"] if Path(link["path"]).exists() or Path(link["destination"]).exists()]
    known = {link["path"] for link in links}
    return links + [plan_link(link, old, target) for link in live_links(old, result["identity"])
                    if link["path"] not in known]


def prepare(store, job, result):
    old = Path(result["path"])
    data = preview_photo(Path(result["root"]), result)
    old_stat = old.stat()
    links = live_links(old, result["identity"]) if result["organized"] else []
    sidecar = old.with_suffix(".xmp")
    sidecar_hash = file_digest(sidecar)
    previous = [result["location"]] if result.get("location") else []
    protected = set()
    with store.connect() as db:
        rows = db.execute("SELECT result FROM jobs WHERE json_extract(result, '$.outputs[0]') = ?", (str(old),))
        for row in rows:
            exported = json.loads(row["result"])
            if exported.get("city"):
                previous.append(exported["city"])
            for field in ("tags", "person_aliases", "descriptive_tags"):
                protected.update(tag.casefold() for tag in exported.get(field, ()))
    tagged, metadata = revised_metadata(data, old, previous, result["confirmed"], protected,
                                        sidecar.read_bytes() if sidecar_hash else None)
    folder = old.parent.parent / city_folder_name(result["confirmed"]) if result["organized"] else old.parent
    checked(folder)
    target = folder / old.name
    if target != old and (checked(target).exists() or checked(target.with_suffix(".xmp")).exists()):
        target = folder / f"{old.stem[:60]}--{job['id'][:8]}{old.suffix}"
        if checked(target).exists() or checked(target.with_suffix(".xmp")).exists():
            raise ValueError("Another photo is already using the corrected destination filename.")
    links = [plan_link(link, old, target) for link in links]
    return {"target": str(target), "links": links, "sha256": digest(tagged), "sidecar": sidecar_hash,
            "metadata": metadata.decode("utf-8") if metadata else None, "previous": previous,
            "protected": sorted(protected), "timestamps": [old_stat.st_atime_ns, old_stat.st_mtime_ns]}


def entry_points_to(path, target, link):
    if not checked(path).is_file():
        return False
    if link.get("digest"):
        return shortcut_target(path) == target
    return path.samefile(target.with_suffix(".xmp") if link.get("sidecar") else target)


def verify_old_link(path, link):
    if (not checked(path).is_file() or identity(path.stat()) != link["identity"]
            or (link.get("digest") and file_digest(path) != link["digest"])):
        raise ValueError(f"A People entry changed before its shortcut could be updated: {path.name}")


def apply(result, *, rewrite=revised_metadata):
    plan = result["relocation"]
    old, target = Path(result["path"]), checked(Path(plan["target"]))
    sidecar, target_sidecar = old.with_suffix(".xmp"), target.with_suffix(".xmp")
    metadata = plan["metadata"].encode("utf-8") if plan["metadata"] else None
    current = file_digest(target)
    if current != plan["sha256"]:
        if current is not None and (target != old or current != result["digest"]):
            raise ValueError("The corrected destination is already in use.")
        original = preview_photo(Path(result["root"]), result)
        tagged, _ = rewrite(original, old, plan["previous"], result["confirmed"], set(plan["protected"]),
                            sidecar.read_bytes() if plan["sidecar"] else None)
        if digest(tagged) != plan["sha256"]:
            raise ValueError("The prepared location tags changed. Review this photo again.")
        target.parent.mkdir(exist_ok=True)
        publish(target, tagged, replace=(target == old))
        os.utime(target, ns=tuple(plan["timestamps"]))
    if metadata and file_digest(target_sidecar) != digest(metadata):
        current_sidecar = file_digest(target_sidecar)
        if current_sidecar is not None and (target != old or current_sidecar != plan["sidecar"]):
            raise ValueError("The corrected sidecar destination is already in use.")
        publish(target_sidecar, metadata, replace=current_sidecar is not None)
    if file_digest(target) != plan["sha256"]:
        raise ValueError("The corrected photo could not be verified.")

    links = plan["links"]
    if target != old and old.exists():
        preview_photo(Path(result["root"]), result)
        if plan["sidecar"] and sidecar.exists() and file_digest(sidecar) != plan["sidecar"]:
            raise ValueError("The previous location sidecar changed before the move.")
    url = None
    if target != old and any(Path(link["path"]).suffix.lower() == ".url"
                             and not entry_points_to(Path(link["destination"]), target, link) for link in links):
        url = web_photo_url(target)
        if not url:
            error = OSError("Waiting for a verified OneDrive URL for the corrected photo. The previous copy is still available.")
            error.retry_after = 60
            raise error
    for link in links:
        source, destination = checked(Path(link["path"])), checked(Path(link["destination"]))
        if entry_points_to(destination, target, link):
            continue
        verify_old_link(source, link)
        if destination != source and destination.exists():
            raise ValueError(f"A different file uses the People entry: {destination.name}")
        if source.suffix.lower() == ".lnk":
            publish(destination, local_shortcut(target, destination.parent), replace=source == destination)
        elif source.suffix.lower() == ".url":
            publish(destination, cloud_shortcut(target, destination.parent, url), replace=source == destination)
        else:
            primary = target_sidecar if link.get("sidecar") else target
            with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
                staging = Path(temporary.name)
            staging.unlink()
            try:
                staging.hardlink_to(primary)
                if destination == source:
                    staging.replace(destination)
                else:
                    destination.hardlink_to(primary)
            finally:
                staging.unlink(missing_ok=True)
    for link in links:
        source, destination = Path(link["path"]), Path(link["destination"])
        if not entry_points_to(destination, target, link):
            raise ValueError(f"Could not verify the updated People entry: {destination.name}")
        if source != destination and source.exists():
            verify_old_link(source, link)
            source.unlink()
    if target != old:
        if old.exists():
            preview_photo(Path(result["root"]), result)
            if live_links(old, result["identity"]):
                raise OSError("People entries changed during the move. The previous photo is still available.")
        if plan["sidecar"] and sidecar.exists():
            if file_digest(sidecar) != plan["sidecar"]:
                raise ValueError("The previous location sidecar changed before cleanup.")
            sidecar.unlink()
        if old.exists():
            old.unlink()
