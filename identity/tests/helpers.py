import io

from PIL import Image


def _make_image_bytes(fmt='PNG', size=(16, 16)):
    buf = io.BytesIO()
    img = Image.new('RGB', size, color=(37, 99, 235))
    img.save(buf, format=fmt)
    return buf.getvalue()
