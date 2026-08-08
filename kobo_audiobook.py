#!/usr/bin/env python3
"""Package audiobooks into Kobo-compatible .mp3z files.

Kobo's sideloaded-audiobook format is a plain zip of MP3 files renamed to
".mp3z", copied to the root of the device. Each MP3 inside is treated as a
chapter, and playback order is the alphabetical order of the filenames.
Only MP3 plays -- m4b/m4a are either ignored or shown-but-unplayable -- so
anything else has to be transcoded.

This script takes a book (a zip, a single audio file, or a folder of audio
files), splits it into per-chapter tracks, transcodes to MP3 where needed,
and writes "<Title>.mp3z".

Requires ffmpeg and ffprobe on PATH.
"""

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

AUDIO_EXTS = {".mp3", ".m4b", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav", ".wma"}

# Bitrates libmp3lame accepts, used when matching the source.
MP3_BITRATES = [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 256, 320]
MP3_SAMPLE_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}


class Fail(Exception):
    """A problem worth reporting to the user rather than a traceback."""


# ---------------------------------------------------------------- ffmpeg glue


def run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise Fail(f"{cmd[0]} failed:\n{proc.stderr.strip()[-2000:]}")
    return proc.stdout


def probe(path):
    out = run([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", str(path),
    ])
    return json.loads(out)


@dataclass
class Source:
    """One audio file on disk, plus what ffprobe says about it."""

    path: Path
    duration: float
    codec: str
    bitrate: int  # bits/sec, 0 if unknown
    channels: int
    sample_rate: int
    chapters: list  # of (start, end, title)

    @classmethod
    def load(cls, path):
        info = probe(path)
        streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        if not streams:
            raise Fail(f"no audio stream in {path.name}")
        audio = streams[0]

        fmt = info.get("format", {})
        duration = float(audio.get("duration") or fmt.get("duration") or 0)
        if duration <= 0:
            raise Fail(f"could not determine duration of {path.name}")

        chapters = []
        for ch in info.get("chapters", []):
            start = float(ch.get("start_time", 0))
            end = float(ch.get("end_time", 0))
            if end - start < 0.5:  # ffmpeg emits zero-length markers on some books
                continue
            chapters.append((start, min(end, duration), ch.get("tags", {}).get("title", "")))
        chapters.sort()

        return cls(
            path=path,
            duration=duration,
            codec=audio.get("codec_name", "?"),
            bitrate=int(audio.get("bit_rate") or fmt.get("bit_rate") or 0),
            channels=int(audio.get("channels") or 2),
            sample_rate=int(audio.get("sample_rate") or 44100),
            chapters=chapters,
        )


def encode_settings(src, want_bitrate):
    """Pick libmp3lame settings, matching the source unless overridden."""
    channels = min(src.channels, 2) or 2
    rate = src.sample_rate if src.sample_rate in MP3_SAMPLE_RATES else 44100

    if want_bitrate != "auto":
        kbps = int(str(want_bitrate).rstrip("kK"))
    elif src.bitrate:
        source_kbps = src.bitrate / 1000
        # AAC at a given bitrate needs a bit more as MP3 to stay transparent.
        target = source_kbps * 1.25 if src.codec != "mp3" else source_kbps
        kbps = min(MP3_BITRATES, key=lambda b: abs(b - target))
        kbps = max(48, min(kbps, 128))
    else:
        kbps = 64

    return kbps, channels, rate


# ------------------------------------------------------------------ planning


@dataclass
class Track:
    """One output MP3: a time range within one source file."""

    source: Source
    start: float
    duration: float
    title: str
    index: int = 0


def split_ranges(start, end, max_seconds):
    """Break [start, end) into near-equal pieces no longer than max_seconds."""
    total = end - start
    if max_seconds <= 0 or total <= max_seconds:
        return [(start, end)]
    pieces = int(total // max_seconds) + (1 if total % max_seconds else 0)
    step = total / pieces
    return [(start + i * step, start + (i + 1) * step if i < pieces - 1 else end)
            for i in range(pieces)]


def plan_source(src, args):
    """Turn one source file into the list of tracks it should become."""
    tracks = []

    if src.chapters:
        # Chapters are contiguous ranges in one file, so merging short ones is
        # just widening a range -- no concatenation needed.
        floor = args.min_minutes * 60
        groups = []
        for start, end, title in src.chapters:
            if groups and (groups[-1][1] - groups[-1][0] < floor or end - start < floor):
                # Absorb into the chapter before it, keeping that chapter's name.
                groups[-1] = (groups[-1][0], end, groups[-1][2])
            else:
                groups.append((start, end, title))

        for start, end, title in groups:
            parts = split_ranges(start, end, args.max_minutes * 60)
            for n, (pstart, pend) in enumerate(parts, 1):
                name = title or "Chapter"
                if len(parts) > 1:
                    name = f"{name} (pt {n})"
                tracks.append(Track(src, pstart, pend - pstart, name))
    else:
        # No chapter metadata: fall back to fixed-length segments.
        segment = args.segment_minutes * 60
        for start, end in split_ranges(0.0, src.duration, segment):
            tracks.append(Track(src, start, end - start, ""))

    return tracks


def plan_book(sources, args):
    tracks = []
    multi_file = len(sources) > 1
    for src in sources:
        if multi_file and not src.chapters:
            # A folder of per-chapter files: keep each file whole (subdividing
            # only if it is very long) and name it after the file.
            stem = src.path.stem
            parts = split_ranges(0.0, src.duration, args.max_minutes * 60)
            for n, (start, end) in enumerate(parts, 1):
                name = stem if len(parts) == 1 else f"{stem} (pt {n})"
                tracks.append(Track(src, start, end - start, name))
        else:
            tracks.extend(plan_source(src, args))

    for i, track in enumerate(tracks, 1):
        track.index = i
    return tracks


# ----------------------------------------------------------------- rendering


def safe_name(text):
    text = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "-", text).strip(" .")
    text = re.sub(r"\s+", " ", text)
    return text[:80]


def render(track, out_dir, width, total, album, settings, reencode):
    kbps, channels, rate = settings
    stem = f"{track.index:0{width}d}"
    if track.title:
        stem += f" - {safe_name(track.title)}"
    out = out_dir / f"{stem}.mp3"

    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-ss", f"{track.start:.3f}",
        "-i", str(track.source.path),
        "-t", f"{track.duration:.3f}",
        "-map", "0:a:0", "-vn", "-map_metadata", "-1",
    ]
    if reencode:
        cmd += ["-c:a", "libmp3lame", "-b:a", f"{kbps}k", "-ac", str(channels), "-ar", str(rate)]
    else:
        cmd += ["-c:a", "copy"]
    cmd += [
        "-metadata", f"title={track.title or stem}",
        "-metadata", f"album={album}",
        "-metadata", f"track={track.index}/{total}",
        "-write_xing", "1",
        "-id3v2_version", "3",
        str(out),
    ]
    run(cmd)
    return out


def write_mp3z(files, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    # MP3 is already compressed; storing is much faster and the same size.
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
        for f in files:
            zf.write(f, arcname=f.name)
    tmp.replace(dest)
    return dest


def volumes(files, max_bytes):
    """Group rendered tracks into one or more .mp3z payloads."""
    if max_bytes <= 0:
        return [files]
    out, current, size = [], [], 0
    for f in files:
        fsize = f.stat().st_size
        if current and size + fsize > max_bytes:
            out.append(current)
            current, size = [], 0
        current.append(f)
        size += fsize
    if current:
        out.append(current)
    return out


# --------------------------------------------------------------------- input


def stage_input(path, workdir):
    """Return (title, [audio files]) for a zip, a bare file, or a folder."""
    if path.is_dir():
        files = sorted(p for p in path.rglob("*") if p.suffix.lower() in AUDIO_EXTS)
        if not files:
            raise Fail(f"no audio files under {path}")
        return path.name, files

    if path.suffix.lower() == ".zip":
        if path.stat().st_size == 0:
            raise Fail("file is empty (an interrupted download?)")
        if not zipfile.is_zipfile(path):
            raise Fail("not a readable zip -- likely a truncated download")
        dest = workdir / "extracted"
        dest.mkdir(parents=True, exist_ok=True)
        extracted = []
        with zipfile.ZipFile(path) as zf:
            for member in zf.infolist():
                name = Path(member.filename).name
                if member.is_dir() or name.startswith(".") or "__MACOSX" in member.filename:
                    continue
                if Path(name).suffix.lower() not in AUDIO_EXTS:
                    continue
                target = dest / name
                with zf.open(member) as fsrc, open(target, "wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)
                extracted.append(target)
        if not extracted:
            raise Fail("zip contains no audio files")
        return path.stem, sorted(extracted)

    if path.suffix.lower() in AUDIO_EXTS:
        return path.stem, [path]

    raise Fail(f"unsupported input type: {path.suffix or 'directory-less file'}")


def collect_inputs(paths):
    """Expand the command-line paths into individual books."""
    books = []
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            raise Fail(f"no such path: {p}")
        if p.is_dir():
            children = sorted(p.iterdir())
            # A folder holding books (zips/audio files) vs. a folder that *is*
            # one book (loose chapter files).
            nested = [c for c in children
                      if c.suffix.lower() == ".zip" or c.is_dir()
                      or c.suffix.lower() in AUDIO_EXTS]
            loose_audio = [c for c in children if c.suffix.lower() in AUDIO_EXTS]
            if len(loose_audio) > 1 and not any(
                c.suffix.lower() == ".zip" or c.is_dir() for c in children
            ):
                books.append(p)
            else:
                books.extend(nested)
        else:
            books.append(p)
    return books


# ----------------------------------------------------------------- top level


def process(path, args):
    workdir = Path(tempfile.mkdtemp(prefix="mp3z-", dir=args.tmp_dir or None))
    try:
        title, files = stage_input(path, workdir)
        sources = [Source.load(f) for f in files]
        tracks = plan_book(sources, args)
        if not tracks:
            raise Fail("nothing to do -- no playable audio found")

        total_secs = sum(t.duration for t in tracks)
        primary = sources[0]
        settings = encode_settings(primary, args.bitrate)
        # Stream-copy only when every source is already MP3 and no resampling
        # was asked for; otherwise transcode.
        reencode = args.force_encode or any(s.codec != "mp3" for s in sources)

        print(f"\n{title}")
        print(f"  source   {', '.join(sorted({s.codec for s in sources}))}, "
              f"{len(files)} file(s), {fmt_hms(total_secs)}")
        print(f"  tracks   {len(tracks)}")
        print(f"  audio    {'transcode to mp3 %dk %s @ %d Hz' % (settings[0], 'mono' if settings[1] == 1 else 'stereo', settings[2]) if reencode else 'copy (already mp3)'}")

        if args.dry_run:
            for t in tracks[:args.dry_run_tracks]:
                print(f"    {t.index:>4}  {fmt_hms(t.start)}  +{fmt_hms(t.duration)}  {t.title}")
            if len(tracks) > args.dry_run_tracks:
                print(f"    ... {len(tracks) - args.dry_run_tracks} more")
            return []

        stage = workdir / "tracks"
        stage.mkdir(parents=True, exist_ok=True)
        width = max(3, len(str(len(tracks))))
        done = 0
        rendered = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {
                pool.submit(render, t, stage, width, len(tracks), title, settings, reencode): t
                for t in tracks
            }
            for future in concurrent.futures.as_completed(futures):
                track = futures[future]
                rendered[track.index] = future.result()
                done += 1
                print(f"\r  render   {done}/{len(tracks)}", end="", flush=True)
        print()

        files_in_order = [rendered[i] for i in sorted(rendered)]
        groups = volumes(files_in_order, int(args.max_part_mb * 1024 * 1024))
        outputs = []
        for n, group in enumerate(groups, 1):
            name = safe_name(title) if len(groups) == 1 else f"{safe_name(title)} - Part {n}"
            dest = Path(args.output) / f"{name}.mp3z"
            write_mp3z(group, dest)
            outputs.append(dest)
            print(f"  wrote    {dest} ({dest.stat().st_size / 1e6:.0f} MB, {len(group)} tracks)")
        return outputs
    finally:
        if not args.keep_temp:
            shutil.rmtree(workdir, ignore_errors=True)


def fmt_hms(seconds):
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def main():
    ap = argparse.ArgumentParser(
        description="Split audiobooks into chapters and package them as Kobo .mp3z files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Copy the resulting .mp3z files to the root of your Kobo over USB.",
    )
    ap.add_argument("inputs", nargs="+",
                    help="zips, audio files, or folders (a folder of zips is expanded)")
    ap.add_argument("-o", "--output", default="output", help="output directory (default: output)")
    ap.add_argument("-j", "--jobs", type=int, default=max(1, (os.cpu_count() or 4) - 1),
                    help="parallel ffmpeg workers")
    ap.add_argument("--bitrate", default="auto",
                    help="MP3 bitrate, e.g. 64k, or 'auto' to match the source (default: auto)")
    ap.add_argument("--force-encode", action="store_true",
                    help="re-encode even when the source is already MP3")
    ap.add_argument("--max-minutes", type=float, default=0,
                    help="split chapters longer than this into parts (0 = never)")
    ap.add_argument("--min-minutes", type=float, default=0,
                    help="merge consecutive chapters shorter than this (0 = never)")
    ap.add_argument("--segment-minutes", type=float, default=15,
                    help="segment length when the source has no chapters (default: 15)")
    ap.add_argument("--max-part-mb", type=float, default=0,
                    help="split the output into multiple .mp3z volumes above this size (0 = one file)")
    ap.add_argument("--dry-run", action="store_true", help="show the split plan and stop")
    ap.add_argument("--dry-run-tracks", type=int, default=20,
                    help="how many tracks to list in --dry-run")
    ap.add_argument("--tmp-dir", help="where to put scratch files (needs room for the whole book)")
    ap.add_argument("--keep-temp", action="store_true", help="leave scratch files behind")
    args = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"error: {tool} not found on PATH. Install it with: brew install ffmpeg")

    try:
        books = collect_inputs(args.inputs)
    except Fail as exc:
        sys.exit(f"error: {exc}")

    if not books:
        sys.exit("error: no books found in the given paths")

    failures = []
    for book in books:
        try:
            process(book, args)
        except Fail as exc:
            failures.append((book, exc))
            print(f"\n{book.name}\n  skipped  {exc}")
        except KeyboardInterrupt:
            sys.exit("\ninterrupted")

    if failures:
        print(f"\n{len(failures)} of {len(books)} inputs skipped.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
