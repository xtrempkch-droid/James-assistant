Modelo KWS pt-BR — FLA-Dataset
================================

Treinado no Kaggle via icefall/zipformer (15 épocas, loss final 0.044).
Palavras detectáveis: direita, esquerda, frente, pare.

Arquivos:
  encoder-*.onnx  decoder-*.onnx  joiner-*.onnx  (fp32)
  encoder-*.int8.onnx  decoder-*.int8.onnx  joiner-*.int8.onnx  (int8, menores)
  tokens.txt   vocabulário BPE (40 tokens, <blk> = id 0)
  bpe.model    SentencePiece (para futuras exportações)
  keywords.txt 4 palavras prontas para sherpa-onnx KWS

Como usar no projeto James:
  1. Copie os .onnx (prefira os .int8.) + tokens.txt para /models/wakeword/
  2. Copie keywords.txt para /models/wakeword/
  3. Edite /config/wake_word.yaml:
       word: "direita"   (ou esquerda/frente/pare)
       sensitivity: 0.25 (ajuste conforme falso positivo)
  4. james-wake-word --check-only
  5. james-wake-word --input-wav seu_audio.wav

Nota: este é um modelo de 4 palavras específicas (FLA-Dataset).
Para o projeto James com palavra-gatilho "James", será necessário
treinar um modelo com gravações próprias (ver tutorial).
