#!/usr/bin/env python3
"""Build the macOS launcher app (VisionProxy Launcher.app) for the panel.

Run inside the tool directory: python3 build_launcher.py
Generates the icon, Info.plist, and the launch script. Re-runnable.
"""
import subprocess
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = ROOT / 'VisionProxy Launcher.app'
CONTENTS = APP / 'Contents'
ABS_TOOL = str(ROOT)  # baked into the launch script as a fallback path


PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>VisionProxy Launcher</string>
    <key>CFBundleDisplayName</key><string>VisionProxy启动器</string>
    <key>CFBundleIdentifier</key><string>local.claude-vision-proxy.launcher</string>
    <key>CFBundleVersion</key><string>1.0</string>
    <key>CFBundleShortVersionString</key><string>1.0</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleExecutable</key><string>launch</string>
    <key>CFBundleIconFile</key><string>AppIcon</string>
    <key>LSMinimumSystemVersion</key><string>11.0</string>
    <key>LSUIElement</key><true/>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
'''


LAUNCH = '''#!/bin/bash
# Launcher for the claude-vision-proxy panel. Starts the proxy, starts the
# panel server, then opens the panel page. Safe to run repeatedly.
set -u
TITLE="VisionProxy启动器"
PANEL_URL="http://127.0.0.1:15723/"
STATE="$HOME/.claude-vision-proxy"
LOG="$STATE/launcher.log"
mkdir -p "$STATE" && chmod 700 "$STATE"
exec >>"$LOG" 2>&1
echo "---- $(date '+%F %T') launcher ----"

notify() {
    osascript -e "display notification \"$2\" with title \"$TITLE\"" >/dev/null 2>&1 || true
}

# Locate the tool directory: relative first (app kept inside the tool dir),
# then the absolute path baked at build time (app moved elsewhere).
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
ABS_TOOL="%abs_tool%"
TOOL=""
for d in "$SELF_DIR/../.." "$ABS_TOOL"; do
    if [ -f "$d/manage.py" ] && [ -f "$d/panel.py" ]; then
        TOOL="$(cd "$d" && pwd)"
        break
    fi
done
if [ -z "$TOOL" ]; then
    echo "tool dir not found (tried: $SELF_DIR/../.. , $ABS_TOOL)"
    notify "启动失败" "未找到工具目录，请把 app 放回 tools/claude-vision-proxy"
    exit 1
fi

# GUI apps launched from Finder/Dock get a minimal PATH; probe absolute paths.
PY=""
for c in /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 \\
         /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.10 \\
         /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3.10; do
    [ -x "$c" ] && PY="$c" && break
done
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "no python >= 3.10 found (got: ${PY:-none})"
    notify "启动失败" "未找到 Python 3.10+，请安装 Homebrew Python"
    exit 1
fi

port_open() {
    "$PY" - "$1" <<'EOF'
import socket, sys
s = socket.socket()
s.settimeout(1)
sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0 else 1)
EOF
}

# 1. Proxy (idempotent; prints "Proxy already running." when up).
if ! OUT="$(cd "$TOOL" && "$PY" manage.py start 2>&1)"; then
    echo "proxy start failed: $OUT"
    notify "代理启动失败" "$OUT（日志：$STATE/proxy.log）"
    exit 1
fi
echo "proxy: $OUT"

# 2. Panel server (background, only if not already listening).
if port_open 15723; then
    echo "panel: already running"
else
    nohup "$PY" "$TOOL/panel.py" --no-browser >>"$STATE/panel.log" 2>&1 &
    for _ in $(seq 1 50); do
        port_open 15723 && break
        sleep 0.1
    done
    if port_open 15723; then
        echo "panel: started"
    else
        echo "panel did not come up; see $STATE/panel.log"
        notify "面板启动失败" "详见 $STATE/panel.log"
        exit 1
    fi
fi

# 3. Open the panel page.
open "$PANEL_URL"

# 4. Tell the user whether Claude Code still points at the proxy.
BASE="$("$PY" - <<'EOF'
import json
try:
    print(json.load(open('$HOME/.claude/settings.json')).get('env', {}).get('ANTHROPIC_BASE_URL', ''))
except Exception:
    print('')
EOF
)"
if [ "$BASE" = "http://127.0.0.1:15722" ]; then
    notify "已启动" "面板已打开，Claude Code 正经代理转发图片"
else
    notify "已启动（需应用配置）" "面板已打开；若需图片转写，请在面板中点「应用并重启代理」"
fi
'''


def make_icon_png(path, size=1024):
    from PIL import Image, ImageDraw

    img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Diagonal gradient background, rounded square.
    c1, c2 = (30, 58, 138), (124, 58, 237)  # blue-900 -> violet-600
    grad = Image.new('RGBA', (size, size))
    gd = ImageDraw.Draw(grad)
    for y in range(size):
        t = y / size
        gd.line([(0, y), (size, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(c1, c2)))
    mask = Image.new('L', (size, size), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.185), fill=255)
    img.paste(grad, (0, 0), mask)

    # White rounded "photo frame" with mountain + sun (vision).
    m = int(size * 0.14)
    fw = size - 2 * m
    fh = int(fw * 0.78)
    fx, fy = m, m + int(size * 0.02)
    d.rounded_rectangle([fx, fy, fx + fw, fy + fh], radius=int(size * 0.055),
                        fill=(255, 255, 255, 235))
    # sun
    sr = int(size * 0.055)
    sx, sy = fx + int(fw * 0.70), fy + int(fh * 0.30)
    d.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(250, 204, 21, 255))
    # mountains
    d.polygon([(fx + int(fw * 0.08), fy + fh * 0.92),
               (fx + int(fw * 0.38), fy + fh * 0.38),
               (fx + int(fw * 0.60), fy + fh * 0.92)], fill=(67, 56, 202, 255))
    d.polygon([(fx + int(fw * 0.45), fy + fh * 0.92),
               (fx + int(fw * 0.72), fy + fh * 0.52),
               (fx + int(fw * 0.94), fy + fh * 0.92)], fill=(109, 40, 217, 255))

    # Yellow lightning bolt, bottom-right (flash).
    b = []
    cx, cy = size * 0.70, size * 0.58
    w, h = size * 0.26, size * 0.34
    b = [(cx + w * 0.55, cy), (cx + w * 0.10, cy + h * 0.52),
         (cx + w * 0.42, cy + h * 0.52), (cx + w * 0.30, cy + h),
         (cx + w * 0.88, cy + h * 0.42), (cx + w * 0.52, cy + h * 0.42)]
    bolt = [(int(x), int(y)) for x, y in b]
    # outline + drop shadow-ish offset
    d.polygon([(x + int(size * 0.008), y + int(size * 0.012)) for x, y in bolt],
              fill=(0, 0, 0, 90))
    d.polygon(bolt, fill=(250, 204, 21, 255), outline=(180, 83, 9, 255), width=int(size * 0.012))

    img.save(path)


def build_icns():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        png = td / 'src.png'
        make_icon_png(png)
        iconset = td / 'AppIcon.iconset'
        iconset.mkdir()
        for px in (16, 32, 64, 128, 256, 512):
            subprocess.run(['sips', '-z', str(px), str(px), str(png),
                            '--out', str(iconset / f'icon_{px}x{px}.png')], check=True)
        for px in (128, 256, 512):
            subprocess.run(['sips', '-z', str(px * 2), str(px * 2), str(png),
                            '--out', str(iconset / f'icon_{px}x{px}@2x.png')], check=True)
        (CONTENTS / 'Resources').mkdir(parents=True, exist_ok=True)
        subprocess.run(['iconutil', '-c', 'icns', str(iconset),
                        '-o', str(CONTENTS / 'Resources' / 'AppIcon.icns')], check=True)


def main():
    if APP.exists():
        shutil.rmtree(APP)
    (CONTENTS / 'MacOS').mkdir(parents=True)
    (CONTENTS / 'Resources').mkdir(parents=True)
    (CONTENTS / 'Info.plist').write_text(PLIST)
    launch = CONTENTS / 'MacOS' / 'launch'
    launch.write_text(LAUNCH.replace('%abs_tool%', ABS_TOOL))
    launch.chmod(0o755)
    build_icns()
    print('Built: ' + str(APP))


if __name__ == '__main__':
    sys.exit(main())
