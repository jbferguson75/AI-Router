from io import BytesIO
from unittest.mock import Mock

from PIL import Image
from pyexiv2 import ImageData

from photo_agent import embed_keywords
from photo_backlog import tag_folder


def make_jpeg(path, color):
    encoded = BytesIO()
    Image.new("RGB", (16, 16), color).save(encoded, "JPEG")
    path.write_bytes(embed_keywords(encoded.getvalue(), ["Existing"]))


def keywords(path):
    with ImageData(path.read_bytes()) as photo:
        return photo.read_xmp()["Xmp.dc.subject"]


def test_backlog_keeps_existing_metadata_and_resumes(monkeypatch, tmp_path):
    source = tmp_path / "photos"
    source.mkdir()
    first, second = source / "first.jpg", source / "second.jpg"
    make_jpeg(first, "blue")
    make_jpeg(second, "yellow")
    model = Mock(return_value=["Beach"])
    monkeypatch.setattr("photo_backlog.suggest_visual_tags", model)

    assert tag_folder(source, "local-vision", tmp_path / "state", limit=1) == 1
    assert keywords(first) == ["Existing", "Beach"]
    assert keywords(second) == ["Existing"]
    assert tag_folder(source, "local-vision", tmp_path / "state") == 1
    assert keywords(second) == ["Existing", "Beach"]
    assert tag_folder(source, "local-vision", tmp_path / "state") == 0
    assert model.call_count == 2


def test_backlog_output_preserves_source_and_existing_destination(monkeypatch, tmp_path):
    source = tmp_path / "photos"
    output = tmp_path / "tagged"
    source.mkdir()
    output.mkdir()
    original = source / "first.jpg"
    make_jpeg(original, "blue")
    original_bytes = original.read_bytes()
    collision = output / "first.jpg"
    make_jpeg(collision, "red")
    collision_bytes = collision.read_bytes()
    model = Mock(return_value=["Beach"])
    monkeypatch.setattr("photo_backlog.suggest_visual_tags", model)

    assert tag_folder(source, "local-vision", tmp_path / "state", output=output) == 0
    assert collision.read_bytes() == collision_bytes
    model.assert_not_called()
    collision.unlink()
    assert tag_folder(source, "local-vision", tmp_path / "state", output=output) == 1
    assert original.read_bytes() == original_bytes
    assert keywords(collision) == ["Existing", "Beach"]
