import os
import sys
import urllib.request
from io import BytesIO
from PIL import Image
from django.shortcuts import redirect
from django.core.files.uploadedfile import InMemoryUploadedFile


def download_image_from_url(url, default_filename='downloaded_image.webp'):
    """Descarga una imagen desde enlace web con User-Agent seguro y la retorna como buffer para Django."""
    if not url or not str(url).strip().startswith(('http://', 'https://')):
        return None
    try:
        req = urllib.request.Request(
            url.strip(),
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            }
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = resp.read()
            if len(data) > 12 * 1024 * 1024:
                return None
            bio = BytesIO(data)
            bio.name = default_filename
            return bio
    except Exception as e:
        print(f"Error descargando imagen desde URL {url}: {e}")
        return None


def optimize_uploaded_image(file_obj, max_dimension=1080, quality=78):
    if not file_obj:
        return file_obj
    try:
        try:
            file_obj.seek(0)
        except Exception:
            pass
        img = Image.open(file_obj)

        # Corregir rotación automática de celular
        try:
            from PIL import ExifTags
            orientation = None
            for k, v in ExifTags.TAGS.items():
                if v == 'Orientation':
                    orientation = k
                    break
            exif = img._getexif()
            if exif and orientation and orientation in exif:
                if exif[orientation] == 3:
                    img = img.rotate(180, expand=True)
                elif exif[orientation] == 6:
                    img = img.rotate(270, expand=True)
                elif exif[orientation] == 8:
                    img = img.rotate(90, expand=True)
        except Exception:
            pass

        if img.mode in ('RGBA', 'P'):
            img = img.convert('RGBA')
        else:
            img = img.convert('RGB')

        img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

        output = BytesIO()
        img.save(output, format='WEBP', quality=quality, method=4)
        output.seek(0)

        original_name = getattr(file_obj, 'name', 'upload.webp') or 'upload.webp'
        base_name = os.path.splitext(os.path.basename(original_name))[0] or 'upload'
        new_name = f"{base_name}.webp"

        return InMemoryUploadedFile(
            output,
            'ImageField',
            new_name,
            'image/webp',
            sys.getsizeof(output),
            None
        )
    except Exception:
        try:
            file_obj.seek(0)
        except Exception:
            pass
        return file_obj


def redirect_to_celestia_idols(request):
    tg_id = request.GET.get('tg_id') or request.session.get('tg_id')
    if tg_id and str(tg_id).isdigit():
        return redirect(f'/celestia/idols/?tg_id={tg_id}')
    return redirect('/celestia/idols/')
