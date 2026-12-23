#!/usr/bin/env python3
"""Continuous local Korean transcription from the XVF3800."""
from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import runpy
import select
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Thread
import tkinter as tk
from tkinter import ttk

import numpy as np

WORK = Path(__file__).resolve().parent
SETTINGS = runpy.run_path(str(WORK / "run-xvf3800-stt.py"))
RATE = SETTINGS["RATE"]
MODEL = SETTINGS["MODEL"]
DEFAULT_DEVICE = "plughw:CARD=Array,DEV=0"
BLOCK_MS = 50
BLOCK_SAMPLES = RATE * BLOCK_MS // 1000
DEFAULT_SENSITIVITY = 5
DEFAULT_SILENCE_MS = 450
APP_NAME = "em3566-realtime-stt"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
CONFIG_FILE = CONFIG_HOME / APP_NAME / "settings.json"


def load_preferences():
    defaults = (DEFAULT_DEVICE, DEFAULT_SENSITIVITY, DEFAULT_SILENCE_MS)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    device = data.get("device")
    sensitivity = data.get("vad_sensitivity")
    silence_ms = data.get("vad_silence_ms")
    return (
        device if isinstance(device, str) and device else DEFAULT_DEVICE,
        sensitivity if type(sensitivity) is int and 1 <= sensitivity <= 10 else DEFAULT_SENSITIVITY,
        silence_ms if type(silence_ms) is int and 150 <= silence_ms <= 1500
        and silence_ms % BLOCK_MS == 0 else DEFAULT_SILENCE_MS,
    )


def write_preferences(device, sensitivity, silence_ms):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG_FILE.parent,
                                prefix=".settings-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"device": device, "vad_sensitivity": sensitivity, "vad_silence_ms": silence_ms},
                      stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(CONFIG_FILE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def list_capture_devices():
    result = subprocess.run(
        ["arecord", "-l"], capture_output=True, text=True, errors="replace",
        timeout=4, env=dict(os.environ, LC_ALL="C"),
    )
    if result.returncode and "no soundcards found" not in result.stderr:
        raise OSError(result.stderr.strip() or "ALSA 오디오 장치를 검색할 수 없습니다.")
    devices = {}
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"card \d+: (\S+) \[(.*)\], device (\d+): (.+)", line)
        if match:
            card, name, device, description = match.groups()
            description = description.split(" [", 1)[0]
            label = f"{name} · {description} ({card}:{device})"
            devices[label] = f"plughw:CARD={card},DEV={device}"
    return devices


class Utterances:
    def __init__(self):
        self.recent = deque(maxlen=5)
        self.reset()
        self.noise = 0.001

    def reset(self):
        self.frames = []
        self.silence = 0
        self.onset = 0
        self.voiced = 0

    def finish(self):
        keep = len(self.frames) - max(self.silence - 3, 0)
        result = np.concatenate(self.frames[:keep]) if self.voiced >= 4 and keep else None
        self.reset()
        self.recent.clear()
        return result

    def feed(self, frame, sensitivity=DEFAULT_SENSITIVITY, silence_ms=DEFAULT_SILENCE_MS):
        rms = float(np.sqrt(np.mean(frame * frame)))
        gain = 2.0 ** ((DEFAULT_SENSITIVITY - sensitivity) / 4.0)
        threshold = max(0.003, self.noise * 3.5) * gain
        speaking = rms >= threshold
        if not self.frames:
            self.recent.append(frame)
            if not speaking:
                self.noise = 0.96 * self.noise + 0.04 * rms
                self.onset = 0
                return None, False
            self.onset += 1
            if self.onset < 2:
                return None, False
            self.frames = list(self.recent)
            self.voiced = self.onset
            return None, True

        if speaking:
            self.voiced += 1
            self.silence = 0
        else:
            self.silence += 1
        self.frames.append(frame)
        if self.silence * BLOCK_MS >= silence_ms or len(self.frames) >= 100:
            return self.finish(), False
        return None, True


class SpeechWindow:
    def __init__(self, root):
        self.root = root
        self.events = Queue()
        self.jobs = Queue(maxsize=2)
        self.exit = Event()
        self.stop_capture = Event()
        self.recording = None
        self.capturing = False
        self.scanning = False
        self.devices = {}
        self.device_message = ""
        self.ready = False
        self.active = False
        self.pending = 0
        self.skipped = 0
        self.preferred_device, sensitivity, silence_ms = load_preferences()
        self.vad = (sensitivity, silence_ms)
        self.last_saved = (self.preferred_device, *self.vad)
        self.save_after = None
        self.save_message = ""

        root.title("실시간 STT · CPU SenseVoice")
        root.geometry("860x540")
        root.minsize(600, 425)
        frame = ttk.Frame(root, padding=20)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="실시간 STT · CPU SenseVoice",
                  font=("Noto Sans CJK KR", 20, "bold")).pack(anchor="w")
        picker = ttk.Frame(frame)
        picker.pack(fill="x", pady=(12, 0))
        ttk.Label(picker, text="녹음 장치").pack(side="left", padx=(0, 8))
        self.device_label = tk.StringVar()
        self.device_box = ttk.Combobox(picker, textvariable=self.device_label, state="disabled")
        self.device_box.pack(side="left", fill="x", expand=True)
        self.device_box.bind("<<ComboboxSelected>>", self.select_device)
        self.refresh_button = ttk.Button(picker, text="새로고침", command=self.refresh_devices)
        self.refresh_button.pack(side="left", padx=(8, 0))
        tty = ttk.Frame(frame)
        tty.pack(fill="x", pady=(12, 10))
        self.start_button = ttk.Button(tty, text="듣기 시작", command=self.start, state="disabled")
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(tty, text="중지", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=8)
        vad = ttk.LabelFrame(frame, text="VAD 음성 감지", padding=(9, 4))
        vad.pack(fill="x", pady=(0, 10))
        vad.columnconfigure(1, weight=1)
        vad.columnconfigure(4, weight=1)
        self.sensitivity = tk.DoubleVar(value=sensitivity)
        self.silence_ms = tk.DoubleVar(value=silence_ms)
        self.sensitivity_label = tk.StringVar(value=str(sensitivity))
        self.silence_label = tk.StringVar(value=f"{silence_ms} ms")
        ttk.Label(vad, text="감도").grid(row=0, column=0, sticky="w")
        ttk.Scale(vad, from_=1, to=10, variable=self.sensitivity,
                  command=self.update_vad).grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Label(vad, textvariable=self.sensitivity_label, width=3).grid(row=0, column=2, sticky="w")
        ttk.Label(vad, text="발화 종료 대기").grid(row=0, column=3, sticky="w", padx=(8, 0))
        ttk.Scale(vad, from_=150, to=1500, variable=self.silence_ms,
                  command=self.update_vad).grid(row=0, column=4, sticky="ew", padx=8)
        ttk.Label(vad, textvariable=self.silence_label, width=8).grid(row=0, column=5, sticky="w")
        self.status = tk.StringVar(value="CPU SenseVoice 모델 준비 중")
        ttk.Label(frame, textvariable=self.status).pack(anchor="w", pady=(0, 9))
        pane = ttk.Frame(frame)
        pane.pack(fill="both", expand=True)
        scroll = ttk.Scrollbar(pane)
        scroll.pack(side="right", fill="y")
        self.text = tk.Text(pane, wrap="word", state="disabled",
                            font=("Noto Sans CJK KR", 14), padx=12, pady=9,
                            yscrollcommand=scroll.set)
        self.text.pack(side="left", fill="both", expand=True)
        scroll.configure(command=self.text.yview)
        root.protocol("WM_DELETE_WINDOW", self.close)
        Thread(target=self.decode, daemon=True).start()
        self.refresh_devices()
        root.after(60, self.tick)

    def update_vad(self, _=None):
        sensitivity = round(self.sensitivity.get())
        silence_ms = BLOCK_MS * round(self.silence_ms.get() / BLOCK_MS)
        self.vad = (sensitivity, silence_ms)
        self.sensitivity_label.set(str(sensitivity))
        self.silence_label.set(f"{silence_ms} ms")
        self.request_save()

    def select_device(self, _event):
        device = self.devices.get(self.device_label.get())
        if device is not None:
            self.preferred_device = device
            self.device_message = ""
            self.request_save()

    def request_save(self):
        if self.save_after is not None:
            self.root.after_cancel(self.save_after)
        self.save_after = self.root.after(250, self.save_preferences)

    def save_preferences(self):
        if self.save_after is not None:
            self.root.after_cancel(self.save_after)
            self.save_after = None
        current = (self.preferred_device, *self.vad)
        if current != self.last_saved:
            try:
                write_preferences(*current)
                self.last_saved = current
                self.save_message = ""
            except OSError as error:
                self.save_message = f"설정 저장 오류 · {error}"
                print(self.save_message, file=sys.stderr, flush=True)

    def refresh_devices(self):
        if self.capturing or self.scanning:
            return
        self.scanning = True
        self.update_controls()
        Thread(target=self.scan_devices, daemon=True).start()

    def scan_devices(self):
        try:
            self.events.put(("devices", list_capture_devices()))
        except (OSError, subprocess.SubprocessError) as error:
            self.events.put(("device_error", str(error)))

    def set_devices(self, devices, error=""):
        self.devices = devices
        by_id = {device: label for label, device in devices.items()}
        selected = by_id.get(self.preferred_device) or by_id.get(DEFAULT_DEVICE) or next(iter(devices), "")
        self.device_box.configure(values=tuple(devices))
        self.device_label.set(selected)
        self.device_message = error
        if not self.device_message and not devices:
            self.device_message = "녹음 장치를 찾을 수 없습니다."
        elif not self.device_message and self.preferred_device not in by_id:
            self.device_message = "저장한 녹음 장치가 연결되지 않아 다른 입력이 선택됐습니다."
        self.scanning = False
        self.update_controls()

    def update_controls(self):
        unavailable = self.capturing or self.scanning
        self.device_box.configure(state="disabled" if unavailable or not self.devices else "readonly")
        self.refresh_button.configure(state="disabled" if unavailable else "normal")
        self.start_button.configure(
            state="normal" if self.ready and self.devices and not unavailable and not self.pending else "disabled"
        )

    def decode(self):
        try:
            sys.path.insert(0, str(WORK / "python"))
            import sherpa_onnx

            recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(MODEL / "model.int8.onnx"), tokens=str(MODEL / "tokens.txt"),
                language="ko", use_itn=True, num_threads=2, provider="cpu",
            )
        except Exception as error:
            self.events.put(("model_error", str(error)))
            return

        print("CPU SenseVoice ready", flush=True)
        self.events.put(("ready", None))
        while not self.exit.is_set():
            try:
                stamp, samples = self.jobs.get(timeout=0.15)
            except Empty:
                continue
            try:
                stream = recognizer.create_stream()
                stream.accept_waveform(RATE, samples)
                recognizer.decode_stream(stream)
                self.events.put(("result", (stamp, stream.result.text.strip())))
            except Exception as error:
                self.events.put(("decode_error", str(error)))

    def enqueue(self, samples):
        if samples is not None and not self.exit.is_set():
            if self.jobs.full():
                self.events.put(("skipped", None))
            else:
                self.events.put(("queued", None))
                self.jobs.put_nowait((datetime.now().strftime("%H:%M:%S"), samples))

    def capture(self, device):
        detector = Utterances()
        process = None
        active = False
        try:
            process = subprocess.Popen(
                ["arecord", "-q", "-D", device, "-t", "raw", "-f", "S16_LE",
                 "-c", "1", "-r", str(RATE), "--period-time=50000", "--buffer-time=200000"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.recording = process
            block_bytes = BLOCK_SAMPLES * 2
            pending = bytearray()
            received_audio = False
            while not self.stop_capture.is_set():
                readable, _, _ = select.select([process.stdout], [], [], 3.0)
                if not readable:
                    raise OSError("선택한 녹음 장치에서 오디오 입력이 없습니다. 장치 연결을 확인해 주세요.")
                chunk = os.read(process.stdout.fileno(), block_bytes - len(pending))
                if not chunk:
                    break
                pending.extend(chunk)
                if len(pending) != block_bytes:
                    continue
                frame = np.frombuffer(pending, dtype="<i2").astype(np.float32) / 32768
                pending.clear()
                if not received_audio:
                    received_audio = True
                    self.events.put(("capture_data", device))
                samples, speech = detector.feed(frame, *self.vad)
                if active != speech:
                    active = speech
                    self.events.put(("voice", active))
                self.enqueue(samples)
            if self.stop_capture.is_set():
                self.enqueue(detector.finish())
            else:
                detail = process.stderr.read(2048).decode(errors="replace").strip()
                self.events.put(("capture_error", detail or "녹음 장치 입력이 종료됐습니다."))
        except (OSError, ValueError) as error:
            if not self.stop_capture.is_set():
                self.events.put(("capture_error", str(error)))
        finally:
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                process.stdout.close()
                process.stderr.close()
            self.recording = None
            self.events.put(("stopped", None))

    def start(self):
        device = self.devices.get(self.device_label.get())
        if not self.ready or self.capturing or self.scanning or self.pending or device is None:
            return
        self.error = ""
        self.skipped = 0
        self.capturing = True
        self.stop_capture.clear()
        self.update_controls()
        self.stop_button.configure(state="normal")
        self.status.set("듣는 중")
        Thread(target=self.capture, args=(device,), daemon=True).start()

    def stop(self):
        self.stop_capture.set()
        self.stop_button.configure(state="disabled")
        process = self.recording
        if process is not None and process.poll() is None:
            process.terminate()

    def close(self):
        self.save_preferences()
        self.exit.set()
        self.stop()
        self.root.destroy()

    def tick(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                break
            if kind == "ready":
                self.ready = True
                self.error = ""
            elif kind == "model_error":
                self.status.set("모델 준비 오류 · " + value)
            elif kind == "devices":
                self.set_devices(value)
            elif kind == "device_error":
                self.set_devices({}, "장치 검색 오류 · " + value)
            elif kind == "capture_data":
                print(f"PCM received from {value}", flush=True)
            elif kind == "voice":
                self.active = value
            elif kind == "queued":
                self.pending += 1
            elif kind in ("result", "decode_error"):
                self.pending = max(0, self.pending - 1)
                if kind == "result":
                    stamp, text = value
                    if text:
                        self.text.configure(state="normal")
                        self.text.insert("end", f"{stamp}  {text}\n")
                        self.text.see("end")
                        self.text.configure(state="disabled")
                else:
                    self.error = "전사 오류 · " + value
            elif kind == "skipped":
                self.skipped += 1
            elif kind == "capture_error":
                self.error = "마이크 오류 · " + value
            elif kind == "stopped":
                self.capturing = False
                self.active = False
                self.stop_button.configure(state="disabled")
        if self.ready:
            self.update_controls()
            status = self.error or self.save_message or (self.device_message if not self.capturing else "")
            if self.scanning:
                status = "녹음 장치 검색 중"
            if not status and self.stop_capture.is_set() and self.capturing:
                status = "마이크 중지 중"
            if not status:
                parts = []
                if self.capturing:
                    parts.append("발화 감지 중" if self.active else "듣는 중")
                if self.pending:
                    parts.append(f"CPU 전사 중 ({self.pending}개)")
                if self.skipped:
                    parts.append(f"처리 한도를 넘은 구간 {self.skipped}개")
                status = " · ".join(parts) or "준비됨 · CPU SenseVoice"
            self.status.set(status)
        self.root.after(60, self.tick)


if __name__ == "__main__":
    root = tk.Tk()
    root.withdraw()
    if root.tk.call("tk", "appname", APP_NAME) == APP_NAME:
        SpeechWindow(root)
        root.deiconify()
        root.mainloop()
    else:
        try:
            root.tk.call("send", APP_NAME, "wm deiconify .; raise .; focus -force .")
        except tk.TclError:
            pass
        root.destroy()
