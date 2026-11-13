# 图片与视频

### 生图和参考图编辑

直接说“用 krea2 画一只猫”或“用 qwen image2.1 生成一张海报”，也可用：

```text
/画 樱花下的少女 | 3:4 | krea2
/画 窗边晒太阳的橘猫 | 16:9 | moss-image
/画 蓝色背景的产品海报 | 16:9 | qwen image2.1
/画 保持<image1>的人物，换上<image2>的衣服，使用<image3>的背景 | qwen image2.1
```

顺序随意，可只写其中几段（提示词必写）。想指定分辨率就再加一段尺寸：

```text
/画 城市夜景壁纸 | 16:9 | 1920x1080 | krea2
/画 竖版海报 | 3:4 | 2k | qwen image2.1
/画 游戏立绘 | 1024x1536
/画 头像 | 1:1 | 2m
```

尺寸写法（`IMAGE:` 行同样支持 `IMAGE: 提示词 | 比例 | 尺寸`）：

| 写法 | 含义 |
| --- | --- |
| `1024x1536`、`1024 × 1536` | 指定宽高像素 |
| `720p`、`1080p`、`1440p`、`2160p` | 短边像素，长边跟比例 |
| `2k`、`4k` | 长边像素（2048、4096） |
| `2m`、`2mp`、`200万像素` | 总像素，按比例分配 |
| `标清`、`高清`、`超清` | 相当于 `720p`、`1080p`、`1440p` |

比例和尺寸同时写时以尺寸为准；没写尺寸就按原来的比例加 `image_megapixels` 自动算。指令里漏了尺寸、只写在聊天原文里（“要 1080p 的”）也认。
像素不是 16 的倍数时就近对齐，出图后再等比还原成点名的像素；超过上限就按模型上限等比缩小，实际尺寸和来源会回消息并记日志。
`100x100` 这类过小的数字当不成尺寸，仍按比例解析。可用配置：`image_size_enabled`（总开关）、`image_size_multiple`（默认 16）、
`image_size_min_side`、`image_size_max_side`、`image_size_max_pixels`、`moss_image_max_pixels`（MOSS 上限更保守，默认 2MP）。
参考图编辑不接受尺寸：画布跟随第一张参考图，模型按官方节点要求对齐至 32 的倍数。
成品超过 `image_max_send_bytes`（默认 4MB，QQ 上传上限）时先无损重压、再转 JPEG、最后才等比缩小，不让图片直接发不出去。


编辑时在**同一条消息**附上 1 至 3 张图片，按上传顺序编号，第一张为编辑目标。
未指定模型的纯文字生图默认 Krea2；带图片默认 Qwen Image 2.1。明确指定 Krea2 或 MOSS 并带参考图会提示改用 Qwen，不能静默忽略图片。
参考图超过 **1,000,000 像素**时按比例缩小至不超过该上限，小图不放大；GIF、APNG、动态 WebP 等只取首帧，统一上传为 PNG，并保留透明通道。

默认由 **Qwen3.8-27B** 润色两种模型的提示词，润色失败回退到原始描述并记日志。
后台“图像与视频”可更改默认生图模型及润色开关。配置项为 `image_default_model`、`image_prompt_refine`、`image_prompt_model`、`qwen_image_timeout`、`moss_image_timeout`。
润色复用现有 LLM 密钥，使用现有 `llm_base`；可通过 `image_prompt_base` 和 `image_prompt_ca` 配置地址与 CA。

MOSS 默认使用官方 `moss-image-prompt-enhancer` 技能：现有润色模型按技能生成 caption 或 Layout 草稿，官方脚本校验并编译后送入正向提示词；Layout 与出图尺寸一致。草稿和结果保存在 `state/image-prompts/`。关闭 `image_prompt_refine` 可停用增强；服务失败或草稿校验失败时回退原提示词。官方技能原件与来源保存在 `skills/moss-image-prompt-enhancer/`。

MOSS 当前使用官方 **MOSS-Image-SFT**（修订 `daf706d2e1c7a6369c17b6d1658671aee6db1ebe`）。通过 `moss_image_model_path` 设置 SFT 模型目录；编码器和 VAE 复用与官方 SFT 哈希一致的 Base 文件，原 Base 权重保留用于回退。

MOSS 支持直接说“用 MOSS 画一只猫”，也可在 `/画` 或 `IMAGE:` 最后指定 `moss-image`；后台默认模型可选 MOSS。MOSS 目前仅接入文生图，不使用阿卡林 LoRA，角色外观需要写进提示词。工作流为 `workflows/moss-image/t2i.json`，`moss_image_model_path` 指向本地完整模型目录，`moss_image_workflow` 可覆盖工作流路径。
指定尺寸时 MOSS 的 caption / Layout 草稿直接用该画布（官方技能默认按比例自动选），Layout 坐标也跟着它算。

Qwen 工作流来自 [Comfy-Org 官方模板](https://github.com/Comfy-Org/workflow_templates)：原件、来源与 SHA256、展开后的 API 工作流保存在 `workflows/qwen-image-2.1/`。
保留官方 25 步、Euler、simple、CFG 1 设置；使用本机 BF16 主模型和文本编码器，编辑保留官方参考 latent 与缓存节点。
上传前已限制分辨率，因此编辑编码器 `resolution=0`，不二次放大。
运行依赖 Pillow，测试：`python3 -m unittest discover -s tests -p test_image.py`。

### 动图与首尾帧

`/动`（或模型回复里的 `VIDEO:` 行）把静图交给 ComfyUI MiniMax H3 出 GIF：`VIDEO: [首帧] [尾帧] | 怎么动 | 比例 | 秒数`。
只写一个来源是普通图生视频；**再写第二个来源就是首尾帧生成**（第一张当开头、第二张当结尾，中间由模型补出过渡）。

| 写法 | 含义 |
| --- | --- |
| `VIDEO: @附件 \| 她眨眼挥手 \| 3秒` | 用消息里的图当首帧 |
| `VIDEO: @附件 @2 \| 从图1变成图2 \| 4秒` | 两张图当首、尾帧（也认 `@1->@2`、`图1和图2`、`第一张和第二张`） |
| `VIDEO: @a.png @b.png \| 过渡 \| 5秒` | 用 ComfyUI `input`/`output` 里的两张已有图 |

对方说了“首尾帧”“图1和图2”而模型只写了一个来源时，会自动取第二张附件当尾帧；尾帧指向不存在的附件、或首尾帧出片失败（未超过一半超时）时，退回单帧图生视频并记日志，不会直接把请求报错丢掉。
首尾帧走 `MiniMaxH3ImageToVideo` 的可选 `last_frame` 输入，本机权重 `minimax_h3_fl2va_bf16.safetensors`（fl2v = first-last-to-video）与 8 步 turbo LoRA 本就支持，无需额外下载。
配置项：`video_flf_workflow`（默认 `/mnt/Comfyui/workflow/video_minimax_h3_flf2v.json`，由 i2v 工作流加一个尾帧 `LoadImage` 节点而来；文件缺失时代码会在 i2v 上现场拼出来）、`video_flf_enabled`、`video_flf_fallback_i2v`。
测试：`python3 -m unittest discover -s tests -p test_video.py`。

### 原片（mp4）取回

GIF 是发给 QQ 看的形态，同一次生成其实还有 h264 的 **mp4 原片**（实测 3 秒一条：GIF 14.3MB / mp4 0.22MB，且 GIF 只有 256 色、帧率低）。默认每条动图都会把原片存进 `state/videos/`（按会话隔离，默认留最近 20 条，`video_raw_keep`）。

| 说法 | 效果 |
| --- | --- |
| “刚才那条动图的 mp4 发我” | 自动认出来，把最近一条原片发出去 |
| “第 2 条原视频给我”、“上次那条睡觉的原片” | 按序号 / 按描述找回旧的 |
| “有哪些原片”、“原片列表” | 只发文字列表 |
| `/视频`、`/原片 2`、`/mp4 最新` | 直接走命令，不经模型 |
| 模型回复里写 `MP4: 2`（可多行，`MP4:` 空着=最近一条） | 与 `VIDEO:` 同一套取回路径 |
| `VIDEO: @附件 \| 让她动 \| 3秒 \| mp4` | 新生成时 GIF + 原片一起发 |
| 同上写 `\| 只要mp4` | 跳过 GIF，只发原片（不转码、发的是模型原样输出） |

实现上是在工作流里再挂一个 `VHS_VideoCombine`（`format=video/h264-mp4`、`pix_fmt=yuv420p`、`crf=video_mp4_crf`），与 GIF 节点吃同一批帧、写同一个 `filename_prefix`，所以**一次生成同时得到 `.gif` 与 `.mp4`，不额外跑一遍模型**；`只要mp4` 时直接把 GIF 节点改成 mp4。发出去走 `akari_web.qq_upload_file`（>1MB 自动分片）+ `msg_type=7`，视频消息被平台拒时降级成普通文件消息（`file_type=4`）。配置项：`video_keep_mp4`（存不存）、`video_raw_enabled`（能不能要）、`video_send_raw_default`（每次生成都顺手发原片）、`video_raw_keep`、`video_mp4_crf`、`video_raw_dir`。
