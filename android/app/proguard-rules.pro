# Only unused library code is removed. Arc's own code keeps its names, so crash reports and on-device tests still read it.
-dontobfuscate
-keep class dev.horizon.voice.** { *; }

# The native halves of these look up Java classes, fields and methods by name.
-keep class ai.onnxruntime.** { *; }
-keep class com.k2fsa.sherpa.onnx.** { *; }

# Optional parts of ONNX Runtime that Arc doesn't include.
-dontwarn com.microsoft.applications.events.**
