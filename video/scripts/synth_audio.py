#!/usr/bin/env python3
"""Generate a CC0 BPM-locked Apple-Keynote-style electronic music bed + SFX kit.

Produces:
  music.wav        Mastered two-pass loudnorm bed (default -17.4 LUFS, -2.0 dBTP)
  music_raw.wav    Unmastered synth bed
  sfx/whoosh.wav   Smooth pan whoosh for horizontal whip cuts
  sfx/swish.wav    Lighter swish for wipes / UI moves
  sfx/click.wav    Crisp tactile click for UI cursor actions
  sfx/hit.wav      Sub bass impact hit (closing hit decays ~3 s)
  sfx/riser.wav    Filtered noise + sweep riser for pre-drop break

Usage:
  synth_audio.py OUT_DIR [--bpm 120] [--bars 12] [--seed 11] [--lufs -17.4] [--tp -2.0]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import wave
from pathlib import Path

import numpy as np

SR = 48000
NOTE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def write_wav(path: Path, x: np.ndarray) -> None:
    arr = np.asarray(x, dtype=np.float64)
    if arr.ndim == 1:
        arr = np.stack([arr, arr], axis=1)
    peak = float(np.abs(arr).max()) if arr.size else 0.0
    if peak > 0.98:
        arr = arr / peak * 0.98
    data = (arr * 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(data.tobytes())


def env_exp(n: int, decay_s: float) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / SR
    return np.exp(-t / max(decay_s, 1e-4))


def onepole_lp(x: np.ndarray, fc: float | np.ndarray) -> np.ndarray:
    a = np.exp(-2.0 * np.pi * np.asarray(fc, dtype=np.float64) / SR)
    a = np.broadcast_to(a, x.shape)
    y = np.empty_like(x, dtype=np.float64)
    acc = 0.0
    for i in range(len(x)):
        ai = float(a[i])
        acc = (1.0 - ai) * float(x[i]) + ai * acc
        y[i] = acc
    return y


def hp(x: np.ndarray, fc: float | np.ndarray) -> np.ndarray:
    return x - onepole_lp(x, fc)


def saw(freq: float, n: int, phase: float = 0.0) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / SR
    return 2.0 * ((t * freq + phase) % 1.0) - 1.0


def hz(name: str, octave: int) -> float:
    return 440.0 * (2.0 ** ((NOTE[name] + 12 * (octave + 1) - 69) / 12.0))


def kick(rng: np.random.Generator) -> np.ndarray:
    n = int(0.35 * SR)
    t = np.arange(n, dtype=np.float64) / SR
    f = 44.0 + 96.0 * np.exp(-t / 0.035)
    ph = 2.0 * np.pi * np.cumsum(f) / SR
    body = np.sin(ph) * env_exp(n, 0.16)
    click = rng.standard_normal(n) * env_exp(n, 0.004) * 0.28
    return (body + click) * 0.92


def clap(rng: np.random.Generator) -> np.ndarray:
    n = int(0.24 * SR)
    x = np.zeros(n, dtype=np.float64)
    for k, off in enumerate((0.0, 0.011, 0.022)):
        i = int(off * SR)
        m = int(0.009 * SR)
        x[i : i + m] += rng.standard_normal(m) * (0.7 - 0.15 * k)
    x += rng.standard_normal(n) * env_exp(n, 0.07) * 0.48
    x = hp(x, 900.0) - hp(x, 5200.0) * 0.5
    return x * 0.42


def hat(rng: np.random.Generator, open_: bool = False) -> np.ndarray:
    n = int((0.15 if open_ else 0.04) * SR)
    x = hp(rng.standard_normal(n), 7200.0) * env_exp(n, 0.048 if open_ else 0.011)
    return x * (0.20 if open_ else 0.15)


def pluck(freq: float) -> np.ndarray:
    n = int(0.22 * SR)
    t = np.arange(n, dtype=np.float64) / SR
    x = np.sign(np.sin(2.0 * np.pi * freq * t)) * 0.45 + np.sin(2.0 * np.pi * 2.0 * freq * t) * 0.35
    return onepole_lp(x * env_exp(n, 0.068), 3600.0) * 0.20


def supersaw(freq: float, n: int) -> np.ndarray:
    return sum(saw(freq * d, n, phase=i * 0.17) for i, d in enumerate((0.992, 0.996, 1.0, 1.004, 1.008))) / 5.0


def sfx_riser(n: int, rng: np.random.Generator) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / SR
    span = max(float(t[-1]), 1e-4)
    f = 180.0 * (10.0 ** (t / span))
    tone = np.sin(2.0 * np.pi * np.cumsum(f) / SR) * 0.28
    noise = hp(rng.standard_normal(n), 2100.0) * 0.36
    return (tone + noise) * ((t / span) ** 2)


def sfx_whoosh(rng: np.random.Generator, dur: float = 0.45, peak: float = 0.55) -> np.ndarray:
    n = int(dur * SR)
    t = np.arange(n, dtype=np.float64) / SR
    env = np.where(t < peak * dur, (t / (peak * dur)) ** 2, np.exp(-(t - peak * dur) / (0.25 * dur)))
    fc = 320.0 + 2800.0 * (np.sin(np.pi * np.clip(t / dur, 0.0, 1.0)) ** 2)
    x = hp(onepole_lp(rng.standard_normal(n), fc), 160.0) * env
    pan = np.linspace(-0.7, 0.7, n)
    return np.stack([x * (1.0 - pan), x * (1.0 + pan)], axis=1) * 0.75


def sfx_click() -> np.ndarray:
    n = int(0.045 * SR)
    t = np.arange(n, dtype=np.float64) / SR
    return (np.sin(2.0 * np.pi * 2400.0 * t) * env_exp(n, 0.005) + np.sin(2.0 * np.pi * 1100.0 * t) * env_exp(n, 0.008)) * 0.35


def sfx_hit(rng: np.random.Generator) -> np.ndarray:
    n = int(3.2 * SR)
    t = np.arange(n, dtype=np.float64) / SR
    f = 38.0 + 82.0 * np.exp(-t / 0.05)
    sub = np.sin(2.0 * np.pi * np.cumsum(f) / SR) * env_exp(n, 0.62)
    crack = hp(rng.standard_normal(n), 1500.0) * env_exp(n, 0.028) * 0.45
    tail = onepole_lp(rng.standard_normal(n), 2400.0) * env_exp(n, 0.85) * 0.14
    return sub * 0.9 + crack + tail


def build_music(bpm: float, bars: int, seed: int, tail_s: float) -> np.ndarray:
    rng = np.random.default_rng(seed)
    beat = 60.0 / bpm
    total = int((bars * 4.0 * beat + tail_s) * SR)
    left = np.zeros(total, dtype=np.float64)
    right = np.zeros(total, dtype=np.float64)
    drums = np.zeros(total, dtype=np.float64)
    kick_times: list[float] = []
    # Minimalist Apple-keynote minor-lift progression (Am - F - C - G)
    prog = [
        ("A", ["A", "C", "E"]),
        ("F", ["F", "A", "C"]),
        ("C", ["C", "E", "G"]),
        ("G", ["G", "B", "D"]),
    ]

    def add(buf: np.ndarray, sig: np.ndarray, t_sec: float, gain: float = 1.0) -> None:
        i = int(t_sec * SR)
        if i >= len(buf):
            return
        j = min(len(buf), i + len(sig))
        buf[i:j] += sig[: j - i] * gain

    brk0 = max(4, bars - 4)
    for bar in range(bars):
        t0 = bar * 4.0 * beat
        root, chord = prog[(bar // 2) % 4] if bar >= 2 else prog[0]
        intro = bar < 2
        build = 2 <= bar < 4
        brk = brk0 <= bar < brk0 + 2
        for b in range(4):
            tb = t0 + b * beat
            if not intro and not brk:
                add(drums, kick(rng), tb)
                kick_times.append(tb)
            if not intro and not brk and b in (1, 3):
                add(drums, clap(rng), tb)
            for h in range(2):
                if not (intro and h == 0):
                    add(drums, hat(rng, open_=(h == 1 and not intro)), tb + h * beat / 2.0)

        n_bar = int(4.0 * beat * SR)
        pad = sum(supersaw(hz(nm, 4), n_bar) for nm in chord) / 3.0
        cut = 880.0 if (intro or brk) else 2500.0
        pad = onepole_lp(pad, np.linspace(cut * 0.58, cut, n_bar)) * (0.16 if (intro or brk) else 0.12)
        add(left, pad * 0.92, t0)
        add(right, pad * 1.0, t0)

        if not intro:
            for e in range(8):
                nb = int(beat / 2.0 * SR * 0.9)
                bass = onepole_lp(saw(hz(root, 2), nb), 480.0) * env_exp(nb, 0.18) * 0.34
                add(left, bass, t0 + e * beat / 2.0)
                add(right, bass, t0 + e * beat / 2.0)

        if not (intro or build or brk):
            arp = chord + [chord[0]]
            for s in range(16):
                nm = arp[s % 4]
                pl = pluck(hz(nm, 5 + (s // 8) % 2))
                pan = 0.35 if (s % 2 == 0) else -0.35
                add(left, pl * (1.0 - pan), t0 + s * beat / 4.0)
                add(right, pl * (1.0 + pan), t0 + s * beat / 4.0)

    # Riser through break leading into final drop
    riser_t = brk0 * 4.0 * beat
    riser = sfx_riser(int(8.0 * beat * SR), rng) * 0.48
    add(left, riser, riser_t)
    add(right, riser, riser_t)

    # Closing hit on exact beat 4 * bars
    hit_t = bars * 4.0 * beat
    h_sig = sfx_hit(rng) * 0.92
    add(left, h_sig, hit_t)
    add(right, h_sig, hit_t)

    # Gentle sidechain ducking on kick
    duck = np.ones(total, dtype=np.float64)
    for kt in kick_times:
        i = int(kt * SR)
        n = int(0.21 * SR)
        j = min(total, i + n)
        if i < total:
            duck[i:j] = np.minimum(duck[i:j], 1.0 - 0.52 * env_exp(n, 0.068)[: j - i])

    left = left * duck + drums
    right = right * duck + drums
    stereo = np.stack([left, right], axis=1)
    stereo = np.tanh(stereo * 1.35) / np.tanh(1.35)
    fade_n = min(int(1.2 * SR), total)
    stereo[-fade_n:] *= np.linspace(1.0, 0.0, fade_n)[:, None]
    return stereo


def master_loudnorm(raw_wav: Path, out_wav: Path, lufs: float, tp: float) -> None:
    p1 = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_wav),
            "-af",
            f"loudnorm=I={lufs}:TP={tp}:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p1.stderr, re.DOTALL)
    if not m:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw_wav), "-af", f"loudnorm=I={lufs}:TP={tp}:LRA=11", str(out_wav)],
            check=True,
        )
        return
    stats = json.loads(m.group(0))
    filt = (
        f"loudnorm=I={lufs}:TP={tp}:LRA=11:"
        f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
        f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
        f"offset={stats['target_offset']}:linear=true"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(raw_wav), "-af", filt, "-ar", str(SR), str(out_wav)],
        capture_output=True,
        text=True,
        check=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--bpm", type=float, default=120.0)
    ap.add_argument("--bars", type=int, default=12)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--lufs", type=float, default=-17.4)
    ap.add_argument("--tp", type=float, default=-2.0)
    ap.add_argument("--tail", type=float, default=2.2)
    args = ap.parse_args()
    if args.bars < 8:
        ap.error("--bars must be >= 8")
    out = args.out
    rng = np.random.default_rng(args.seed)
    raw = out / "music_raw.wav"
    mastered = out / "music.wav"
    write_wav(raw, build_music(args.bpm, args.bars, args.seed, args.tail))
    write_wav(out / "sfx" / "whoosh.wav", sfx_whoosh(rng, 0.44))
    write_wav(out / "sfx" / "swish.wav", sfx_whoosh(rng, 0.24, 0.58) * 0.65)
    write_wav(out / "sfx" / "click.wav", sfx_click())
    write_wav(out / "sfx" / "hit.wav", sfx_hit(rng) * 0.85)
    write_wav(out / "sfx" / "riser.wav", sfx_riser(int(1.6 * SR), rng) * 0.55)
    master_loudnorm(raw, mastered, args.lufs, args.tp)
    hit_s = args.bars * 4.0 * 60.0 / args.bpm
    total_s = hit_s + args.tail
    print(f"OK bpm={args.bpm} bars={args.bars} hit_at={hit_s:.2f}s total={total_s:.2f}s -> {mastered}")


if __name__ == "__main__":
    main()
