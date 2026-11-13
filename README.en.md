# Akari Bot

[中文](README.md)

A QQ Bot engineering project integrating persona dialogue, multimodal services, and background work. The Python core handles messages, authorization, persistent queues, and delivery; Pi executes tasks. Image, video, voice, and music generation run in separately deployed services.

The contribution is service orchestration and task/delivery state handling, not a foundation model or model weights. Availability depends on configured dependencies. The core and console do not themselves require a GPU.

## Capabilities and boundaries

| Capability | Dependency/implementation |
| --- | --- |
| Persona/image dialogue | Chat Completions-compatible service; vision model for images |
| Image/video generation | Local ComfyUI workflows |
| Voice | Separate TTS; IndexTTS adapter source included |
| Music | Optional YuE/YuE2, Seed-VC, Demucs, SheetSage2, and FFmpeg pipeline |
| Work tasks | Pi CLI; queue, session isolation, cancellation, artifacts, retries of delivery |
| Console | Configuration, tasks, logs, service status, diagnostics |

The persona model interprets requests and dispatches through `akari_task`; the backend checks authorization, queue limits, and session scope again. Capability questions, planning, or explicit requests not to execute should not dispatch work. Interpretation can fail; specify important file boundaries and execution limits.

Tasks/outbox state persist in SQLite. Generated summaries and QQ delivery are tracked separately: a reply is not proof of successful delivery. Unexpected termination preserves artifacts and marks interruption rather than replaying external operations automatically. See [task contracts](docs/tasks.md).


Images support Krea2, Qwen Image 2.1 generation/editing with up to three references, and MOSS Image SFT with prompt enhancement. Video supports first/last frames and MP4 retrieval. These require separately configured services and models; see the [image/video guide (Chinese)](docs/media.md).

## Requirements and startup

Requires Linux/POSIX, Python 3.11+, a QQ Bot application with relevant message/media permissions, and a model service. Optional features need Pi/Node.js, FFmpeg, Pillow, ComfyUI, and their generation environments.

```bash
git clone https://github.com/222222222l/Akari-Bot.git
cd Akari-Bot
python3 scripts/init_config.py
python3 akari_bot.py
```

Initialization creates local `config.json` and `music/config.json` without overwriting existing files. Edit the complete configuration with QQ application details, model endpoint, and credential-file paths; do not replace it with a partial documentation example.

Bot `llm_base` excludes `/v1`; the program appends `/v1/chat/completions`. Pi provider configuration commonly includes `/v1`. Keep credentials in protected local files. The example enables only basic chat/search, leaves optional functions off, and has an empty task allowlist; configure features before enabling them.

Start the console in another terminal:

```bash
python3 akari_admin.py --port 18763
```

Open `http://127.0.0.1:18763` locally and authenticate with `state/admin/access.token`; do not upload that file. Service controls require [systemd deployment](docs/deployment.md).

## Use and verification

Commands include `/帮助`, `/任务`, `/进度`, `/取消`, `/结果`, `/文件`, and `/补发`. `/聊` explicitly requests chat only. See [tasks](docs/tasks.md) and [music](docs/singing.md) for work modes and media workflows. Supply music/reference audio with appropriate permissions.

```bash
python3 -m unittest discover -s tests -v
node tests/test_context.mjs
```

Default tests do not send QQ messages. Some integration tests require Pi, FFmpeg, and local HTTP access. Model inference, real QQ delivery, and browser acceptance need separate validation; unit tests do not establish them. See [development](docs/development.md).

## Data, provenance, and licensing

Runtime configuration, secrets, user records, model caches, and audio are not part of the source distribution. Backups must account for sensitive task text, attachments, logs, and outbox state. Actual QQ responses determine media limits. See [console documentation](docs/admin.md).

Music upstreams include [YuE](https://github.com/multimodal-art-projection/YuE), [Seed-VC](https://github.com/Plachtaa/seed-vc), [SheetSage2](https://huggingface.co/m-a-p/SheetSage2), Demucs, and FFmpeg; installation configuration defines dependency versions. Third-party code, models, voices, and character materials retain their respective terms/permissions. This repository currently specifies no independent open-source license.
