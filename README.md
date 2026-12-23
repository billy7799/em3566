# EM3566

[DX-M1 카메라와 CPU 실시간 STT 운영 가이드 (Word)](docs/EM3566_DXM1_Camera_CPU_STT_Guide_KO.docx)

Debian 12와 Xfce가 설치된 Boardcon EM3566에서 사용한 실행 소스, 배포 설정, 바탕화면 바로가기입니다.

| 경로 | 내용 |
| --- | --- |
| [camera/](camera/) | USB 카메라 실행 스크립트, YOLO11n 설정, DX-APP 소스 패치 |
| [stt/](stt/) | CPU SenseVoice 실시간 GUI와 WAV 전사 CLI, 녹음 장치와 VAD 설정 |
| [desktop/](desktop/) | Xfce 바로가기와 microSD에서 각 데모를 여는 실행기 |

## 보드에서 실행

- **DX-M1 카메라 검출** 아이콘을 열면 USB 카메라를 1280×720·30 FPS로 받아 추론 경로에 초당 10프레임을 공급합니다. YOLO11n은 DX-M1에서 비동기로 실행되며 늦은 프레임은 건너뜁니다. HDMI는 1280×720·60Hz로 전환됩니다. MP4 저장은 꺼져 있습니다. **Q** 또는 **Esc**로 종료하면 데모 실행 전 HDMI 모드를 복원합니다.
- **실시간 STT** 아이콘을 열고 마이크를 고른 뒤 **듣기 시작**을 누릅니다. CPU SenseVoice INT8로 한국어를 전사합니다. USB 장치를 바꿨다면 **새로고침**을 누릅니다. 감도와 발화 종료 대기 값은 듣는 중에도 변경할 수 있습니다.
- 저장된 STT 설정은 **XVF3800, VAD 감도 5, 종료 대기 450ms**입니다. 앱은 사용자 홈의 `~/.config/em3566-realtime-stt/settings.json`에 설정을 저장합니다.

두 실행기는 SD 카드 UUID로 설치 경로를 찾고, 카드가 삽입돼 있지만 마운트되지 않은 경우 UDisks로 열기를 시도합니다. 다른 microSD로 옮길 때는 `desktop/bin/`의 두 실행기에서 `SD_UUID`를 대상 파티션의 UUID로 바꿉니다. 데스크톱 파일의 `Exec` 경로는 EM3566의 `linaro` 계정 기준입니다.

## 기존 EM3566 설치에 파일 반영

Git 저장소의 루트에서 아래 명령을 실행합니다. 기본 마운트가 `/mnt/sd-root`인 보드 기준입니다. DX-RT 3.5.1, DX-M1 드라이버, YOLO11n DXNN 모델, ARM64 SenseVoice INT8 모델과 Python 의존성은 기존 설치를 사용합니다.

```bash
sd=/mnt/sd-root
sdk="$sd/dx-sdk"
stt="$sd/xvf3800-stt"
app="$sdk/dx-all-suite/dx-runtime/dx_app"
model_config="$app/src/cpp_example/object_detection/yolo11/yolo11-n_640x640/config.json"

install -m 755 camera/run-yolo11-usb-camera.sh "$sdk/"
install -m 644 camera/config/yolo11-n_640x640.json "$model_config"
install -m 644 stt/run-xvf3800-stt.py stt/run-xvf3800-stt-gui.py "$stt/"
install -Dm 755 desktop/bin/em3566-dxm1-camera "$HOME/.local/bin/em3566-dxm1-camera"
install -Dm 755 desktop/bin/em3566-realtime-stt "$HOME/.local/bin/em3566-realtime-stt"
install -Dm 755 desktop/em3566-dxm1-camera.desktop "$HOME/Desktop/em3566-dxm1-camera.desktop"
install -Dm 755 desktop/em3566-realtime-stt.desktop "$HOME/Desktop/em3566-realtime-stt.desktop"

settings="${XDG_CONFIG_HOME:-$HOME/.config}/em3566-realtime-stt/settings.json"
if [ ! -f "$settings" ]; then
    install -Dm 600 stt/config/settings.json "$settings"
fi
```

### 카메라 C++ 소스

[DX-APP](https://github.com/DEEPX-AI/dx_app)의 `df205d82e0b89a9d5f4d18732ef634fb55caa013` 기준으로 보드에 적용된 변경은 [카메라 패치](camera/patches/dx-app-em3566.patch)에 들어 있습니다. 패치는 YOLO11n 후처리, 비동기 프레임 흐름, 미리보기 초기화 및 지연 계측을 포함합니다.

새 DX-APP 체크아웃에서 `git apply --check`로 변경이 적용 가능한지 확인한 뒤 패치를 적용합니다. 기존 EM3566의 DX-RT 헤더와 라이브러리 환경에서 CMake 대상 `yolo11-n_640x640_async`를 빌드합니다. 실행 스크립트가 기대하는 바이너리 경로와 모델 경로는 다음과 같습니다.

- `dx-sdk/all-suite-install/bin/yolo11-n_640x640_async.timing`
- `dx-sdk/models/yolo11-n_640x640.dxnn`

### 음성 전사 런타임

실시간 GUI는 같은 디렉터리의 `run-xvf3800-stt.py`에서 모델 위치와 샘플레이트를 읽습니다. 보드의 기존 `xvf3800-stt/python/`과 `xvf3800-stt/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/`을 사용합니다. 음성 녹음, 전사 기록, 모델 파일, SDK 바이너리는 이 저장소에 포함하지 않습니다.

## 기존 실측

카메라 최종 로그의 안정화 구간은 **450프레임, 평균 지연 167.8ms, HDMI 미리보기 10.00 FPS**였습니다. 지연은 프레임 읽기 완료부터 화면 표시 처리까지입니다. CPU SenseVoice의 기존 6.10초 WAV 전사 시간은 모델 로딩을 제외한 3회 중앙값 **2.372초**였습니다.
