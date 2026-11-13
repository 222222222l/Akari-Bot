# Akari Bot

[English](README.en.md)

集成角色对话、多模态服务与后台任务的 QQ Bot 工程。Python 核心负责消息、授权、持久队列与交付，Pi 执行工作任务；图片、视频、语音与音乐由单独部署的生成服务提供。

项目贡献是服务编排、任务状态与交付流程，不包含自研基础模型或模型权重。功能是否可用取决于已配置依赖；核心和控制台本身不要求GPU。

## 功能与边界

| 能力 | 依赖与实现 |
| --- | --- |
| 角色/图片对话 | 兼容Chat Completions的模型；图片需要视觉模型 |
| 图片/视频 | 本机ComfyUI工作流 |
| 语音 | 独立TTS；提供IndexTTS适配源码 |
| 音乐 | YuE/YuE2、Seed-VC、Demucs、SheetSage2与FFmpeg的可选管线 |
| 工作任务 | Pi CLI；队列、会话隔离、取消、附件和补发 |
| 控制台 | 配置、任务、日志、服务状态与诊断 |

角色模型理解需求并通过 `akari_task` 派发；后台重新检查授权、队列和会话范围。询问能力、讨论方案或要求先不执行不应派发。角色理解可能出错；重要文件范围与执行限制应写明。

任务/发件箱使用SQLite持久化。角色回复摘要与QQ送达分别记录，生成了回复不等于已经发送成功。异常退出保留产物并标记中断，不自动重放外部操作。详细契约见 [任务文档](docs/tasks.md)。


图片支持 Krea2、Qwen Image 2.1 文生图及最多三张参考图编辑、MOSS Image SFT 与提示词增强；视频支持首尾帧及原始 MP4 留存和取回。需单独部署相应服务与模型，配置与指令见 [图片与视频](docs/media.md)。

## 环境与启动

需要Linux/POSIX、Python 3.11+，QQ机器人应用与实际消息/媒体权限，以及模型服务。可选功能另需Pi/Node.js、FFmpeg、Pillow、ComfyUI和相应生成环境。

```bash
git clone https://github.com/222222222l/Akari-Bot.git
cd Akari-Bot
python3 scripts/init_config.py
python3 akari_bot.py
```

初始化生成本地 `config.json` 和 `music/config.json`，不覆盖已有配置。编辑完整配置，填写QQ应用信息、模型地址和密钥文件路径；不要把说明片段覆盖成完整配置。

Bot的 `llm_base` 不带 `/v1`，程序追加 `/v1/chat/completions`；Pi的provider配置通常需要 `/v1`。保持凭据在本地保护文件中。示例仅启用基础聊天与搜索，可选功能关闭、任务授权名单为空，需配置后逐项启用。

另开终端启动控制台：

```bash
python3 akari_admin.py --port 18763
```

本机打开 `http://127.0.0.1:18763`，使用 `state/admin/access.token` 中的口令登录；不要上传该文件。控制台的服务启停依赖 [systemd部署](docs/deployment.md)。

## 使用与验证

常用指令：`/帮助`、`/任务`、`/进度`、`/取消`、`/结果`、`/文件`、`/补发`；`/聊` 明确只聊天。工作模式和音乐功能详见 [任务](docs/tasks.md)、[音乐](docs/singing.md)；音乐素材与参考音频须自行准备并确认权限。

```bash
python3 -m unittest discover -s tests -v
node tests/test_context.mjs
```

默认测试不发送QQ消息；部分集成测试依赖Pi、FFmpeg与本地HTTP能力。模型推理、真实QQ交付和浏览器验收是独立验证，不能由单元测试通过推定。方法见 [开发文档](docs/development.md)。

## 数据、来源与许可

运行配置、密钥、用户记录、模型缓存和音频不随源码发布。备份需考虑任务原文、附件、日志和发件箱敏感性；QQ媒体限额以应用真实响应为准。界面与访问控制见 [控制台](docs/admin.md)。

音乐上游包括 [YuE](https://github.com/multimodal-art-projection/YuE)、[Seed-VC](https://github.com/Plachtaa/seed-vc)、[SheetSage2](https://huggingface.co/m-a-p/SheetSage2)，以及Demucs/FFmpeg；依赖版本由安装配置定义。第三方实现、模型、声音和角色素材分别受其许可/使用权限约束。本仓库当前未指定独立开源许可证。
