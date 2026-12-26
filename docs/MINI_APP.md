# Telegram Mini App · 查车评

私聊机器人，点「📖 查车评」进入小程序。首页按提交时间从新到旧展示用户有权限查看的有效评价。在首页停留时，每 15 秒检查最新一页。往下浏览时，列表顶部会提示有更新，点击后回到最新一页。

在顶部输入老师姓名或 `@用户名`，也可以直接点车评里的老师名。老师主页按评价里填写的日期排序，支持从新到旧、从旧到新、指定日期和日期范围。范围包含开始、结束两天。同名老师显示所属集群。车评卡片显示综合分和过程，可以打开 Telegram 原帖。链接优先指向当前专帖讨论串，其次为直发频道，最后为主动换图前保留的讨论串。故障重建后，旧串不再作为备选。没有可用正文时，卡片不显示综合分、过程或原帖链接。

已发布的出击证明会在首页和老师主页的卡片内显示。滑到图片时才加载，点按可放大。图片读取机器人保存的本地文件，沿用评价的集群权限。如果只在 Telegram 里删除原帖，机器人确认丢失前，小程序仍可能显示图片。确认丢失后，只有其他有效副本也发布了证明图，图片才能继续查看。通过机器人撤下车评后，图片接口会拒绝读取。文件缺失时，卡片会显示「出击证明不可查看」。

## 部署

小程序和 Telegram 轮询由两个命令运行，共用 Go 二进制和 PostgreSQL。小程序以只读事务查询，最多使用 4 条 PostgreSQL 连接。使用现有机器人 Token 核验 Telegram 启动数据，并沿用机器人的集群访问规则。小程序对已确认的访问权限缓存 45 秒。

1. 用 Go 模式构建当前版本。为小程序使用一个独立的 HTTPS 域名，将根路径代理到 `127.0.0.1:8091`。保留 `Authorization` 请求头，避免将该请求头写入日志，并对 API 响应关闭共享缓存。
2. 在 cpbot 工作目录用与机器人相同的 `ENV_FILE` 启动 `.runtime/cpbot-go serve-mini-app`。建议用独立 systemd 服务管理。小程序沿用现有 `DATABASE_PATH` 定位证明图目录，服务账户需要读取这些文件。若设置了 `CPBOT_MINI_APP_LISTEN`，反向代理使用对应的回环地址。
3. 用 `curl -fsS http://127.0.0.1:8091/healthz` 检查数据库连接和 HTTP 服务。再把小程序 HTTPS 根地址写入 `CPBOT_MINI_APP_URL`，用 `bash manage.sh restart` 重读机器人配置。
4. 在 Telegram 私聊发送 `/start`。用有权限的成员验收首页、老师搜索、日期筛选、图片放大和原帖跳转，再用无权限的成员核对访问受限状态。

使用 `bash manage.sh update` 更新 Go 版本时，构建和机器人更新成功后，脚本会重启正在运行的 `cpbot-mini-app.service`。首次用旧脚本拉取这项修复时，更新完成后需执行一次 `sudo systemctl restart cpbot-mini-app.service`，再退出 Telegram 小程序并重新打开。

`bash manage.sh upgrade /path/to/cpbot-new` 的 Go 目录升级同样会重启原本运行的小程序。安装和失败回退均原子替换二进制；机器人或小程序启动检查失败时恢复原代码和原服务状态。停止或未安装的小程序不会被升级操作自动启动。使用尚不具备这项修复的旧维护脚本做第一次目录升级时，应先停止小程序，升级后再手动启动；新代码不能改变当前正在执行的旧脚本。

临时隐藏入口时，清空 `CPBOT_MINI_APP_URL` 后重启机器人。需要同时关闭小程序服务时，停止对应的 systemd 服务。

## 独立环境验收

```bash
CPBOT_GO=go CPBOT_PG_BIN=/path/to/postgresql/bin \
  python3 lab/postgres_mini_app_e2e.py
```

脚本构建真实服务，启动临时 PostgreSQL 并输出 `result.json`。加 `--browser` 后，可用产物目录里的 `browser-url.txt` 在 Codex 内置浏览器复查。打开首页后，用 `kill -USR1 "$(cat /path/to/artifacts/runner.pid)"` 向验收库写入一条迟录的评价。首页应在一个轮询周期内显示这条新评价。复查完成后向该进程发送 `TERM`，脚本会停止小程序和临时 PostgreSQL。
