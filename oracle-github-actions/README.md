# 甲骨文大阪抢机（GitHub Actions 版）

和本地/服务器版是同一个脚本 `oci_retry_osaka.py`：
diu-osaka、大阪、2 OCPU/12GB、100GB、VPU 10、Ubuntu 24.04、
只开 22 端口、180 秒+抖动、429 退避 600 秒、防重复与卷额度检查。

区别只是运行地点：GitHub 的临时 runner。每轮跑 330 分钟，
到时自动触发下一轮接力；抢到后自动禁用 workflow；
配置/API 错误则停链报错，不空转。

## 你要做的

1. 在你自己的 GitHub 建一个仓库（公开仓库 Actions 分钟免费；
   私有仓库每月约 2000 分钟，接力跑一天多就用完）。
   不要给仓库加协作者，GitHub 账号开 MFA。
2. 把本包文件上传到仓库根目录，保持 `.github/workflows/`
   目录结构。
3. 仓库 Settings → Secrets and variables → Actions，添加 6 个
   secret（私钥只填进这里，不要发给 Muse）：
   - OCI_USER / OCI_FINGERPRINT / OCI_TENANCY：控制台生成
     API 密钥时给出的配置段里的值
   - OCI_REGION：ap-osaka-1
   - OCI_PRIVATE_KEY：下载的 .pem 私钥全文
   - OCI_SSH_PUBLIC_KEY：你的 SSH 公钥全文
4. 可选即时通知：再加两个 secret，TELEGRAM_BOT_TOKEN 和
   TELEGRAM_CHAT_ID，成功或报错时 workflow 会直接发 Telegram
   消息给你。不加也不影响抢机。
5. 启动前先停掉 Cloud Shell 旧重试，避免双线。
6. Actions 页选 OCI Osaka Retry → Run workflow。
   把运行链接发给 Muse 盯日志。

## 风险提示

公开仓库接力跑属于 GitHub 条款的灰色地带，过度使用可能被
限制 Actions 或仓库。日志在公开仓库人人可见，脚本不打印
完整 OCID 和密钥，但尝试时间和结果是公开的。

## 成功后

去控制台核对公网 IP 并 SSH 登录；作废 API 密钥；
删除仓库 Secrets；确认 workflow 已禁用。
