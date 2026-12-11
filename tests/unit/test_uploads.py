import io

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from accounts.models import KYC
from accounts.uploads import clean_document, clean_image, kyc_document_path, profile_photo_path
from tests.uploads import jpeg, pdf


def opened(content):
    return Image.open(io.BytesIO(content.read()))


def test_images_are_shrunk_and_lose_their_metadata():
    image = opened(clean_image(jpeg(size=(1200, 900), gps=True), max_side=300))
    assert max(image.size) == 300 and image.format == "JPEG"
    assert not image.getexif()


def test_transparent_images_stay_png():
    buffer = io.BytesIO()
    Image.new("RGBA", (50, 50), (0, 0, 0, 0)).save(buffer, format="PNG")
    cleaned = clean_image(SimpleUploadedFile("a.png", buffer.getvalue()), max_side=300)
    assert cleaned.name.endswith(".png") and opened(cleaned).mode == "RGBA"


@pytest.mark.parametrize("content", [b"not an image", b"GIF89a" + b"0" * 32, b"<svg></svg>"])
def test_files_that_are_not_images_are_refused(content):
    with pytest.raises(ValidationError):
        clean_image(SimpleUploadedFile("photo.jpg", content), max_side=300)


def test_large_files_are_refused(settings):
    settings.UPLOADS = {"MAX_BYTES": 1024}
    with pytest.raises(ValidationError, match="at most"):
        clean_image(jpeg(), max_side=300)


def test_pdfs_are_kept_and_images_re_encoded_as_documents():
    original = pdf()
    content = original.read()
    assert clean_document(original).read() == content
    assert clean_document(jpeg()).name.endswith(".jpg")


def test_stored_names_are_random_and_grouped_by_customer():
    kyc = KYC(user_id="11111111-1111-1111-1111-111111111111")
    first, second = kyc_document_path(kyc, "upload.jpg"), kyc_document_path(kyc, "upload.jpg")
    assert first.startswith(f"kyc/{kyc.user_id}/") and first.endswith(".jpg") and first != second
    assert "amina" not in profile_photo_path(kyc, "amina-id.jpg")
