import subprocess

import numpy as np

FFMPEG = "/usr/bin/ffmpeg"


def load_peaks(path, rate=8000):
    """Decode to mono s16le. Returns (samples float32 [-1..1], duration_sec)."""
    p = subprocess.run(
        [FFMPEG, "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(rate),
         "-f", "s16le", "-"],
        capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode(errors="replace"))
    data = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    return data, len(data) / rate


def fade_gain(pos, start, end, fade_in, fade_out, gain_db=0.0):
    """Linear volume multiplier for preview at position pos inside [start, end]."""
    g = 1.0
    if fade_in > 0:
        g *= min(1.0, max(0.0, (pos - start) / fade_in))
    if fade_out > 0:
        g *= min(1.0, max(0.0, (end - pos) / fade_out))
    g *= 10 ** (gain_db / 20)
    return max(0.0, min(10.0, g))


def export(src, dst, start, end, fade_in=0.0, fade_out=0.0, gain_db=0.0,
           normalize=False, speed=1.0, bitrate=192):
    speed = max(0.5, min(2.0, float(speed)))
    # length of the cut piece after speed change
    out_len = (end - start) / speed
    filters = []
    if fade_in > 0:
        filters.append(f"afade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        # fades are applied after atempo, so use the output-length timeline
        filters.append(f"afade=t=out:st={max(0.0, out_len - fade_out):.3f}:d={fade_out:.3f}")
    # order: atempo -> volume -> loudnorm -> afade (fade last, so normalization can't undo it)
    chain = []
    if abs(speed - 1.0) > 1e-9:
        chain.append(f"atempo={speed:.4f}")
    if gain_db:
        chain.append(f"volume={gain_db}dB")
    if normalize:
        chain.append("loudnorm")
    chain += filters
    cmd = [FFMPEG, "-y", "-v", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
           "-i", src]
    # -ss/-to before -i are input options; fine for accurate trimming
    if chain:
        cmd += ["-af", ",".join(chain)]
    cmd += ["-vn", "-b:a", f"{int(bitrate)}k", "-map_metadata", "0", dst]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode(errors="replace"))
