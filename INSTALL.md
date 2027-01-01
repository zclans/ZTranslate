# ZTranslate 설치 지침 — 설치를 맡은 AI와 직접 설치하는 분께

설치 담당 AI는 아래 작업을 직접 수행하고 마지막에 **첫 사용 및 사전 조사 안내**까지 제공하세요. 실제로 실행하지 못한 단계는 완료로 보고하지 마세요. 계정 비밀번호, 토큰, API 키, 로그인 파일은 요구하거나 열람하지 마세요.

## 1. Windows PC 확인

PowerShell에서 다음을 확인하세요. 장치 일련번호나 PC 이름은 필요하지 않습니다.

```powershell
Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,NumberOfLogicalProcessors
Get-CimInstance Win32_OperatingSystem | Select-Object OSArchitecture,TotalVisibleMemorySize,FreePhysicalMemory
Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    nvidia-smi --query-gpu=name,memory.total,memory.free,driver_version --format=csv
}
Get-PSDrive -PSProvider FileSystem | Select-Object Name,Free
py -3.12 -c "import struct,tkinter; print(struct.calcsize('P')*8)"
```

RAM 수치는 KiB, 디스크 여유 공간은 바이트입니다. Python 3.12 x64와 tkinter가 없다면 [Python 설치본](https://www.python.org/downloads/windows/) 또는 `winget install -e --id Python.Python.3.12`로 준비하세요. Git이 없으면 GitHub의 Code → Download ZIP으로 받아 압축을 풀어도 됩니다. 앱과 모델을 쓸 공간이 충분한 사용자 폴더를 선택하세요. 이미 설치되어 있다면 기존 설정과 작업 파일을 보존하세요.

## 2. 설치 담당자가 모델을 판단하세요

고정 모델을 일괄 설치하거나 사용자에게 모델 선택을 떠넘기지 마세요. 영상 재생 등 동시 작업을 고려하여 **현재 여유 자원**과 응답 속도를 기준으로 하나를 먼저 고르세요. 아래는 추천 출발점이며 최소 사양이나 성능 보장이 아닙니다.

| 상황 | 실행 장치 | 먼저 고려할 모델 |
| --- | --- | --- |
| NVIDIA CUDA 사용 가능, 여유 VRAM이 넉넉함 | cuda | large-v3-turbo |
| NVIDIA GPU에 다른 작업 부하가 크거나 VRAM이 제한적임 | cuda | small 또는 base |
| CUDA 불가, CPU와 여유 RAM이 충분함 | cpu | small |
| 내장 그래픽 환경에서 CPU 성능이나 메모리가 빠듯함 | cpu | base |

AMD·Intel 그래픽만 있는 경우 이 앱에서는 CPU를 선택하세요. CPU는 INT8, CUDA는 FP16으로 동작합니다. large-v2도 지원하지만 실시간성보다 별도의 품질 비교가 필요할 때 고려하세요. 여러 GPU가 있다면 실제 기본 CUDA 장치의 여유 메모리를 기준으로 판단하세요.

## 3. 앱과 패키지 설치

새로 설치할 때는 원하는 상위 폴더에서 다음을 실행하세요. 이미 내려받았다면 저장소 루트로 이동하세요.

```powershell
git clone https://github.com/zclans/ZTranslate.git
Set-Location ZTranslate
py -3.12 -m venv .venv
```

Python 실행기 대신 확인한 Python 3.12 실행 파일을 직접 사용해도 됩니다. 아래 설치 명령은 **둘 중 하나만** 실행하세요.

```powershell
# CUDA 선택 시
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\설치.ps1
# CPU 선택 시
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\설치.ps1 -CpuOnly
```

스크립트 실행이 제한된 환경은 가상환경에서 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`를 사용하세요. CUDA는 파일명을 `requirements-gpu.txt`로 바꾸세요. 시스템 정책을 영구 변경할 필요가 없습니다.

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -c "import tkinter, live_subtitles.ui"
.\.venv\Scripts\python.exe -m live_subtitles.check
```

각 명령의 종료 코드와 오류를 확인하세요. gpu_count가 0이면 CUDA를 강행하지 말고 CPU로 전환하세요. loopbacks가 비었으면 Windows에서 재생 장치를 활성화한 뒤 다시 확인하세요. default_loopback은 기본 장치이며 브라우저가 실제로 쓰는 장치와 다를 수 있습니다.

## 4. 선택한 모델만 설치하고 검증

앱을 닫은 상태에서 아래 예시의 두 값을 **판단한 모델과 장치로 교체**하세요. 지원 값은 위 표와 같습니다.

```powershell
.\.venv\Scripts\python.exe -m live_subtitles.prepare --model small --device cpu --save
```

첫 실행은 모델을 models/에 다운로드합니다. 실제 추론 엔진으로 2초 무음을 두 번 처리하고, 성공하면 기존 설정에서 음성 인식 모델과 장치만 갱신합니다. 저장 없이 시험하려면 --save를 빼세요. **OK**와 **Saved Whisper settings.**를 확인하세요. 무음 시간은 실제 발화의 번역 속도가 아닙니다.

다운로드 오류는 네트워크와 디스크부터 확인하세요. 메모리가 부족하거나 추론이 느리면 더 작은 모델로, CUDA 실행이 안 되면 CPU로 바꿔 재검증하세요. 실패한 조합을 저장하지 마세요. 설치가 끝나면 다음 명령으로 실행하고 **일본어 실시간 자막** 창이 열렸는지 확인하세요.

```powershell
.\실행.cmd
```

## 5. 설치 후 반드시 사용자에게 안내할 내용

설치만 보고하고 끝내지 마세요. [README](README.md)의 실제 버튼 이름을 사용해 다음을 사용자의 언어로 안내하세요.

1. 설치 위치, 다시 실행할 파일, 선택한 Whisper 모델·장치와 선택 이유, 추론 검증 결과를 알려 주세요. 감지한 재생 장치 중 어떤 항목을 선택하면 되는지 설명하세요.
2. ChatGPT 브라우저 로그인 또는 Claude Code 구독 로그인과 **실시간 번역** 모델 선택을 안내하세요. 사용자가 직접 인증하고 권한을 승인합니다. 번역은 외부 서비스로 텍스트를 보내며 사용량이 발생할 수 있습니다.
   - 구독이 없으면 **Gemini 무료 API 키**를 안내하세요. 사용자가 직접 [Google AI Studio](https://aistudio.google.com/apikey)에서 키를 만들고, 앱의 **Gemini 키** 창에서 **붙여넣기 → 등록**을 누릅니다. 등록하면 Gemini 모델이 자동으로 선택됩니다. **키를 채팅으로 받거나 대신 입력하지 마세요.**
   - Gemini를 안내할 때는 다음을 꼭 알리세요. 원래는 소비자용이 아닌 개발 용도로 발급되는 키이므로 평소 쓰는 계정 대신 서브 계정이나 새 Google 계정을 추천합니다. 무료 한도가 적어 말이 이어지는 방송은 하루 약 1시간이 한계이고, 자막을 덜 자주 고치며, 웹 사전 조사를 지원하지 않습니다. 결제를 연결한 프로젝트의 키는 요금이 나올 수 있으므로 무료 등급인지 확인하게 하세요. 앱은 모델마다 하루 500회에서 멈춥니다. 무료 키로 보낸 내용은 Google이 제품 개선에 쓰고 사람이 검토할 수 있으므로 개인 통화에는 맞지 않습니다. 만 18세 이상만 쓸 수 있습니다. 자세한 내용은 README의 **Gemini 무료 API 키로 번역하기**에 있습니다.
   - **모델을 직접 추천하세요.** 장시간이 아닌 번역에는 품질과 속도의 균형이 가장 좋은 **Claude Sonnet 5.6** 또는 **GPT-6.1 Terra**를 추천하고, 사용자가 구독 중인 서비스에 맞춰 하나를 골라 주세요. 어떤 구독이 있는지 모르면 먼저 물어보세요.
   - 몇 시간씩 이어서 볼 계획이면 구독 한도에 먼저 닿을 수 있다는 점을 알리고 **Claude Haiku 5.5** 같은 가벼운 모델을 안내하세요. 이유는 README의 **번역 모델 고르기**에 있습니다.
   - Whisper는 소리를 글자로, 번역 모델은 그 글자를 한국어로 옮긴다는 차이를 함께 설명하세요. 번역 모델 선택은 PC 사양과 관계없습니다.
3. **사전 조사 안내를 생략하지 마세요.** 먼저 작동 방식을 쉬운 말로 설명하세요. 고른 번역 모델이 시작 전에 웹을 한 차례 조사해 이름과 용어를 정리하고, 그 자료로 표기를 맞추며, 방송 중에는 다시 검색하지 않습니다. 이름이나 전문 용어가 많으면 **예**, 일상 대화나 급한 시작이면 **아니요**를 권하세요. 시청할 방송을 알고 있다면 거기에 맞춰, 모르면 채워 넣는 형식으로 복사 가능한 조사 주제를 한 개 작성해 주세요. 방송·회차, 출연자·별명, 고유명사 표기를 포함하세요. **번역 시작**을 누르면 나오는 질문에서 **예**와 **아니요**의 차이, 입력한 주제가 다음에 기본으로 채워지는 점, 방송이 바뀌면 주제를 고쳐야 하는 점, 조사 결과는 그 번역에만 쓰이는 점, 꼭 지켜야 할 표기는 주제에 직접 적어야 하는 점을 설명하세요.
4. **번역 시작** 후 준비 완료를 기다리고 일본어 음성으로 첫 자막과 ✓를 확인하는 방법, 팝업 조절, **중지 → 자막 저장** 순서를 안내하세요. 실제 로그인이나 방송 번역을 확인하지 않았다면 로컬 추론 검증과 구분하세요.
