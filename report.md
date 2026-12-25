| |old|new debug|new release|new release compiled|
|---|---|---|---|---|
|start ms|2450.0|2235.0|1568.0|1550.0|
|cpu ms in first 1.5 s|4220.0|4165.0|1880.0|1860.0|
|memory MB|54.5|55.0|35.75|36.85|
|java heap MB|11.9|11.9|4.4|4.3|
|scroll cpu ms|3055.0|3000.0|3050.0|3030.0|
|scroll frames|98.5|90.5|114.0|112.0|
|scroll p50|95.0|99.0|93.0|97.0|
|scroll p90|137.5|150.0|121.0|131.0|
|scroll p99|300.0|300.0|250.0|275.0|
|4 messages cpu ms|7925.0|8210.0|7400.0|7200.0|
|wake word running|1.0|1.0|1.0|1.0|
|wake word background cpu % of a core|31.5|5.0|4.55|4.8|
|main thread wakeups in 20 s|12.5|0.0|0.0|0.0|

```

dev.horizon.voice.NetReuseTest:
Error in testReuse:
java.net.UnknownHostException: Unable to resolve host "slack.com": No address associated with hostname
	at java.net.Inet6AddressImpl.lookupHostByName(Inet6AddressImpl.java:156)
	at java.net.Inet6AddressImpl.lookupAllHostAddr(Inet6AddressImpl.java:103)
	at java.net.InetAddress.getAllByName(InetAddress.java:1152)
	at com.android.okhttp.Dns$1.lookup(Dns.java:41)
	at com.android.okhttp.internal.http.RouteSelector.resetNextInetSocketAddress(RouteSelector.java:178)
	at com.android.okhttp.internal.http.RouteSelector.nextProxy(RouteSelector.java:144)
	at com.android.okhttp.internal.http.RouteSelector.next(RouteSelector.java:86)
	at com.android.okhttp.internal.http.StreamAllocation.findConnection(StreamAllocation.java:176)
	at com.android.okhttp.internal.http.StreamAllocation.findHealthyConnection(StreamAllocation.java:128)
	at com.android.okhttp.internal.http.StreamAllocation.newStream(StreamAllocation.java:97)
	at com.android.okhttp.internal.http.HttpEngine.connect(HttpEngine.java:289)
	at com.android.okhttp.internal.http.HttpEngine.sendRequest(HttpEngine.java:232)
	at com.android.okhttp.internal.huc.HttpURLConnectionImpl.execute(HttpURLConnectionImpl.java:465)
	at com.android.okhttp.internal.huc.HttpURLConnectionImpl.getResponse(HttpURLConnectionImpl.java:411)
	at com.android.okhttp.internal.huc.HttpURLConnectionImpl.getResponseCode(HttpURLConnectionImpl.java:542)
	at com.android.okhttp.internal.huc.DelegatingHttpsURLConnection.getResponseCode(DelegatingHttpsURLConnection.java:106)
	at com.android.okhttp.internal.huc.HttpsURLConnectionImpl.getResponseCode(HttpsURLConnectionImpl.java:30)
	at dev.horizon.voice.NetReuseTest.testReuse(NetReuseTest.java:19)
	at android.test.InstrumentationTestCase.runMethod(InstrumentationTestCase.java:220)
	at android.test.InstrumentationTestCase.runTest(InstrumentationTestCase.java:205)
	at android.test.AndroidTestRunner.runTest(AndroidTestRunner.java:195)
	at android.test.AndroidTestRunner.runTest(AndroidTestRunner.java:181)
	at android.test.InstrumentationTestRunner.onStart(InstrumentationTestRunner.java:563)
	at android.app.Instrumentation$InstrumentationThread.run(Instrumentation.java:2594)
Caused by: android.system.GaiException: android_getaddrinfo failed: EAI_NODATA (No address associated with hostname)
	at libcore.io.Linux.android_getaddrinfo(Native Method)
	at libcore.io.ForwardingOs.android_getaddrinfo(ForwardingOs.java:133)
	at libcore.io.BlockGuardOs.android_getaddrinfo(BlockGuardOs.java:222)
	at libcore.io.ForwardingOs.android_getaddrinfo(ForwardingOs.java:133)
	at java.net.Inet6AddressImpl.lookupHostByName(Inet6AddressImpl.java:135)
	... 29 more

Test results for InstrumentationTestRunner=.E
Time: 0.048

FAILURES!!!
Tests run: 1,  Failures: 0,  Errors: 1



```
{'old': {'start ms': [3377, 2762, 3340, 2942, 2324, 2495, 3034, 2252, 2405, 2301, 2820, 2668, 2212, 2290, 2380, 2339], 'cpu ms in first 1.5 s': [3660, 4000, 4550, 4350, 4230, 4110, 4610, 4040, 4340, 4210, 4410, 4070, 4170, 3940, 4280, 4400], 'memory MB': [54.6, 54.4], 'java heap MB': [11.9, 11.9], 'scroll cpu ms': [3240, 2870], 'scroll frames': [99, 98], 'scroll p50': [97, 93], 'scroll p90': [150, 125], 'scroll p99': [300, 300], '4 messages cpu ms': [8090, 7760], 'wake word running': [True, True], 'wake word background cpu % of a core': [31.1, 31.9], 'main thread wakeups in 20 s': [12, 13]}, 'new debug': {'start ms': [2312, 2016, 2283, 2472, 2216, 2285, 2533, 2326, 2506, 2079, 2077, 2144, 2254, 2160, 1794, 1859], 'cpu ms in first 1.5 s': [4430, 4200, 4170, 4160, 4050, 4250, 4330, 4130, 4460, 4240, 4070, 4080, 4160, 4230, 3900, 3940], 'memory MB': [54.5, 55.5], 'java heap MB': [11.9, 11.9], 'scroll cpu ms': [3010, 2990], 'scroll frames': [89, 92], 'scroll p50': [101, 97], 'scroll p90': [150, 150], 'scroll p99': [300, 300], '4 messages cpu ms': [8030, 8390], 'wake word running': [True, True], 'wake word background cpu % of a core': [5.0, 5.0], 'main thread wakeups in 20 s': [0, 0]}, 'new release': {'start ms': [1620, 1597, 1713, 1502, 1743, 1679, 1759, 1549, 1720, 1539, 1545, 1508, 1497, 1500, 1531, 1587], 'cpu ms in first 1.5 s': [1740, 1840, 1930, 1620, 1940, 1920, 2000, 1980, 1870, 1740, 1920, 1840, 1800, 1910, 1850, 1890], 'memory MB': [34.9, 36.6], 'java heap MB': [4.4, 4.4], 'scroll cpu ms': [3250, 2850], 'scroll frames': [114, 114], 'scroll p50': [97, 89], 'scroll p90': [125, 117], 'scroll p99': [250, 250], '4 messages cpu ms': [7350, 7450], 'wake word running': [True, True], 'wake word background cpu % of a core': [4.6, 4.5], 'main thread wakeups in 20 s': [0, 0]}, 'new release compiled': {'start ms': [1837, 1578, 1498, 1375, 1525, 1571, 1632, 1560, 1535, 1540, 1710, 1734, 1528, 1621, 1497, 1480], 'cpu ms in first 1.5 s': [1980, 1790, 1760, 1750, 1900, 1860, 1870, 1810, 1700, 1740, 1950, 1960, 1860, 1890, 1710, 1870], 'memory MB': [36.2, 37.5], 'java heap MB': [4.3, 4.3], 'scroll cpu ms': [2910, 3150], 'scroll frames': [108, 116], 'scroll p50': [97, 97], 'scroll p90': [129, 133], 'scroll p99': [300, 250], '4 messages cpu ms': [6990, 7410], 'wake word running': [True, True], 'wake word background cpu % of a core': [4.8, 4.8], 'main thread wakeups in 20 s': [0, 0]}}
commit 4b8801ca482e104d2e7af9246316f35b26f6638c
