param([switch]$CpuOnly)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.12 이상 설치 여부를 확인해 주세요.' }
}
$requirements = if ($CpuOnly) { 'requirements.txt' } else { 'requirements-gpu.txt' }
& '.\.venv\Scripts\python.exe' -m pip install --disable-pip-version-check -r $requirements
if ($LASTEXITCODE -ne 0) { throw '패키지 설치에 실패했습니다.' }
Write-Host '패키지 설치가 완료되었습니다. README의 음성 인식 모델 설정을 진행해 주세요.'
