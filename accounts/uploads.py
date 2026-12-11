"""Checks and storage paths for files customers upload. Every image is decoded and re-encoded, which
drops anything hidden in it (including location metadata) and refuses files that only pretend to be
images. Stored names are random, so they reveal nothing about the customer or the original file."""
from __future__ import annotations

import io
import uuid
import warnings

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.utils.translation import gettext_lazy as _
from PIL import Image, ImageOps, UnidentifiedImageError

IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
PDF_MAGIC = b"%PDF-"
DOCUMENT_MAX_SIDE = 2400
IMAGE_ACCEPT = "image/jpeg,image/png,image/webp"
DOCUMENT_ACCEPT = IMAGE_ACCEPT + ",application/pdf"


def kyc_storage():
    return storages["kyc"]


def _random_name(prefix: str, instance, filename: str) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    return f"{prefix}/{instance.user_id}/{uuid.uuid4().hex}.{extension}"


def profile_photo_path(instance, filename: str) -> str:
    return _random_name("profiles", instance, filename)


def kyc_document_path(instance, filename: str) -> str:
    return _random_name("kyc", instance, filename)


def _check_size(upload) -> None:
    limit = settings.UPLOADS["MAX_BYTES"]
    if upload.size > limit:
        raise ValidationError(_("Files can be at most %(megabytes)d MB.") % {"megabytes": limit // (1024 * 1024)})


def clean_image(upload, *, max_side: int) -> ContentFile:
    """`upload` as a re-encoded JPEG (or PNG, when it has transparency) no larger than `max_side`."""
    _check_size(upload)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            upload.seek(0)
            with Image.open(upload) as image:
                if image.format not in IMAGE_FORMATS:
                    raise ValidationError(_("Upload a JPEG, PNG or WebP image."))
                image = ImageOps.exif_transpose(image)
                image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                transparent = image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)
                image = image.convert("RGBA" if transparent else "RGB")
                buffer = io.BytesIO()
                image.save(buffer, format="PNG" if transparent else "JPEG", quality=88, optimize=True)
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning, OSError) as error:
        raise ValidationError(_("That file isn't an image we can read.")) from error
    return ContentFile(buffer.getvalue(), name="upload.png" if transparent else "upload.jpg")


def clean_document(upload) -> ContentFile:
    """An identity document: a PDF kept as it is, or an image re-encoded like any other."""
    _check_size(upload)
    upload.seek(0)
    if upload.read(len(PDF_MAGIC)) == PDF_MAGIC:
        upload.seek(0)
        return ContentFile(upload.read(), name="document.pdf")
    return clean_image(upload, max_side=DOCUMENT_MAX_SIDE)
