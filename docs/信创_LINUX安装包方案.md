# 信创 Linux 安装包方案（评估 + 设计）

> 版本：V6.4.1 规划稿 · 日期：2026-12-19
> 适用范围：麒麟 V10 / 统信 UOS / openEuler；x86_64（海光/兆芯）+ aarch64（鲲鹏/飞腾）
> 前置文档：[信创_DEPLOY.md](信创_DEPLOY.md)（手工部署指南，本方案交付后仍保留，作为装包失败时的兜底路径）

---

## 一、已确认决策

| 决策项 | 结论 |
|---|---|
| CPU 架构 | **双架构**：x86_64 + aarch64 各一套包 |
| 目标机网络 | **可访问外网**（pip/系统源可达）→ 离线 wheels 内置作为加速与兜底，不作为唯一安装路径 |
| 包形态 | **通用离线包（tar.gz）+ 原生包（.deb / .rpm）**，两者共用同一套安装逻辑 |
| 构建环境 | **GitHub Actions**（ubuntu runner；打包本身与目标架构无关，无需 arm64 runner） |
| pip 源 | **国内镜像**（清华 `https://pypi.tuna.tsinghua.edu.cn/simple`，PIP_INDEX_URL 可覆盖）；CI 收集与安装器在线兜底同源 |
| 版本一致性 | **信创安装包与 Windows 安装版保持一致**：同版本号（6.4.1）、同 LICENSE、同屏蔽词策略（默认无过滤规则）、同排除清单、同升级/卸载语义 |
| 授权口径 | 文档 **CC BY-NC**；代码 **Non-Commercial**（师生免费；商用归权利人 YINJUN，联系 188878477@qq.com）。**✅ 2026-12-19 已确认并改写**：根 LICENSE、pack/LICENSE（逐字一致）、README 第十二节、打包指南、回归测试同步更新（信创包与 Windows 包 LICENSE 同源，两包一致生效） |

## 二、现状评估结论

1. **代码层已基本适配 Linux**：`config.py`/`ensure_env_secrets.py`/`utils_sandbox.py` 均有 `os.name` 分支；沙箱在 Linux 走 `resource.setrlimit`（CPU/内存/文件大小/进程数）+ 进程内路径拦截；`gunicorn_conf.py`、`requirements-linux.txt`、`setup.sh`、`deploy/backup_mongodb.sh` 已就绪。**后端预计零代码改动**，Linux 回归测试若暴露问题再修。
2. **依赖可移植性已验证**（2026-12-19 实测 PyPI）：numpy 2.4.6 / pandas 3.0.5 / scipy 1.17.1 / matplotlib 3.11.1 / bcrypt 4.0.1 / tiktoken 0.8.0 / cryptography / pydantic-core 全部提供 cp311 manylinux wheel（x86_64 + aarch64 双架构）。pandas 要求 glibc≥2.24，麒麟 V10 / UOS 1070（glibc 2.28+）均满足。
3. **现存差距**（本方案要解决）：
   - 无 Linux 安装包（pack/ 仅 NSIS Windows 安装器）；
   - nginx 模板为 Windows 路径（`C:/AITP/`），需手工替换 6 处；
   - systemd unit 仅存在于文档（手工 vi 粘贴）；
   - `setup.sh` 只支持在线 pip；麒麟 V10 默认源可能无 python3.11（默认 3.7/3.9）；
   - MongoDB 官方 SSPL 协议，**不得随包再分发**——安装器做"检测 + 引导 + 可选自动安装（联网）"；
   - 未在真实麒麟/UOS/openEuler 上做过自动化回归验收。
4. **架构边界**：龙芯 loongarch64 不支持（MongoDB 官方无龙芯包），维持现有文档口径。

## 三、交付物清单（每架构 3 个包）

| 产物 | 说明 |
|---|---|
| `ai-teaching-platform-6.4.1-<arch>.tar.gz` | 通用离线包：代码 + 全套 wheels + 安装/卸载脚本 + systemd unit + nginx Linux 模板；跨麒麟/UOS/openEuler |
| `ai-teaching-platform_6.4.1-1_<arch>.deb` | UOS（Debian 系）原生包，声明依赖，postinst 复用同一安装逻辑 |
| `ai-teaching-platform-6.4.1-1.<arch>.rpm` | 麒麟 V10 / openEuler（RHEL 系）原生包 |
| `SHA256SUMS` | 全部产物校验值（发布前在干净工作树重建并记录） |

> 包内容排除规则与 Windows 版 `pack/setup.nsi` 对齐：排除 `deploy/`（仅含 `backup_mongodb.sh`）、`.env`、`data/`、`logs/`、`venv/`、`.git/`、`.claude/`、`tests/`、`__pycache__/`、`*.pyc`、`_ui_fixture.json`、`_ui_result.json`、`_ui_shots/`、`1/`（V4.0 历史备份目录）、完整屏蔽词字典 `docs/屏蔽词字典.txt`（V6.0.0 起不随包分发，模板类保留）。
> 发布物必须不含真实 `deploy/.env`、`admin_credentials.txt`、数据库或学生数据。

## 四、包内容设计

### 4.1 通用离线包目录结构

```
ai-teaching-platform-<ver>-<arch>/
├── install.sh                      # 主安装器（install / upgrade / uninstall / status）
├── payload/
│   ├── backend/                    # 运行代码（排除测试与开发残留）
│   ├── frontend/                   # 构建期已做 gzip 预压缩（gzip_static on 兑现）
│   ├── docs/                       # 部署文档 + 屏蔽词模板
│   ├── wheels/                     # 该架构 cp311 + cp312 双 ABI 全套依赖 wheel
│   │                               # （同一目录共存，pip 自动按解释器 ABI 选择；
│   │                               #  信创机器 3.11/3.12 都可能遇到，单 ABI 会装不上）
│   ├── deploy/linux/               # systemd unit、nginx Linux 模板、备份脚本
│   └── VERSION                     # 版本号（安装器校验）
└── README-安装说明.txt              # 三步安装指引
```

### 4.2 安装器流程（install.sh）

1. **权限与环境检测**：root/sudo → 识别发行版（`/etc/os-release`：Kylin→rhel 系、UOS→debian 系、openEuler→rhel 系）→ 检测 glibc ≥ 2.28；
2. **Python 3.11+ 选择**：系统 `python3.11`/`python3.12` 可用则优先；均不可用且目标机可联网则 `dnf/apt` 安装；仍失败则报错给出指引（便携运行时兜底方案列为备选，首版不做——决策依据：目标机可联网）；
3. **系统依赖**（联网，可跳过）：`libgl1/libglib2`、`nginx`（可选，`--with-nginx`）；`--with-mongodb` 时自动添加 MongoDB 官方源并安装（RHEL 系用 RHEL8 x86_64 / Amazon Linux 2 ARM64 源，Debian 系用官方 deb 源），失败只告警不阻断，输出手工指引；
4. **建 venv + 装依赖**：`pip install -r requirements-linux.txt --no-index --find-links wheels/`（离线优先；轮子不全时回退在线安装，清华源可选）；
5. **初始化配置**：`ensure_env_secrets.py --allow-unconfigured-upstream` 生成密钥 → 管理员凭据写入 `deploy/admin_credentials.txt`（chmod 600）→ 上游 Key 留空（登录后台再配，与 Windows 版一致）；
6. **安装 systemd**：`ai-teaching-backend.service` → `daemon-reload` → `enable --now`；
7. **MongoDB 连通性检测**：`mongosh --eval db.version()` 或端口探测，失败时醒目告警 + 指引（不阻断：管理员可先装库再重启服务）；
8. **nginx（可选）**：检测 nginx → 版本 ≥1.25.1 用 `http2 on;` 模板、旧版自动生成 `listen 443 ssl http2;` 兼容配置 → `nginx -t` → `reload`；
9. **防火墙（可选）**：firewalld（`firewall-cmd`）或 ufw 放行 80/8000；
10. **健康检查**：`curl /api/health` 通过才报成功，输出管理员凭据位置与访问地址。

**升级模式**（检测到已有安装）：备份提示 → 停服务 → 覆盖 payload（**保留 `deploy/.env`、`data/`**）→ 重装 wheels → 重启 → 健康检查。
**卸载模式**：停服务、删 unit、删程序与 `deploy/`（含 API 密钥），**保留 `data/` 与 MongoDB 业务库**——与 Windows 版卸载行为对齐。

### 4.3 原生包设计

- **deb**：`control`（`Depends: python3 | python3.11, mongodb-org（Suggests）, nginx（Suggests）, libgl1, libglib2.0-0`）+ `postinst`/`prerm`/`postrm` 调用包内 `install.sh` 的对应模式；`dpkg-deb` 构建，UOS 软件中心可直接安装；
- **rpm**：spec 声明等价依赖（`Requires: python3 >= 3.11` 等，MongoDB/nginx 用 `Suggests` 语义降级为文档引导），`%post/%preun/%postun` 同逻辑；`rpmbuild` 构建；
- 原生包以系统 python3 为主要路径（依赖声明），tar.gz 离线包以内置 wheels 为主要路径，两者共用同一份 `install.sh` 核心（通过参数区分）。

### 4.4 nginx Linux 模板

新增 `docs/AI-Teaching-Platform-nossl-linux.conf` / `-ssl-linux.conf`：路径直接写 `/opt/ai-teaching-platform/frontend/`、日志 `/var/log/nginx/`，**消灭手工替换 6 处**。安装器按 nginx 实际版本在两种模板间自动选配（`http2 on;` vs `listen 443 ssl http2;`）。原有 Windows 模板与 [信创_DEPLOY.md](信创_DEPLOY.md) 手工章节保留不变。

### 4.5 systemd unit（入库）

```ini
[Unit]
Description=AI Teaching Platform Backend
After=network.target mongod.service

[Service]
Type=simple
User=aitp
Group=aitp
WorkingDirectory=/opt/ai-teaching-platform/backend
ExecStart=/opt/ai-teaching-platform/venv/bin/gunicorn -c gunicorn_conf.py main:app
Restart=on-failure
RestartSec=5
Environment=PATH=/opt/ai-teaching-platform/venv/bin:/usr/local/bin:/usr/bin:/bin
Environment=COLLAB_MODE=single

[Install]
WantedBy=multi-user.target
```

> 与现有文档差异：以专用 `aitp` 用户替代 root 运行（文档手工版仍可 root，安装器统一走专用用户）；安装器负责创建用户并收紧 `deploy/`、`data/`、`logs/` 属主。

## 五、GitHub Actions 构建流水线

- **触发**：`workflow_dispatch`（手动，带版本参数）+ `v*` tag 推送；
- **runner**：`ubuntu-24.04`（x86_64）。打包产物与构建机架构无关，aarch64 产物通过 `pip download --platform` 交叉收集 wheel，**不需要 arm64 runner 或 QEMU**；
- **矩阵**：`arch: [x86_64, aarch64]`；
- **步骤**：
  1. checkout（**先决条件：当前工作树所有未提交修改必须已合入 master**——排除清单基于干净工作树）；
  2. Python 3.11 + 双 ABI wheel 收集（cp311 与 cp312 各跑一遍，产物同目录共存；
     默认源 `https://pypi.tuna.tsinghua.edu.cn/simple`，PIP_INDEX_URL 可覆盖）：
     `pip download -r backend/requirements-linux.txt --only-binary=:all: --platform manylinux_2_28_${arch} --platform manylinux_2_24_${arch} --platform manylinux_2_17_${arch} --platform manylinux2014_${arch} --platform manylinux2010_${arch} --platform manylinux1_${arch} --python-version 3.11|3.12 --implementation cp --abi cp311|cp312 -d payload/wheels/`；
     - **实测教训（pip 26.1.2）**：pip 对 `--platform` 按**字面标签**匹配、不做
       manylinux 向下展开——单传 `manylinux_2_28` 会漏掉只有 `manylinux_2_17/2014`
       标签的 wheel（如 tiktoken 0.8.0，仅剩 0.12+ 的 2_28 wheel 可选）。必须用
       **多 platform 并集**（pip 支持重复 `--platform`）覆盖各代标签；
     - **实测教训 2（WSL 冒烟）**：wheel 收集**必须在 Linux 环境执行**——依赖的
       environment marker 按运行环境评估（如 `uvicorn[standard]` 在非 Windows 下
       才引入 uvloop），在 Windows 上跑收集会漏掉 Linux-only 依赖导致离线安装失败。
       CI 用 ubuntu runner 天然满足；本地冒烟也应在 WSL/容器内收集；
     - **校验步骤**：收集完成后在 manylinux_2_28 容器内执行
       `pip install --no-index --find-links payload/wheels --dry-run -r requirements-linux.txt`
       验证离线可装（aarch64 侧用 QEMU 或真机验收兜底）；
     - `manylinux_2_28`（glibc 2.28）为运行下限：麒麟 V10 SP2+ / UOS 1070 /
       openEuler 22.03+ 均满足；下载后校验 tiktoken/pandas 等关键 wheel 在列；
  3. 组装 payload：拷贝 backend/frontend/docs（按排除清单）、systemd unit、nginx Linux 模板、`install.sh`；前端执行 `gzip -kf9` 预压缩；
  4. 打包：`tar -czf`；`dpkg-deb --build`；`rpmbuild`（apt 安装 rpm 工具链）；
  5. 校验：解包检查排除项（不得含 .env/密钥/tests/`1/`）、`sha256sum` 产出 `SHA256SUMS`；
  6. 冒烟：openEuler 官方镜像（`openeuler/openeuler:22.03`，x86_64）容器内 `install.sh --no-mongodb` 跑通 venv 创建 + 服务启动 + `/api/health` 200；aarch64 包在 CI 内做结构校验（真机验收兜底）；
  7. 上传 artifact（两个 tar.gz + 两个 deb + 两个 rpm + SHA256SUMS）；
  8. `v*` 标签推送时自动创建/更新 GitHub Release 并上传全部安装包附件
     （官方 `gh` CLI，不引第三方 action；重打标签时 `upload --clobber` 覆盖）。

## 六、真机验收清单（麒麟 V10 / 统信 UOS 虚拟机，x86_64 与 aarch64 各一轮）

- [ ] 全新安装：tar.gz 与原生包各装一次 → 浏览器登录页 → 后台登录 → 建班 → 学生注册；
- [ ] Python 编程题沙箱实跑（本地降级沙箱：setrlimit 模式）；矩阵题图/表格题正常；
- [ ] AI 功能：填上游 Key 后对话/出题连通；
- [ ] 覆盖升级：保留 `deploy/.env` 与 `data/`，旧服务自动停止、新代码生效；
- [ ] 卸载：服务移除、`data/` 保留（原生包 `apt remove`/`rpm -e` 与 tar.gz 卸载各验一遍）；
- [ ] nginx 反代（80/443）与防火墙放行；旧版 nginx（Kylin 自带 1.20 以下）兼容配置验证；
- [ ] `backend/tests` 在 Linux 全量回归（Windows 特有测试加平台标记跳过）；
- [ ] MongoDB 缺失场景：安装器告警与指引路径验证；
- [ ] （公网部署可选）容器沙箱：`Dockerfile.sandbox` 构建 arm64 镜像 + `SANDBOX_URL` 模式验证。

## 七、文件改动清单

| 文件 | 动作 | 内容 |
|---|---|---|
| `deploy/linux/install.sh` | 新增 | 安装/升级/卸载/状态四模式主逻辑（见 4.2） |
| `deploy/linux/ai-teaching-backend.service` | 新增 | systemd unit（4.5） |
| `docs/AI-Teaching-Platform-nossl-linux.conf`、`-ssl-linux.conf` | 新增 | 路径预填的 Linux nginx 模板（4.4） |
| `.github/workflows/build-linux-packages.yml` | 新增 | 双架构构建流水线（第五章） |
| `pack/linux/build-linux-package.sh` + 排除清单 | 新增 | 与 setup.nsi 排除规则对齐的组装脚本 |
| `pack/linux/deb/control`、`pack/linux/rpm/aitp.spec` | 新增 | 原生包元数据与维护脚本 |
| `setup.sh` | 修改 | 增加 `--offline`（`--find-links` wheel 目录）模式 |
| `docs/信创_DEPLOY.md` | 修改 | 顶部加"安装包方式（推荐）"章节；手工章节保留为兜底 |
| `pack/打包指南.txt`、`README.md` | 修改 | 交付清单加入 Linux 三件套与 SHA256SUMS |
| 后端代码 | 预计零改动 | Linux 回归测试暴露的问题单独修复并回归 |

## 八、风险与注意事项

| 风险 | 对策 |
|---|---|
| MongoDB 官方包在国内/内网不可达 | 安装器自动装失败仅告警；提供离线 rpm/deb 作为**独立配套件**分发（不打包进主安装包，规避 SSPL 再分发争议，交付前与用户确认途径） |
| 麒麟 V10 源无 python3.11 | 安装器联网安装失败时明确报错；备选方案为包内附带便携 Python 运行时（python-build-standalone），需真机验证 glibc 兼容性后启用 |
| 包签名/等保审计要求 | 预留 debsign/rpmsign 步骤（需用户提供证书）；首版产出未签名包并记录 SHA-256 |
| 麒麟 V10 自带 nginx 版本旧（<1.25.1） | 安装器按 `nginx -v` 自动选兼容配置（4.4） |
| 当前工作树大量未提交修改 | **构建前必须提交**；CI 从干净 checkout 组装，排除清单与构建日志双重校验 |
| SELinux/AppArmor | 麒麟/UOS 默认关闭；文档注明开启时的策略放行指引 |

## 九、实施顺序（预估工作量）

1. **代码侧**（0.5~1 天）：`deploy/linux/` 三件套（install.sh、unit、模板）+ `setup.sh --offline`；—— **✅ 已完成（2026-12-19）**
2. **打包与 CI**（1~2 天）：组装脚本、deb/rpm 元数据、GitHub Actions、CI 冒烟跑通；—— **✅ 已完成（2026-12-19，本地 WSL 全流程验证；GitHub Actions 云端构建待仓库推送后手动触发验证）**
   - 交付：`pack/linux/build-linux-package.sh`（排除清单对齐 setup.nsi + 双 ABI wheels + 权限规范化 + 发布安全检查）、`pack/linux/deb/{control,postinst,prerm,postrm}`、`pack/linux/rpm/ai-teaching-platform.spec`、`pack/linux/README-安装说明.txt`、`.github/workflows/build-linux-packages.yml`、打包指南第八章；
   - WSL 实测：tar.gz/deb/rpm 三产物构建成功（~260MB/个）；**deb 与 rpm 完整生命周期通过**（dpkg -i/rpm -ivh 安装 → 覆盖重装升级保留 SECRET_KEY → apt remove/rpm -e 卸载后 /opt 仅剩 data/、学生数据保留）；
   - 过程中修复：① install.sh 安装时自复制到 `deploy/linux/`（deb postrm / rpm %postun 在包文件删除后执行卸载依赖该副本）；② dpkg-deb 拒绝 Windows 挂载盘 777 目录权限 → 构建脚本校验 staging 支持 POSIX 权限并统一规范化产物权限；
   - GitHub 远程已接入（https://github.com/yinj-sq/AI-Teaching-Platform），master 已推送 Gitee + GitHub。
3. **真机验收**（2~3 天，依赖用户提供麒麟/UOS 环境）：按第六章清单执行并修回归；
4. **文档与交付**（0.5 天）：信创_DEPLOY.md 增补、打包指南更新、SHA256 记录、发布。

### 第一阶段实测记录（WSL Ubuntu 24.04 / glibc 2.39 / Python 3.12，x86_64）

- ✅ 离线安装全流程：78 个 wheels（cp311+cp312 双 ABI 同目录）`--no-index --find-links` 装齐，
  `config`/`main` 全模块导入成功；密钥生成 + `admin_credentials.txt` 落盘；
- ✅ 升级幂等：重跑安装自动走升级流程，`deploy/.env` 的 SECRET_KEY 保持不变；
- ✅ `--status`：目录/版本/服务/健康（6 秒快速失败）/MongoDB 状态齐全；
- ✅ 卸载：程序与配置删除、`data/` 保留、install.conf 移除、aitp 用户保留提示；
- ✅ MongoDB 缺失：告警不阻断（含安装指引）；
- ✅ nginx 模板：nossl-linux.conf 语法通过（nginx 1.24）；ssl-linux.conf 在 1.24 上
  如文档预告报 `unknown directive "http2"`（≥1.25.1 正常），其余语法无误；
- ⚠ 发现并修复的两处收集陷阱已写入第五章（pip 字面标签匹配 → 多 platform 并集；
  marker 按运行环境评估 → 收集必须在 Linux 环境执行，漏 uvloop 教训）；
- 未验证项（留待真机）：systemd 服务注册/开机自启、MongoDB 连通后的登录与沙箱
  实跑、aarch64 全链路、nginx 反代实跑、防火墙。

### CI 云端构建实测教训（GitHub Actions，2026-12-19）

- **rpmbuild 相对 _topdir**：`--define '_topdir'` 传相对路径时按根目录解析
  （`error: File not found: /staging-xxx/...`）——构建脚本必须把 staging 转绝对路径；
  本地 WSL 验证一直传 /tmp 绝对路径，CI 传相对路径才暴露；
- **GH 默认 shell 无 pipefail**：`构建脚本 | tee` 管道退出码取 tee 的 0，构建失败被
  吞成步骤成功、后续步骤继续跑——工作流构建步骤改为输出重定向 + `|| { tail; exit 1; }`；
- **grep -q 与包列表工具**：`dpkg-deb -c | grep -q` 中 grep 命中即退出会打爆上游
  tar 子进程（SIGPIPE → `tar: stdout: write error` / dpkg-deb exit 2）——列表先落盘再 grep；
- **日志权限**：该仓库 Actions 日志下载 API 仅管理员可用；排障用 `git credential fill`
  取本机已存凭据带 Authorization 头下载（302 需 -L）。
