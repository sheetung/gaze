# 观己 · fnOS 原生应用包

管理员和获授权的普通账号均可打开桌面「观己 Gaze」，或在同一系统域名访问 `/app/com-gaze/`。独立端口及旧书签不再可用；无需端口转发。Docker 和独立 Python 部署不受影响。

## 安装、升级和卸载

1. 本包保留最低系统版本 **fnOS 1.2.1200**。在应用中心安装依赖应用 `python312`，再手动安装 `.fpk`。安装向导不收集端口或密码。
2. 在应用中心的观己设置中填写允许访问的飞牛登录用户名（多个用逗号隔开），并在应用访问权限中给这些账号显示入口。授权一次后，用日常账号点桌面「观己」即可，不用另输口令。授权账号共享同一份观看记录和设置。
3. 覆盖升级保留 `$TRIM_PKGVAR/data` 和 `$TRIM_PKGETC/config.toml`，不再使用旧 `port.conf`。卸载默认保留数据；明确选择删除才清理，建议先备份上述两处。

## 入口和运行环境

- `fnos-app/app/ui/config` 声明一个 `iframe` 入口，`gatewayPrefix=/app/com-gaze`，`url=/app/com-gaze/`，`gatewaySocket=app.sock`，`allUsers=false` 且 `control.accessPerm=editable`。
- 二进制依赖（cryptography/cffi，供加密备份使用）按架构各装一份到 `app/lib-arch/arm64` 与 `app/lib-arch/x86_64`，`cmd/main` 按 `uname -m` 选择；纯 Python 依赖在 `app/lib`。
- `cmd/main` 用专用包用户 `gaze` 启动 `python3 -m gaze.cli serve`，导出 `GAZE_GATEWAY_SOCKET=$TRIM_APPDEST/app.sock`；只监听 Unix socket，不绑定 TCP。`python312` 提供解释器，应用代码与 Python 依赖在 `target/gaze` 和 `target/lib`，不需要 Docker。
- fnOS 网关校验 NAS 登录态；观己在 Unix socket 上检查管理员或用户名授权名单。不要把 socket 公开给任意本机用户或其他代理，不要用 `chmod 666/777` 排错。
- 版本说明：官方为 `TRIM_SYS_TIMEZONE` 指定 fnOS 1.2.1200；统一网关文档未单列其最低系统版本，也未指定网关 worker 的用户或组。本包沿用原有版本下限，不将其当作真机验证结论。

## 验证与排错

1. 应用中心启动、停止、再次启动观己：启动和状态都检查进程及 `GET /app/com-gaze/healthz` 的 JSON 响应，不仅仅查看 socket 是否存在。安装时检查源码、依赖；启动失败在应用中心给出建议，详细日志位于 `/var/apps/com.gaze/var/app.log`。
2. 在 NAS 上用包用户或管理员检查服务端本身：

   ```sh
   curl --unix-socket /var/apps/com.gaze/target/app.sock http://localhost/app/com-gaze/healthz
   ```

   正常返回 `{"ok":true}`。若 socket 不存在，检查 `python312`、应用日志和 `target` 的包用户写权限。
3. 在**实际 fnOS 桌面**用已授权的普通账号打开页面、保存设置，再确认未授权账号访问业务接口被拒绝。若本地健康检查成功而系统入口报 502，核对网关注册、worker 身份、目录遍历权限和 socket ACL；只能授权经核实的系统网关身份。Linux/Docker 本地探针不能替代这一步。

## 开发、签名与打包

在仓库根目录运行包配置和向导测试（不打包）：

```sh
python -m pytest tests/test_fnos_package.py tests/test_uninstall_wizard.py
```

由发布者在版本、依赖和测试确认后生成 `.fpk`：

```sh
python fnos/release.py --fnpack /path/to/fnpack --key /private/developer.key --cert /private/developer.crt
```

脚本准备源码与依赖、同步 manifest 版本并调用 fnpack。本包是源码直跑，不使用容器镜像。

应用中心的「开发者」信息来自 manifest：`maintainer_url` 指向产品主页 `https://sheetung.github.io/gaze/`（可点击打开介绍、截图与安装说明），`distributor_url` 指向源码仓库。

### CI 为什么不签名

公开仓库的工作流不接触签名私钥，只用 `fnpack build --nosign` 生成供手动安装测试的包。正式签名由发布者在可信环境完成；如已准备好代码与依赖，也可直接运行 `fnpack build --key /private/developer.key --cert /private/developer.crt --directory fnos/fnos-app`。

官方参考：[统一网关](https://developer.fnnas.com/docs/core-concepts/gateway-registration/) · [应用入口](https://developer.fnnas.com/docs/core-concepts/app-entry/) · [Manifest](https://developer.fnnas.com/docs/core-concepts/manifest/) · [Python 运行时](https://developer.fnnas.com/docs/core-concepts/runtime/) · [生命周期](https://developer.fnnas.com/docs/core-concepts/framework/) · [环境变量](https://developer.fnnas.com/docs/core-concepts/environment-variables/)
