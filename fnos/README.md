# 飞牛 fnOS 原生应用包

把「观己」打包成 fnOS 原生应用（`.fpk`）。安装时只会问一件事：**对外服务端口**；
其余配置（B站登录、大模型、Webhook）安装后在应用页面里填写。

参考：<https://developer.fnnas.com/docs/guide/>

## 目录

```
fnos/
├── README.md
└── fnos-app/                # fnpack 项目根目录
    ├── manifest             # 应用元信息（端口用 ${wizard_port}）
    ├── ICON.PNG             # 64×64
    ├── ICON_256.PNG         # 256×256
    ├── config/
    │   ├── privilege        # 以专用用户 gaze 运行
    │   └── resource         # 声明 gaze/exports 共享目录
    ├── wizard/install       # 安装向导：只问端口
    ├── cmd/                 # 生命周期脚本（install/upgrade/uninstall/config/main）
    └── app/
        ├── docker/docker-compose.yaml
        └── ui/{config,images/}
```

## 运行方式

**原生 Python 应用，不使用 Docker。**

- 依赖 fnOS 的 `python312`（`manifest: install_dep_apps=python312`）
- 打包时把 `gaze` 源码和 `httpx/tzdata` 依赖一起装进包里（`app/gaze`、`app/lib`）
- 生命周期脚本直接用 `python3 -m gaze.cli serve --host 0.0.0.0 --port <端口>` 起服务
- 端口来自安装向导；入口用 `type: iframe` + `port: ${wizard_port}`
- 数据在 `$TRIM_PKGVAR/data`，配置在 `$TRIM_PKGETC/config.toml`，日志在 `$TRIM_PKGVAR/app.log`

启动失败时最后 30 行日志会写入 `TRIM_TEMP_LOGFILE`，应用中心会直接展示。

## 改完源码怎么发签名包

一条命令搞定（准备依赖 → 打包 → 校验签名 → 打印体积/SHA256）：

```powershell
# Windows 本地（自备 fnpack 可执行文件）
python fnos/release.py --bump patch `
  --key C:\path\developer.key --cert C:\path\developer.crt `
  --fnpack .tools\fnpack.exe
```

```bash
# 在 NAS 上（推荐，私钥不外传；NAS 已装 fnpack）
cd ~/gaze && git pull
python3 fnos/release.py --bump patch \
  --key ~/developer.key --cert ~/developer.crt
```

脚本做的事：

1. `--bump patch|minor|major`（可选）同时改 `gaze/__init__.py` 与 `pyproject.toml`
2. 跑 `fnos/prepare.py`：拷源码 + 装 `httpx/tzdata` 到 `app/`，并把 manifest 版本写成项目版本
3. `fnpack build --key --cert` 生成 `com.gaze.fpk`
4. 校验包里存在 `META-INF/signature.json`，打印体积与 SHA-256

输出示例：

```
产物 : com.gaze.fpk
体积 : 1.66 MB
SHA256: c8ab3b3e...c0e73
版本 : 0.1.0
签名 : 已签名 ✓
```

> **发新版一定要升版本号**（`--bump`），否则 fnOS 认为版本没变，装不上/不会触发升级。

CI 方式：推 `v*` tag（例如 `v0.3.23`）→ 自动构建镜像 + 打包**未签名** `.fpk` 并挂到 Release。
CI 不持有签名私钥，原因见下文「CI 为什么不签名」。

## 本地打包

```bash
# 0) 先准备源码与依赖（生成 app/gaze 与 app/lib，已在 .gitignore 中忽略）
python3 fnos/prepare.py

# 1) 下载 fnpack（按开发机系统）
#    Linux x86: https://static2.fnnas.com/fnpack/fnpack-1.3.4-linux-amd64
#    Windows  : https://static2.fnnas.com/fnpack/fnpack-1.3.4-windows-amd64

# 2) 无签名（仅本地测试，不能上架）
fnpack build --nosign --directory fnos/fnos-app

# 3) 有证书时签名打包
fnpack cert import -key ./developer.key -crt ./developer.crt
fnpack build --directory fnos/fnos-app
```

产物是当前目录下的 `Gaze.fpk`。

Windows 上 `fnpack cert import` 会往 `%APPDATA%\fnpack` 写证书，遇到权限问题时可直接在打包时指定密钥：

```powershell
fnpack build --key .\developer.key --cert .\developer.crt --directory fnos/fnos-app
```

签好名的包会多出 `META-INF/`（`developer.crt` + `signature.json`），可用于正常安装。

> Windows 上如果报 `Create tmp dir ... Access is denied`，把 `TEMP`/`TMP` 指到一个可写目录再执行。

## 签名证书

需要的两个文件：

| 文件 | 来源 |
| --- | --- |
| `developer.key` | 生成 CSR 时本地产生，**不要外传** |
| `developer.crt` | 在 [开发者中心](https://developer.fnnas.com/console) 用 CSR 申请后签发 |

目前打包用的 NAS 上只有 `~/developer.key` 与 `~/developer.csr`，**还没有签发的 `.crt`**。
拿到 `.crt` 后放到同一目录，在 NAS 上执行：

```bash
fnpack cert import -key ~/developer.key -crt ~/developer.crt
cd /path/to/gaze/fnos/fnos-app && fnpack build
```

## CI 为什么不签名

仓库是公开的，所以**签名私钥不进 CI**。

Actions Secrets 虽然加密，但一个公开仓库里任何人都能提 PR。只要某个被合并的
workflow 能读到 secrets，私钥就可以被打出来——而拿到私钥就能以本项目的名义
签发任意安装包。这笔风险不值得用「省一次手动打包」去换。

因此 CI 只产出**未签名包**（文件名带 `-unsigned`），用于可打包性验证与内容预览。

## 持续集成

`.github/workflows/fnos-package.yml`：

| 触发 | 行为 |
| --- | --- |
| 推 `main` 且改 `fnos/**` 或该 workflow | **只校验能否打包**（`fnpack build --nosign`），产物立即丢弃 |
| 手动运行 | 构建 amd64 + arm64 镜像并推送到 GHCR |
| 推送 `v*` tag | 构建镜像 + 打包**未签名** `.fpk` 并挂到 Release |

Release 作业会额外做三件事，避免误发：核对 tag 与代码里的版本号一致、
确认包内**没有** `META-INF/signature.json`、在 Release 正文写明「未签名，勿直接安装」。

## 想要能装的包

未签名包没法直接在应用中心安装，任选一条：

**A. 自己签名**（推荐，私钥只在你手上）

```bash
git clone https://github.com/sheetung/gaze && cd gaze
python3 fnos/prepare.py
fnpack build --key developer.key --cert developer.crt --directory fnos/fnos-app
```

产出的 `com.gaze.fpk` 里会有 `META-INF/developer.crt` 与 `META-INF/signature.json`，
可以正常安装。

**B. 开发者模式**

用 `fnpack build --nosign` 的产物配合设备的开发者模式安装。不同 fnOS 版本入口不同，
且不保证可长期使用。

**C. 用 Docker**

完全绕开 fpk，见仓库根目录 README 的 Docker 部署一节。

## 安装测试

1. 把 `Gaze.fpk` 放到 fnOS 设备
2. 应用中心 → 手动安装（本地安装入口）
3. 端口填你想用的（默认 8787），安装完成后从桌面图标打开

## 已知待验证

- `app/ui/config` 里的桌面入口用的是 `type: url` + `port: ${wizard_port}`。不同 fnOS 版本对
  端口型入口的字段支持可能不同，首次在真机安装时请确认图标能正常打开页面。
- 这个 fpk 是**源码直跑**：依赖 `python312`，包内自带 `app/gaze` 与 `app/lib`，
  启动时不拉取任何镜像，也不需要外网。
