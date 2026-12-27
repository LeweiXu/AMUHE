#!/usr/bin/env python3
"""Convert a directory of chapter TXT files into a single EPUB.

Usage:
	python compile.py ./chapters --title "My Book"
	python compile.py ./chapters -o book.epub --author "Author Name"

Dependencies:
	pip install ebooklib markdown
"""

from __future__ import annotations

import argparse
import html
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path

from ebooklib import epub
from markdown import markdown as md_to_html

from scripts.resolve_mitemin_images import resolve_mitemin_images


ARC_DEFINITIONS: list[tuple[str, int, int | None]] = [
	("Arc 1: The Pure", 1, 24),
	("Arc 2: The Inviter", 25, 37),
	("Arc 3: The Precious", 38, 61),
	("Arc 4: The Beloved", 62, 85),
	("Arc 5: The One Who Obstructs", 86, 113),
	("Arc 6: The One Who Breaks Through", 114, 146),
	("Arc 7: The One Who Bares Fangs At Reason", 147, 174),
	("Arc 8: The One Who Sows Death", 175, 201),
	("Arc 9: The Parting", 202, 224),
	("Arc 10: The Unaccepted", 225, 249),
	("Arc 11: The Blissful", 250, 260),
	("Arc 12: The Extraneous", 261, None),
]


@dataclass
class ChapterSource:
	"""Represents one chapter extracted from .txt or .md source files."""

	title: str
	body: str
	chapter_number: int | None
	source_path: Path
	source_index: int
	is_markdown: bool
	is_synopsis: bool = False


def natural_sort_key(path: Path) -> list[object]:
	"""Sort paths by filename using natural ordering (1, 2, 10)."""
	name = path.name.lower()
	return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def extract_chapter_number(text: str) -> int | None:
	"""Best-effort extraction of chapter number from title or filename-like text."""
	match = re.search(r"chapter\s*([0-9]+)", text, flags=re.IGNORECASE)
	if match:
		return int(match.group(1))

	match = re.search(r"\bc\s*([0-9]{1,4})\b", text, flags=re.IGNORECASE)
	if match:
		return int(match.group(1))

	match = re.search(r"\b([0-9]{1,4})\b", text)
	if match:
		return int(match.group(1))

	return None


def split_title_and_body(text: str, fallback_title: str) -> tuple[str, str]:
	"""Use the first non-empty line as chapter title and the rest as body."""
	lines = [line.rstrip() for line in text.splitlines()]

	first_non_empty = None
	for idx, line in enumerate(lines):
		if line.strip():
			first_non_empty = idx
			break

	if first_non_empty is None:
		return fallback_title, ""

	title = lines[first_non_empty].strip()
	body_lines = lines[first_non_empty + 1 :]
	body = "\n".join(body_lines).strip()
	return title or fallback_title, body


def split_markdown_into_chapters(markdown_text: str, fallback_title: str) -> list[tuple[str, str]]:
	"""Split markdown into chapters using level-1 headings (# ...)."""
	heading_re = re.compile(r"^\s*#\s+(.+?)\s*$", flags=re.MULTILINE)
	matches = list(heading_re.finditer(markdown_text))

	if not matches:
		return [(fallback_title, markdown_text.strip())]

	chapters: list[tuple[str, str]] = []
	preface = markdown_text[: matches[0].start()].strip()
	for idx, match in enumerate(matches):
		title = match.group(1).strip()
		content_start = match.end()
		content_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown_text)
		body = markdown_text[content_start:content_end].strip()
		if idx == 0 and preface:
			body = f"{preface}\n\n{body}".strip()
		chapters.append((title or fallback_title, body))

	return chapters


def arc_for_chapter_number(chapter_number: int | None) -> str | None:
	"""Return the arc title for a numbered chapter, if any."""
	if chapter_number is None or chapter_number <= 0:
		return None

	for arc_title, start, end in ARC_DEFINITIONS:
		if chapter_number < start:
			continue
		if end is None or chapter_number <= end:
			return arc_title

	return None


def text_body_to_xhtml(body: str) -> str:
	"""Convert plain text body to simple EPUB-safe XHTML paragraphs."""
	if not body.strip():
		return "<p></p>"

	chunks = re.split(r"\n\s*\n", body.strip())
	paragraphs = []
	for chunk in chunks:
		clean = "\n".join(line.rstrip() for line in chunk.splitlines()).strip()
		if not clean:
			continue
		escaped = html.escape(clean).replace("\n", "<br/>")
		paragraphs.append(f"<p>{escaped}</p>")

	return "\n".join(paragraphs) if paragraphs else "<p></p>"


def markdown_body_to_xhtml(body: str) -> str:
	"""Convert markdown body text into XHTML fragment for EPUB chapter content."""
	if not body.strip():
		return "<p></p>"

	raw_html = md_to_html(body, extensions=["extra", "sane_lists", "nl2br"])
	# Markdown converts "* * *" / "---" / "___" to <hr>; render as visible scene break instead.
	raw_html = re.sub(r"<hr\s*/?>", '<p style="text-align:center;">* * *</p>', raw_html)
	# ebook readers are sensitive to uppercase/self-closing variants; keep simple HTML5-like tags.
	return raw_html.strip() or "<p></p>"


def guess_image_media_type(image_path: Path) -> str | None:
	"""Best-effort media type detection for local image assets."""
	media_type, _ = mimetypes.guess_type(image_path.name)
	if media_type in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
		return media_type

	suffix = image_path.suffix.lower()
	if suffix in {".jpg", ".jpeg"}:
		return "image/jpeg"
	if suffix == ".png":
		return "image/png"
	if suffix == ".gif":
		return "image/gif"
	if suffix == ".webp":
		return "image/webp"
	return None


def make_unique_epub_image_name(image_path: Path, used_names: set[str]) -> str:
	"""Create a stable, collision-resistant EPUB path for an embedded image."""
	base_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", image_path.stem).strip("._") or "image"
	ext = image_path.suffix.lower() or ".bin"
	candidate = f"{base_stem}{ext}"
	counter = 2
	while candidate in used_names:
		candidate = f"{base_stem}_{counter}{ext}"
		counter += 1
	used_names.add(candidate)
	return f"images/{candidate}"


def embed_local_markdown_images(
	body_xhtml: str,
	markdown_source_path: Path,
	project_root: Path,
	book: epub.EpubBook,
	cache: dict[str, str],
	used_names: set[str],
) -> str:
	"""Embed local markdown image references into EPUB and rewrite img src paths."""
	img_src_re = re.compile(r'(<img\b[^>]*?\bsrc\s*=\s*)(["\'])([^"\']+)\2', flags=re.IGNORECASE)

	def replace_src(match: re.Match[str]) -> str:
		prefix = match.group(1)
		quote = match.group(2)
		src = match.group(3).strip()
		if not src or src.startswith(("http://", "https://", "data:", "mailto:", "#")):
			return match.group(0)

		src_no_query = src.split("?", 1)[0].split("#", 1)[0].strip()
		if not src_no_query:
			return match.group(0)

		src_path = Path(src_no_query)
		if src.startswith("/"):
			local_image = (project_root / src.lstrip("/\\")).resolve()
		else:
			local_image = (markdown_source_path.parent / src_path).resolve()

		if not local_image.exists() or not local_image.is_file():
			return match.group(0)

		media_type = guess_image_media_type(local_image)
		if media_type is None:
			return match.group(0)

		cache_key = str(local_image)
		epub_image_path = cache.get(cache_key)
		if epub_image_path is None:
			epub_image_path = make_unique_epub_image_name(local_image, used_names)
			book.add_item(
				epub.EpubItem(
					uid=f"img_{len(cache) + 1:05d}",
					file_name=epub_image_path,
					media_type=media_type,
					content=local_image.read_bytes(),
				)
			)
			cache[cache_key] = epub_image_path

		return f"{prefix}{quote}{epub_image_path}{quote}"

	return img_src_re.sub(replace_src, body_xhtml)


def find_supported_files(input_dir: Path, recursive: bool = False) -> list[Path]:
	"""Return sorted list of supported chapter source files."""
	pattern = "**/*" if recursive else "*"
	files = [
		p
		for p in input_dir.glob(pattern)
		if p.is_file() and p.suffix.lower() in {".txt", ".md", ".markdown"}
	]
	return sorted(files, key=natural_sort_key)


def read_text_file(path: Path, encoding: str) -> str:
	"""Read text file with a preferred encoding and common fallback."""
	try:
		return path.read_text(encoding=encoding)
	except UnicodeDecodeError:
		return path.read_text(encoding="utf-8", errors="replace")


def load_chapter_sources(input_dir: Path, encoding: str, recursive: bool) -> list[ChapterSource]:
	"""Load chapter entries from supported source files."""
	files = find_supported_files(input_dir, recursive=recursive)
	if not files:
		return []

	chapters: list[ChapterSource] = []
	source_index = 0

	for file_path in files:
		content = read_text_file(file_path, encoding=encoding)
		if not content.strip():
			continue
		suffix = file_path.suffix.lower()
		is_synopsis_file = file_path.stem.lower() == "c0"

		if suffix == ".txt":
			fallback_title = file_path.stem
			title, body = split_title_and_body(content, fallback_title)
			number_from_title = extract_chapter_number(title)
			number_from_file = extract_chapter_number(file_path.stem)
			chapter_number = number_from_title if number_from_title is not None else number_from_file
			if is_synopsis_file:
				chapter_number = None
			chapters.append(
				ChapterSource(
					title=title,
					body=body,
					chapter_number=chapter_number,
					source_path=file_path,
					source_index=source_index,
					is_markdown=False,
					is_synopsis=is_synopsis_file,
				)
			)
			source_index += 1
			continue

		# Markdown files can contain multiple chapters.
		fallback_title = file_path.stem
		sections = split_markdown_into_chapters(content, fallback_title)
		for title, body in sections:
			number_from_title = extract_chapter_number(title)
			number_from_file = extract_chapter_number(file_path.stem)
			chapter_number = number_from_title if number_from_title is not None else number_from_file
			if is_synopsis_file:
				chapter_number = None
			chapters.append(
				ChapterSource(
					title=title,
					body=body,
					chapter_number=chapter_number,
					source_path=file_path,
					source_index=source_index,
					is_markdown=True,
					is_synopsis=is_synopsis_file,
				)
			)
			source_index += 1

	def sort_key(ch: ChapterSource):
		if ch.is_synopsis:
			return (0, -1, ch.source_index)
		if ch.chapter_number is None:
			return (2, 10**9, ch.source_index)
		return (1, ch.chapter_number, ch.source_index)

	return sorted(chapters, key=sort_key)


def directory_txt_to_epub(
	input_dir: Path,
	output_epub: Path,
	title: str,
	author: str,
	language: str,
	identifier: str,
	encoding: str,
	recursive: bool,
	resolve_mitemin: bool = True,
) -> int:
	"""Build a single EPUB from chapter TXT files.

	Returns number of chapters written to EPUB.
	"""
	if not input_dir.exists() or not input_dir.is_dir():
		raise ValueError(f"Input must be an existing directory: {input_dir}")

	project_root = Path(__file__).resolve().parent
	if resolve_mitemin:
		resolve_mitemin_images(
			chapters_dir=input_dir,
			public_dir=project_root / "public",
			recursive=recursive,
		)

	chapter_sources = load_chapter_sources(input_dir, encoding=encoding, recursive=recursive)
	if not chapter_sources:
		raise ValueError(f"No .txt/.md files found in: {input_dir}")

	book = epub.EpubBook()
	book.set_identifier(identifier)
	book.set_title(title)
	book.set_language(language)
	if author.strip():
		book.add_author(author)

	# Use a project-level cover image, independent of markdown content.
	cover_path = Path(__file__).resolve().parent / "public" / "cover.png"
	has_cover = cover_path.exists()
	if has_cover:
		book.set_cover("cover.png", cover_path.read_bytes())
		# EpubCoverHtml sets is_linear=False by default, which causes many readers
		# to skip it. Force it to linear so it appears as the first page.
		cover_page = book.get_item_with_id("cover")
		if cover_page is not None:
			cover_page.is_linear = True

	style = """
	body { font-family: serif; line-height: 1.5; }
	h1 { text-align: center; margin-top: 1.2em; margin-bottom: 1.2em; }
	p { text-indent: 1.5em; margin: 0.35em 0; white-space: normal; }
	""".strip()
	nav_css = epub.EpubItem(
		uid="style_nav",
		file_name="style/nav.css",
		media_type="text/css",
		content=style,
	)
	book.add_item(nav_css)

	chapters: list[epub.EpubHtml] = []
	chapter_pairs: list[tuple[ChapterSource, epub.EpubHtml]] = []
	image_cache: dict[str, str] = {}
	used_image_names: set[str] = set()
	for idx, source in enumerate(chapter_sources, start=1):
		chapter_title = source.title
		if source.is_markdown:
			body_xhtml = markdown_body_to_xhtml(source.body)
			body_xhtml = embed_local_markdown_images(
				body_xhtml=body_xhtml,
				markdown_source_path=source.source_path,
				project_root=project_root,
				book=book,
				cache=image_cache,
				used_names=used_image_names,
			)
		else:
			body_xhtml = text_body_to_xhtml(source.body)

		chapter = epub.EpubHtml(
			title=chapter_title,
			file_name=f"chap_{idx:03d}.xhtml",
			lang=language,
		)
		chapter.content = (
			f"<h1>{html.escape(chapter_title)}</h1>\n"
			f"{body_xhtml}"
		)
		chapter.add_item(nav_css)
		book.add_item(chapter)
		chapters.append(chapter)
		chapter_pairs.append((source, chapter))

	toc_entries: list[object] = []
	synopsis_chapters = [chapter for source, chapter in chapter_pairs if source.is_synopsis]
	if synopsis_chapters:
		if len(synopsis_chapters) == 1:
			toc_entries.append(synopsis_chapters[0])
		else:
			toc_entries.append((epub.Section("Synopsis", href=synopsis_chapters[0].file_name), tuple(synopsis_chapters)))

	for arc_title, _start, _end in ARC_DEFINITIONS:
		arc_chapters = [
			chapter
			for source, chapter in chapter_pairs
			if arc_for_chapter_number(source.chapter_number) == arc_title
		]
		if arc_chapters:
			toc_entries.append((epub.Section(arc_title, href=arc_chapters[0].file_name), tuple(arc_chapters)))

	unnumbered = [
		chapter
		for source, chapter in chapter_pairs
		if source.chapter_number is None and not source.is_synopsis
	]
	if unnumbered:
		toc_entries.append((epub.Section("Extras", href=unnumbered[0].file_name), tuple(unnumbered)))

	book.toc = tuple(toc_entries) if toc_entries else tuple(chapters)
	book.spine = [*(["cover"] if has_cover else []), "nav", *chapters]
	book.add_item(epub.EpubNcx())
	book.add_item(epub.EpubNav())

	output_epub.parent.mkdir(parents=True, exist_ok=True)
	epub.write_epub(str(output_epub), book, {})
	return len(chapters)


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description="Convert a directory of TXT chapter files into a single EPUB.",
	)
	parser.add_argument("input_dir", type=Path, nargs="?", default=Path("translated_chapters"), help="Directory containing chapter .txt files (default: translated_chapters)")
	parser.add_argument(
		"-o",
		"--output",
		type=Path,
		default=Path("AMUHE.epub"),
		help="Output EPUB path (default: <input_dir_name>.epub next to directory)",
	)
	parser.add_argument("--title", type=str, default="A Maiden's Unwanted Heroic Epic", help="Book title")
	parser.add_argument("--author", type=str, default="Hifumi Shigoro", help="Author name")
	parser.add_argument("--language", type=str, default="en", help="Language code (default: en)")
	parser.add_argument(
		"--identifier",
		type=str,
		default="txt-chapters-book",
		help="Unique EPUB identifier",
	)
	parser.add_argument(
		"--encoding",
		type=str,
		default="utf-8",
		help="Preferred input text encoding (default: utf-8)",
	)
	parser.add_argument(
		"--recursive",
		action="store_true",
		help="Include .txt files in subdirectories",
	)
	parser.add_argument(
		"--no-resolve-mitemin",
		action="store_true",
		help="Skip resolving mitemin.net page links to local images before compiling",
	)
	return parser


def main() -> None:
	args = build_parser().parse_args()

	input_dir = args.input_dir
	output_epub = args.output or input_dir.with_name(f"{input_dir.name}.epub")
	title = args.title or input_dir.name

	count = directory_txt_to_epub(
		input_dir=input_dir,
		output_epub=output_epub,
		title=title,
		author=args.author,
		language=args.language,
		identifier=args.identifier,
		encoding=args.encoding,
		recursive=args.recursive,
		resolve_mitemin=not args.no_resolve_mitemin,
	)
	print(f"Done. Wrote EPUB with {count} chapter(s): {output_epub}")


if __name__ == "__main__":
	main()
