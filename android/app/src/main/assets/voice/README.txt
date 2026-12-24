Arc's speaking voice: Pocket TTS by Kyutai (english_2026-04), CC-BY-4.0
Model: https://huggingface.co/kyutai/pocket-tts
ONNX export: https://huggingface.co/OpenVoiceOS-Model-Exports/pockettts-en-kyutai-2026_04-unicode

voice.bin is the model's reading of one recording: speaker p279, sentence 143, from the CSTR VCTK Corpus
(University of Edinburgh, CC-BY-4.0), first microphone, trimmed and set to an even level.
vocabulary.txt lists the pieces and scores of the model's tokenizer.
Both models were changed so that each step returns only its new attention rows. The build downloads the weights and
applies that change (android/voice/).
