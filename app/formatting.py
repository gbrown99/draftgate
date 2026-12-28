"""Small helpers for showing values to people."""


def format_bytes(size: int) -> str:
    value = float(size)
    unit = "B"
    for larger_unit in ("KiB", "MiB", "GiB", "TiB"):
        if value < 1024:
            break
        value /= 1024
        unit = larger_unit
    return f"{value:.1f}".removesuffix(".0") + f" {unit}"
