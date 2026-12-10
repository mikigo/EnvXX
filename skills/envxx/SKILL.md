---
name: envxx
description: |
  使用 EnvXX 管理免安装的 Python、Node.js、Go、JDK、Rust 运行时，以及在 EnvXX 仓库里新增一个工具 provider。
  当用户需要运行某个版本的 Python/Node/Go/Java/Rust、抱怨机器上没有装某种运行时、想把工具下载到本地目录而不是全局安装、
  需要给项目单独准备一套运行时、或者问"这个项目怎么加一个新工具"时使用。也适用于用户提到 envxx 命令、~/.envxx 目录、
  项目级 .envxx、portable/免安装运行时、绿色版工具、多版本并存、或希望删掉一个目录就等于卸载的场景。
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
  - Glob
  - Grep
---

# EnvXX

EnvXX 把一个工具的**官方免安装版**下载到一个 store 目录，按需调用。它不管依赖，不编译源码，不维护 lockfile：只负责"这个工具本身装在哪"。删掉 store 就等于卸载。

两件事：**用它**，或者**给它加工具**。

## 判断用户要哪一半

- 要跑 python/node/go/java、机器上没有、或者要指定版本 → 看「使用」。
- 要在 EnvXX 仓库里支持一个新工具、或者改一个已有 provider → 看「扩展」，细读 `references/adding-a-provider.md`。

不确定就看仓库里有没有 `envxx/providers/`：有就是后者。

## 使用

### 基本形状

```bash
envxx python3.11 -m pip install requests   # 没有 3.11 会先下载再执行
envxx node22 -v
envxx go1.27 version
envxx rust1.91 cargo --version
envxx claude                               # 应用类，写名字就行
```

选择器把工具名和版本连在一起写：`python3.11`、`node22`、`go1.27`、`jdk21`、`rust1.91`。别名也认：`golang1.27` 等于 `go1.27`，`java21` 和 `temurin21` 等于 `jdk21`，`nodejs22` 等于 `node22`，`rustc1.91` 等于 `rust1.91`。裸写工具名（`envxx node`）走的是子命令帮助，不会执行。

### 管理子命令

```bash
envxx <tool> search            # 远端有哪些版本
envxx <tool> search --all      # 完整历史（默认按版本线折叠）
envxx <tool> list              # 本地已下载
envxx <tool> install 3.11.9    # 只下载不运行
envxx <tool> install -U        # 忽略本地缓存，重新查询最新版
envxx <tool> where             # 入口的绝对路径
envxx <tool> update            # 升到最新（应用类）
envxx <tool> uninstall 3.11.18 # 应用类可简写 rm
```

列表一律**新版本在前**。`search` 对版本多的工具每行只显示最新补丁（Go 显示 `1.27.4` 而不是 1.27 线的全部）。

`rust search` 默认只列前 10 行，末尾提示 `N more, use --all`；`envxx rust search --all` 才是完整历史。这是 provider 在 `ToolSpec.search_limit` 里声明的事，其他运行时不设就不截断（`go search` 默认仍列出全部版本线）。

版本号也可以直接跟在选择器后面，管理命令放在其后：

```bash
envxx python3.12 install       # 等同 envxx python install 3.12
envxx python3.12 where         # 等同 envxx python where 3.12
envxx python3.12 list          # 版本无意义，等同 envxx python list
```

`list` 和 `search` 覆盖所有版本，所以选择器里的版本会被丢掉。

`install` 和第一次运行会先用 `downloads/` 里已下好的包：运行时归档名带版本，命中就不再请求版本列表、也不再下载。`-U` / `--update` 是唯一的绕过方式，用于检查并安装远端更新的补丁。

### 换入口

同一个工具的不同入口直接写名字：

```bash
envxx python3.11 pip install requests
envxx node22 npm run dev
envxx node22 npx create-vite
envxx go1.27 gofmt -l .
envxx rust1.91 cargo build
```

`envxx run` 是给脚本拼接用的等价写法：

```bash
envxx run python@3.11:pip --version
envxx run node@22:npm --version
```

**默认入口不要重复写。** JDK 的默认入口是 `java`，`envxx jdk21 --version` 对，`envxx jdk21 java --version` 会把 `java` 当参数传给 java 自己，报 `ClassNotFoundException`。同理 `envxx node22 node -v` 不成立。只有非默认入口（`pip`、`npm`、`javac`、`gofmt`）才需要显式写。

### 装进运行时的命令

`pip install` 装到某个 Python 里的控制台脚本，可以按名字跑：

```bash
envxx python3.11 pip install black
envxx python3.11 black .
```

前提是脚本确实在 `Scripts/`（Unix 的 `bin/`）里。名字没找到不会报错，而是按普通参数交给默认入口，所以 `envxx python3.11 script.py` 行为不变。副作用：如果当前目录恰好有个同名文件或包，Python 会按自己的规则处理它（例如 `envxx python3.11 envxx` 会去找 `./envxx/`）。

### 支持的工具

运行时（可多版本并存）：`python`、`node`、`go`、`jdk`、`rust`
应用（留最新即可）：`claude`、`opencode`、`cc-switch`、`xterm`、`wt`、`notepad--`、`marktext`、`dbeaver`、`git`、`dufs`

`xterm`、`wt`、`notepad--` 只有 Windows 版。`dbeaver` 支持 Windows 和 Linux，macOS 上会报不支持（官方只发 dmg）。`marktext` 三个平台都有。这些限制来自上游发了什么资产，不要假设它们跨平台。

`notepad--` 的 arm64 包只有部分版本附带，arm64 机器上能列的版本比 x64 少得多。`marktext` 的 v0.24 线还在 rc 阶段，会被过滤掉。

Python 的版本目录来自 Astral 的官方索引，覆盖 3.8 到 3.16 的全部构建，所以 `envxx python3.8 ...` 这类老版本也能直接装。索引 20MB、缓存一天，第一次查询会慢一些。

Rust 装的是官方**独立安装包**（不是 rustup）：`rust1.91` 直接给你 `rustc`、`cargo`、`rustdoc`、`rustfmt`、`cargo-fmt`、`clippy`。Windows x64 用 GNU 目标，自带 mingw 链接器，不用先装 Visual Studio；Windows arm64 只能 MSVC，需要本机有 VS C++ 工具链。x64 和 Linux arm64 最早能装到 1.19.0，arm64 的 Windows/macOS 最早 1.49.0，更早的版本列表里根本没有。没有 rustup 的 `rustup target add`，只有 host 自己的标准库。

### 只下载安装包的工具

`vscode`、`git`、`7zip`、`wechat`、`wecom` 是另一类：官方只发安装程序，没有绿色版。

`envxx wechat install` **下载后会自动打开安装程序**，装不装由用户点。文件落在 `downloads/`，命令先打印绝对路径。

脚本或 CI 里（stdio 不是终端）不会弹窗口，只打印路径，否则会卡住等人点。

不要告诉用户这几个工具"装好了"，也不要建议用 `envxx wechat` 直接运行——它们没有可运行的入口。

- `list` 显示已下载的安装包，`where` 给出文件路径。
- 没下载过时 `where` 会报错并提示先 `install`。
- 微信和企业微信的目录只有当前版本，`search` 只有一行；VS Code、Git 和 7-Zip 能列历史。
- Git 的版本号带重打包序号（`2.56.0.windows.4`），这是标识的一部分，不要截短成 `2.56.0` 去查。
- 这类工具不占 `tools/`，删 `downloads/` 里的文件就能清掉。


### 让工具直接可调用

```bash
envxx python3.10 set-path      # 生成 ~/.envxx/bin/python3.10.exe，bin 不在 PATH 时自动加进去
envxx bin                      # 列出已生成的命令
```

之后 `python3.10 script.py` 直接可用，不用每次加 envxx 前缀。

- `set-path` 默认**前置**，新加的目录才有机会生效；`--append` 放末尾。
- 已存在的条目不重排，重复执行是幂等的。
- shim 永远指向**全局** store：PATH 是机器级的，指向项目会在项目删除后失效。项目内对 runtime 执行 `set-path` 会报错，这是有意的。
- `set-path --remove` 删除 shim 或从 PATH 摘除目录；`envxx unset-path <dir>` 是它摘目录的专用写法，动词和 `envxx unset-env` 一致。

### 更新 envxx 自己

`envxx self-update` 按安装方式选上游：下载的二进制走 GitHub Releases 覆盖自身，`pip install` 的走 `pip install --upgrade`，pipx/uv tool 装的只打印对应命令（加 `--yes` 才代跑），源码并从 checkout 运行的直接拒绝并提示 `git pull`。`--check` 只看版本，`--dry-run` 只打印。

Windows 用改名法替换（旧文件挪成 `.old`，下次启动清扫），失败会把旧文件改回来；新二进制替换前先跑 `--version` 校验。终端里执行命令时如有新版本会在 **stderr** 提示一行，`ENVXX_NO_UPDATE_CHECK=1` 关闭，CI 自动不提示。

### 环境变量

`envxx set-env NAME VALUE` 写用户级环境变量（Windows 注册表、POSIX shell rc），`envxx unset-env NAME` 删除（`set-env --unset` 仍然可用），`--list` 查看。`PATH` 会被拒绝，必须用 `set-path` 以免整条覆盖。

写入后**已开的终端不会自动生效**，这是操作系统机制。提示里会给出立即刷新的命令。

### Store 位置

全局 store 按类型分两个目录：`~/.envxx/runtime/`（python、node、go、jdk、rust）和 `~/.envxx/app/`（其余所有）。`downloads/`、`cache/`、`.locks/` 也在全局，跨项目共用。

**只有运行时能进项目级。** 优先级：`ENVXX_HOME` → 从 cwd 向上找到的项目级 `.envxx`（仅 runtime） → `~/.envxx`。

**`envxx init` 现在只生成 `envxx.toml`**（从版本文件检测，或 `--python 3.11` 等显式指定），不创建 `.envxx`、不安装、不写 lock；下一步是 `envxx sync`。`envxx <runtime> install` 仍默认装进当前目录的 `./.envxx`，目录不存在时自动创建（含 `.project` 标记；已有 `.gitignore` 时追加 `.envxx/`，没有则只提示）。安装前先向上找已存在的 store，所以从子目录安装仍落在仓库根。查找在家目录和第一个含 `.git` 的目录停止。`-g` / `--global` 写到 `~/.envxx`，放在工具名前或后都认（`envxx -g python3.11 x.py`、`envxx python3.11 -g x.py`），但只在参数开头位置识别，之后的 `-g` 属于工具本身。

run 的优先级：项目有就用项目，项目没有再用全局，都没有才装进项目。`-g` 跳过前两步。

写命令时注意两点：

- 装 runtime 默认进项目，要进全局加 `-g`；装应用永远进全局，`-g` 无作用。
- `envxx <tool> list` 同时列两个 store，`store` 列标出来源；`list -g` 只看全局。用户问"为什么看不到某版本"，先看 `store` 列，或用 `-g` 确认。

### 项目环境（`envxx.toml`）

仓库可以把运行时版本声明下来：`envxx init` 从 `.python-version`、`.nvmrc`、`go.mod`、`rust-toolchain.toml` 等生成 `envxx.toml`（或用 `--python 3.11` 显式指定），`envxx sync` 安装并写 `envxx.lock`，`envxx sync --locked --offline` 用于 CI，`envxx status` 显示 requested/locked/installed 三方状态，`envxx exec -- <cmd>` 只在项目 runtime 的 PATH 下执行。`envxx sync --import` 等价于 init + sync。

`envxx.lock` 只锁运行时精确版本和原生 lock 的 sha256；语言包依赖仍由 `uv.lock`、`package-lock.json`、`Cargo.lock`、`go.sum` 负责。项目 runtime 本身就是隔离环境，不创建 venv。`sync` 会调用原生管理器：Python 用 pip/uv，Node 检测 npm/pnpm/yarn/bun，Go 用 `go mod download`，Rust 用 `cargo fetch`，JDK 用 Maven/Gradle wrapper。`-U` / `--update` 才会绕过 downloads 缓存去查新版本。`status` 会同时显示运行时和依赖锁的漂移（`--json` 给机器读）；`task`/`shell` 在项目环境里执行。

## 扩展：加一个工具

新增工具是填空：写一个 provider，登记进注册表，然后对着**真实的包结构**验证。`references/adding-a-provider.md` 有字段说明、平台映射、checksum 策略、测试写法和验证手法。

最短路径：

1. 读 `envxx/providers/git_provider.py`（GitHub release，zip 解包）和 `envxx/providers/go_provider.py`（清单自带 sha256）当模板。
2. 新建 `envxx/providers/<tool>_provider.py`，定义 `ToolSpec` 和 `Provider` 子类。
3. 在 `envxx/providers/__init__.py` 的 `_PROVIDER_TYPES` 登记，补 `__all__`。
4. 在 `tests/test_runtimes.py` 或 `tests/test_providers.py` 加用例，用假 payload，不联网。
5. 跑 `python -m pytest -q`，再做一次真实安装。

### 三条约定

**排序只在基类发生。** `_fetch_versions()` 返回什么顺序都行，`Provider.search()` 统一排成新版本在前。不要在 provider 里 `sort`。需要折叠时才覆写 `display_versions()`，用 `latest_per_line(self.search(), depth=N)`。

**先解包看一眼再写路径。** 顶层有没有目录决定 `strip_top`；二进制在 `bin/`、包根、还是 `Contents/Home/bin/`（macOS 的 JDK）决定 `entrypoints`。猜不出来。大包用 Range 读 zip 末尾的中央目录，或读 tarball 头几兆，不要下 200MB 确认。

**校验要么来自 API，要么指向校验文件。** `api_digest` 是 payload 自带 digest，`shasums_file` 是 `<hex>  <name>` 列表，`sha256_file` 是单行 hex。拿不到就写 `none`，别假装有。

## 常见坑

全是实际撞过的，按遇到概率排：

- **同名参数被当成脚本。** `envxx python3.12 install` 曾经在装完之后让 Python 去找名为 `install` 的文件。管理命令名要认得出来，见 `MANAGE_COMMANDS`。
- **默认入口重复写。** `envxx jdk21 java -version` 必然失败，见「换入口」。
- **macOS 的 JDK 是 bundle**：`Contents/Home/bin/java`，Windows/Linux 是 `bin/java`。
- **包的顶层目录不能猜。** Go 的顶层叫 `go`，ripgrep 12 之前还是平铺的，MinGit 也是平铺。
- **Adoptium 版本字段不一致**：`openjdk_version` 可能四段也可能 `27+35`，用 `semver` 再剥 `+`。
- **Git Bash 的 `test -f foo` 对 `foo.exe` 也返回真**，`basename` 会丢扩展名。
- **`hasattr` 判断可选方法**通常说明它该在基类里。

## 排障

按报错定位环节：

**`has no <name> at <path>`**：安装成功但找不到入口。对比报错里的 path 和实际目录（`envxx <tool> list` 给路径，或直接 ls）。多数是路径写错：顶层目录名不对，或 macOS bundle 多两层。改 `entrypoint_candidates()`，不要改安装逻辑。

**`can't open file` / `MODULE_NOT_FOUND` / `ClassNotFoundException`**：参数被当成脚本或模块名了。见「默认入口不要重复写」和「同名参数被当成脚本」。注意这类错误发生在**安装成功之后**，安装日志末尾已经打印过 `installed ...`，所以不是安装失败。

**`not available for <platform>`**：远端没有当前平台的构建。筛选条件太窄（只匹配 `unknown-linux-gnu` 而项目只发 `musl`），或平台映射写错。先 `search --all` 看版本，再看资产名。

**`checksum mismatch`**：下载内容和 digest 不符。检查是不是选了 `installer` 而不是 `archive`（Go 清单两种都有），或镜像返回了错误页。

**`GitHub API rate limit`**：等配额，或设 `GITHUB_TOKEN`。分页拉目录时最容易撞上。

## 环境

- Store 默认 `~/.envxx`，优先级见上。
- 镜像变量：`ENVXX_GITHUB_MIRROR`、`ENVXX_GITHUB_API`、`ENVXX_GITHUB_RAW`、`ENVXX_NODE_DIST`、`ENVXX_CCSWITCH_MIRROR`。Go 走 `dl.google.com`，JDK 走 Adoptium API，不在镜像范围内。
- GitHub 未登录限流 60 次/小时，设 `GITHUB_TOKEN` 提到 5000。
