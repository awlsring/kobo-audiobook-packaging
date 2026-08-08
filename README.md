# kobo-audiobook-packaging

Turns audiobooks into `.mp3z` files that a Kobo can play.

## TL;DR

Set it up:

```bash
brew install ffmpeg
```

Put the audiobooks in `input/` folder, then run:

```bash
./kobo_audiobook.py input -o output
```

Then copy `output/*.mp3z` to the root (not in any folders!) of the Kobo by connecting it via USB.

## The format

Kobo's sideloaded-audiobook format is a plain zip of MP3 files with the
extension changed to `.mp3z`, copied to the **root of the device** over USB.
Inside the zip:

- **MP3 only.** `.m4b` doesn't show up in the library at all and `.m4a` shows
  up but won't play, so AAC books have to be transcoded.
- **Each MP3 is one chapter**, and playback order is the *alphabetical order of
  the filenames* — hence the zero-padded `001 - `, `002 - ` prefixes.
- Flat layout. No metadata is read: the book title comes from the `.mp3z`
  filename, and chapters display as unnamed.

## Setup

### With Nix

The repo ships a flake and an `.envrc`, so the tools land on your PATH when you
`cd` in:

```bash
direnv allow
```

`nix develop` gets you the same shell if you'd rather not use direnv.

### Without Nix

The script itself is stdlib-only Python 3, so the only thing to install is
ffmpeg (which is also where `ffprobe` comes from):

```bash
brew install ffmpeg
```

On Debian/Ubuntu that's `sudo apt install ffmpeg python3`. The script checks for
both binaries at startup and tells you if either is missing.

## Usage

```bash
./kobo_audiobook.py input -o output
```

Accepts, in any mix:

- a zip containing one book (`input/Circe.zip`)
- a bare audio file (`Circe.m4b`, `Circe.mp3`)
- a folder of loose per-chapter files, treated as one book
- a folder containing any of the above, expanded into one book each

Preview the split without encoding anything:

```bash
./kobo_audiobook.py input --dry-run
```

Then copy `output/*.mp3z` to the root of the Kobo.

## How it splits

1. If the source has **chapter metadata** (most `.m4b` files do), one track per
   chapter.
2. If it doesn't — a single monolithic MP3, say — it's cut into fixed-length
   segments, 15 minutes by default (`--segment-minutes`).
3. A folder of per-chapter files keeps one track per file.

Sources that are already MP3 are stream-copied, so splitting them is fast and
lossless. AAC sources are re-encoded with `libmp3lame` at a bitrate matched to
the source (`--bitrate` to override).

## Options worth knowing

| Flag | What it does |
| --- | --- |
| `--min-minutes N` | Merge runs of short chapters into the preceding one. Useful for books with 200 two-minute chapters. |
| `--max-minutes N` | Split any chapter longer than N into `(pt 1)`, `(pt 2)`, … |
| `--segment-minutes N` | Segment length for sources with no chapters (default 15). |
| `--max-part-mb N` | Emit multiple `Title - Part 1.mp3z` volumes instead of one large file. |
| `--bitrate 64k` | Force a bitrate instead of matching the source. |
| `--force-encode` | Re-encode even MP3 sources (e.g. to shrink a 128k book). |
| `-j N` | Parallel ffmpeg workers (defaults to CPUs − 1). |
| `--tmp-dir DIR` | Scratch location. Needs room for a full decoded copy of the book. |

## Notes

- Books must be DRM-free; this does not strip DRM.
- The player is basic: it doesn't restore playback position after you navigate
  away, and it stops when the app closes.
- Supported on Sage, Libra 2, Libra Colour, Elipsa/Elipsa 2E, Clara 2E,
  Clara Colour, and Clara BW.
