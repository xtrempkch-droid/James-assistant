# Audio subsystem

audio:
  sample_rate: 16000
  channels: 1
  tts:
    model_path: "models/tts/kokoro-v1.0.onnx"
    voices_path: "models/tts/voices-v1.0.bin"
    voice: "af_heart"
    language: "en-us"
    speed: 1.0

# Add under assistant.wake_word (already present):
#   frame_samples: 1280                 # 80 ms at 16 kHz, s16 mono
#   cooldown_seconds: 2.0
