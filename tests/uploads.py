import io

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image


def jpeg(name="photo.jpg", size=(1200, 900), *, gps=False) -> SimpleUploadedFile:
    """A JPEG upload, optionally carrying location metadata."""
    image = Image.new("RGB", size, "#336699")
    exif = Image.Exif()
    exif[0x010F] = "Phone maker"
    if gps:
        exif[0x8825] = {1: "S", 2: (1.0, 17.0, 0.0), 3: "E", 4: (36.0, 49.0, 0.0)}
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


def pdf(name="id.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, b"%PDF-1.7\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF", content_type="application/pdf")


def documents() -> dict:
    return {"id_front": pdf(), "id_back": jpeg("back.jpg"), "selfie": jpeg("selfie.jpg")}
