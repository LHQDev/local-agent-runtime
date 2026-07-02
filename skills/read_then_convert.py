from __future__ import annotations

from skills.file_reader import file_reader
from skills.format_converter import format_converter


def read_then_convert(
    path: str,
    target_format: str,
    max_chars: int = 2000,
    output_filename: str | None = None,
    *,
    data_root: str | None = None,
    output_dir: str | None = None,
) -> dict:
    """Read a local text file, convert its content, and write the converted file."""
    # Compose existing primitive skills so Agent workflows can reuse the same B2 contracts.
    read_result = file_reader(path, max_chars=max_chars, data_root=data_root)
    converted = format_converter(
        read_result["content"],
        target_format,
        output_filename=output_filename,
        output_dir=output_dir,
    )
    return {
        "source": read_result["source"],
        "num_chars": read_result["num_chars"],
        "truncated": read_result["truncated"],
        "target_format": target_format,
        "formatted_text": converted["formatted_text"],
        "generated_file_path": converted["generated_file_path"],
    }
