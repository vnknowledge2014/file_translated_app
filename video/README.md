# InfiTrans Video Studio (HyperFrames + Apple-Motion Audio)

Programmatic HTML/CSS/GSAP films rendered deterministically to MP4 via **HyperFrames** (`heygen-com/hyperframes`, Apache-2.0) with CC0 BPM-locked audio synthesized locally (`video/scripts/synth_audio.py`, modeled after `IskakovDamir/apple-motion`).

## Projects
- **`video/launch/`** — 26.0 s Apple-Keynote launch commercial (120 BPM, 12 bars, closing hit at exact `24.0 s`).
- **`video/demo/`** — 32.0 s 4-chapter interactive feature walkthrough (112 BPM, 14 bars, chapters at `0 / 8 / 17 / 24 s`).

## Rebuild Commands
```bash
# 1. Synthesize mastered audio beds & SFX (ignored in git)
InfiTransCLI/.venv/bin/python video/scripts/synth_audio.py video/launch/assets/audio --bpm 120 --bars 12 --seed 11 --lufs -17.4 --tp -2.0 --tail 2.2
InfiTransCLI/.venv/bin/python video/scripts/synth_audio.py video/demo/assets/audio --bpm 112 --bars 14 --seed 23 --lufs -20.0 --tp -2.0 --tail 2.2

# 2. Preview / check / snapshot
npx -y hyperframes@latest preview video/launch
npx -y hyperframes@latest check video/launch --json
npx -y hyperframes@latest snapshot video/launch --at 1.8,5.8,10.4,12.8,15.5,20.0,24.6 --out video/launch/out/review

# 3. Render masters
npx -y hyperframes@latest render video/launch --output video/launch/out/launch-master.mp4
npx -y hyperframes@latest render video/demo --output video/demo/out/demo-master.mp4
```
