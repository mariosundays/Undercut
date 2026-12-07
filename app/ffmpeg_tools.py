"""FFmpeg discovery, and media probing through PyAV.

Metadata is read with PyAV rather than ffprobe.exe: PyAV already carries a
complete FFmpeg in its own libraries, so bundling ffprobe.exe as well shipped
the same code twice for ~88 MB. Encoding still shells out to ffmpeg.exe, whose
two-pass rate control the size estimate is calibrated against.
"""

import bisect
import os
import shutil
import subprocess
import sys
import time

import av

# Prevent ffmpeg child processes from flashing a console window under pythonw.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_COMMON_DIRS = [
    r"C:\ffmpeg\bin",
    r"C:\Program Files\ffmpeg\bin",
    os.path.expandvars(r"%LOCALAPPDATA%\ffmpeg\bin"),
]


def _bundled_dirs():
    """Places a packaged build might keep its own ffmpeg.

    PyInstaller 6 puts onedir payloads under `_internal/`, while onefile
    unpacks to `_MEIPASS` and older layouts sat beside the exe - so check all
    three rather than betting on one.
    """
    if not getattr(sys, "frozen", False):
        return []

    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(meipass)
    exe_dir = os.path.dirname(sys.executable)
    roots.append(os.path.join(exe_dir, "_internal"))
    roots.append(exe_dir)

    return [os.path.join(root, "ffmpeg") for root in roots]


def _find(name):
    """Locate an ffmpeg-family binary.

    A bundled copy wins over the system one: a packaged build must behave the
    same everywhere, rather than picking up whatever version happens to be
    installed on the machine.
    """
    for folder in _bundled_dirs():
        candidate = os.path.join(folder, name + ".exe")
        if os.path.isfile(candidate):
            return candidate

    found = shutil.which(name)
    if found:
        return found
    for folder in _COMMON_DIRS:
        candidate = os.path.join(folder, name + ".exe")
        if os.path.isfile(candidate):
            return candidate
    return None


FFMPEG = _find("ffmpeg")

# Packet-table limits: past either, the probe keeps only the stream average
# so a feature-length file does not stall loading.
MAX_PACKETS = 400_000
MAX_DEMUX_SECONDS = 2.0
# Shortest window the per-range bitrate is read over (seconds).
MIN_RATE_WINDOW = 1.0


def available():
    """Whether the app can export. Probing only needs PyAV, which is a hard
    dependency, so ffmpeg alone decides this."""
    return bool(FFMPEG)


def run(args, **kwargs):
    """Run a command with no console window, capturing text output."""
    return subprocess.run(
        args, capture_output=True, text=True, creationflags=NO_WINDOW,
        encoding="utf-8", errors="replace", **kwargs
    )


class MediaInfo:
    """Everything the app needs to know about a source file."""

    def __init__(self, path, duration, width, height, fps, has_audio,
                 vcodec, acodec, filesize, abitrate,
                 vbitrate=0, packet_times=None, packet_bytes=None):
        self.path = path
        self.duration = duration
        self.width = width
        self.height = height
        self.fps = fps
        self.has_audio = has_audio
        self.vcodec = vcodec
        self.acodec = acodec
        self.filesize = filesize
        self.abitrate = abitrate
        # Whole-stream video bitrate (bits/sec), 0 if unknown.
        self.vbitrate = vbitrate
        # Sorted video packet start times (s, 0 = first frame) and the
        # cumulative bytes BEFORE each one, plus the total as a final entry -
        # so the bytes in packets [i, j) are packet_bytes[j] - packet_bytes[i].
        # Empty when the demux was skipped or failed.
        self.packet_times = packet_times if packet_times is not None else []
        self.packet_bytes = packet_bytes if packet_bytes is not None else []

    def video_bitrate(self, start, end):
        """Bits/sec of the video stream between `start` and `end` seconds.

        Read from the packet table when there is one; otherwise the stream
        average, then the file's average minus audio, then 0 (unknown).
        """
        times = self.packet_times
        if times and len(self.packet_bytes) == len(times) + 1:
            # A very short window is dominated by whichever keyframe falls in
            # it, so read at least a second around it.
            span = end - start
            if span < MIN_RATE_WINDOW:
                mid = (start + end) / 2
                start = max(0.0, mid - MIN_RATE_WINDOW / 2)
                end = start + MIN_RATE_WINDOW
            i = bisect.bisect_left(times, start)
            j = bisect.bisect_left(times, end)
            if j > i and end > start:
                # Clamp to the last packet's end, so a window running past
                # the stream is not diluted by time that holds no frames.
                last_end = times[-1] + 1.0 / max(self.fps or 25.0, 1.0)
                span = min(end, last_end) - start
                if span > 0:
                    return (self.packet_bytes[j] - self.packet_bytes[i]) * 8 / span
        if self.vbitrate > 0:
            return float(self.vbitrate)
        if self.filesize > 0 and self.duration > 0:
            rest = self.filesize * 8 / self.duration - (self.abitrate or 0)
            if rest > 0:
                return float(rest)
        return 0.0

    @property
    def name(self):
        return os.path.basename(self.path)

    @property
    def resolution(self):
        return f"{self.width}x{self.height}"


def _is_cover_art(stream):
    """True for embedded thumbnail streams, which are not the real video."""
    try:
        return bool(stream.disposition & av.stream.Disposition.attached_pic)
    except (AttributeError, TypeError):
        return False


def _packet_table(container, video):
    """Demux (no decode) the video packets into a time -> bytes table.

    Returns (times, cumulative_bytes, total_bytes), or ([], [], 0) if the
    file is too big to scan quickly or the demux fails - the caller then
    falls back to the stream average.
    """
    try:
        tb = video.time_base
        if not tb:
            return [], [], 0
        pairs = []
        deadline = time.perf_counter() + MAX_DEMUX_SECONDS
        for packet in container.demux(video):
            if not packet.size:
                continue            # the flush packet at the end
            stamp = packet.pts if packet.pts is not None else packet.dts
            if stamp is None:
                continue
            pairs.append((float(stamp * tb), packet.size))
            if len(pairs) > MAX_PACKETS or (
                    len(pairs) % 2000 == 0 and time.perf_counter() > deadline):
                return [], [], 0
        if not pairs:
            return [], [], 0
        # Presentation order, not decode order (B-frames are stored ahead).
        pairs.sort()
        origin = pairs[0][0]        # the trim bar's 0 is the first frame
        times = [t - origin for t, _ in pairs]
        cumulative = [0] * (len(pairs) + 1)
        running = 0
        for k, (_, size) in enumerate(pairs):
            running += size
            cumulative[k + 1] = running
        return times, cumulative, running
    except Exception:
        return [], [], 0


def probe(path):
    """Read stream + format metadata for one media file. Returns None on failure."""
    try:
        container = av.open(path)
    except Exception:
        # Unreadable, not a media file, or no demuxer for it.
        return None

    try:
        video = None
        audio = None
        for stream in container.streams:
            if stream.type == "video" and video is None:
                if _is_cover_art(stream):
                    continue
                video = stream
            elif stream.type == "audio" and audio is None:
                audio = stream

        if video is None:
            return None

        # Container duration is authoritative; fall back to the stream's own.
        duration = 0.0
        if container.duration:
            duration = container.duration / av.time_base
        if duration <= 0 and video.duration and video.time_base:
            duration = float(video.duration * video.time_base)

        # average_rate matches ffprobe's avg_frame_rate; base_rate its
        # r_frame_rate. 25 is the same last resort the old path used.
        fps = 0.0
        if video.average_rate:
            fps = float(video.average_rate)
        if fps <= 0 and video.base_rate:
            fps = float(video.base_rate)
        if fps <= 0:
            fps = 25.0

        codec = video.codec_context
        try:
            filesize = os.path.getsize(path)
        except OSError:
            filesize = 0

        abitrate = 0
        acodec = ""
        if audio is not None:
            acodec = audio.codec_context.name or ""
            try:
                abitrate = int(audio.bit_rate or 0)
            except (ValueError, TypeError):
                abitrate = 0

        # How hard the source itself is encoded, per range, so the export can
        # aim to keep that quality rather than a fixed guess.
        try:
            vbitrate = int(video.bit_rate or 0)
        except (ValueError, TypeError):
            vbitrate = 0
        times, cumulative, total = _packet_table(container, video)
        if total and duration > 0:
            vbitrate = int(total * 8 / duration)

        return MediaInfo(
            path=path,
            duration=duration,
            width=codec.width or 0,
            height=codec.height or 0,
            fps=fps,
            has_audio=audio is not None,
            vcodec=codec.name or "?",
            acodec=acodec,
            filesize=filesize,
            abitrate=abitrate,
            vbitrate=vbitrate,
            packet_times=times,
            packet_bytes=cumulative,
        )
    except Exception:
        return None
    finally:
        container.close()
