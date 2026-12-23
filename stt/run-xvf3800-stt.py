#!/usr/bin/env python3
"""Record the XVF3800 and run local Korean SenseVoice transcription."""

import argparse
import json
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import time
import wave

WORK = Path(__file__).resolve().parent
MODEL = WORK / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
RATE = 16000


def record(duration, device):
    recordings = WORK / "recordings"
    recordings.mkdir(exist_ok=True)
    target = recordings / datetime.now().strftime("xvf3800-%Y%m%d-%H%M%S-%f.wav")
    pending = target.with_suffix(".wav.part")
    print(f"{duration}초 녹음을 시작합니다. 말씀해 주세요.", flush=True)
    try:
        subprocess.run(
            ["arecord", "-q", "-D", device, "-f", "S16_LE", "-c", "1",
             "-r", str(RATE), "-s", str(round(duration * RATE)), "-t", "wav", str(pending)],
            check=True,
            timeout=duration + 8,
        )
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description="XVF3800 한국어 음성 전사")
    parser.add_argument("--duration", type=int, default=5, choices=range(1, 31), metavar="SECONDS")
    parser.add_argument("--device", default="plughw:CARD=Array,DEV=0")
    parser.add_argument("--wav", type=Path, help="기존 16 kHz 모노 PCM WAV 전사")
    parser.add_argument("--json", action="store_true", help="WAV 전사 결과를 JSON으로 출력")
    args = parser.parse_args()
    if args.json and args.wav is None:
        parser.error("--json 사용 시 --wav가 필요합니다.")

    sys.path.insert(0, str(WORK / "python"))
    import numpy as np
    import sherpa_onnx

    model = MODEL / "model.int8.onnx"
    tokens = MODEL / "tokens.txt"
    if not model.is_file() or not tokens.is_file():
        parser.exit(1, f"SenseVoice 모델을 찾을 수 없습니다. {MODEL}\n")

    started = time.perf_counter()
    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model), tokens=str(tokens), language="ko",
        use_itn=True, num_threads=2, provider="cpu",
    )
    initialized = time.perf_counter() - started
    try:
        path = args.wav.resolve() if args.wav else record(args.duration, args.device)
        with wave.open(str(path), "rb") as audio:
            if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (RATE, 1, 2):
                parser.error("입력 파일은 16 kHz, 모노, 16-bit PCM WAV여야 합니다.")
            samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
    except (OSError, wave.Error, subprocess.SubprocessError) as err:
        parser.exit(1, f"녹음 또는 WAV 읽기 오류: {err}\n")

    peak = int(np.abs(samples.astype(np.int32)).max(initial=0))
    signal = samples.astype(np.float32) / 32768.0
    started = time.perf_counter()
    stream = recognizer.create_stream()
    stream.accept_waveform(RATE, signal)
    recognizer.decode_stream(stream)
    elapsed = time.perf_counter() - started
    text = stream.result.text.strip()
    if args.json:
        print(json.dumps({"text": text, "audio_s": len(signal) / RATE,
                          "load_s": initialized, "transcribe_s": elapsed}, ensure_ascii=False))
        return
    print(f"음성 {len(signal) / RATE:.2f}초 | 모델 초기화 {initialized:.2f}초 | 전사 {elapsed:.2f}초 | 입력 피크 {peak}/32768")
    print(f"인식 결과: {text}" if text else "인식된 발화가 없습니다.")
    print(f"WAV: {path}")
    if args.wav is None:
        transcript = path.with_suffix(".txt")
        transcript.write_text(text + "\n", encoding="utf-8")
        print(f"전사 파일: {transcript}")


if __name__ == "__main__":
    main()
