"""Record docs/media from a real run of the explorer. Run with ``make media``.

Starts the API on an empty table directory, lets the guided demo play in a
headless browser at normal speed, and writes:

- ``demo.mp4``: the whole tour, unedited apart from trimming the page load;
- ``demo.gif``: the race and the diff from the same recording;
- ``explorer-light.png``, ``explorer-dark.png``, ``conflict.png``, ``diff.png``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import imageio_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "media"
PORT = 8743
URL = f"http://127.0.0.1:{PORT}"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    ffmpeg = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error"]
    with tempfile.TemporaryDirectory() as tmp:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.app:app", "--port", str(PORT)],
            cwd=ROOT,
            env={**os.environ, "FLOE_DEMO_DIR": f"{tmp}/tables"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"{URL}/api/datasets").close()
                    break
                except OSError:
                    time.sleep(0.1)
            out = subprocess.run(
                ["node", "e2e/record.mjs", URL, tmp],
                cwd=ROOT / "web",
                check=True,
                capture_output=True,
                text=True,
            )
        finally:
            server.terminate()
            server.wait()
        marks = json.loads(out.stdout.strip().splitlines()[-1])
        webm = f"{tmp}/demo.webm"
        subprocess.run(
            [*ffmpeg, "-ss", "0.7", "-i", webm, "-c:v", "libx264", "-crf", "26", "-preset", "slow"]
            + ["-pix_fmt", "yuv420p", "-r", "25", "-movflags", "+faststart", str(OUT / "demo.mp4")],
            check=True,
        )
        start, end = marks["2"] - 0.5, marks["4"] + 6
        vf = "fps=6,scale=960:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=64[p];[b][p]paletteuse=dither=none"
        subprocess.run(
            [*ffmpeg, "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", webm, "-vf", vf]
            + [str(OUT / "demo.gif")],
            check=True,
        )
        for name in ("explorer-light", "explorer-dark", "conflict", "diff"):
            (OUT / f"{name}.png").write_bytes(Path(tmp, f"{name}.png").read_bytes())
    for f in sorted(OUT.iterdir()):
        print(f"{f.relative_to(ROOT)}  {f.stat().st_size / 1e6:.2f} MB")
    print(f"tour length: {marks['end'] - marks['1']:.0f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
