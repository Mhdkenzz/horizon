# Runs Arc's device tests with made-up keys and faked services.
A=android/app/build/outputs/apk
adb install -g $A/debug/app-debug.apk && adb install $A/androidTest/debug/app-debug-androidTest.apk || exit 1
R=$(adb shell pm list instrumentation | tr -d '\r' | sed -n 's/^instrumentation:\([^ ]*\).*/\1/p' | grep dev.horizon | head -1)
bad=0
for c in ArcPlannerTest ArcChatFlowTest ArcChannelsTest ChatMemoryStoreTest MainActivityUiTest DesktopResultTest; do
  timeout 300 adb shell am instrument -w -e class dev.horizon.voice.$c "$R" > /tmp/$c.txt 2>&1
  cat /tmp/$c.txt
  if grep -q '^OK (' /tmp/$c.txt; then echo "::notice::$c $(grep '^OK (' /tmp/$c.txt | tr -d '\r')"
  else bad=1; echo "::error::$c $(tr -d '\r' < /tmp/$c.txt | grep -v '^$' | head -25 | cut -c1-300 | sed 's/$/%0A/' | tr -d '\n')"; fi
done
exit $bad
