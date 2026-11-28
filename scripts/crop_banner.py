import argparse

from PIL import Image

from app import public_assets

ASPECT_RATIO = 6


def crop_banner(y: int) -> tuple[int, int]:
    """Crop the server banner to a full-width 6:1 strip for Sonolus and save it beside the banner.

    Args:
        y: Top edge of the strip, in pixels from the top of the banner.

    Returns:
        tuple[int, int]: Width and height of the saved strip.
    """
    source = public_assets.DIRECTORY / public_assets.BANNER
    target = public_assets.DIRECTORY / public_assets.BANNER_SONOLUS
    if not source.is_file():
        raise SystemExit(f"{source} doesn't exist")
    with Image.open(source) as image:
        width, height = image.size
        strip = width // ASPECT_RATIO
        if strip < 1 or strip > height:
            raise SystemExit(
                f"{source.name} is {width}x{height}, which can't hold a {ASPECT_RATIO}:1 strip"
            )
        if not 0 <= y <= height - strip:
            raise SystemExit(
                f"--y must be between 0 and {height - strip} for this {width}x{height} banner"
            )
        image.crop((0, y, width, y + strip)).save(target, "PNG", optimize=True)
    return width, strip


def main() -> None:
    """Parse the command line and write the Sonolus banner."""
    parser = argparse.ArgumentParser(
        description=(
            f"Crop assets/{public_assets.BANNER} to a full-width {ASPECT_RATIO}:1 strip and save "
            f"it as assets/{public_assets.BANNER_SONOLUS}, the banner the Sonolus server shows."
        )
    )
    parser.add_argument(
        "--y",
        type=int,
        default=0,
        help="top edge of the strip, in pixels from the top of the banner (default: 0)",
    )
    args = parser.parse_args()
    width, height = crop_banner(args.y)
    print(
        f"Wrote assets/{public_assets.BANNER_SONOLUS} ({width}x{height} from y={args.y}). "
        "Publish it with scripts.upload_assets --apply."
    )


if __name__ == "__main__":
    main()
