# Imagens de instalação — James-assistant

Este arquivo é o **texto da release**. O workflow `.github/workflows/build-image.yml`
usa exatamente este conteúdo (`body_path: RELEASE.md`), então ele serve para dois
casos:

- **Automático:** ao empurrar uma tag `v*`, as duas imagens são construídas e
  anexadas à release com este texto.
- **Manual:** se você publicar a release à mão (`gh release create`), copie o
  corpo daqui. Os dois caminhos nunca divergem porque a fonte é uma só.

---

## Duas imagens, dois propósitos

| Imagem | Base | libc | Voz (Kokoro) | Palavra-gatilho | Tamanho |
|---|---|---|---|---|---|
| `james-assistant-ubuntu-*.img` | Ubuntu 24.04 | glibc | **sim** | sim | ~850 MB |
| `james-assistant-alpine-*.img` | Alpine 3.20 | musl | **não** | sim | ~600 MB |

Ambas são **100% offline depois do boot**: nenhum pacote é baixado na
instalação, e o assistente não acessa a internet a menos que você ligue as
consultas externas opcionais (desligadas por padrão).

### Qual escolher

- **Quer a voz funcionando?** Use **Ubuntu**. O motor da voz (`onnxruntime`) só é
  publicado compilado para glibc; em Alpine/musl não há como carregá-lo. É a
  imagem completa.
- **Quer o menor sistema possível, sem voz?** Use **Alpine**. O Hub, o painel, a
  memória, o `llama-server` e o detector de palavra-gatilho funcionam — só não
  fala. Responde por texto (`james-chat`), painel web e API.

Os binários externos no Alpine **são builds musl nossos**, verificados com
inferência real. Não dependem de `gcompat`.

Na imagem Ubuntu os binários de `packages/` são **trocados no build** pelos
builds oficiais glibc da mesma versão (`llama.cpp b13539` e
`sherpa-onnx v2.0.3`, com `sha256` fixo no `scripts/build-image.sh`), porque os
musl não carregam em glibc. A imagem também leva `python3-pip` e o pacote
Python `kokoro-onnx` já instalado: a voz só precisa receber os modelos
`.onnx`/`.bin` pelo painel, sem internet.

## Passo a passo

Cada sistema tem seu próprio tutorial. Siga o do arquivo que você baixou:

- **Ubuntu** → [tutorial-ubuntu.md](https://github.com/xtrempkch-droid/James-assistant/blob/main/tutorial-ubuntu.md)
- **Alpine** → [tutorial-alpine.md](https://github.com/xtrempkch-droid/James-assistant/blob/main/tutorial-alpine.md)

Os dois tutoriais cobrem: gravar o pendrive, abrir em máquina virtual, primeiro
boot, login, colocar o modelo `.gguf`, conversar por texto, abrir o painel,
instalar componentes e resolver os problemas mais comuns.

A palavra-gatilho tem um terceiro tutorial, mais detalhado, porque é a parte que
falha em silêncio (o serviço fica `started` mesmo sem ouvir nada):
[tutorial-palavra-gatilho.md](https://github.com/xtrempkch-droid/James-assistant/blob/main/tutorial-palavra-gatilho.md)

## Gravação

**Atenção:** o comando abaixo apaga o pendrive inteiro. Confira o `/dev/sdX` com
`lsblk` antes.

```bash
# Ubuntu (ISO híbrida: serve para pendrive E para abrir em VM)
sudo dd if=james-assistant-ubuntu-gpu-simples.img \
        of=/dev/sdX bs=8M status=progress oflag=sync
sync

# Alpine (disco cru com duas partições: ESP + raiz)
sudo dd if=james-assistant-alpine-gpu-simples.img \
        of=/dev/sdX bs=8M status=progress oflag=sync
sync
```

Confira a integridade antes de gravar:

```bash
sha256sum -c james-assistant-ubuntu-gpu-simples.img.sha256
```

## Abrir em máquina virtual (sem gravar pendrive)

```bash
qemu-system-x86_64 -enable-kvm -m 4096 -smp 4 \
  -drive file=james-assistant-ubuntu-gpu-simples.img,format=raw,if=virtio,snapshot=on \
  -boot d
```

`snapshot=on` descarta as escritas ao desligar — o arquivo fica intacto e você
pode testar quantas vezes quiser.

## Depois do primeiro boot

A senha do usuário `hub` está em `credentials-ubuntu.txt` ou
`credentials-alpine.txt`, anexado a esta release — e também dentro da imagem,
em `/root/james-credentials.txt`. A máquina inicia sozinha, sem menu de
instalação.

> O arquivo traz a linha **Build:**. O mesmo número aparece no console, no
> banner antes do `login:` e no rodapé de `http://<ip>:8090/admin/login`. Se
> não bater com o do seu arquivo, a imagem gravada é outra.

### Instalar no disco interno (imagem Ubuntu)

A imagem roda do pendrive. Para o sistema morar no HD/SSD:

```bash
sudo james-install-to-disk --list      # só lista
sudo james-install-to-disk            # pergunta o disco e APAGA
```

Ele cria GPT (BIOS boot + ESP + raiz ext4), grava o `BOOTX64.EFI`, registra a
entrada de boot UEFI e instala o GRUB para boot por BIOS. Depois: desligue,
remova o pendrive, ligue de novo.

```bash
# login: hub  (senha em credentials.txt)
sudo -i                      # virar root
passwd hub                   # trocar a senha

systemctl status james-hub.target          # Ubuntu
rc-service james-hub status  / rc-status   # Alpine

curl -s http://127.0.0.1:8080/v1/health    # o Hub respondendo
james-chat                                 # conversar por texto
```

Painel web, de outro computador da mesma rede:
`http://<ip-da-maquina>:8090/admin/`

## O modelo de linguagem não vem na imagem

As imagens são publicadas **sem o `.gguf`** para ficarem abaixo de 1 GB. Sem um
modelo em `/models`, o assistente responde `503 modelo indisponível` — é a
ausência do arquivo, não defeito.

Duas formas de colocar:

1. **Painel** → aba *Modelo* → enviar do seu computador (funciona sem internet
   no servidor).
2. **Terminal:**

   ```bash
   sudo cp qwen2.5-3b-instruct-q4_k_m.gguf /models/
   sudo chown hub:hub /models/qwen2.5-3b-instruct-q4_k_m.gguf
   sudo james-install-component --component model
   ```

O nome precisa ser o que `/config/models.json` espera:
`qwen2.5-3b-instruct-q4_k_m.gguf`.

## Versões

| Componente | Versão empacotada |
|---|---|
| Hub / painel / memória | 1.0.0 |
| `llama-server` | musl estático (Alpine) / llama.cpp `b13539` glibc oficial (Ubuntu) |
| Detector de palavra-gatilho | sherpa-onnx 2.0.3 (glibc na imagem Ubuntu; musl no pacote Alpine) |
| Kokoro | só na imagem Ubuntu (`kokoro-onnx` já instalado no build) |
