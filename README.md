# EnvXX

[![release](https://img.shields.io/github/v/release/mikigo/EnvXX?include_prereleases&sort=semver)](https://github.com/mikigo/EnvXX/releases)
[![license](https://img.shields.io/github/license/mikigo/EnvXX)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)

跨 Windows、Linux、macOS 的免安装运行时管理器。官方发布的绿色版下载到同一个目录，按需调用；删除目录即完成卸载。

```bash
envxx python3.11 install   # 装好后 python、pip 直接可用
envxx node22 install       # npm、npx 同样出现在 PATH 上
envxx go1.27 version
envxx claude
```

没有安装向导，不写注册表。运行时装完自动进入 PATH，用 `envxx use` 切换版本；应用通过 `envxx <name>` 调用。卸载时执行 `envxx path --remove-all` 并删除 `~/.envxx`，不留残留。

## 为什么做这个

配置一台新机器要重复同一套动作：下载 Python、Node、Go 和 JDK，确认架构，解压到某个位置，再配好 PATH。换一台机器，这套动作再来一遍。

EnvXX 把下载、解压和 PATH 配置收拢成几条命令，产物放在 `~/.envxx`。每个工具都是上游官方构建，没有二次打包；每个版本独占一个目录，多个版本可以并存，由 `envxx <tool><ver> use` 选择哪个在 PATH 上。

```bash
envxx path --remove-all && rm -rf ~/.envxx   # 卸载完成
```

## 安装

从 [Releases](https://github.com/mikigo/EnvXX/releases/latest) 下载对应平台的压缩包，解压后将二进制放入 PATH。

| 系统 | 压缩包 | 二进制 |
| --- | --- | --- |
| Windows x64 | `<版本>-windows-x64.zip` | `<版本>-windows-x64/envxx.exe` |
| Windows arm64 | `<版本>-windows-arm64.zip` | `<版本>-windows-arm64/envxx.exe` |
| Linux x64 | `<版本>-linux-x64.zip` | `<版本>-linux-x64/envxx` |
| Linux arm64 | `<版本>-linux-arm64.zip` | `<版本>-linux-arm64/envxx` |
| macOS Apple Silicon | `<版本>-macos-arm64.zip` | `<版本>-macos-arm64/envxx` |
| macOS Intel | `<版本>-macos-x64.zip` | `<版本>-macos-x64/envxx` |

`<版本>` 是 tag 去掉 `v`：tag `v1.8.0` 对应 `1.8.0-linux-x64.zip`。文件名带版本，`releases/latest/download/...` 这类固定路径无法使用，需要先查询 API：

```bash
version=$(curl -s https://api.github.com/repos/mikigo/EnvXX/releases/latest \
  | grep -o '"tag_name": *"v[^"]*"' | cut -d'"' -f4); version=${version#v}
curl -L -o envxx.zip "https://github.com/mikigo/EnvXX/releases/latest/download/${version}-linux-x64.zip"
unzip envxx.zip
chmod +x "${version}-linux-x64/envxx" && sudo mv "${version}-linux-x64/envxx" /usr/local/bin/
```

二进制是自包含的：typer、rich、httpx 都打在里面，目标机器不需要安装 Python。

Linux 二进制要求 glibc 2.17 以上（CentOS/RHEL 7、Ubuntu 16.04 及更晚）。这个下限由打包所用的 python-build-standalone 解释器决定，与构建机的 glibc 无关，因此麒麟 V10（2.31）、统信 UOS、Ubuntu 20.04 都能直接运行，无需在这些系统上编译。

从源码安装：

```bash
pip install -e .
```

## 快速上手

```bash
envxx python3.11 -m pip install requests   # 本地没有 3.11 会先下载
envxx node22 -v
envxx go1.27 version
envxx jdk21 --version
envxx rust1.91 cargo --version
```

工具名和版本连在一起写：`python3.11`、`node22`、`go1.27`、`jdk21`、`rust1.91`。别名也认：`golang1.27`、`java21`、`temurin21`、`nodejs22`、`rustc1.91`。

显式 `install` 会把该版本放到 PATH 最前面，新开的终端里 `python` 就是它。同一工具再装其他版本会替换旧条目，已装版本仍保留在磁盘上，`envxx python3.10 use` 可随时切回。

## 支持的工具

### 运行时

多个版本可以并存，`python3.11` 和 `python3.12` 各占一个目录。

| 工具 | 版本写法 | 入口 | 来源 |
| --- | --- | --- | --- |
| Python | `python3.11`、`python3.11.9` | `python`、`pip` | python-build-standalone |
| Node.js | `node22`、`node22.14.0` | `node`、`npm`、`npx` | nodejs.org LTS |
| Go | `go1.27`、`go1.27.4` | `go`、`gofmt` | go.dev |
| JDK | `jdk21`、`java21` | `java`、`javac`、`jar` | Adoptium Temurin |
| Rust | `rust1.91`、`rust1.91.0` | `rustc`、`cargo`、`rustdoc`、`rustfmt`、`cargo-fmt`、`clippy-driver`、`cargo-clippy` | static.rust-lang.org 独立安装包 |

### 便携应用

解包即用，保留最新版即可。

| 工具 | 版本写法 | 入口 | 来源 |
| --- | --- | --- | --- |
| Claude Code | `claude` | `claude` | Open VSX |
| opencode | `opencode` | `opencode` | GitHub Release |
| CC Switch | `cc-switch` | `cc-switch` | GitHub Release |
| MobaXterm | `xterm` | `xterm` | mobatek.net |
| Windows Terminal | `wt` | `wt`、`WindowsTerminal` | GitHub Release |
| Notepad-- | `notepad--3.9`、`ndd3.9` | `notepad--` | GitHub Release |
| MarkText | `marktext0.23`、`mt0.23` | `marktext` | GitHub Release |
| DBeaver | `dbeaver` | `dbeaver` | GitHub Release |
| dufs | `dufs` | `dufs` | GitHub Release |

### 安装器应用

只下载并打开安装程序，是否安装由用户决定。EnvXX 不代为安装，因为这类软件会写入 Program Files，无法做到删除目录即卸载。

| 工具 | 版本写法 | 来源 |
| --- | --- | --- |
| Git for Windows | `git` | git-scm.com |
| VS Code | `vscode`、`code` | update.code.visualstudio.com |
| 7-Zip | `7zip`、`7z` | 7-zip.org |
| 微信 | `wechat`、`weixin` | pc.weixin.qq.com |
| 企业微信 | `wecom`、`wechatwork` | work.weixin.qq.com |

## 用法

### 管理版本

```bash
envxx <tool> search            # 远端有哪些版本
envxx <tool> search --all      # 完整历史（默认每个版本线只显示最新补丁）
envxx <tool> list              # 本地已下载
envxx <tool> install 3.11.9    # 只下载不运行（运行时会进 PATH）
envxx <tool> install -U        # 忽略本地下载缓存，重新查询最新版
envxx <tool> use 3.11          # 切换 PATH 指向的版本（仅运行时）
envxx <tool> update            # 升到最新（应用类）
envxx <tool> where             # 入口的绝对路径
envxx <tool> uninstall 3.11.18 # 删除某个版本（应用类可简写 rm）
```

版本号也可以直接跟在工具名后面：

```bash
envxx python3.12 install       # 等同 envxx python install 3.12
envxx python3.12 where         # 等同 envxx python where 3.12
envxx python3.12 list          # 版本无意义，等同 envxx python list
```

所有列表都是新版本在前。`search` 每个版本线只显示最新补丁，`--all` 才是全部。

`install` 和第一次运行会先检查 `downloads/`：运行时的归档文件名里已经带版本，命中就跳过版本查询和下载，直接解压。需要确认远端是否有更新的补丁时，用 `-U` / `--update` 绕过缓存；否则 `envxx python3.10` 在有 3.10 缓存时不会请求远端。

`uninstall` 删除的如果是 PATH 上的版本，会自动切换到剩下的最新版本；一个都不剩时，将该工具从 PATH 移除。

Windows 上可能有程序正占用某个版本的文件——典型情况是编辑器里的 rust-analyzer 把工具链的 `rustc_driver-*.dll` 映射进了进程。此时目录无法删除，但可以改名。`install`、`--force` 和 `uninstall` 会把旧目录改名为 `<版本>.retired`：新版本照常安装，占用方继续使用旧路径，下次启动 `envxx` 时清理。`.retired` 目录不算已安装版本，`list` 中看不到。只有连改名也失败（目录名本身被占用）时才报错，并提示关闭占用程序。

### 运行工具

未安装的版本会在第一次调用时自动下载：

```bash
envxx python3.11 script.py     # 需要时先装 3.11，再执行
```

这种隐式下载不会修改 PATH（运行脚本不等于将版本设为默认），只会提示 `envxx python3.11 use`。修改 PATH 的动作只有 `install` 和 `use`。

应用直接写名字：

```bash
envxx claude
envxx node -v                  # 参数会原样传给 node
```

裸的工具名（`envxx node`）显示子命令帮助，不执行。

### 其他入口

Python 带 `pip`，Node 带 `npm`、`npx`，Go 带 `gofmt`，Rust 带 `cargo` 和几个 `rust-*` 工具：

```bash
envxx python3.11 pip install requests
envxx node22 npm run dev
envxx node22 npx create-vite
envxx go1.27 gofmt -l .
```

默认入口不需要重复写。JDK 的默认入口是 `java`，所以 `envxx jdk21 --version` 即可，不需要写成 `envxx jdk21 java --version`。

`envxx run` 是脚本中拼接命令的等价写法：

```bash
envxx run python@3.11:pip --version
envxx run node@22:npm --version
```

### 装完直接用

`install` 之后，该运行时的全部命令都可以直接调用：

```bash
envxx python3.10 install       # -> ~/.envxx/runtime/python/3.10.22
python -c "import sys; print(sys.version)"
pip install requests
```

具体加入哪些目录由每个工具声明的入口决定：

| 工具 | Windows | Linux / macOS |
| --- | --- | --- |
| Python | `runtime/python/<ver>`、`.../Scripts` | `runtime/python/<ver>/bin` |
| Node.js | `runtime/node/<ver>` | `runtime/node/<ver>/bin` |
| Go | `runtime/go/<ver>/bin` | 同左 |
| JDK | `runtime/jdk/<ver>/bin` | `bin`；macOS 是 `Contents/Home/bin` |
| Rust | `runtime/rust/<ver>/bin` | 同左 |

同一个工具只有一个版本能占用 `python`、`node` 等命令名，因此**最后一次安装或 `use` 的版本生效**：装 3.11 会把 3.10 的目录从 PATH 替换掉，不会同时保留两份。已安装的其他版本仍在磁盘上，切换方式：

```bash
envxx python3.10 use           # 把已安装的 3.10 设为当前版本
envxx python list              # 标出哪个版本 (on PATH)
```

只有显式 `install` 和 `use` 会修改 PATH。第一次运行时才下载的版本不会修改 PATH，只提示一条 `envxx python3.11 use`；`ENVXX_HOME` 被设置时也不修改（用于沙箱或 CI，不应改动真实环境）。

Windows 的 python-build-standalone 归档把 pip 作为模块提供，`Scripts/` 是空的。`install` 会用归档里 pip 自带的启动器模板就地生成 `Scripts/pip.exe`、`pip3.exe`，因此 `pip` 和 `python` 一样在装完后直接可用；旧版本目录重新执行一次 `install` 即可补上。

应用（claude、dufs、marktext 等）不进入 PATH：它们的入口文件名不一定等于命令名（MobaXterm 的程序名为 `MobaXterm_Personal_26.6.exe`），请继续用 `envxx claude` 调用。

管理这些条目：

```bash
envxx path                     # 列出 PATH（绝对路径），标出哪些目录属于哪个运行时
envxx path -s                  # 系统级 PATH
envxx path --sync              # 按已安装的版本重建（手工删过目录、或迁移机器后）
envxx path --remove-all        # 一次性摘掉所有 envxx 管理的目录
envxx path --clean             # 清理 2.x 遗留的 ~/.envxx/bin
```

`envxx set-path <dir>` / `envxx unset-path <dir>` 仍可手动增删任意目录，与运行时的自动管理互不影响。

PATH 是机器级的：执行 `rm -rf ~/.envxx` 前先运行 `envxx path --remove-all`，否则会留下指向不存在目录的条目。

### 更新 envxx 自己

```bash
envxx self-update            # 更新
envxx self-update --check    # 只看有没有新版
envxx self-update --dry-run  # 只打印会做什么
```

更新源按安装方式自动选择：

| 怎么装的 | 从哪里更新 |
| --- | --- |
| 下载的二进制 | GitHub Releases，覆盖自身 |
| `pip install envxx` | `pip install --upgrade envxx` |
| `pipx install envxx` | 提示 `pipx upgrade envxx`，加 `--yes` 才代跑 |
| `uv tool install envxx` | 提示 `uv tool upgrade envxx`，加 `--yes` 才代跑 |

从源码 checkout（含 editable 安装）会直接拒绝，并提示使用 `git pull`。

Windows 上正在运行的 exe 不能覆盖，但可以改名：旧文件先改名为 `envxx.exe.old`，新文件顶替，`.old` 在下次启动时删除。替换失败会自动恢复旧文件，不会留下无法运行的 envxx。新二进制会先执行一次 `--version` 校验，校验不通过则不替换。

终端里执行普通命令时，如有新版会在 stderr 提示一行；设置 `ENVXX_NO_UPDATE_CHECK=1` 关闭，CI 环境自动不提示。

### 环境变量

```bash
envxx env                      # 用户级环境变量（默认）
envxx env -u                   # 同上，显式写 --user
envxx env -s                   # 系统级（machine）环境变量；只在 Windows 有
envxx path                     # 用户级 PATH，标出哪些目录由 envxx 管理
envxx path -s                  # 系统级 PATH
envxx set-env FOO bar          # 用户级：Windows 写注册表，其他平台写 shell rc
envxx unset-env FOO            # 删除（等价 set-env FOO --unset）
envxx set-env FOO --unset      # 旧写法，仍然可用
envxx set-env --list           # 看 envxx 设过哪些
```

`env` / `path` 只读；`-s` / `--sys` / `--system` 切换到系统级。读取不需要管理员权限，写入（`set-env --system`、`set-path --system`）才需要。

Windows 上两者展示注册表中的完整内容。POSIX 的 shell 环境在启动时由 rc 文件拼出，文件本身无法描述其他程序设置了什么，因此那里 `env` 只列 envxx 写入的变量，`path` 只列 envxx 写入 PATH 块的目录，并会注明这一点。

`PATH` 会被拒绝——整条替换会丢失其他所有条目，请使用 `set-path`。每次写入前，旧值备份到 `~/.envxx/.backup/`。POSIX 上 envxx 只维护一个带标记的块（`# >>> envxx: PATH >>>`），块外的 PATH 内容原样保留。

改动对新终端生效，已打开的终端保留旧环境；命令会打印免重开的刷新方法。

### 一个 store

所有内容都在 `~/.envxx`，没有项目级副本，也没有 `-g`：在任何目录里安装都进入同一个 store，新开的终端立刻可用。需要更换位置时使用 `ENVXX_HOME`，它会将整个 store 指向别处（沙箱、CI），此时 PATH 不会被改动。

## 存储

```
~/.envxx/
├── runtime/      python、node、go、jdk、rust（会出现在 PATH 上）
├── app/          claude、dufs、marktext……（用 envxx <tool> 调用）
├── downloads/    下载缓存，支持断点续传
├── cache/        远端版本列表，缓存、过期后条件请求验证
├── .backup/      每次改环境变量或 PATH 前的旧值
├── .update/      self-update 的临时解包目录
└── .locks/       并发安装时的锁
```

`ENVXX_HOME` 可以修改位置。2.x 的 `bin/`（启动器 shim）已经移除：每次启动会自动把 `~/.envxx/bin` 从 PATH 摘掉并删除该目录（目录被占用的旧启动器留到下次），`envxx path --clean` 可手动再执行一次。

## 行为说明

### Python

版本目录来自 Astral 的官方索引（`releases.astral.sh`，uv 使用的也是这个源）。一次请求返回全部 500 多个构建，覆盖 3.8 到 3.16——GitHub release API 只列仍在维护的版本线，3.8/3.9/3.10 在那里查不到。索引约 20 MB，缓存一周；过期后先发条件请求，未变化则不重新下载。每个构建都带 sha256，下载时校验。

同一版本有多个构建变体时优先 `install_only_stripped`：它与 `install_only` 是同一个解释器，只是缺少调试符号，Windows 上 3.11 为 25 MB（`install_only` 为 49 MB）。旧构建没有 stripped 版本时自动回退到 `install_only`。

### JDK

只列 17 以上的 LTS 线加上最新特性版本；Adoptium 仍在发布 Java 8 和 11，但默认展示只是噪音。默认版本是最新版本，需要 LTS 时写 `jdk21`。macOS 上的包是 bundle，入口在 `Contents/Home/bin/java`，EnvXX 会自动定位。

### Rust

与 rustup 不同，这里安装官方**独立安装包**（standalone），不安装 rustup 管理的工具链：从 `static.rust-lang.org/dist` 按组件下载 `rustc-<版本>-<host>.tar.xz`、`cargo`、`rust-std`、`rustfmt`、`clippy`、`rust-src` 和（Windows GNU 上的）`rust-mingw` 七个包，按 rust 官方 installer 的方式合并到版本目录根下。七个包合计约 157 MB；将整包 `rust-<版本>-<host>.tar.xz` 下载后再挑组件约需 290 MB。差额主要是 `rust-docs`（解包后约 600 MB）、LLVM 工具和 rust-analyzer 的压缩体积，这些都不安装。安装后约 980 MB，删除目录即卸载。

`rust-src` 是标准库源码，解压到 `lib/rustlib/src/rust`，rust-analyzer 依靠它回答 `can't load standard library from sysroot`，安装后即可使用。手工制作绿色版通常要另下 `rustc-<版本>-src.tar.xz`（263 MB，完整编译器源码）再改成这个目录名；上游另外发布的 `rust-src` 组件（打包 5.7 MB，解压约 70 MB）内容一致且跨平台通用，因此直接使用组件。它是 toolchain 的一部分而非可选项：早先安装的版本目录缺少这份源码时，`install` 会识别为不完整并补上缺失组件。

Windows x64 使用 **GNU** 目标（`x86_64-pc-windows-gnu`），自带 mingw 链接器，安装后即可执行 `rustc` / `cargo build`，不需要机器预装 Visual Studio。Windows arm64 没有 GNU 构建，只能使用 MSVC，链接需要本机安装 Visual Studio C++ 工具链，与 rustup 的默认行为相同。

每个平台可安装的最早版本由上游发布决定：x64（Windows/Linux/macOS）和 Linux arm64 从 `1.19.0` 起提供 `.tar.xz`；arm64 Windows 和 arm64 macOS 从 `1.49.0` 起才有构建。更早的版本不会出现在列表中，`install` 会直接报错，而不是下载到一半才返回 404。

与 rustup 的另一项差别是**不追加 target**：只包含 host 自身的标准库。需要交叉编译时，请自行补充 `rust-std-<target>`。

### 版本显示

版本较多的工具（Go、JDK、Node、Rust）默认每个版本线只显示一行——`1.27.4` 而不是 1.27 的每个补丁，`search --all` 列出全部补丁。

Rust 的历史有一百多行，即使折叠到每个版本线也只显示最前 10 行，末尾提示剩余数量；`envxx rust search --all` 给出完整列表。这个 10 行上限由 provider 自己声明（`ToolSpec.search_limit`），其他运行时未设置则不截断——Go 默认仍列出全部版本线。

### Git for Windows

使用官方安装器（`Git-*.exe`），与下载页一致。安装器会配置 shell 集成和凭据管理器，这是安装器自身的行为，不属于 EnvXX。

版本号带重打包序号——`2.56.0.windows.1` 到 `.4` 是同一个上游版本的四个不同构建，因此保留完整 tag。`search` 每个上游版本只显示最新一次重打包，`--all` 全部列出。

版本列表使用 tags 接口（约 200 KB），不下载 releases（翻到底约 9 MB）。tags 不带资产信息，因此 arm64 以上游第一次发布 arm64 安装器的版本 `2.47.1` 作为下限，x64 有完整历史。

### 安装器应用

```bash
envxx wechat install
```

下载到 `downloads/`，打印绝对路径，然后打开安装程序。是否安装、如何安装由用户决定。关闭窗口不会丢失文件，随时可以再次打开。

stdio 不是终端时（脚本、CI）不会弹出窗口，只打印路径，避免流水线卡在等待用户点击。

`list` 报告 `downloads/` 中有什么，而不是解包内容，因为这类工具不会创建 `runtime/` 或 `app/` 条目。`where` 打印安装包路径。重复 `install` 不会重新下载。

微信和企业微信没有版本历史——页面上只挂当前版本，因此 `search` 只有一行。VS Code 和 7-Zip 可以列出多个版本。

### pip 安装的控制台脚本

装进运行时 `Scripts/`（或 `bin/`）的脚本可以按名字调用：

```bash
envxx python3.11 pip install black
envxx python3.11 black .
```

找不到的名字会作为普通参数透传，因此 `envxx python3.11 script.py` 的行为不变。

## 配置

### 镜像

默认指向国内可用的镜像。海外或走代理的环境用 `ENVXX_NO_MIRROR=1` 一次关闭全部默认镜像；将单个变量置空只关闭对应项，显式赋值则覆盖默认值：

| 变量 | 默认值 | 覆盖范围 |
| --- | --- | --- |
| `ENVXX_GITHUB_MIRROR` | `mirrors.ustc.edu.cn/github-release` | Temurin 的 JDK、Git for Windows、DBeaver 等 GitHub Release 资产 |
| `ENVXX_PBS_DIST` | `cdn.npmmirror.com/binaries/python-build-standalone` | python-build-standalone 的构建包 |
| `ENVXX_NODE_DIST` | `mirrors.ustc.edu.cn/node` | nodejs.org/dist（索引、资产、SHASUMS256） |
| `ENVXX_RUST_DIST` | `mirrors.ustc.edu.cn/rust-static/dist` | static.rust-lang.org/dist（组件包和 `.sha256`） |
| `ENVXX_GITHUB_API` | 无（官方） | api.github.com |
| `ENVXX_GITHUB_RAW` | 无（官方） | raw.githubusercontent.com |
| `ENVXX_CCSWITCH_MIRROR` | `dl.ccswitch.io` | CC Switch 自己的 CDN |

`ENVXX_GITHUB_MIRROR` 支持两种形态，按顺序尝试，均失败后回落到官方源：`<mirror>/<owner>/<repo>/<tag>/<file>`（USTC 这类路径重写）和 `<mirror>/<owner>/<repo>/releases/download/<tag>/<file>`（gh-proxy 这类前缀代理）。因此同一个变量既适合镜像站，也适合 `https://gh-proxy.com`。

默认值按 httpx 实测选择，而非 curl。以下两点需要说明：

- `mirrors.cloud.tencent.com` 不可用。它对 Python 的 TLS 指纹返回 567 质询页（988 字节的脚本），curl 能通过，httpx 不能，因此不在默认值中。
- USTC 的 python-build-standalone 目录只是 302 跳回 github.com，没有自己的缓存，因此 Python 走 npmmirror，其余走 USTC。

镜像未覆盖的内容：opencode、dufs、CC Switch、7-Zip、Windows Terminal、Notepad--、MarkText 在 USTC 上没有镜像，`envxx self-update` 也没有（mikigo/EnvXX 不在镜像站中）。这些仍直连 github.com。

校验和始终优先从发布方获取，镜像只提供字节：镜像不能用自己的摘要替代上游摘要。

### 下载连接数

大于 8 MB 的文件默认使用 4 条连接分段下载（`ENVXX_DOWNLOAD_CONNECTIONS` 可调，设为 `1` 关闭）：

```bash
ENVXX_DOWNLOAD_CONNECTIONS=8 envxx python3.12 install
```

分段仅在服务端支持 Range 时启用，不支持则回退到单流。对并发限流的镜像（USTC 即如此，4 条连接只放行 1 条）在第一次收到 429 后改用单流，并在本次运行中记住该 host，后续文件不再探测。

### 限流

GitHub API 未登录每小时 60 次，设置 `GITHUB_TOKEN` 可提高到 5000。元数据缓存一周，过期后用 `If-None-Match` / `If-Modified-Since` 重新验证，命中 `304` 时不重新下载。大文件支持断点续传，分段下载的分片状态也能跨进程续上。

## 各工具的细节

**CC Switch** —— 官方 CDN 只放 v4.0.29 之后的文件，老版本仍从 GitHub 获取：先试镜像，404 后回落。版本列表走 tags 接口（每页几十 KB），不下载 releases（每页几 MB）。

**MobaXterm** —— 没有 API。下载地址中的构建号无法从版本号推出，列表由抓取下载页得到。changelog 有完整历史，但只有最新两个稳定版挂链接；旧版本标记为 `archived`，安装时明确报错，而不是给出死链。仅支持 Windows。

**Windows Terminal** —— 只收稳定通道。预览版通过 `prerelease` 标记和 `WindowsTerminalPreview` 资产前缀双重过滤，即使某个预览版漏打标记也会被排除。版本号为四段（`1.25.3131.0`）。两个入口：`wt` 是命令行（分屏、开新标签），`WindowsTerminal` 是 GUI。

**Notepad--** —— 只收 Windows 便携包。macOS 资产是 `.dmg` 安装镜像，Linux 资产停在 v3.8 且命名不统一，都不适合便携 store。arm64 包只有部分版本附带，因此 arm64 上 `search` 只列真正有对应资产的版本。

**MarkText** —— Electron 应用，Windows 和 macOS 有 zip，Linux 有 tar.gz。压缩包是扁平的：`marktext.exe` 和 Electron 运行时文件位于根目录，没有外层文件夹，因此不剥层。发布候选（`v0.24.0-rc.*`）会被过滤。它提供 `SHA256SUMS.txt`，下载时校验。

**DBeaver** —— Windows 有 zip，Linux 有 tar.gz，macOS 只有 dmg；dmg 是安装镜像，因此 macOS 上明确报不支持。压缩包解开是单个 `dbeaver/` 目录，内含 JRE（约 194 MB），安装时剥掉这层目录。

**dufs** —— 默认使用 [mikigo/dufs-shadcn-assets](https://github.com/mikigo/dufs-shadcn-assets) 替换自带界面。资源包在第一次运行时下载到 `~/.envxx/tools/dufs/.assets`。自行指定 `--assets` 时以用户的为准；其他参数原样透传给 dufs。资源包获取失败时静默退回自带界面，不会让命令失败。

**Claude Code** —— 走 Open VSX 而不是官方 VS Code 市场。两边是同一批构建（大文件字节一致），但 Open VSX 提供无需登录的 REST API。opencode 和 CC Switch 直接使用 GitHub Release 中的官方压缩包。

## 开发

需要 Python 3.10+。

```bash
pip install -e ".[dev]"
python -m pytest -q
```

平台相关代码（shell rc 文件、注册表、桌面打开方式）只有实际运行在对应系统上才会走到。单机只能覆盖一个平台，因此提供交叉开关：

```bash
PYTHONPATH=tests python -m pytest -q -p cross_platform --cross-platform=linux
```

三种取值：`windows`、`linux`、`macos`。CI 在 Ubuntu 和 Windows 上各跑一遍，本地的 `--cross-platform` 用于推送前确认另一半。

添加工具只需编写一个 provider 并注册，命令行解析由注册表驱动，无需修改。运行时只要声明 `entrypoints`，安装后进入 PATH 的目录会从入口所在位置自动推导（`Provider.path_directories`），无需额外配置。步骤见 `skills/envxx/references/adding-a-provider.md`。

## 发布

版本号只写在一处：`envxx/__init__.py`。`envxx --version` 读它，`pyproject.toml` 通过 `dynamic = ["version"]` 读它，发布包名来自 tag。

tag 是同一个数字的第二份拷贝，两者可能漂移。为此有两道保险：

```bash
scripts/release.sh --dry-run   # 读 __version__，显示将要打的 tag
scripts/release.sh --push      # 打 tag 并推送，剩下交给 CI
```

脚本要求工作区干净、tag 不重复，版本号从代码读取而不是手工输入。CI 在 tag 触发时还会比对 tag 和 `__version__`，不一致直接失败，版本号不匹配的包无法发布。手动触发（`workflow_dispatch`）没有 tag 可比，会跳过这项检查。

Linux 的两个 job 不使用 runner 自带的 Python 打包，而是下载固定版本的 python-build-standalone。原因：`actions/setup-python` 安装的是基于镜像 glibc 编译的解释器，22.04 runner 产出的 `libpython3.12.so.1.0` 要求 `GLIBC_2.35`，在麒麟 V10（2.31）上连 `--version` 都无法运行。python-build-standalone 不论宿主是什么都按 glibc 2.17 编译，因此下限由它决定。workflow 中固定 tag 和 sha256：浮动版本会在某次重打包后悄悄抬高下限，而这个问题只在旧系统上才会暴露。`tests/test_cli.py` 读取 workflow，防止退回使用 runner 的 Python。

Linux 使用 `scripts/envxx-linux.spec` 而不是命令行参数，因为还要完成一件命令行做不到的事：不打包系统库（`exclude_system_libraries()`）。`pydantic_core` 依赖 `libgcc_s.so.1`，PyInstaller 会把它解析为构建机 `/usr/lib` 下的那份——Ubuntu 22.04 的 libgcc 本身要求 `GLIBC_2.35`，即使解释器降到 2.17 也无法弥补。打包进去反而有害：PyInstaller 会把 `_MEIPASS` 放进子进程的 `LD_LIBRARY_PATH`，这份 libgcc 会覆盖系统自带的，导致 `envxx node22` 加载 runner 的 libgcc 而不是系统库。libgcc 每个 glibc 发行版都有，按照 manylinux 的约定属于不应打包的系统库；`libpython` 例外，它不在 `/usr/lib` 下，来自固定版本的 python-build-standalone，必须随二进制分发。

`glibc floor` 步骤会解出产物中所有 `.so`，读取最高 `GLIBC_` 符号版本，超过 2.17 就让构建失败。runner 无法真正在旧 glibc 上运行，因此采用测试而不是实际运行。2.1.1 就是在这一步被拦下的——没有它，这个包会再次发布出去。

## 许可证

[Apache-2.0](LICENSE)
