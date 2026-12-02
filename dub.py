#!/usr/bin/env python3
"""
Украинский дубляж видео по субтитрам WebVTT.

  dub video.mp4 [subs.vtt] [--voice polina|ostap] [--bg 0.15] [--max-speed 1.4]

Результат: <video>_UA.mp4 рядом с исходным видео:
  • аудиодорожка 1 — украинская озвучка поверх приглушённого оригинала (по умолчанию)
  • аудиодорожка 2 — оригинальный английский звук
  • субтитры (украинские), включаются в плеере
"""
import argparse
import asyncio
import html
import math
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import edge_tts

VOICES = {
    "polina": "uk-UA-PolinaNeural",
    "ostap": "uk-UA-OstapNeural",
}
SR = 24000            # частота дорожки озвучки
BYTES_PER_SAMPLE = 2  # s16le mono
SENTENCE_END = re.compile(r"[.!?…:;»\"]$")


# ---------------------------------------------------------------- VTT ----

def parse_ts(ts: str) -> float:
    parts = ts.strip().replace(",", ".").split(":")
    parts = [float(p) for p in parts]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, s = parts
    return h * 3600 + m * 60 + s


def parse_vtt(path: Path):
    text = path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    cues = []
    for block in blocks:
        lines = [l for l in block.strip().split("\n") if l.strip()]
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        start_s, end_s = lines[idx].split("-->")
        start = parse_ts(start_s)
        end = parse_ts(end_s.strip().split()[0])
        body = " ".join(lines[idx + 1:])
        body = re.sub(r"<[^>]+>", "", body)          # теги <c>, <i>, <v ...>
        body = html.unescape(body)
        body = re.sub(r"\s+", " ", body).strip()
        body = re.sub(r"^[-–—]\s*", "", body)
        if body and not re.fullmatch(r"[\[\(].*[\]\)]", body):  # [музика]
            cues.append({"start": start, "end": end, "text": body})
    cues.sort(key=lambda c: c["start"])
    return cues


def group_cues(cues, max_len=14.0, max_gap=0.6):
    """Склеивает куски субтитров в целые фразы — так интонация естественнее."""
    groups = []
    for c in cues:
        if groups:
            g = groups[-1]
            if (not SENTENCE_END.search(g["text"])
                    and c["start"] - g["end"] <= max_gap
                    and c["end"] - g["start"] <= max_len):
                g["text"] += " " + c["text"]
                g["end"] = c["end"]
                continue
        groups.append(dict(c))
    return groups


# ---------------------------------------------------------------- TTS ----

async def tts_to_mp3(text, voice, rate_pct, out: Path, retries=4):
    rate = f"{'+' if rate_pct >= 0 else ''}{rate_pct}%"
    err = None
    for attempt in range(retries):
        try:
            await edge_tts.Communicate(text, voice, rate=rate).save(str(out))
            if out.exists() and out.stat().st_size > 0:
                return
        except Exception as e:  # сеть / лимит — пробуем ещё
            err = e
        await asyncio.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"TTS не удался для фразы: {text[:60]}… ({err})")


def decode_pcm(mp3: Path) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(mp3), "-f", "s16le", "-ac", "1",
         "-ar", str(SR), "-"],
        check=True, capture_output=True).stdout


def trim_silence_tail(pcm: bytes, thresh=200) -> bytes:
    """Срезает тишину в конце фразы (edge-tts добавляет ~0.5–0.8 c)."""
    n = len(pcm) // 2
    mv = memoryview(pcm).cast("h")
    i = n - 1
    while i > 0 and abs(mv[i]) < thresh:
        i -= 1
    i = min(n, i + int(0.08 * SR))
    return pcm[: i * 2]


async def synth_segment(i, g, voice, max_speed, tmp: Path, sem, progress):
    async with sem:
        mp3 = tmp / f"{i:04d}.mp3"
        await tts_to_mp3(g["text"], voice, 0, mp3)
        pcm = trim_silence_tail(decode_pcm(mp3))
        dur = len(pcm) / BYTES_PER_SAMPLE / SR
        slot = g["slot"]
        if slot > 0 and dur > slot * 1.02:
            need = min(dur / slot, max_speed)
            rate_pct = min(100, math.ceil((need - 1) * 100) + 4)
            await tts_to_mp3(g["text"], voice, rate_pct, mp3)
            pcm = trim_silence_tail(decode_pcm(mp3))
        progress()
        return pcm


async def synth_all(groups, voice, max_speed, tmp, concurrency=6):
    sem = asyncio.Semaphore(concurrency)
    done = 0
    total = len(groups)

    def progress():
        nonlocal done
        done += 1
        print(f"\r  озвучка: {done}/{total}", end="", flush=True)

    res = await asyncio.gather(*[
        synth_segment(i, g, voice, max_speed, tmp, sem, progress)
        for i, g in enumerate(groups)])
    print()
    return res


# ------------------------------------------------------------- ffmpeg ----

def probe(video: Path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type", "-of", "csv=p=0", str(video)],
        check=True, capture_output=True, text=True).stdout.split()
    has_audio = "audio" in out
    duration = float(next(x for x in out if re.fullmatch(r"[\d.]+", x)))
    return duration, has_audio


def build_track(groups, pcms, duration, wav: Path):
    total = int((duration + 30) * SR) * BYTES_PER_SAMPLE
    buf = bytearray(total)
    cursor = 0.0
    late = 0.0
    for g, pcm in zip(groups, pcms):
        pos = max(g["start"], cursor)
        late = max(late, pos - g["start"])
        off = int(pos * SR) * BYTES_PER_SAMPLE
        if off + len(pcm) > len(buf):
            buf.extend(bytes(off + len(pcm) - len(buf)))
        buf[off:off + len(pcm)] = pcm
        cursor = pos + len(pcm) / BYTES_PER_SAMPLE / SR + 0.05
    end = max(int(duration * SR) * BYTES_PER_SAMPLE, int(cursor * SR) * BYTES_PER_SAMPLE)
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(BYTES_PER_SAMPLE)
        w.setframerate(SR)
        w.writeframes(bytes(buf[:end]))
    return late


def mux(video, wav, vtt, out, bg, has_audio):
    cmd = ["ffmpeg", "-v", "error", "-stats", "-y",
           "-i", str(video), "-i", str(wav), "-i", str(vtt)]
    if has_audio and bg > 0:
        fc = (f"[0:a]aresample=48000,volume={bg}[bg];"
              f"[1:a]aresample=48000,volume=1.0[fg];"
              f"[bg][fg]amix=inputs=2:duration=longest:normalize=0[ua]")
        cmd += ["-filter_complex", fc, "-map", "0:v", "-map", "[ua]"]
    else:
        cmd += ["-map", "0:v", "-map", "1:a"]
    if has_audio:
        cmd += ["-map", "0:a"]
    cmd += ["-map", "2:s",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-c:s", "mov_text",
            "-metadata:s:a:0", "language=ukr", "-metadata:s:a:0", "title=Українська",
            "-disposition:a:0", "default",
            "-metadata:s:s:0", "language=ukr", "-metadata:s:s:0", "title=Українська",
            "-disposition:s:0", "0"]
    if has_audio:
        cmd += ["-metadata:s:a:1", "language=eng",
                "-metadata:s:a:1", "title=English (original)",
                "-disposition:a:1", "0"]
    cmd += ["-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)


# --------------------------------------------------------------- main ----

def find_vtt(video: Path) -> Path:
    vtts = sorted(video.parent.glob("*.vtt"), key=lambda p: p.stat().st_mtime,
                  reverse=True)
    if not vtts:
        sys.exit(f"Не нашёл .vtt рядом с {video.name}. Укажите файл субтитров вторым аргументом.")
    print(f"  субтитры: {vtts[0].name} (самый свежий .vtt в папке)")
    return vtts[0]


def main():
    ap = argparse.ArgumentParser(description="Украинский дубляж видео по субтитрам .vtt")
    ap.add_argument("video", type=Path)
    ap.add_argument("vtt", type=Path, nargs="?")
    ap.add_argument("--voice", choices=VOICES, default="polina",
                    help="polina (женский, по умолчанию) или ostap (мужской)")
    ap.add_argument("--bg", type=float, default=0.15,
                    help="громкость оригинала под озвучкой: 0 — убрать, 1 — как есть (по умолч. 0.15)")
    ap.add_argument("--max-speed", type=float, default=1.4,
                    help="макс. ускорение фразы, если не влезает (по умолч. 1.4)")
    ap.add_argument("-o", "--out", type=Path)
    a = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"Нужен {tool}: brew install ffmpeg")
    video = a.video.expanduser().resolve()
    if not video.exists():
        sys.exit(f"Нет файла {video}")
    vtt = a.vtt.expanduser().resolve() if a.vtt else find_vtt(video)
    out = a.out or video.with_name(video.stem + "_UA.mp4")

    print(f"▶ {video.name}")
    duration, has_audio = probe(video)
    groups = group_cues(parse_vtt(vtt))
    if not groups:
        sys.exit("В субтитрах не найдено ни одной фразы.")
    for i, g in enumerate(groups):
        nxt = groups[i + 1]["start"] if i + 1 < len(groups) else duration
        g["slot"] = max(0.3, nxt - g["start"] - 0.05)
    print(f"  фраз: {len(groups)}, длительность видео: {duration/60:.1f} мин")

    with tempfile.TemporaryDirectory(prefix="uadub_") as t:
        tmp = Path(t)
        pcms = asyncio.run(synth_all(groups, VOICES[a.voice], a.max_speed, tmp))
        wav = tmp / "dub.wav"
        late = build_track(groups, pcms, duration, wav)
        print("  сборка видео…")
        mux(video, wav, vtt, out, a.bg, has_audio)

    if late > 1.5:
        print(f"  ⚠ местами озвучка отстаёт от картинки до {late:.1f} c "
              f"(можно поднять --max-speed)")
    print(f"✔ Готово: {out}")


if __name__ == "__main__":
    main()
