<!-- 拉取请求自查清单。用不上的小节可以删掉。 -->

## 改了什么

## 验证证据

<!-- 改动命中 `.github/visual-manifest.toml` 中的 `ui_paths` 时，须通过 `gh >= v2.107.0 --attach` 附 1–3 个精选省流量原生 `user-attachments` 视觉证据（WebP 截图，目标 < 300 KB、硬上限 <= 1 MiB，无损像素级诊断比对可特例附 PNG；或高压缩 H.264 MP4 短视频，<= 20s、<= 4 MiB）；纯重构请注明 `[skip-visual: <理由>]`。 -->

## 自查清单

- [ ] 每个提交标题都写成 `type(scope): 摘要`。
- [ ] 每个提交标题都用中文（至少 2 个汉字），type 与 scope 保留英文。
- [ ] `gate` 这项检查是绿的（命中 `ui_paths` 时已附原生视觉证据或显式豁免）。


> 这项检查跑在服务端，不依赖你的机器。想在推送前就发现同样的问题，本地门禁启用一次即可：`just doctor --fix`（或 `pengj-templates-cli gate hooks install`）。
