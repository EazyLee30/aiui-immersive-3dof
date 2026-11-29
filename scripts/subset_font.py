#!/usr/bin/env python3
"""Subset an OpenType (.otf/.ttf) pixel font to the characters used by an AIUI project.

Preserves OTF/TTF format and verifies zero glyphs present in the source font were dropped.
Keep the accompanying SIL OFL license notice (e.g. FusionPixel-OFL.txt) intact.

Dependencies:
  Required: fonttools (python3 -m pip install fonttools)
"""
from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

try:
    from fontTools.ttLib import TTFont
except ImportError as exc:
    raise SystemExit(
        "fonttools is required for subset_font.py. Install it with: python3 -m pip install fonttools"
    ) from exc


EXCLUDED_DIRS = {".git", ".aix", "node_modules", "__pycache__", ".DS_Store"}
DEFAULT_EXTENSIONS = (".js", ".ts", ".ink", ".json", ".wxml", ".wxss")
DEFAULT_EXTRA_CHARS = (
    "·…—–−‐‑⁃•◦○●◎◇◆□■△▲▽▼★☆♪♫♬♭♮♯▶▷▸►◀◁◂◄⏸⏹⏭⏮›‹»«"
    "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ①②③④⑤⑥⑦⑧⑨⑩"
    "°±×÷≠≈≤≥∞←↑→↓↔↕↖↗↘↙"
    "，。、：；！？～（）【】《》「」『』“”‘’＂＇￥％＃＠＆＊＋－＝／＼｜＿"
)


def zip_deflate_size(path: Path) -> int:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(path, arcname=path.name)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue()), "r") as zf:
        return zf.infolist()[0].compress_size


def collect_chars(
    source_dirs: list[Path],
    extensions: set[str],
    charset_files: list[Path],
    extra_chars: str,
    include_default_extra: bool,
) -> tuple[set[str], int]:
    chars: set[str] = set()
    scanned_files = 0
    for directory in source_dirs:
        root = directory.resolve()
        if not root.is_dir():
            raise SystemExit(f"Source directory does not exist: {directory}")
        for item in sorted(root.rglob("*")):
            rel = item.relative_to(root)
            if any(part in EXCLUDED_DIRS for part in rel.parts):
                continue
            if item.is_symlink() or not item.is_file():
                continue
            if item.suffix.lower() not in extensions:
                continue
            try:
                text = item.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            scanned_files += 1
            chars.update(text)

    for cf in charset_files:
        p = cf.resolve()
        if not p.is_file():
            raise SystemExit(f"Charset file does not exist: {cf}")
        chars.update(p.read_text(encoding="utf-8"))

    if extra_chars:
        chars.update(extra_chars)

    if include_default_extra:
        for cp in range(0x20, 0x7F):
            chars.add(chr(cp))
        chars.update(DEFAULT_EXTRA_CHARS)

    return {c for c in chars if ord(c) >= 0x20}, scanned_files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--font", required=True, type=Path, help="Full source .otf or .ttf font file")
    parser.add_argument("--output", required=True, type=Path, help="Output subsetted .otf or .ttf font file")
    parser.add_argument("--in-place", action="store_true", help="Allow overwriting --font when --output == --font")
    parser.add_argument(
        "--source-dir",
        action="append",
        type=Path,
        default=[],
        help="Project source directory to scan for characters (repeatable)",
    )
    parser.add_argument(
        "--charset-file",
        action="append",
        type=Path,
        default=[],
        help="Additional UTF-8 text file whose characters must be included (repeatable)",
    )
    parser.add_argument("--extra-chars", default="", help="Additional literal characters to include")
    parser.add_argument(
        "--no-default-extra",
        action="store_true",
        help="Do not automatically add printable ASCII (U+0020-007E) and common CJK punctuation/symbols",
    )
    parser.add_argument(
        "--extensions",
        default=",".join(DEFAULT_EXTENSIONS),
        help="Comma-separated file extensions to scan (default: .js,.ts,.ink,.json,.wxml,.wxss)",
    )
    parser.add_argument("--write-charset", type=Path, help="Optional path to record the included character list")
    parser.add_argument("--report", type=Path, help="Optional path to write JSON subsetting report")
    args = parser.parse_args()

    src_font = args.font.resolve()
    out_font = args.output.resolve()
    if not src_font.is_file():
        raise SystemExit(f"Source font does not exist: {args.font}")
    if src_font == out_font and not args.in_place:
        raise SystemExit("Refusing to overwrite --font in place without --in-place (keep the full source font).")
    if not args.source_dir and not args.charset_file and not args.extra_chars and args.no_default_extra:
        raise SystemExit("Provide at least one --source-dir, --charset-file, or --extra-chars.")

    extensions = {
        (ext.strip().lower() if ext.strip().startswith(".") else "." + ext.strip().lower())
        for ext in args.extensions.split(",")
        if ext.strip()
    }
    target_chars, scanned_files = collect_chars(
        args.source_dir,
        extensions,
        args.charset_file,
        args.extra_chars,
        include_default_extra=not args.no_default_extra,
    )

    tt_src = TTFont(str(src_font))
    cmap_src = tt_src.getBestCmap() or {}
    present = sorted((c for c in target_chars if ord(c) in cmap_src), key=ord)
    missing_from_src = sorted((c for c in target_chars if ord(c) not in cmap_src), key=ord)
    if not present:
        raise SystemExit("Zero requested characters were found in the source font cmap.")

    out_font.parent.mkdir(parents=True, exist_ok=True)
    charset_text = "".join(present)
    if args.write_charset:
        rec = args.write_charset.resolve()
        rec.parent.mkdir(parents=True, exist_ok=True)
        rec.write_text(charset_text + "\n", encoding="utf-8")

    tmp_charset = out_font.with_name(f".{out_font.name}.charset.tmp")
    tmp_out = out_font.with_name(f".{out_font.name}.subset.tmp")
    try:
        tmp_charset.write_text(charset_text, encoding="utf-8")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "fontTools.subset",
                str(src_font),
                f"--text-file={tmp_charset}",
                f"--output-file={tmp_out}",
                "--layout-features=*",
                "--glyph-names",
                "--symbol-cmap",
                "--legacy-cmap",
                "--notdef-glyph",
                "--notdef-outline",
                "--recommended-glyphs",
                "--name-IDs=*",
                "--name-legacy",
                "--name-languages=*",
            ],
            check=True,
        )
        tt_out = TTFont(str(tmp_out))
        cmap_out = tt_out.getBestCmap() or {}
        dropped = [c for c in present if ord(c) not in cmap_out]
        if dropped:
            raise SystemExit(f"Subset verification failed: {len(dropped)} source-present codepoints dropped.")
        before_raw = src_font.stat().st_size
        before_zip = zip_deflate_size(src_font)
        tmp_out.replace(out_font)
    finally:
        tmp_charset.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)

    after_raw = out_font.stat().st_size
    after_zip = zip_deflate_size(out_font)
    result = {
        "sourceFont": str(src_font),
        "outputFont": str(out_font),
        "scannedFiles": scanned_files,
        "glyphsBefore": len(tt_src.getGlyphOrder()),
        "glyphsAfter": len(tt_out.getGlyphOrder()),
        "codepointsIncluded": len(present),
        "codepointsMissingFromSource": len(missing_from_src),
        "droppedCodepoints": 0,
        "unpackedBytesBefore": before_raw,
        "unpackedBytesAfter": after_raw,
        "zipDeflatedBytesBefore": before_zip,
        "zipDeflatedBytesAfter": after_zip,
        "passed": True,
    }
    if args.write_charset:
        result["charsetRecord"] = str(args.write_charset.resolve())
    if args.report:
        rp = args.report.resolve()
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
