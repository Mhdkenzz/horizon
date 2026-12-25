import os,subprocess
P="dev.horizon.voice";os.makedirs("out",exist_ok=True)
def adb(*a):r=subprocess.run(["adb",*a],capture_output=True,timeout=300);return (r.stdout+r.stderr).decode(errors="replace")
print(adb("install","-r","-g","apks/new-debug.apk"),adb("install","-r","apks/test.apk"));adb("logcat","-c")
r=adb("shell","ping -c1 -W2 slack.com")+adb("shell",f"am instrument -w -e class {P}.NetReuseTest {P}.test/android.test.InstrumentationTestRunner")[:1500]+adb("logcat","-d","-s","NetReuse")
print(r);open("out/report.md","w").write(r)
