#!/bin/sh
# Build the no-network, one-button app for test_studio_device_live.py with Debian/Ubuntu tools.
# Dependencies: aapt, android-framework-res, libsmali-java, apksigner, a JDK.
set -eu
out=$(realpath -m "${1:?output apk path required}")
[ ! -e "$out" ] || { echo 'output already exists' >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
cat > AndroidManifest.xml <<'XML'
<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="org.qdtoday.studiofixture">
  <uses-sdk android:minSdkVersion="21" android:targetSdkVersion="24"/>
  <application android:debuggable="true" android:label="QD Device Test" android:theme="@android:style/Theme.Material.Light.NoActionBar">
    <activity android:name=".Main" android:exported="true"><intent-filter><action android:name="android.intent.action.MAIN"/><category android:name="android.intent.category.LAUNCHER"/></intent-filter></activity>
  </application>
</manifest>
XML
cat > Main.smali <<'SMALI'
.class public Lorg/qdtoday/studiofixture/Main;
.super Landroid/app/Activity;
.implements Landroid/view/View$OnClickListener;
.method public constructor <init>()V
 .locals 0
 invoke-direct {p0}, Landroid/app/Activity;-><init>()V
 return-void
.end method
.method protected onCreate(Landroid/os/Bundle;)V
 .locals 2
 invoke-super {p0,p1}, Landroid/app/Activity;->onCreate(Landroid/os/Bundle;)V
 new-instance v0, Landroid/widget/Button;
 invoke-direct {v0,p0}, Landroid/widget/Button;-><init>(Landroid/content/Context;)V
 const-string v1, "RUN CHECKIN"
 invoke-virtual {v0,v1}, Landroid/widget/Button;->setText(Ljava/lang/CharSequence;)V
 invoke-virtual {v0,p0}, Landroid/widget/Button;->setOnClickListener(Landroid/view/View$OnClickListener;)V
 invoke-virtual {p0,v0}, Landroid/app/Activity;->setContentView(Landroid/view/View;)V
 return-void
.end method
.method public onClick(Landroid/view/View;)V
 .locals 1
 check-cast p1, Landroid/widget/Button;
 const-string v0, "CHECKED IN"
 invoke-virtual {p1,v0}, Landroid/widget/Button;->setText(Ljava/lang/CharSequence;)V
 return-void
.end method
SMALI
smali assemble Main.smali -o classes.dex
aapt package -f -M AndroidManifest.xml -I "${ANDROID_FRAMEWORK_RES:-/usr/share/android-framework-res/framework-res.apk}" -F unsigned.apk
aapt add unsigned.apk classes.dex
# Cross the old 64 MiB application and 100 MiB server limits using a stored, non-executable asset.
python3 - <<'PY'
import zipfile
with zipfile.ZipFile('unsigned.apk', 'a', compression=zipfile.ZIP_STORED) as archive, archive.open('assets/size-test.dat', 'w') as asset:
    block = bytes(1024 * 1024)
    for _ in range(101):
        asset.write(block)
PY
FIXTURE_PASS=$(python3 -c 'import os; print(os.urandom(20).hex())')
export FIXTURE_PASS
keytool -genkeypair -keystore fixture.p12 -alias fixture -dname 'CN=QD isolated test' -keyalg RSA -validity 1 -storepass:env FIXTURE_PASS -keypass:env FIXTURE_PASS
apksigner sign --ks fixture.p12 --ks-pass env:FIXTURE_PASS --out "$out" unsigned.apk
apksigner verify "$out"
sha256sum "$out"
