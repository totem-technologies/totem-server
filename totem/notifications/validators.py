import unicodedata

from ninja.errors import ValidationError


def validate_fid(fid: str) -> None:
    if any(c.isspace() or unicodedata.category(c) == "Cc" for c in fid):
        raise ValidationError(errors=[{"fid": "INVALID_FID"}])
