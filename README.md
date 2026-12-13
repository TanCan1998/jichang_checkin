# 通用机场签到

[![Scheduled check-in](https://github.com/TanCan1998/jichang_checkin/actions/workflows/main.yml/badge.svg?branch=main)](https://github.com/TanCan1998/jichang_checkin/actions/workflows/main.yml)

通过 GitHub Actions 定时为兼容 SSPANEL 的站点签到，并在 Cookie 失效时用账号密码自动续期。请先确认目标站点允许自动签到，并妥善保管 Cookie 与账号凭据。

## 配置

在仓库的 **Settings → Secrets and variables → Actions** 添加以下 Actions secrets：

| 名称 | 必需 | 说明 |
| --- | --- | --- |
| `URL` | 是 | 站点地址，例如 `https://example.com`。填写站点根地址，不要在末尾加 `/`。 |
| `COOKIE` | 二选一 | 已登录账号的完整请求头 Cookie，每个账号一行。行数可以少于账号数，缺失的账号直接用 `EMAIL` / `PASSWORD` 登录。续期成功后会被自动覆盖为最新 Cookie。 |
| `EMAIL` | 二选一 | 账号（邮箱或用户名，按站点登录表单要求），每个账号一行。用于 Cookie 失效后自动登录续期。 |
| `PASSWORD` | 二选一 | 账号密码，每个账号一行，顺序与 `EMAIL` 一致。 |
| `IMAP_PASSWORD` | 否 | 邮箱授权码，每个账号一行，顺序与 `EMAIL` 一致；站点要求邮箱验证码时用于自动读码。Gmail 需使用应用专用密码。 |
| `IMAP_USER` | 否 | 邮箱地址，每个账号一行；默认使用 `EMAIL`。 |
| `IMAP_HOST` | 否 | IMAP 服务器；默认按邮箱域名推断（gmail.com → imap.gmail.com）。 |
| `IMAP_PORT` | 否 | IMAP 端口，默认 `993`。 |
| `GH_PAT` | 否 | 用于把续期后的 Cookie 写回 `COOKIE` 的 Fine-grained PAT，需要本仓库的 **Secrets: Read and write** 权限。未配置时续期只在本次运行生效。 |
| `SCKEY` | 否 | Server 酱 SendKey。未设置时不发送通知。 |

`COOKIE` 与 `EMAIL` / `PASSWORD` 至少填写一组：只填 Cookie 时可以签到，但 Cookie 过期后需要手动更新；同时填写时按行号把 Cookie 与账号配对，`COOKIE` 行数不能多于账号数，缺少 Cookie 的账号会自动登录。

在浏览器中登录站点后，可从开发者工具的 Network 请求头中复制 Cookie。不要把 Cookie、邮箱或密码写入代码、提交记录或公开日志。工作流只读取上述 secrets。

### 自动续期的工作原理

1. 先用 `COOKIE` 中的 Cookie 请求 `/user/checkin`。
2. 站点返回 401/403、跳转到 `/auth/login`、返回非 JSON 页面，或提示“未登录 / 请先登录 / 登录已过期”时，判定 Cookie 已失效。
3. 用配对的 `EMAIL` / `PASSWORD` 走站点登录流程（`/auth/login`），自动完成 GeeTest 点选验证，拿到新 Cookie 后用同一个会话直接签到。
4. 若配置了 `GH_PAT`，用 `gh secret set COOKIE` 把新 Cookie 写回 Secret，下一次运行就能直接用上新 Cookie；写回失败只记录提示，不影响本次签到结果。

登录页启用 GeeTest v4 时，程序使用 `wulu-geetest-bypass` 自动识别 `word`（文字点选）与 `ai`（无感）题型；遇到暂不支持的 `icon` / `nine` 会重新换题，连续多次只下发不支持题型时才失败并提示改用有效 Cookie。

若站点在密码登录后要求邮箱 8 位验证码（`phase=email_code`），配置 `IMAP_PASSWORD` 后程序会在提交密码前记录邮箱 UID，登录后轮询新邮件并自动提交验证码。Gmail 需先开启两步验证，再在 **Google 账号 → 安全性 → 应用专用密码** 生成 16 位密码，填入 `IMAP_PASSWORD`（每个账号一行）。未配置 IMAP 时，该步骤会明确提示改用有效 Cookie。

### 创建 `GH_PAT`

1. 打开 GitHub **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**。
2. **Repository access** 选择 *Only select repositories*，勾选本仓库。
3. **Permissions → Repository permissions → Secrets** 设为 *Read and write*（`Metadata` 会自动带上 *Read*）。
4. 生成后把令牌填进本仓库的 `GH_PAT` secret。令牌过期或权限不足时，日志会出现 `Secrets.COOKIE 写回失败`，Cookie 续期仍只在当次运行有效。

## 运行

1. 在仓库 **Actions** 页面启用工作流。
2. 选择 **Common airport Checkin**，点击 **Run workflow** 手动运行。
3. 在工作流运行记录的摘要中查看已签到账号数、各账号累计签到天数、本次签到流量和当前剩余/总流量；当前流量在站点提供同源 JSON 订阅数据时按字节读取，否则只显示用户中心页面提供的值，不从四舍五入后的用量估算总流量。`Run sign` 步骤也会显示逐账号结果。若站点未提供累计签到次数，该项显示“站点未提供”。代码推送只运行测试，摘要会明确说明签到已跳过。

工作流每天北京时间 **00:10** 自动运行（GitHub 调度可能延迟）。定时和手动运行会先执行测试，再进行签到；对 `main.py`、依赖、测试或工作流文件的推送只运行测试，不会签到。

程序按账号逐个签到。接口报告“今日已签到”视为成功；Cookie 过期且无法续期、网络或签到失败会使工作流失败。`SCKEY` 推送失败和 `COOKIE` 写回失败只记录错误，不会改变签到结果。

## 本地测试

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

本地运行时可以在环境变量里提供 `URL`、`COOKIE`、`EMAIL`、`PASSWORD` 直接验证；没有 `GH_PAT` 或 `GITHUB_REPOSITORY` 时只跳过 Secret 写回，不会报错。

依赖及 GitHub Actions 运行环境由 `requirements.txt` 和 `.github/workflows/main.yml` 管理。

## 独立仓库

如果 GitHub 仓库仍显示为 fork，可在仓库 **Settings → General → Danger Zone → Leave fork network** 中解除 fork 关系。此操作不可撤销；解除后仓库将成为独立仓库，不再与上游同步。
