# 将 Consult/Lab 部署到 Render 免费实例

面向受邀访客的短时作品演示。只使用虚构文字与模拟附件。不要上传真实病历、身份信息、患者照片或真实报告。

## 首次上线

1. 确认 GitHub 的 `main` 已包含 [render.yaml](../render.yaml) 和 [Dockerfile.render](../Dockerfile.render)。本地提交需要先在 GitHub Desktop 里点 **Push origin**。
2. 登录自己的 Render 工作区，打开 [部署入口](https://render.com/deploy?repo=https%3A%2F%2Fgithub.com%2FMmei11%2FAgent)。也可以在控制台选择 **New → Blueprint**，选择 `Mmei11/Agent` 的 `main` 分支。
3. 核对预览中只有一个 Web Service，地区为 Singapore，实例类型为 **Free**，没有付费数据库或磁盘。若页面提示付费资源，请先停止部署并核对所选方案。
4. 在 Render 的创建表单填入下表中的两项密钥，再确认部署。两项均用 [sync: false](https://render.com/docs/blueprint-spec) 配置。不要填进仓库、前端环境变量、网址、日志或聊天。
5. 服务状态变成 **Live** 后，打开 Render 分配的 HTTPS 地址。把该地址发给受邀者，邀请码单独分享。上方部署入口供项目所有者创建服务，访客直接访问服务网址。

| 环境变量 | 如何填写 |
| --- | --- |
| `DASHSCOPE_API_KEY` | 使用专门为这次演示创建的百炼密钥。默认使用项目中的中国内地兼容端点。若密钥所在地域不同，同时按账号的配置修改 `DASHSCOPE_BASE_URL` 和可用的模型名。 |
| `DEMO_INVITE_CODE` | 用密码管理器生成独立的随机字符串，建议至少 24 位。程序拒绝少于 16 个字符的值，也拒绝与模型密钥相同的值。 |

## 如何验收

- 无痕窗口打开首页，应显示邀请码输入框。访问 `/health` 只返回 `{"status":"ok"}`，不会调用百炼。未登录的 `/me/sessions` 应返回 401，`/docs` 应返回 404。
- 输入邀请码并确认隐私说明后进入临时工作区。再开一个独立浏览器登录相同邀请码，两边的历史互不可见。每次重新输入邀请码都会新建工作区。
- 需要验证真实模型时，发送一条虚构案例，查看流式回答及百炼用量。报告解读可同时选一张模拟图片与一份含文字的测试 PDF。提交后可能产生多次模型调用。单纯打开网页、创建工作区和上传文件不调用模型。
- 退出前可在「隐私与数据」中导出会话，或输入邀请码删除当前工作区和附件。退出后不能重新登录原工作区。

## 费用与数据

- [Render 免费方案](https://render.com/docs/free) 的每个工作区每月共享 750 小时。连续 15 分钟没有入站流量会休眠，下一次访问唤醒通常约需 1 分钟。带宽和构建时长另有配额。若已绑定支付方式，检查工作区的消费上限与用量，超额可能收费。
- SQLite 和附件只存于容器的 `/data`。休眠、重启、重新部署都可能清空它们。附件本身 24 小时后失效。访客提交的文字、图片和 PDF 提取内容可能发送至百炼，深度搜索还可能使用外部检索服务。
- 主模型默认 `qwen-plus`，快模型 `qwen3.8-flash`，识图模型 `qwen3-vl-plus`。模型名可在 Render 环境变量中调整。未接入外部 pgvector，知识工具使用 `stub`，不返回向量库命中。MCP 和外部追踪默认关闭。
- `MODEL_REQUESTS_PER_HOUR` 默认为 60。单进程对最近 60 分钟的百炼 HTTP 请求计数，识图、重试也占用额度。达到上限后后续对话请求返回 429。重启或休眠后计数重置，按请求计数无法限定账单金额。请在百炼侧单独监控费用。已有 GitHub Nightly 的调用单独计算。

## 更新与停用

- [部署按钮](https://render.com/docs/deploy-to-render) 配置为关闭自动发布。代码推送完成后，在 Render 服务页面选择 **Manual Deploy → Deploy latest commit**。若修改了 Blueprint 配置，先同步 Blueprint 并核对变更。
- 邀请码泄露时，在服务的 Environment 中更换 `DEMO_INVITE_CODE` 并重新部署。若百炼密钥泄露，请在百炼撤销旧密钥后再更新 Render 环境变量。演示结束可在 Render 暂停服务。
- 本地开发继续使用原有 Docker Compose。公网镜像使用单独的构建白名单，单进程 FastAPI 同时提供前端资源和 API，监听平台注入的 `PORT`。请保留 [公网入口](../backend/app/api/hosted.py)，直接暴露本地开发入口会跳过邀请码和访客隔离。
