"""Resolve photo GPS metadata to a nearby place using a local GeoNames dataset."""

from functools import cache
import math
from pathlib import PureWindowsPath
import unicodedata

from PIL import ExifTags

from photo_image import open_photo_image


MAX_CITY_DISTANCE_KM = 25
MAX_SAVED_PLACE_DISTANCE_KM = 0.25
EARTH_RADIUS_KM = 6371
MAX_LOCATION_NAME = 120


def normalize_location_name(value):
    name = unicodedata.normalize("NFC", " ".join(value.split()))
    if name and (len(name) > MAX_LOCATION_NAME or not name.isprintable()):
        raise ValueError(f"Use a printable location name up to {MAX_LOCATION_NAME} characters.")
    return name or None


def location_keywords(location):
    if not location:
        return []
    city, _, region = location.partition(",")
    region = " ".join(region.replace(",", " ").split())
    return [name for name in (city.strip(), region) if name]


def city_folder_name(location):
    folder = location.translate(str.maketrans({character: "-" for character in '<>:"/\\|?*'})).strip(" .")
    if not folder or PureWindowsPath(folder).is_reserved():
        return "_" + folder
    return folder


def signed_coordinate(values, direction, positive, negative, limit):
    if isinstance(direction, bytes):
        direction = direction.decode("ascii")
    direction = direction.strip("\0 ").upper()
    degrees, minutes, seconds = map(float, values)
    coordinate = degrees + minutes / 60 + seconds / 3600
    if (direction not in {positive, negative} or degrees < 0 or not 0 <= minutes < 60
            or not 0 <= seconds < 60 or not 0 <= coordinate <= limit):
        raise ValueError("Invalid GPS coordinate")
    return -coordinate if direction == negative else coordinate


def photo_coordinates(data):
    try:
        with open_photo_image(data) as image:
            gps = image.getexif().get_ifd(ExifTags.IFD.GPSInfo)
        tags = ExifTags.GPS
        return (
            signed_coordinate(gps[tags.GPSLatitude], gps[tags.GPSLatitudeRef], "N", "S", 90),
            signed_coordinate(gps[tags.GPSLongitude], gps[tags.GPSLongitudeRef], "E", "W", 180),
        )
    except (AttributeError, OSError, IndexError, KeyError, SyntaxError, TypeError, ValueError, ArithmeticError):
        return None


@cache
def city_index():
    try:
        from geonamescache import GeonamesCache
        import numpy as np
    except ImportError as error:
        raise RuntimeError("Install requirements-photo.txt to enable offline city lookup.") from error

    dataset = GeonamesCache(min_city_population=500)
    cities = dataset.get_cities().values()
    countries = {code: country["name"].strip() for code, country in dataset.get_countries().items()}
    states = {code: state["name"].strip() for code, state in dataset.get_us_states().items()}
    names = []
    for city in cities:
        code = city["countrycode"]
        region = countries.get(code)
        if code == "US":
            region = states.get(city["admin1code"], region)
        names.append(f"{city['name']}, {region}" if region else city["name"])
    latitude, longitude = np.radians([(city["latitude"], city["longitude"]) for city in cities]).T
    horizontal = np.cos(latitude)
    return names, np.array((horizontal * np.cos(longitude), horizontal * np.sin(longitude), np.sin(latitude)))


def city_from_photo(data):
    coordinates = photo_coordinates(data)
    if coordinates is None:
        return None
    return nearest_city(*coordinates)


def nearest_saved_place(latitude, longitude, places):
    match = nearest_saved_place_entry(latitude, longitude, places)
    return match[2] if match is not None else None


def nearest_saved_place_entry(latitude, longitude, places):
    latitude, longitude = map(math.radians, (latitude, longitude))
    max_distance = math.sin(MAX_SAVED_PLACE_DISTANCE_KM / (2 * EARTH_RADIUS_KM)) ** 2
    closest = None
    for saved_lat, saved_lon, name in places:
        entry = (saved_lat, saved_lon, name)
        saved_lat, saved_lon = map(math.radians, (saved_lat, saved_lon))
        distance = (math.sin((saved_lat - latitude) / 2) ** 2
                    + math.cos(latitude) * math.cos(saved_lat) * math.sin((saved_lon - longitude) / 2) ** 2)
        if distance <= max_distance and (closest is None or distance < closest[0]):
            closest = (distance, entry)
    return closest[1] if closest else None


def nearest_city(latitude, longitude):
    latitude, longitude = map(math.radians, (latitude, longitude))
    horizontal = math.cos(latitude)
    names, (x, y, z) = city_index()
    # Unit-vector distance handles the international date line and polar regions.
    scores = x * (horizontal * math.cos(longitude)) + y * (horizontal * math.sin(longitude)) + z * math.sin(latitude)
    nearest = int(scores.argmax())
    if scores[nearest] >= math.cos(MAX_CITY_DISTANCE_KM / EARTH_RADIUS_KM):
        return names[nearest]
    return None
