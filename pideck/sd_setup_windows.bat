@echo off
chcp 65001 >nul
setlocal

echo ============================================================
echo   PiDeck SDカード かんたん書き込みツール v1.7 (Windows)
echo   ※ Tailscale Auth Keyを最初から入れたい場合にご利用ください
echo ============================================================
echo.
set "DRIVE="
set /p DRIVE="microSDカードのドライブ文字を入力 (例 E): "
if not defined DRIVE (
  echo [エラー] ドライブ文字が入力されていません。
  pause
  exit /b 1
)
set "DRIVE=%DRIVE::=%"
set "DRIVE=%DRIVE:\=%"

if "%DRIVE%"=="" (
  echo [エラー] ドライブ文字が入力されていません。
  pause
  exit /b 1
)
if /I "%DRIVE%"=="C" (
  echo [安全停止] Cドライブへの書き込みは誤操作防止のため禁止されています。
  pause
  exit /b 1
)
set "TARGET=%DRIVE%:\"
if not exist "%TARGET%" (
  echo [エラー] ドライブ %TARGET% が見つかりません。
  pause
  exit /b 1
)

set "SRC=%~dp0"
if exist "%SRC%pideck\server.py" (
  set "APP_SRC=%SRC%pideck\"
) else (
  set "APP_SRC=%SRC%"
)

echo.
echo [1/3] 配布ファイルを確認中...
if not exist "%APP_SRC%readiness.py" (
  echo [エラー] readiness.py が不足しています。配布 ZIP の再取得先 https://github.com/Naya-Kami/Pi-Deck
  pause
  exit /b 1
)
where python >nul 2>&1
if %errorlevel%==0 (
  python "%APP_SRC%readiness.py" --files --check-copy-space "%TARGET%."
  if errorlevel 1 (
    echo [エラー] 上に表示されたファイルまたは空き容量を確認してください。
    pause
    exit /b 1
  )
) else (
  echo Python が見つかりません。配布ファイルの整合性は Pi の起動後に確認します。
  powershell -NoProfile -Command ^
    "$ErrorActionPreference='Stop'; $required=0L;" ^
    "foreach ($file in (Get-ChildItem -LiteralPath $env:APP_SRC -File -Recurse -Force)) {" ^
    "  $relative=$file.FullName.Substring($env:APP_SRC.Length);" ^
    "  $dest=Join-Path ($env:TARGET+'pideck') $relative;" ^
    "  $old=Get-Item -LiteralPath $dest -ErrorAction SilentlyContinue;" ^
    "  $required += [Math]::Max(0L,$file.Length-$old.Length)" ^
    "}; if ($required -gt ([IO.DriveInfo]::new($env:TARGET)).AvailableFreeSpace) { exit 1 }"
  if errorlevel 1 (
    echo [エラー] 空き容量を確認してください。ZIP を USB メモリか scp で Pi に渡せます。
    pause
    exit /b 1
  )
)

echo [2/3] PiDeck 本体を %TARGET%pideck へコピー中...
if not exist "%TARGET%pideck" mkdir "%TARGET%pideck"
xcopy "%APP_SRC%*" "%TARGET%pideck\" /E /I /Y /Q >nul
if errorlevel 1 (
  echo [エラー] PiDeck のコピーに失敗しました。
  pause
  exit /b 1
)
if exist "%TARGET%user-data" (
  echo 既存の user-data を使います。Pi を起動して SSH で接続し、次のコマンドを実行してください。
  echo sudo bash /boot/firmware/pideck/sd_card_boot/pideck-firstboot.sh
  pause
  exit /b 0
)

set "TSKEY="
set "UIPASS="
set /p TSKEY="Tailscale Auth Key (例 tskey-auth-... / 空欄でEnter可): "
set /p UIPASS="ブラウザログイン用パスワード (15文字以上 / 空欄なら後から設定): "

if defined UIPASS (
  powershell -NoProfile -Command "if (([Text.Encoding]::UTF32.GetByteCount($env:UIPASS) / 4) -lt 15) { exit 1 }"
  if errorlevel 1 (
    echo パスワードは15文字以上にしてください。
    exit /b 1
  )
)
echo [3/3] 初回起動自動セットアップ設定 (user-data / meta-data) を配置中...
if not exist "%TARGET%meta-data" copy "%APP_SRC%sd_card_boot\meta-data" "%TARGET%meta-data" >nul
powershell -NoProfile -Command "$sq = [string][char]39; $dq = [string][char]34; $q = { param($v) $sq + ([string]$v).Replace($sq, ($sq + '\' + $sq + $sq)) + $sq }; $lines = @('#cloud-config', 'hostname: pideck', 'manage_etc_hosts: true', 'runcmd:', '  - |', '    set -eu', ('    export PIDECK_PORT=8090'), ('    export PIDECK_PREINSTALL_APPS=' + $dq + 'tailscale,nginx,uptime-kuma' + $dq), ('    export TS_HOSTNAME=' + $dq + 'pideck' + $dq), ('    export TS_AUTHKEY=' + (& $q $env:TSKEY)), ('    export PIDECK_PASSWORD=' + (& $q $env:UIPASS)), '    for candidate in /boot/firmware/pideck /boot/pideck /boot/efi/pideck; do', ('      if [ -f ' + $dq + '${candidate}/sd_card_boot/pideck-firstboot.sh' + $dq + ' ]; then'), ('        bash ' + $dq + '${candidate}/sd_card_boot/pideck-firstboot.sh' + $dq + ' ' + $dq + '${candidate}' + $dq), '        exit 0', '      fi', '    done', ('    echo ' + $sq + 'PiDeck の配布ファイルが見つかりません。 https://github.com/Naya-Kami/Pi-Deck' + $sq + ' >&2'), '    exit 1'); $out = Join-Path $env:TARGET 'user-data'; [System.IO.File]::WriteAllText($out, (($lines -join [char]10) + [char]10), (New-Object System.Text.UTF8Encoding($false)))"
if errorlevel 1 (
  echo [エラー] user-data の作成に失敗しました。
  pause
  exit /b 1
)

echo.
echo ============================================================
echo   完了しました！SDカードをRaspberry Piへ挿して電源ON後、
echo   インストール後に https://pideck.local:8090 を開いてください。
echo ============================================================
echo.
pause
