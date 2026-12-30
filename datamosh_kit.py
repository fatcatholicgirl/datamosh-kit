#!/usr/bin/env python3
"""Reusable codec-level datamoshing for MPEG-4 Part 2 video.

Requires Python 3.9+, NumPy, and ffmpeg/ffprobe on PATH.
All frame indices are zero-based. Time values are seconds. Every effect replaces
compressed frames in place, so the number of frames and the audio timing stay fixed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence, Union

import numpy as np

PathLike = Union[str, os.PathLike]
# AVI is kept in memory. The conservative limit also keeps files inside classic AVI.
MAX_AVI_BYTES = 1024 ** 3
GOP_SIZE = 600  # FFmpeg's native MPEG-4 encoder caps the GOP length at 600 frames.
PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
)


# ---------------------------------------------------------------------------
# Process and file helpers
# ---------------------------------------------------------------------------

def _run(args: Sequence[Any]) -> bytes:
    """Run a command without a shell and return stdout, raising on failure."""
    cmd = [str(a) for a in args]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Could not run {cmd[0]}. Install FFmpeg and add it to PATH.") from exc
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{cmd[0]} failed with exit code {result.returncode}:\n{message}")
    return result.stdout


def _ffmpeg(*args: Any) -> bytes:
    """Run FFmpeg non-interactively. Callers supply a new temporary output path."""
    return _run(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", *args])


def _same_file(a: PathLike, b: PathLike) -> bool:
    """Return True if two paths refer to the same file."""
    pa, pb = Path(a), Path(b)
    if pa.resolve() == pb.resolve():
        return True
    return pa.exists() and pb.exists() and os.path.samefile(pa, pb)


def _check_output(path: PathLike, inputs: Sequence[Optional[PathLike]] = (),
                  overwrite: bool = False) -> Path:
    """Reject writes that would destroy an input or an existing file."""
    out = Path(path)
    for src in inputs:
        if src is not None and _same_file(out, src):
            raise ValueError(f"Output must differ from input: {out}")
    if out.exists() and not overwrite:
        raise FileExistsError(f"{out} already exists; use --overwrite to replace it")
    if not out.parent.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {out.parent}")
    return out


@contextmanager
def _output(path: PathLike, inputs: Sequence[Optional[PathLike]] = (),
            overwrite: bool = False) -> Iterator[Path]:
    """Write into a same-directory temporary file and publish only on success."""
    out = _check_output(path, inputs, overwrite)
    fd, name = tempfile.mkstemp(prefix=".datamosh-", suffix=out.suffix, dir=str(out.parent))
    os.close(fd)
    temp = Path(name)
    try:
        yield temp
        # mkstemp creates private files; give delivered media normal read permissions.
        if os.name == "posix":
            os.chmod(temp, 0o644)
        if overwrite:
            os.replace(temp, out)
        else:
            try:
                # A hard link fails atomically if another process created the file.
                os.link(temp, out)
            except FileExistsError:
                raise FileExistsError(f"{out} already exists") from None
            except OSError:
                # Some filesystems (for example FAT/exFAT) do not support hard links.
                if out.exists():
                    raise FileExistsError(f"{out} already exists") from None
                os.replace(temp, out)
    finally:
        if temp.exists():
            temp.unlink()


def probe(path: PathLike) -> dict:
    """Return FFprobe metadata for a media file."""
    if not Path(path).is_file():
        raise FileNotFoundError(f"Input file not found: {path}")
    data = _run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams",
        "-of", "json", str(Path(path).resolve()),
    ])
    return json.loads(data)


def _video_stream(info: dict) -> dict:
    """Select the first real video stream, ignoring embedded cover art."""
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic"):
            return stream
    raise ValueError("Input has no video stream")


def _audio_stream(info: dict) -> Optional[dict]:
    """Select the first audio stream, or return None for a silent clip."""
    return next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)


def _number(value: Any, name: str, minimum: Optional[float] = None) -> float:
    """Validate a finite numeric value."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return float(value)


def _integer(value: Any, name: str, minimum: Optional[int] = None) -> int:
    """Validate an integer frame index or count."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def parse_fps(value: Any) -> Fraction:
    """Parse a frame rate such as 48, 29.97, or '30000/1001'."""
    try:
        if isinstance(value, bool):
            raise ValueError
        fps = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        raise ValueError(f"Invalid frame rate: {value!r}") from None
    if fps <= 0 or fps > 1000:
        raise ValueError(f"Frame rate must be between 0 and 1000: {value!r}")
    return fps


def _source_fps(stream: dict) -> Fraction:
    """Choose the source's constant frame rate, falling back to its average rate."""
    for key in ("r_frame_rate", "avg_frame_rate"):
        try:
            fps = parse_fps(stream.get(key, "0"))
            if fps <= 240:
                return fps
        except ValueError:
            pass
    raise ValueError("Could not determine a frame rate; specify fps explicitly")


def time_to_frame(seconds: float, fps: Union[Fraction, float, int]) -> int:
    """Convert seconds to the nearest zero-based frame index."""
    rate = fps if isinstance(fps, Fraction) else parse_fps(fps)
    return int(round(Fraction(str(_number(seconds, "time", 0))) * rate))


def _start_time(stream: dict, info: dict) -> float:
    """Get a stream's start time, falling back to the container start."""
    for value in (stream.get("start_time"), info.get("format", {}).get("start_time")):
        try:
            result = float(value)
            if math.isfinite(result):
                return result
        except (TypeError, ValueError):
            pass
    return 0.0


# ---------------------------------------------------------------------------
# AVI container and MPEG-4 frame headers
# ---------------------------------------------------------------------------

def _chunks(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, bytes]]:
    """Iterate RIFF chunks: 4-byte tag, little-endian size, payload, even padding."""
    p = start
    while p < end:
        if p + 8 > end:
            raise ValueError(f"Truncated AVI chunk header at byte {p}")
        tag = data[p:p + 4]
        size = struct.unpack_from("<I", data, p + 4)[0]
        if p + 8 + size > end:
            raise ValueError(f"Truncated AVI chunk {tag!r} at byte {p}")
        yield tag, data[p + 8:p + 8 + size]
        p += 8 + size + (size & 1)


def _chunk(tag: bytes, payload: bytes) -> bytes:
    """Serialize one RIFF chunk and add padding for an odd-sized payload."""
    return tag + struct.pack("<I", len(payload)) + payload + (b"\0" if len(payload) & 1 else b"")


def frame_type(frame: bytes) -> str:
    """Read the MPEG-4 Part 2 VOP coding type: I, P, B, S, or ? if unknown."""
    if not frame:
        return "?"
    p = frame.find(b"\x00\x00\x01\xb6")
    if p < 0 or p + 4 >= len(frame):
        return "?"
    # The first two bits after the VOP start code are vop_coding_type.
    return "IPBS"[frame[p + 4] >> 6]


@dataclass
class AVI:
    """A video-only MPEG-4 Part 2 AVI held as its header and compressed frames."""

    header: bytes
    frames: list[bytes]
    fps: Fraction
    width: int
    height: int

    @property
    def types(self) -> list[str]:
        """Frame type of every compressed frame."""
        return [frame_type(f) for f in self.frames]

    def info(self, all_frames: bool = False) -> dict:
        """Return a JSON-serializable summary of the stream and its frame types."""
        types = self.types
        result = {
            "width": self.width,
            "height": self.height,
            "fps": str(self.fps),
            "frames": len(self.frames),
            "duration": float(len(self.frames) / self.fps),
            "counts": {t: types.count(t) for t in sorted(set(types))},
            "keyframes": [i for i, t in enumerate(types) if t == "I"],
        }
        if all_frames:
            result["frame_types"] = [
                {"frame": i, "time": float(i / self.fps), "type": t, "bytes": len(self.frames[i])}
                for i, t in enumerate(types)
            ]
        return result


def _validate_frames(frames: Sequence[bytes]) -> None:
    """Ensure the stream starts with an independent image and contains only I/P frames."""
    if not frames:
        raise ValueError("AVI contains no video frames")
    types = [frame_type(f) for f in frames]
    if types[0] != "I":
        raise ValueError("First frame must be an MPEG-4 I-frame")
    for i, t in enumerate(types):
        if t not in ("I", "P"):
            raise ValueError(
                f"Frame {i} has type {t!r}; only I/P MPEG-4 Part 2 frames are supported. "
                "Prepare the clip with this module."
            )


def read_avi(path: PathLike) -> AVI:
    """Read a prepared video-only MPEG-4 Part 2 AVI without decoding its frames."""
    if Path(path).stat().st_size >= MAX_AVI_BYTES:
        raise ValueError("AVI is 1 GiB or larger; split the clip into smaller sections")
    data = Path(path).read_bytes()
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"AVI ":
        raise ValueError("Expected an AVI file")
    riff_end = 8 + struct.unpack_from("<I", data, 4)[0]
    if riff_end > len(data) or riff_end < 12:
        raise ValueError("Truncated or invalid RIFF container")
    if len(data) > riff_end and b"AVIX" in data[riff_end:riff_end + 16]:
        raise ValueError("Multi-RIFF OpenDML AVI is unsupported; split the clip")

    header = None
    frames: list[bytes] = []

    def read_movie(payload: bytes) -> None:
        for tag, body in _chunks(payload, 0, len(payload)):
            if tag == b"LIST" and body[:4] == b"rec ":
                read_movie(body[4:])  # Some muxers group frames in rec lists.
            elif tag == b"00dc":
                frames.append(body)
            elif tag == b"JUNK" or tag.startswith(b"ix"):
                continue  # Padding and indexes are rebuilt by write_avi().
            else:
                raise ValueError(
                    f"Unsupported movie chunk {tag!r}; prepare a video-only MPEG-4 AVI"
                )

    for tag, body in _chunks(data, 12, riff_end):
        if tag == b"LIST" and body[:4] == b"hdrl":
            header = body[4:]
        elif tag == b"LIST" and body[:4] == b"movi":
            read_movie(body[4:])
    if header is None:
        raise ValueError("Missing AVI header")

    streams = [
        body[4:] for tag, body in _chunks(header, 0, len(header))
        if tag == b"LIST" and body[:4] == b"strl"
    ]
    if len(streams) != 1:
        raise ValueError("Use a video-only AVI; run the prepare command first")
    stream = dict(_chunks(streams[0], 0, len(streams[0])))
    sh, sf = stream.get(b"strh", b""), stream.get(b"strf", b"")
    if len(sh) < 40 or sh[:4] != b"vids":
        raise ValueError("AVI does not contain a valid video stream")
    if len(sf) < 20:
        raise ValueError("Missing AVI video format")
    if sf[16:20].lower() not in (b"fmp4", b"xvid", b"divx", b"dx50", b"mp4v", b"mp4s", b"m4s2"):
        raise ValueError(f"Unsupported AVI codec {sf[16:20]!r}; prepare the clip first")

    scale, rate = struct.unpack_from("<II", sh, 20)
    if not scale or not rate:
        raise ValueError("Invalid AVI frame rate")
    width, height = struct.unpack_from("<ii", sf, 4)
    _validate_frames(frames)
    return AVI(header, frames, Fraction(rate, scale), width, abs(height))


def write_avi(path: PathLike, header: bytes, frames: Sequence[bytes],
              overwrite: bool = False) -> Path:
    """Write compressed frames and rebuild frame counts, keyframe flags, and idx1.

    OpenDML indexes are removed because their old offsets would be invalid.
    """
    _validate_frames(frames)
    count = len(frames)
    largest = max(map(len, frames))

    def rebuild(payload: bytes) -> bytes:
        out = bytearray()
        for tag, body in _chunks(payload, 0, len(payload)):
            b = bytearray(body)
            if tag == b"LIST":
                kind = bytes(b[:4])
                if kind == b"odml":
                    continue
                if kind == b"strl":
                    b = bytearray(kind + rebuild(bytes(b[4:])))
            elif tag == b"avih":
                flags = struct.unpack_from("<I", b, 12)[0]
                struct.pack_into("<I", b, 12, flags | 0x10)  # AVIF_HASINDEX
                struct.pack_into("<I", b, 16, count)
                struct.pack_into("<I", b, 28, largest)
            elif tag == b"strh":
                struct.pack_into("<I", b, 32, count)
                struct.pack_into("<I", b, 36, largest)
            elif tag == b"indx":
                continue
            out += _chunk(tag, bytes(b))
        return bytes(out)

    movie = bytearray(b"movi")
    index = bytearray()
    for f in frames:
        flags = 0x10 if frame_type(f) == "I" else 0  # AVIIF_KEYFRAME
        # idx1 offsets are relative to the beginning of the movi list payload.
        index += struct.pack("<4sIII", b"00dc", flags, len(movie), len(f))
        movie += _chunk(b"00dc", f)

    body = (
        b"AVI " + _chunk(b"LIST", b"hdrl" + rebuild(header))
        + _chunk(b"LIST", bytes(movie)) + _chunk(b"idx1", bytes(index))
    )
    if len(body) + 8 >= MAX_AVI_BYTES:
        raise ValueError("Output exceeds 1 GiB; split the clip into smaller sections")
    with _output(path, overwrite=overwrite) as temp:
        temp.write_bytes(_chunk(b"RIFF", body))
    return Path(path)


# ---------------------------------------------------------------------------
# Preparation
# ---------------------------------------------------------------------------

def load_events(events: Union[PathLike, dict]) -> dict:
    """Load an event document from a JSON path, or accept an existing dictionary."""
    if isinstance(events, dict):
        doc = events
    else:
        with open(events, "r", encoding="utf-8") as f:
            doc = json.load(f)
    if not isinstance(doc, dict):
        raise ValueError("Event JSON must be an object with keyframes and events")
    _check_keys(doc, {
        "description", "fps", "quality", "intra_penalty", "keyframes", "events", "export",
    }, "event document")
    if not isinstance(doc.get("events"), list):
        raise ValueError("Event document must contain an 'events' list")
    return doc


def _check_keys(obj: Any, allowed: set[str], name: str) -> None:
    """Catch misspelled JSON fields instead of silently ignoring them."""
    if not isinstance(obj, dict):
        raise ValueError(f"{name} must be a JSON object")
    unknown = set(obj) - allowed
    if unknown:
        raise ValueError(f"Unknown field(s) in {name}: {', '.join(sorted(unknown))}")


def _recovery_times(doc: dict) -> list[float]:
    """Combine explicit keyframes with the end time of every event."""
    keys = doc.get("keyframes", [])
    if not isinstance(keys, list):
        raise ValueError("'keyframes' must be a list of times in seconds")
    result = [_number(k, "keyframe", 0) for k in keys]
    for e in doc["events"]:
        if not isinstance(e, dict):
            raise ValueError("Every event must be a JSON object")
        if "end" in e:
            result.append(_number(e["end"], "event end", 0))
    return sorted(set(result))


def _timeline_offset(info: dict, stream: dict) -> float:
    """Time by which the video stream starts after FFmpeg's default input origin.

    FFmpeg normally subtracts the container's start time from every stream.
    """
    try:
        origin = float(info.get("format", {}).get("start_time", 0))
        if not math.isfinite(origin):
            origin = 0.0
    except (TypeError, ValueError):
        origin = 0.0
    return _start_time(stream, info) - origin


def _video_filters(info: dict, fps: Fraction) -> str:
    """Build the constant-frame-rate filter used for both encoding and analysis."""
    stream = _video_stream(info)
    filters = []
    offset = _timeline_offset(info, stream)
    if abs(offset) > 0.000001:
        # Keep the first video image at time zero if audio begins before the video.
        filters.append(f"setpts=PTS-{offset:.9f}/TB")
    filters.append(f"fps={fps.numerator}/{fps.denominator}")
    return ",".join(filters)


def prepare(input_path: PathLike, output_path: PathLike,
            keyframes: Sequence[float] = (), *, fps: Optional[Any] = None,
            quality: int = 3, intra_penalty: int = 10000,
            overwrite: bool = False) -> Path:
    """Encode any FFmpeg-readable video to a high-quality, video-only MPEG-4 AVI.

    keyframes are recovery times in seconds. Frame 0 is always a keyframe.
    A recovery time equal to the end of the clip is unnecessary and is ignored.
    quality is the MPEG-4 quantizer (1 = best, 31 = worst). intra_penalty discourages
    individual intra-coded blocks inside P-frames, which would partially heal a mosh.
    """
    info = probe(input_path)
    stream = _video_stream(info)
    rate = parse_fps(fps) if fps is not None else _source_fps(stream)
    quality = _integer(quality, "quality", 1)
    if quality > 31:
        raise ValueError("quality must be between 1 and 31")
    intra_penalty = _integer(intra_penalty, "intra_penalty", 0)

    indices = sorted({time_to_frame(t, rate) for t in keyframes} - {0})
    filters = [_video_filters(info, rate)]
    if int(stream.get("width", 0)) % 2 or int(stream.get("height", 0)) % 2:
        # yuv420p requires even dimensions. Padding avoids stretching the image.
        filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
    filters.extend(["setsar=1", "format=yuv420p"])

    args: list[Any] = [
        "-i", Path(input_path).resolve(), "-map", f"0:{stream['index']}", "-an", "-sn", "-dn",
        "-vf", ",".join(filters),
        "-c:v", "mpeg4", "-q:v", quality, "-bf", 0, "-g", GOP_SIZE,
        "-sc_threshold", 1000000000, "-intra_penalty", intra_penalty,
    ]
    if indices:
        # Use exact frame times, rounded down to nanoseconds to avoid landing late.
        times = []
        for i in indices:
            t = Fraction(i, 1) / rate
            nanos = math.floor(t * 1_000_000_000)
            times.append(f"{nanos // 1_000_000_000}.{nanos % 1_000_000_000:09d}".rstrip("0").rstrip("."))
        args += ["-force_key_frames", ",".join(times)]

    with _output(output_path, [input_path], overwrite) as temp:
        _ffmpeg(*args, "-f", "avi", temp)
        avi = read_avi(temp)
        types = avi.types
        for i in indices:
            if i == len(avi.frames):
                continue
            if i > len(avi.frames):
                raise ValueError(f"Keyframe {i} is beyond the end of the video ({len(avi.frames)} frames)")
            if types[i] != "I":
                raise RuntimeError(f"Encoder did not create the requested keyframe at frame {i}")
    return Path(output_path)


def prepare_from_events(input_path: PathLike, output_path: PathLike,
                        events: Union[PathLike, dict], *,
                        overwrite: bool = False, **overrides: Any) -> Path:
    """Prepare a clip with the encoding settings and recovery points in an event document."""
    doc = load_events(events)
    settings = {
        "fps": doc.get("fps"),
        "quality": doc.get("quality", 3),
        "intra_penalty": doc.get("intra_penalty", 10000),
    }
    settings.update({k: v for k, v in overrides.items() if v is not None})
    return prepare(input_path, output_path, _recovery_times(doc), overwrite=overwrite, **settings)


# ---------------------------------------------------------------------------
# Motion analysis and compressed-frame edits
# ---------------------------------------------------------------------------

def motion_scores(path: PathLike, *, fps: Optional[Any] = None,
                  stream: Optional[dict] = None) -> np.ndarray:
    """Measure mean absolute RGB change between consecutive downscaled frames.

    The video is streamed through FFmpeg, so memory use stays small. Score 0 is zero.
    For a prepared AVI, its own frame rate is used automatically.
    """
    info = probe(path)
    video = stream or _video_stream(info)
    rate = parse_fps(fps) if fps is not None else _source_fps(video)

    width, height = int(video["width"]), int(video["height"])
    rotation = 0.0
    for side in video.get("side_data_list", []):
        if "rotation" in side:
            rotation = float(side["rotation"])
    if not rotation:
        rotation = float(video.get("tags", {}).get("rotate", 0) or 0)
    if int(round(rotation)) % 180 == 90:
        width, height = height, width
    w, h = (90, 160) if height > width else (160, 90)

    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-nostdin",
        "-i", str(Path(path).resolve()), "-map", f"0:{video['index']}", "-an",
        "-vf", _video_filters(info, rate) + f",scale={w}:{h}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    size = w * h * 3
    scores: list[float] = []
    previous = None
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors)
        except FileNotFoundError as exc:
            raise RuntimeError("Could not run ffmpeg. Install FFmpeg and add it to PATH.") from exc
        try:
            assert proc.stdout is not None
            while True:
                raw = proc.stdout.read(size)
                if not raw:
                    break
                if len(raw) != size:
                    raise RuntimeError("Incomplete frame during motion analysis")
                current = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
                scores.append(0.0 if previous is None else float(np.abs(current - previous).mean()))
                previous = current
            code = proc.wait()
            errors.seek(0)
            message = errors.read().decode("utf-8", "replace").strip()
            if code:
                raise RuntimeError(f"Motion analysis failed:\n{message}")
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    return np.asarray(scores, dtype=np.float64)


def pick_peak(frames: Sequence[bytes], scores: Sequence[float], fps: Fraction,
              center: float, radius: float = 0.35) -> int:
    """Choose the highest-motion P-frame within center +/- radius seconds.

    I-frames and frame 0 are excluded. The earliest frame wins a tie.
    """
    center_i = time_to_frame(center, fps)
    radius_i = time_to_frame(radius, fps)
    if len(scores) != len(frames):
        raise ValueError(
            f"Motion analysis has {len(scores)} frames but the AVI has {len(frames)}; "
            "use the original clip that produced this AVI"
        )
    candidates = [
        i for i in range(max(1, center_i - radius_i), min(len(frames), center_i + radius_i + 1))
        if frame_type(frames[i]) == "P"
    ]
    if not candidates:
        raise ValueError(f"No P-frame found within {radius}s of {center}s")
    return max(candidates, key=lambda i: float(scores[i]))


def find_peak(avi_path: PathLike, center: float, radius: float = 0.35, *,
              original: Optional[PathLike] = None) -> int:
    """Find the highest-motion P-frame near a time.

    Pass the original video to measure motion before the MPEG-4 preparation encode;
    otherwise analyze the prepared AVI.
    """
    avi = read_avi(avi_path)
    scores = motion_scores(original if original is not None else avi_path, fps=avi.fps)
    return pick_peak(avi.frames, scores, avi.fps, center, radius)


def _check_range(frames: Sequence[bytes], start: int, end: int) -> None:
    """Validate a nonempty target range [start, end), preserving the initial I-frame."""
    _integer(start, "start", 1)
    _integer(end, "end", 1)
    if not start < end <= len(frames):
        raise ValueError(f"Invalid target range [{start}, {end}) for {len(frames)} frames")
    for i in range(start, end):
        if frame_type(frames[i]) != "P":
            raise ValueError(
                f"Target frame {i} is an {frame_type(frames[i])}-frame. "
                "An event cannot cross a recovery keyframe."
            )


def bloom(frames: Sequence[bytes], start: int, count: int, source_frame: int) -> list[bytes]:
    """Write count copies of one P-frame over [start, start + count).

    Returns a new list of the same length. count is the total number of copies,
    not the number of additional copies.
    """
    _integer(count, "count", 1)
    _integer(source_frame, "source_frame", 0)
    end = start + count
    _check_range(frames, start, end)
    if source_frame >= len(frames) or frame_type(frames[source_frame]) != "P":
        raise ValueError(f"Bloom source frame {source_frame} must be an existing P-frame")
    out = list(frames)
    out[start:end] = [frames[source_frame]] * count
    return out


def melt(frames: Sequence[bytes], start: int, end: int, donor_frame: int, *,
         skip_keyframes: bool = False) -> list[bytes]:
    """Replace [start, end) with consecutive donor P-frames from the same clip.

    Returns a new list of the same length. By default an I-frame in the donor range
    raises an error. Set skip_keyframes=True to omit donor I-frames and continue.
    """
    _check_range(frames, start, end)
    _integer(donor_frame, "donor_frame", 0)
    if donor_frame >= len(frames):
        raise ValueError(f"Donor frame {donor_frame} is beyond the end of the video")
    if not isinstance(skip_keyframes, bool):
        raise ValueError("skip_keyframes must be true or false")

    selected: list[bytes] = []
    i = donor_frame
    while len(selected) < end - start:
        if i >= len(frames):
            raise ValueError("Donor range runs past the end of the video")
        kind = frame_type(frames[i])
        if kind == "I" and skip_keyframes:
            i += 1
            continue
        if kind != "P":
            raise ValueError(
                f"Donor frame {i} is an {kind}-frame. Choose another donor range "
                "or enable skip_keyframes."
            )
        selected.append(frames[i])
        i += 1
    out = list(frames)
    out[start:end] = selected
    return out


def apply_events(avi_path: PathLike, output_path: PathLike,
                 events: Union[PathLike, dict], *,
                 original: Optional[PathLike] = None,
                 overwrite: bool = False) -> list[dict]:
    """Apply a JSON event document to a clean prepared AVI.

    All donor frames are taken from the unmodified input AVI. Returns a report
    describing the resolved frame indices. The output frame count is unchanged.
    """
    _check_output(output_path, [avi_path, original], overwrite)
    doc = load_events(events)
    avi = read_avi(avi_path)
    if doc.get("fps") is not None and parse_fps(doc["fps"]) != avi.fps:
        raise ValueError(f"Event file expects {doc['fps']} fps, but AVI is {avi.fps} fps")
    base = avi.frames
    fps = avi.fps
    scores = None

    def frame_at(seconds: Any) -> int:
        return time_to_frame(seconds, fps)

    def segment(spec: dict, position: int, length: int) -> tuple[list[bytes], dict]:
        """Build one replacement sequence from the original compressed frames."""
        nonlocal scores
        kind = spec.get("type")
        if kind == "bloom":
            selectors = [k for k in ("source_frame", "auto") if k in spec]
            if len(selectors) > 1:
                raise ValueError("Use either source_frame or auto, not both")
            if "source_frame" in spec:
                source = _integer(spec["source_frame"], "source_frame", 0)
            else:
                auto = spec.get("auto", {"center": float(position / fps), "radius": 0.35})
                _check_keys(auto, {"center", "radius"}, "auto")
                if "center" not in auto:
                    raise ValueError("auto requires a center time")
                if scores is None:
                    scores = motion_scores(original if original is not None else avi_path, fps=fps)
                source = pick_peak(base, scores, fps, auto["center"], auto.get("radius", 0.35))
            changed = bloom(base, position, length, source)
            return changed[position:position + length], {
                "type": "bloom", "start_frame": position, "frames": length,
                "source_frame": source,
            }

        if kind == "melt":
            selectors = [k for k in ("donor", "donor_frame") if k in spec]
            if len(selectors) != 1:
                raise ValueError("A melt requires exactly one of donor (seconds) or donor_frame")
            donor = (_integer(spec["donor_frame"], "donor_frame", 0)
                     if "donor_frame" in spec else frame_at(spec["donor"]))
            changed = melt(base, position, position + length, donor,
                           skip_keyframes=spec.get("skip_keyframes", False))
            return changed[position:position + length], {
                "type": "melt", "start_frame": position, "frames": length,
                "donor_frame": donor,
            }
        raise ValueError(f"Unknown event type: {kind!r}")

    fields = {
        "bloom": {"type", "count", "source_frame", "auto"},
        "melt": {"type", "count", "donor", "donor_frame", "skip_keyframes"},
        "sequence": {"type", "segments"},
    }
    out = list(base)
    occupied: list[tuple[int, int]] = []
    reports: list[dict] = []

    for number, event in enumerate(doc["events"], 1):
        name = event.get("name", f"event {number}") if isinstance(event, dict) else f"event {number}"
        try:
            if not isinstance(event, dict) or event.get("type") not in fields:
                raise ValueError("Event type must be bloom, melt, or sequence")
            kind = event["type"]
            _check_keys(event, fields[kind] | {"name", "start", "end"}, str(name))
            if "start" not in event or "end" not in event:
                raise ValueError("Every event requires start and end times")
            start, end = frame_at(event["start"]), frame_at(event["end"])
            _check_range(base, start, end)
            if end < len(base) and frame_type(base[end]) != "I":
                raise ValueError(
                    f"Recovery frame {end} ({event['end']}s) is not an I-frame. "
                    "Prepare the clip with this time as a keyframe."
                )
            for a, b in occupied:
                if start < b and a < end:
                    raise ValueError(f"Event overlaps another event at frames [{a}, {b})")
            occupied.append((start, end))

            if kind == "sequence":
                parts = event.get("segments")
                if not isinstance(parts, list) or not parts:
                    raise ValueError("A sequence requires a nonempty segments list")
            else:
                parts = [{k: v for k, v in event.items() if k not in ("name", "start", "end")}]

            position = start
            details = []
            for j, part in enumerate(parts):
                if not isinstance(part, dict) or part.get("type") not in ("bloom", "melt"):
                    raise ValueError("Each segment must be a bloom or a melt")
                _check_keys(part, fields[part["type"]], "segment")
                if "count" in part:
                    length = _integer(part["count"], "count", 1)
                elif j == len(parts) - 1:
                    length = end - position
                else:
                    raise ValueError("Only the final segment may omit count")
                if length <= 0 or position + length > end:
                    raise ValueError("Segments do not fit within the event window")
                replacement, detail = segment(part, position, length)
                out[position:position + length] = replacement
                details.append(detail)
                position += length
            # Any unfilled remainder keeps its original compressed P-frames.
            # Those frames still apply to the moshed image until the recovery keyframe.
            reports.append({
                "name": name, "start_frame": start, "end_frame": end,
                "start": event["start"], "end": event["end"], "segments": details,
            })
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc

    assert len(out) == len(base)
    write_avi(output_path, avi.header, out, overwrite=overwrite)
    return reports


# ---------------------------------------------------------------------------
# Final export
# ---------------------------------------------------------------------------

def finish(avi_path: PathLike, output_path: PathLike, original: PathLike, *,
           crf: float = 18, preset: str = "slow",
           keep_lossless: Optional[PathLike] = None,
           overwrite: bool = False) -> Path:
    """Decode a moshed AVI to lossless FFV1, then export H.264/AAC with faststart.

    Audio comes from original. Inputs without audio produce a silent MP4.
    keep_lossless optionally saves the intermediate Matroska file as well.
    """
    crf = _number(crf, "crf", 0)
    if crf > 51:
        raise ValueError("crf must be between 0 and 51")
    if preset not in PRESETS:
        raise ValueError(f"Unknown H.264 preset: {preset}")
    avi = read_avi(avi_path)
    info = probe(original)
    video = _video_stream(info)
    audio = _audio_stream(info)
    fps = avi.fps
    duration = float(len(avi.frames) / fps)
    fps_text = f"{fps.numerator}/{fps.denominator}"

    if keep_lossless is not None:
        _check_output(keep_lossless, [avi_path, original, output_path], overwrite)

    with tempfile.TemporaryDirectory(prefix="datamosh-") as work:
        lossless = Path(work) / "decoded.mkv"
        # Sequential decoding applies every edited P-frame and bakes the glitch into pixels.
        _ffmpeg(
            "-i", Path(avi_path).resolve(), "-map", "0:v:0", "-an",
            "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
            "-fps_mode", "passthrough", lossless,
        )
        decoded = json.loads(_run([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
            "-show_entries", "stream=nb_read_frames", "-of", "json", lossless,
        ]))
        decoded_count = int(decoded["streams"][0].get("nb_read_frames", 0))
        if decoded_count != len(avi.frames):
            raise RuntimeError(
                f"Decoder produced {decoded_count} frames; expected {len(avi.frames)}. "
                "Stopping to avoid changing the duration or audio sync."
            )

        args: list[Any] = [
            "-i", lossless, "-i", Path(original).resolve(), "-map", "0:v:0",
        ]
        if audio is not None:
            args += ["-map", f"1:{audio['index']}"]
            offset = _timeline_offset(info, video)
            if abs(offset) > 0.000001:
                # Shift audio by the same amount as video so their relative timing remains.
                args += [
                    "-af",
                    f"asetpts=PTS-{offset:.9f}/TB,"
                    "aresample=48000:async=1:first_pts=0,"
                    f"atrim=duration={duration:.9f}",
                ]
        args += [
            "-c:v", "libx264", "-preset", preset, "-crf", f"{crf:g}",
            "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-maxrate", "11M", "-bufsize", "22M", "-r", fps_text,
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-t", f"{duration:.6f}", "-movflags", "+faststart",
        ]
        with _output(output_path, [avi_path, original], overwrite) as temp:
            _ffmpeg(*args, "-f", "mp4", temp)
            result = probe(temp)
            out_video = _video_stream(result)
            if int(out_video.get("nb_frames", 0)) != len(avi.frames):
                raise RuntimeError(
                    f"Final export has {out_video.get('nb_frames')} frames; expected {len(avi.frames)}"
                )

        if keep_lossless is not None:
            with _output(keep_lossless, [avi_path, original, output_path], overwrite) as temp:
                shutil.copyfile(lossless, temp)
    return Path(output_path)


def _export_settings(doc: dict) -> dict:
    """Read optional final-export settings from an event document."""
    settings = doc.get("export", {})
    _check_keys(settings, {"crf", "preset"}, "export")
    return dict(settings)


def render(input_path: PathLike, output_path: PathLike,
           events: Union[PathLike, dict], *, overwrite: bool = False,
           preset: Optional[str] = None) -> list[dict]:
    """Run prepare, apply, and finish in one call, cleaning up intermediate files."""
    doc = load_events(events)
    _check_output(output_path, [input_path], overwrite)
    settings = _export_settings(doc)
    if preset is not None:
        settings["preset"] = preset
    with tempfile.TemporaryDirectory(prefix="datamosh-render-") as work:
        source = Path(work) / "source.avi"
        moshed = Path(work) / "moshed.avi"
        prepare_from_events(input_path, source, doc)
        report = apply_events(source, moshed, doc, original=input_path)
        finish(moshed, output_path, input_path, overwrite=overwrite, **settings)
    return report


# ---------------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str, output: bool = False) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument("input", help="Input file")
        if output:
            p.add_argument("output", help="Output file")
            p.add_argument("--overwrite", action="store_true", help="Replace an existing output file")
        return p

    p = command("prepare", "Encode a video to a video-only MPEG-4 Part 2 AVI", True)
    p.add_argument("--events", help="JSON event file defining encoding settings and recovery keyframes")
    p.add_argument("--keyframes", type=float, nargs="*", default=[], metavar="SECONDS",
                   help="Additional recovery keyframe times in seconds")
    p.add_argument("--fps", help="Output frame rate, e.g. 48 or 30000/1001 (default: source rate)")
    p.add_argument("--quality", type=int, help="MPEG-4 quantizer, 1-31; lower is better (default: 3)")
    p.add_argument("--intra-penalty", type=int, help="Penalty for intra blocks in P-frames (default: 10000)")

    p = command("info", "Report AVI frame types and keyframes as JSON")
    p.add_argument("--all", action="store_true", help="List the type and size of every frame")

    p = command("peak", "Find the highest-motion P-frame near a time")
    p.add_argument("--time", type=float, required=True, help="Center of the search in seconds")
    p.add_argument("--radius", type=float, default=0.35, help="Search radius in seconds (default: 0.35)")
    p.add_argument("--original", help="Measure motion on the original video instead of the AVI")

    p = command("bloom", "Repeat one P-frame, overwriting existing frames", True)
    p.add_argument("--start", type=float, required=True, help="Start time in seconds")
    p.add_argument("--count", type=int, required=True, help="Total number of copies to write")
    choice = p.add_mutually_exclusive_group()
    choice.add_argument("--source-frame", type=int, help="Exact P-frame index to repeat")
    choice.add_argument("--near", type=float, help="Auto-pick near this time (default: near --start)")
    p.add_argument("--radius", type=float, default=0.35, help="Auto-pick search radius in seconds")
    p.add_argument("--original", help="Original video for automatic motion analysis")

    p = command("melt", "Splice donor P-frames into a time range", True)
    p.add_argument("--start", type=float, required=True, help="Start time in seconds, inclusive")
    p.add_argument("--end", type=float, required=True, help="End time in seconds, exclusive")
    p.add_argument("--donor", type=float, required=True, help="Donor start time in seconds")
    p.add_argument("--skip-keyframes", action="store_true", help="Skip I-frames encountered in the donor range")

    p = command("apply", "Apply all events from a JSON file", True)
    p.add_argument("--events", required=True, help="JSON event file")
    p.add_argument("--original", help="Original video for automatic motion analysis")

    p = command("finish", "Decode losslessly and export an H.264 MP4 with original audio", True)
    p.add_argument("--original", required=True, help="Original video providing the audio")
    p.add_argument("--events", help="Optional JSON event file containing export settings")
    p.add_argument("--crf", type=float, help="H.264 quality; lower is better (default: 18)")
    p.add_argument("--preset", choices=PRESETS, help="H.264 encoding preset (default: slow)")
    p.add_argument("--keep-lossless", help="Also save the lossless FFV1 intermediate to this .mkv path")

    p = command("render", "Run the complete pipeline from an original video to an MP4", True)
    p.add_argument("--events", required=True, help="JSON event file")
    p.add_argument("--preset", choices=PRESETS, help="Override the H.264 encoding preset")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the CLI and return a process exit status."""
    args = _parser().parse_args(argv)

    def show(value: Any) -> None:
        print(json.dumps(value, indent=2))

    try:
        if args.command == "prepare":
            overrides = {"fps": args.fps, "quality": args.quality, "intra_penalty": args.intra_penalty}
            if args.events:
                doc = dict(load_events(args.events))
                doc["keyframes"] = _recovery_times(doc) + list(args.keyframes)
                prepare_from_events(args.input, args.output, doc, overwrite=args.overwrite, **overrides)
            else:
                settings = {k: v for k, v in overrides.items() if v is not None}
                prepare(args.input, args.output, args.keyframes, overwrite=args.overwrite, **settings)
            show(read_avi(args.output).info())
        elif args.command == "info":
            show(read_avi(args.input).info(all_frames=args.all))
        elif args.command == "peak":
            index = find_peak(args.input, args.time, args.radius, original=args.original)
            avi = read_avi(args.input)
            show({"frame": index, "time": float(index / avi.fps)})
        elif args.command in ("bloom", "melt"):
            _check_output(args.output, [args.input, getattr(args, "original", None)], args.overwrite)
            avi = read_avi(args.input)
            start = time_to_frame(args.start, avi.fps)
            if args.command == "bloom":
                source = args.source_frame
                if source is None:
                    center = args.near if args.near is not None else args.start
                    source = find_peak(args.input, center, args.radius, original=args.original)
                edited = bloom(avi.frames, start, args.count, source)
                print(f"Bloom source frame: {source}")
            else:
                edited = melt(avi.frames, start, time_to_frame(args.end, avi.fps),
                              time_to_frame(args.donor, avi.fps),
                              skip_keyframes=args.skip_keyframes)
            write_avi(args.output, avi.header, edited, overwrite=args.overwrite)
        elif args.command == "apply":
            show(apply_events(args.input, args.output, args.events,
                              original=args.original, overwrite=args.overwrite))
        elif args.command == "finish":
            settings = _export_settings(load_events(args.events)) if args.events else {}
            if args.crf is not None:
                settings["crf"] = args.crf
            if args.preset is not None:
                settings["preset"] = args.preset
            finish(args.input, args.output, args.original,
                   keep_lossless=args.keep_lossless, overwrite=args.overwrite, **settings)
        elif args.command == "render":
            show(render(args.input, args.output, args.events,
                        overwrite=args.overwrite, preset=args.preset))
        if hasattr(args, "output"):
            print(f"Wrote {args.output}", file=sys.stderr)
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
