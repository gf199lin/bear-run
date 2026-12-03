# -*- coding: utf-8 -*-
"""把 v-1117 稳定版目录打包成单文件自解压 .cmd。

用法：
    python tools/make_v1117_bundle.py \
        --src backup/v-1117-verified-20261203 \
        --out outputs/v1117原版-双击运行.cmd

生成的 .cmd 双击后：
  1. 把内置 zip 解压到 %LOCALAPPDATA%\\BearRun-v1117-verified
  2. 写 .ready 标记，第二次双击跳过解压
  3. 运行 python tools\\dual_radar_manager.py

注意：源目录只读，脚本不修改它。
"""
import os, io, sys, zipfile, base64, hashlib, argparse

EXCLUDE_DIRS = {"__pycache__", ".git"}


def collect(src):
    out = []
    for base, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for n in names:
            p = os.path.join(base, n)
            out.append((p, os.path.relpath(p, src).replace("\\", "/")))
    return out


HEAD = r'''@echo off
setlocal
title BearRun v1117-verified (self-contained)
set "DST=%LOCALAPPDATA%\BearRun-v1117-verified"
set "SELF=%TEMP%\br1117_self.dat"
set "ZIP=%TEMP%\br1117_payload.zip"

if exist "%DST%\.ready" goto RUN

echo [1/3] Unpacking BearRun v1117-verified ...
if exist "%DST%" rd /s /q "%DST%"
mkdir "%DST%" 2>nul
copy /y "%~f0" "%SELF%" >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=[IO.File]::ReadAllText($env:TEMP+'\br1117_self.dat',[Text.Encoding]::ASCII);$m='@@B'+'64DATA@@';$i=$s.IndexOf($m)+11;if($i -lt 11){exit 9};[IO.File]::WriteAllBytes($env:TEMP+'\br1117_payload.zip',[Convert]::FromBase64String($s.Substring($i).Trim()))"
if errorlevel 1 ( echo [ERROR] decode failed & pause & exit /b 1 )

echo [2/3] Extracting ...
python -c "import sys,zipfile;zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "%ZIP%" "%DST%"
if errorlevel 1 ( echo [ERROR] unzip failed & pause & exit /b 1 )
del "%ZIP%" 2>nul
del "%SELF%" 2>nul
> "%DST%\.ready" echo ok

:RUN
cd /d "%DST%"
if not exist "tools\dual_radar_manager.py" ( echo [ERROR] payload missing & pause & exit /b 1 )
echo [3/3] Starting dual radar manager ...
echo.
python tools\dual_radar_manager.py
if errorlevel 1 pause
exit /b 0
@@B64DATA@@
'''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="v-1117 稳定版目录（只读）")
    ap.add_argument("--out", required=True, help="输出 .cmd 路径")
    ap.add_argument("--zip-tmp", default=None, help="中间 zip 路径（默认放到输出目录下的 _work）")
    args = ap.parse_args()

    src = os.path.abspath(args.src)
    out = os.path.abspath(args.out)
    if not os.path.isdir(src):
        sys.exit("源目录不存在: %s" % src)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    zip_tmp = args.zip_tmp or os.path.join(os.path.dirname(out), "_work", "v1117_payload.zip")
    os.makedirs(os.path.dirname(zip_tmp), exist_ok=True)

    files = collect(src)
    print("打包文件数:", len(files))
    with zipfile.ZipFile(zip_tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p, rel in files:
            zf.write(p, rel)
    size = os.path.getsize(zip_tmp)
    print("zip: %.1f MB" % (size / 1024 / 1024))

    with open(zip_tmp, "rb") as f:
        b64 = base64.b64encode(f.read())
    print("base64: %.1f MB" % (len(b64) / 1024 / 1024))

    with open(out, "wb") as f:
        f.write(HEAD.encode("ascii"))
        for i in range(0, len(b64), 1 << 20):
            f.write(b64[i:i + (1 << 20)])
        f.write(b"\r\n")

    h = hashlib.sha256()
    with open(out, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    print("输出: %s (%.1f MB)" % (out, os.path.getsize(out) / 1024 / 1024))
    print("SHA256: %s" % h.hexdigest().upper())
    os.remove(zip_tmp)


if __name__ == "__main__":
    main()
