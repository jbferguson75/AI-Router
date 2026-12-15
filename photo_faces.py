"""Local face detection and matching using the OpenCV Zoo ONNX models."""

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from agent_store import DATA_DIR
from photo_image import open_photo_image


MODEL_DIR = DATA_DIR / "photo_models"
MODEL_ROOT = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models"
MODELS = (
    ("face_detection_yunet", "face_detection_yunet_2023mar.onnx",
     232589, "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    ("face_recognition_sface", "face_recognition_sface_2021dec.onnx",
     38696353, "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
)


def install_models():
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for folder, name, size, digest in MODELS:
        target = MODEL_DIR / name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            print(f"Already installed: {name}")
            continue
        print(f"Downloading {name}...", flush=True)
        with urlopen(f"{MODEL_ROOT}/{folder}/{name}", timeout=60) as response:
            data = response.read(size + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Downloaded model failed verification: {name}")
        atomic_write(target, data)


def atomic_write(path, data, *, modified_ns=None):
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            temp_path = Path(temporary.name)
            temporary.write(data)
        if modified_ns is not None:
            os.utime(temp_path, ns=(temp_path.stat().st_atime_ns, modified_ns))
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def open_photo(data):
    from PIL import ImageOps

    with open_photo_image(data) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


class FaceModels:
    def __init__(self):
        detector_path, recognizer_path = [MODEL_DIR / model[1] for model in MODELS]
        if not detector_path.is_file() or not recognizer_path.is_file():
            raise ValueError("Photo models are missing. Run python photo_faces.py with the app's Python.")
        try:
            import cv2
            import numpy as np
        except ImportError as error:
            raise ValueError("Install requirements-photo.txt in the app's Python environment.") from error
        self.cv2 = cv2
        self.np = np
        self.detector = cv2.FaceDetectorYN.create(str(detector_path), "", (320, 320), 0.85)
        self.recognizer = cv2.FaceRecognizerSF.create(str(recognizer_path), "")

    def faces(self, data):
        image = open_photo(data)
        image.thumbnail((2048, 2048))
        width, height = image.size
        if min(width, height) < 32:
            return []
        pixels = self.cv2.cvtColor(self.np.asarray(image), self.cv2.COLOR_RGB2BGR)
        self.detector.setInputSize((width, height))
        _, detections = self.detector.detect(pixels)
        if detections is None:
            return []
        faces = []
        for detection in sorted(detections, key=lambda face: (float(face[0]), float(face[1]))):
            aligned = self.recognizer.alignCrop(pixels, detection)
            embedding = self.recognizer.feature(aligned).flatten()
            embedding /= self.np.linalg.norm(embedding) or 1.0
            x, y, w, h = (float(value) for value in detection[:4])
            box = [max(0, x / width), max(0, y / height),
                   min(1, (x + w) / width), min(1, (y + h) / height)]
            faces.append((box, embedding.tolist()))
        return faces


if __name__ == "__main__":
    install_models()
