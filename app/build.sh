#!/bin/bash
set -e
cd "$(dirname "$0")"
# JDK 24 的 javac 会生成空 synthetic $1 类，触发 build-tools 34 d8 的 NPE，固定用 JDK 17
export JAVA_HOME=$HOME/Library/Java/JavaVirtualMachines/ms-17.0.16/Contents/Home
export PATH="$JAVA_HOME/bin:$PATH"
SDK=$HOME/dev/android-sdk
BT=$SDK/build-tools/34.0.0
AJAR=$SDK/platforms/android-34/android.jar
VERSION=${1:-1.0}
OUT=inkdash-v$VERSION.apk

rm -rf build/gen build/res-flat build/classes build/dex build/base.apk build/inkdash-aligned.apk
mkdir -p build/gen build/res-flat build/classes build/dex

$BT/aapt2 compile --dir res -o build/res-flat/res.zip
$BT/aapt2 link -o build/base.apk -I "$AJAR" --manifest AndroidManifest.xml \
    --java build/gen --auto-add-overlay build/res-flat/res.zip
javac --release 11 -classpath "$AJAR" -encoding UTF-8 -d build/classes \
    $(find src build/gen -name '*.java')
$BT/d8 --release --min-api 24 --lib "$AJAR" --output build/dex \
    $(find build/classes -name '*.class')
(cd build/dex && zip -q ../base.apk classes.dex)

if [ ! -f build/inkdash.jks ]; then
    keytool -genkeypair -keystore build/inkdash.jks -alias inkdash -keyalg RSA \
        -keysize 2048 -validity 10000 -storepass inkdash123 -keypass inkdash123 \
        -dname "CN=InkDash, OU=Personal, O=Kang, L=Hangzhou, C=CN" >/dev/null 2>&1
fi

$BT/zipalign -f 4 build/base.apk build/inkdash-aligned.apk
$BT/apksigner sign --ks build/inkdash.jks --ks-pass pass:inkdash123 \
    --key-pass pass:inkdash123 --out "$OUT" build/inkdash-aligned.apk 2>/dev/null
$BT/apksigner verify "$OUT" 2>/dev/null && echo "BUILD OK: $OUT"
ls -lh "$OUT"
