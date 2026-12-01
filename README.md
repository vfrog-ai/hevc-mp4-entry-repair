# hevc-mp4-entry-repair

Makes H.265 (HEVC) MP4 files whose video track switches between sample entries play in Chrome, Edge and Firefox.
It rewrites only the container: no frame is decoded or re-encoded, and every video sample keeps its bytes.

## The problem

An MP4 video track may hold more than one sample entry (`stsd`), that is more than one block of decoder settings
(VPS / SPS / PPS), and switch between them through the `stsc` table. This is valid ISO BMFF, and it is how an `hvc1`
track carries a change of parameter sets. Such files typically come from frame-accurate cutting: most frames are
stream-copied from the source and a few frames at a cut point are re-encoded, so the track ends up with the source's
parameter sets and the re-encoder's.

Safari, QuickTime and ffmpeg follow the switch. The built-in players of Chrome, Edge and Firefox apply the first sample
entry to the whole track: at the first switch they stop with a decode error or show a corrupted picture.

The tool also corrects a second defect. Some camera muxers write profile, tier and level bytes into the `hvcC` header
that contradict the stream's own SPS, for example "profile 12, level 0" on a Main profile, level 5.0 stream. Decoders
ignore these bytes, but Chrome's Media Source path rejects such an entry.

## What it changes

1. In front of every sync sample (keyframe) it writes that sample's own VPS / SPS / PPS, about 90 bytes, when the track
   has more than one sample entry. The sample entries stay as they are. A sample that starts with an access unit
   delimiter keeps the delimiter first and gets the sets right after it.
2. It corrects the twelve profile / tier / level bytes of an `hvcC` header from that entry's own SPS, where they differ.
3. It rewrites the index (`stsz`, `co64`) for the new sizes and offsets.

Not changed: the bytes of every video sample and the frame times. The output is a new file, a few kB larger, with a
different hash. A file with a single sample entry only gets the header bytes. Running the tool on a repaired file returns
the same file.

## Usage

Python 3.8 or later, standard library only.

```
python3 repair_clip.py IN.mp4 OUT.mp4            # write the repaired copy; IN is never modified
python3 repair_clip.py --check IN.mp4            # report what the file needs; changes nothing
python3 repair_clip.py --verify IN.mp4 OUT.mp4   # prove OUT holds IN's samples byte for byte, with the same timing
```

Each call prints one JSON line. Exit code 0 means success, 1 a failed `--verify`, 2 an error (for example not an MP4).
One call handles one file, and calls can run in parallel.

IN must be a local file the tool can seek in. OUT is written under a temporary name next to its final name and renamed
when it is complete, so a failed or interrupted run leaves no partial OUT.

## Running it over many files

1. Run `--check` on every file first. It changes nothing, and a file the tool cannot handle shows up as an error line
   before anything is written.
2. Repair each file to a new path.
3. Run `--verify` on each pair.

## Verifying a result

`--verify` compares the two files sample by sample without decoding. To compare the decoded pictures and their times
as well, hash ffmpeg's frame checksums of both files; the two lines must be equal:

```
ffmpeg -v error -i IN.mp4  -map 0:v:0 -fps_mode passthrough -f framemd5 - | grep -v '^#' | sha256sum
ffmpeg -v error -i OUT.mp4 -map 0:v:0 -fps_mode passthrough -f framemd5 - | grep -v '^#' | sha256sum
```

## Cost

Measured on one CPU core with the input in the file cache; no GPU is used:

- repair: 0.35 s for a 1.58 GB file, and 5.1 s for 35 files (5.6 GB) including Python start-up; memory below 50 MB;
- `--verify`: 1.6 s for the 1.58 GB file (it reads both files once).

The time goes into reading and writing the files.

## Tested with

- Repaired files play, including seeking, in the built-in players of Chromium 156 and Firefox 161 on macOS.
- They decode completely in Apple's AVFoundation, ffmpeg 6.1 and 9.0, GPAC 26.07 and Bento4 1.6, with frames and frame
  times identical to the input.
- 878 real files (143 GB, up to 1.58 GB each, up to 29 switches between sample entries): each repaired, verified and
  checked again.
- 29 constructed corner cases, among them three sample entries, the index in front of the video data, extra and
  oversized boxes, damaged and truncated inputs, parallel writers and interrupted writes.

## Limits

- Ordinary (not fragmented) MP4 with exactly one track, a video track of type `hvc1` or `hev1` with 4-byte NAL lengths.
  Files with an audio track or several video tracks are refused.
- The output layout is `ftyp`, `mdat` (64-bit size), `moov`; other top-level boxes of the input are not carried over.
- A formal note: `hvc1` expects parameter sets only in the sample entry. The repaired files keep them there and repeat
  them in the samples as well. Every player and tool listed above accepts that.

## Licence

MIT, see [LICENSE](LICENSE).
