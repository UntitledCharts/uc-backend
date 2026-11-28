import json
from functools import lru_cache
from pathlib import Path, PurePosixPath

from app.models import schemas
from app.services.storage import Storage

ROOT = Path(__file__).resolve().parent.parent
DIRECTORY = ROOT / "assets"
MANIFEST = ROOT / "assets.json"
STORAGE_PREFIX = "assets/"
BANNER = "banner.png"
BANNER_WEBP = "banner.webp"
BANNER_SONOLUS = "banner_sonolus.png"


def storage_key(path: str, digest: str) -> str:
    """Storage key of a public asset's content.

    Args:
        path: Path inside the assets folder, with forward slashes.
        digest: SHA-1 hex of the file.

    Returns:
        str: The key, named after the content so a changed file gets a new URL.
    """
    return f"{STORAGE_PREFIX}{digest}{PurePosixPath(path).suffix}"


@lru_cache(maxsize=1)
def manifest() -> dict[str, str]:
    """Read the hashes of the uploaded assets from assets.json.

    Returns:
        dict[str, str]: SHA-1 hex by path inside the assets folder, empty when the file is missing.
    """
    if not MANIFEST.is_file():
        return {}
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{MANIFEST.name} must map asset paths to hashes")
    return {str(path): str(digest) for path, digest in data.items()}


def file_ref(storage: Storage, path: str) -> schemas.FileRef | None:
    """Build the public reference of an asset uploaded with scripts.upload_assets.

    Args:
        storage: Storage client.
        path: Path inside the assets folder, with forward slashes.

    Returns:
        schemas.FileRef | None: Hash and URL of the uploaded content, or None when assets.json
            doesn't list the asset.
    """
    digest = manifest().get(path)
    if digest is None:
        return None
    return schemas.FileRef(hash=digest, url=storage.public_url(storage_key(path, digest)))
