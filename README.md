# datamosh-kit

Codec-level datamoshing for MPEG-4 Part 2 video. The kit rearranges compressed frames so a decoder applies the wrong motion to the picture already on screen. It does not paint extra colors, overlays, or pixel shaders on top of the footage.

Typical results:

- **Bloom** — repeat one P-frame so its motion vectors keep stretching the image
- **Melt / motion transplant** — paste P-frames from another moment of the same clip over a later range, so that moment’s motion drives the current picture
- **Recovery** — a forced I-frame at the end of each event restores a clean image

![Synthetic test clip before and after datamoshing](docs/synthetic_contact_sheet.jpg)

The contact sheet above is from a synthetic FFmpeg test pattern. The top row is the source; the bottom row is the same timestamps after the kit ran `examples/synthetic.json`.

## What datamoshing is

Compressed video usually stores a complete picture only occasionally. An **I-frame** is a full image. A **P-frame** stores mostly motion vectors and residual corrections relative to the previous reconstructed frame. The decoder applies each P-frame to whatever image it currently holds.

Classic datamosh tricks exploit that:

1. Remove or skip I-frames so later P-frames keep updating an older picture (a melt).
2. Duplicate a P-frame so the same motion is applied again and again (a bloom).
3. Move P-frames from another moment so foreign motion warps the current image (a transplant).

This kit does those edits on MPEG-4 Part 2 packets inside an AVI. Every effect **replaces** existing compressed frames. Nothing is inserted or deleted, so frame count, duration, and audio timing stay the same. Donor frames always come from the clean prepared AVI of the same clip.

It does **not** edit H.264, HEVC, VP9, or AV1 packets. H.264 sources are transcoded to MPEG-4 Part 2 first, then moshed, then exported as a normal H.264 MP4.

## Requirements

- Python 3.9 or newer
- [NumPy](https://numpy.org/)
- FFmpeg 7 or newer, with `ffmpeg` and `ffprobe` on `PATH`

FFmpeg must include the `mpeg4`, `ffv1`, `libx264`, and `aac` encoders. The original kit was checked on Python 3.13 and FFmpeg 7.1. Different FFmpeg versions can change encoded bytes or automatic motion picks.

FFglitch is **not** required. This repository does not call FFglitch or amplify motion vectors; bloom and melt work by repeating or relocating whole P-frames.

## Install

```bash
git clone https://github.com/fatcatholicgirl/datamosh-kit.git
cd datamosh-kit
python3 -m pip install -r requirements.txt
```

Confirm FFmpeg is available:

```bash
ffmpeg -version
ffprobe -version
python3 datamosh_kit.py --help
```

`datamosh_kit.py` is a single importable module and command-line tool. Copy that file into another project if you only need the library.

## Quick start with a synthetic clip

You can try the kit without your own footage. Generate a short H.264 test clip with FFmpeg, then render the example events:

```bash
ffmpeg -f lavfi -i "testsrc2=size=640x360:rate=25:duration=4" \
  -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=4" \
  -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest synthetic.mp4

python3 datamosh_kit.py render synthetic.mp4 synthetic_moshed.mp4 \
  --events examples/synthetic.json
```

`testsrc` works as well if you prefer the older pattern. The synthetic events file expects a clip longer than 3 seconds.

The same pipeline as separate steps:

```bash
mkdir -p work
python3 datamosh_kit.py prepare synthetic.mp4 work/source.avi --events examples/synthetic.json
python3 datamosh_kit.py info work/source.avi
python3 datamosh_kit.py apply work/source.avi work/moshed.avi \
  --events examples/synthetic.json --original synthetic.mp4
python3 datamosh_kit.py finish work/moshed.avi work/synthetic_moshed.mp4 \
  --original synthetic.mp4 --events examples/synthetic.json
```

Pass `--original` to `apply` so automatic bloom selection measures the source video. Without it, motion is measured on the prepared AVI, which can occasionally choose a different frame.

On Windows, use `py` instead of `python3` if needed, and create the working folder with `mkdir work`.

Existing output files are protected. Add `--overwrite` to replace an output. The module never writes over one of the command’s input files.

## How the effects work

### Preparation

Preparation encodes the input as MPEG-4 Part 2 (the `mpeg4` encoder, `FMP4` tag) in a video-only AVI:

- constant frame rate
- `yuv420p`, square pixels
- no B-frames (`-bf 0`)
- GOP size 600 (the encoder’s maximum)
- scene-change keyframes disabled
- `-intra_penalty 10000` by default, which discourages intra-coded blocks inside P-frames that would partially heal a mosh
- forced I-frames at frame 0 and at each event’s end time

B-frames stay off because they can refer to both earlier and later frames, and their decode order can differ from display order. With only I- and P-frames in display order, repeating and moving packets is predictable.

The module then reads the compressed frames, rearranges them, and writes a new AVI with rebuilt indexes. Frame type comes from the first two bits after the MPEG-4 VOP start code `00 00 01 B6`.

### Bloom (P-frame duplication)

A bloom writes `count` copies of one P-frame over a range. Each copy reapplies that frame’s motion vectors and residuals, stretching the image further. This is different from holding a decoded still.

You can name the source with `source_frame`, or let the kit pick it. Automatic selection measures the mean absolute difference between consecutive downscaled RGB frames and chooses the highest-motion P-frame near a given time. I-frames and frame 0 are excluded. Ties go to the earliest frame.

### Melt (motion transplant)

In this kit, `melt` copies consecutive P-frames from another moment of the **same** prepared clip into the target range. The picture already on screen is pushed around by that other moment’s motion.

This is the in-place equivalent of a classic I-frame melt: the decoder keeps applying P-frames that do not belong to the current picture, until a recovery I-frame. The kit does not drop frames or shorten the clip.

If the donor range hits an I-frame, the edit fails unless `"skip_keyframes": true`, in which case those I-frames are skipped and later P-frames are used.

Donor frames must come from the same clip so dimensions and MPEG-4 configuration match. To borrow motion from a different video, concatenate the videos into one clip first.

### Sequence

A `sequence` event runs bloom and melt segments one after another inside one time window. Only the last segment may omit `count`; if omitted, that segment fills the rest of the window.

If a bloom or sequence leaves part of the event unfilled, those positions keep their original P-frames. Those frames still apply to the already moshed image until the recovery keyframe.

### Recovery keyframes

An event ends at an I-frame placed at its end time. That I-frame restores a clean image. An event that reaches the end of the clip does not need a recovery keyframe.

The encoder also creates a keyframe at frame 0 and, at most, every 600 frames. An event cannot cross one of these keyframes. Target frames inside an event must all be P-frames.

## Events JSON format

All times are seconds from the beginning of the video. Times convert to the nearest frame. Ranges include `start` and exclude `end`. Half-frame ties round to the nearest even frame.

| Field | Meaning |
|---|---|
| `fps` | Optional frame rate as a number or a string such as `"30000/1001"`. Default: source frame rate. Variable-frame-rate input is converted to constant frame rate. |
| `quality` | MPEG-4 quantizer from 1 to 31. Default: 3. Lower values give higher quality and larger files. |
| `intra_penalty` | Penalty for intra blocks within P-frames. Default: 10000. |
| `keyframes` | Extra keyframe times. Preparation always adds frame 0 and every event’s `end`. |
| `events` | Nonoverlapping events. Each has `type`, `start`, `end`, and an optional `name`. |
| `export` | Optional `crf` and `preset`. Defaults: 18 and `slow`. |
| `description` | Optional notes. |

Event types:

- **`bloom`**: repeat a P-frame. `count` is the total number of frames written. Use `source_frame` for an exact index, or `auto` with `center` and `radius`. If neither is given, search within 0.35 seconds of the event start.
- **`melt`**: copy donor frames. Give exactly one of `donor` (seconds) or `donor_frame` (index). Optional `skip_keyframes`.
- **`sequence`**: a nonempty `segments` list of bloom and melt objects.

`count` is a length **in frames**. If omitted on a top-level bloom or melt, the operation fills the rest of the event.

Example (`examples/synthetic.json`):

```json
{
  "keyframes": [0, 1.24, 2.36],
  "events": [
    {
      "name": "auto bloom",
      "type": "bloom",
      "start": 0.32,
      "end": 1.24,
      "count": 9,
      "auto": {"center": 1.8, "radius": 0.28}
    },
    {
      "name": "donor melt",
      "type": "melt",
      "start": 1.52,
      "end": 2.36,
      "donor": 0.68,
      "skip_keyframes": true
    },
    {
      "name": "ending bloom",
      "type": "bloom",
      "start": 2.64,
      "end": 3.0,
      "source_frame": 14
    }
  ]
}
```

`examples/dance_clip_events.json` is a longer four-event document written for a 48 fps, 689-frame, 720×1280 clip (bloom, melt, and two sequences). The source footage is not included in this repository. Use that file as a format reference, or with your own clip of matching length and frame rate.

To lock a bloom to a specific frame, replace `auto` with `"source_frame": 128`.

## Other command-line operations

```bash
# List every frame's type
python3 datamosh_kit.py info work/source.avi --all

# Find a high-motion frame
python3 datamosh_kit.py peak work/source.avi --time 1.8 --radius 0.28 --original synthetic.mp4

# Write 9 copies of frame 52, starting at 0.32 seconds
python3 datamosh_kit.py bloom work/source.avi work/bloom.avi --start 0.32 --count 9 --source-frame 52

# Automatic bloom selection near the start
python3 datamosh_kit.py bloom work/source.avi work/auto.avi --start 0.32 --count 9 --original synthetic.mp4

# Splice in donor motion
python3 datamosh_kit.py melt work/source.avi work/melt.avi --start 1.52 --end 2.36 --donor 0.68 --skip-keyframes

# Prepare a different clip with explicit settings
python3 datamosh_kit.py prepare other.mov work/other.avi --fps 30000/1001 --keyframes 1.5 3.0
```

The standalone `bloom` and `melt` commands edit only the frames you specify. Create recovery keyframes yourself when preparing the clip. The JSON workflow creates and checks recovery keyframes automatically.

Run `python3 datamosh_kit.py --help` or add `--help` to any subcommand for all options.

## Equivalent FFmpeg commands

The kit is a thin wrapper around these steps. For a 25 fps synthetic clip with recovery keyframes at 1.24, 2.36, and 3.0 seconds:

```bash
# 1. Prepare
ffmpeg -i synthetic.mp4 -map 0:v:0 -an \
  -vf "fps=25,setsar=1,format=yuv420p" \
  -c:v mpeg4 -q:v 3 -bf 0 -g 600 -sc_threshold 1000000000 \
  -intra_penalty 10000 -force_key_frames "1.24,2.36,3.0" source.avi

# 2. Edit compressed frames with datamosh_kit.py

# 3. Decode and lock in the glitch losslessly
ffmpeg -i moshed.avi -map 0:v:0 -an \
  -c:v ffv1 -level 3 -pix_fmt yuv420p -fps_mode passthrough decoded.mkv

# 4. Export and restore audio
ffmpeg -i decoded.mkv -i synthetic.mp4 -map 0:v:0 -map 1:a:0 \
  -c:v libx264 -preset slow -crf 18 -profile:v high -pix_fmt yuv420p \
  -maxrate 11M -bufsize 22M -r 25 \
  -c:a aac -b:a 192k -ar 48000 \
  -t 4.000000 -movflags +faststart synthetic_moshed.mp4
```

The final audio is the original soundtrack re-encoded to AAC at 192 kb/s and 48 kHz. Silent inputs export without audio. `+faststart` moves the MP4 metadata to the beginning for playback. Add `--keep-lossless work/decoded.mkv` to `finish` if you want to keep the FFV1 intermediate.

## Python API

```python
import datamosh_kit as dm

report = dm.render("input.mp4", "output.mp4", "examples/synthetic.json")

dm.prepare_from_events("input.mp4", "source.avi", "examples/synthetic.json")
avi = dm.read_avi("source.avi")
print(avi.fps, avi.width, avi.height, avi.info())

peak = dm.find_peak("source.avi", center=1.8, radius=0.28, original="input.mp4")
edited = dm.bloom(avi.frames, start=8, count=9, source_frame=peak)
edited = dm.melt(edited, start=38, end=59, donor_frame=17, skip_keyframes=True)
dm.write_avi("manual.avi", avi.header, edited)
dm.finish("manual.avi", "manual.mp4", original="input.mp4")
```

| API | Purpose |
|---|---|
| `prepare(input, output, keyframes=(), *, fps=None, quality=3, intra_penalty=10000, overwrite=False)` | Encode an input video. |
| `prepare_from_events(input, output, events, *, overwrite=False)` | Prepare using an event document. |
| `read_avi(path)` | Return an `AVI` object with `header`, compressed `frames`, `fps`, `width`, and `height`. |
| `write_avi(path, header, frames, overwrite=False)` | Save compressed frames and rebuild the AVI index. |
| `frame_type(frame)`, `avi.types`, `avi.info(all_frames=False)` | Inspect frame types. |
| `motion_scores(path, *, fps=None)` | Return a NumPy array of frame-difference scores. |
| `find_peak(avi_path, center, radius=0.35, *, original=None)` | Find the highest-motion P-frame. |
| `pick_peak(frames, scores, fps, center, radius=0.35)` | Reuse previously computed motion scores. |
| `bloom(frames, start, count, source_frame)` | Return a new frame list with a bloom. |
| `melt(frames, start, end, donor_frame, *, skip_keyframes=False)` | Return a new frame list with donor frames. |
| `apply_events(avi_path, output_path, events, *, original=None, overwrite=False)` | Apply events and return a report of resolved indices. |
| `finish(avi_path, output_path, original, *, crf=18, preset="slow", keep_lossless=None, overwrite=False)` | Export the final MP4. |
| `render(...)` | Run all stages and remove temporary files. |

Low-level edit functions take **frame indices**. JSON and most CLI options take **seconds**. Edit functions return new lists and leave their inputs unchanged.

Rendering is blocking and uses temporary disk space. Run it in a worker thread or background process. Catch `ValueError`, `RuntimeError`, and `OSError`.

## Limitations

- **MPEG-4 Part 2 only.** The kit reads VOP headers in MPEG-4 Part 2 frames. It does not datamosh H.264 packets. H.264 (and other FFmpeg-readable sources) are converted to MPEG-4 Part 2 first. The moshed pictures are then encoded as a normal H.264 MP4 for playback.
- H.264 uses NAL units, optional B-frames, multiple reference frames, and interdependent frame numbers. Repeating or moving H.264 packets can make a decoder freeze, conceal errors, or fail. A native H.264 editor would need its own NAL-aware implementation.
- The AVI is loaded into memory. Only single-RIFF, video-only MPEG-4 Part 2 AVIs smaller than 1 GiB are supported. Split larger projects into shorter clips. The lossless intermediate is disk-heavy and lives in the system temporary directory during `finish` / `render`.
- The module uses the first video stream, ignoring cover art, and the first audio stream. Subtitles and extra audio tracks are not copied.
- Phone rotation metadata is applied by FFmpeg. Odd dimensions are padded by one pixel. Video is converted to 8-bit `yuv420p`. HDR tone mapping is not included.
- If the source video starts after the other streams, video and audio timelines are shifted to begin at the first video image.
- Very long repeats can saturate the image into blocks or flat colors. Use fewer repeats or a different source frame if that happens.
- Final export is capped at 11 Mb/s with a 22 Mb buffer. High-resolution projects may need those limits raised in `finish()`.
- The `ultrafast` H.264 preset can disable High-profile features. Use the default or a normal preset for final exports.
- Donor motion comes from the same prepared clip. Cross-clip transplants need a concatenated source.

## Layout

```
datamosh_kit.py          CLI and library
requirements.txt         NumPy
examples/synthetic.json  events for the synthetic quick start
examples/dance_clip_events.json
docs/synthetic_contact_sheet.jpg
LICENSE                  MIT
```

## License

MIT. See [LICENSE](LICENSE).
