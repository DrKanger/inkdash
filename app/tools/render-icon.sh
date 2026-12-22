#!/bin/bash
# 从 icon.svg 重生成五档 mipmap 图标（依赖本机 Chrome headless）
cd "$(dirname "$0")"
CH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
for n s in mdpi 48 hdpi 72 xhdpi 96 xxhdpi 144 xxxhdpi 192; do
    printf '<!doctype html><body style="margin:0;background:#fff"><img src="file://%s/icon.svg" style="width:%spx;height:%spx;display:block">' \
        "$PWD" "$s" "$s" > /tmp/inkdash-icon-wrap.html
    "$CH" --headless --disable-gpu --hide-scrollbars --window-size=$s,$s \
        --virtual-time-budget=1500 --screenshot=/tmp/inkdash-icon-$n.png \
        "file:///tmp/inkdash-icon-wrap.html" 2>/dev/null
    cp /tmp/inkdash-icon-$n.png ../res/mipmap-$n/ic_launcher.png
done
echo "icons rendered"