AI 教学平台 V6.4.1 —— Linux（信创）安装包
==========================================
适用：麒麟 V10 / 统信 UOS / openEuler；x86_64（海光/兆芯）与 aarch64（鲲鹏/飞腾）
注意：龙芯（loongarch64）因 MongoDB 官方不支持而无法部署。

【三步安装】
  1. 解压    tar -xzf ai-teaching-platform-6.4.1-<架构>.tar.gz
  2. 进入    cd ai-teaching-platform-6.4.1-*
  3. 安装    sudo ./install.sh --with-nginx --with-mongodb
             （直接 sudo ./install.sh 也可；--with-nginx 启用反向代理，
              --with-mongodb 尝试联网安装 MongoDB）

  装完浏览器打开 http://服务器IP/（未启用 nginx 时带 :8000），
  管理员账号密码：cat /opt/ai-teaching-platform/deploy/admin_credentials.txt

【常用命令】（在解压目录执行）
  sudo ./install.sh --status             查看服务与健康状态
  sudo ./install.sh --upgrade            升级（自动保留配置与数据）
  sudo ./install.sh --uninstall --yes    卸载（保留学生数据与备份）
  sudo systemctl restart ai-teaching-backend    重启后端
  sudo journalctl -u ai-teaching-backend -f     实时看日志

【原生包】
  UOS（Debian 系）：sudo dpkg -i ai-teaching-platform_6.4.1-1_arm64.deb
  麒麟/openEuler ：sudo rpm -ivh ai-teaching-platform-6.4.1-1.aarch64.rpm
  安装流程与 tar.gz 完全一致；卸载用 apt remove / rpm -e（同样保留数据）。

【说明】
  - 包内自带全部依赖 wheel，离线优先安装，无需 pip 源；联网环境自动兜底；
  - 未装 MongoDB 时安装器只告警并给指引（不阻断）；上游 AI 密钥登录后台再填；
  - 沙箱默认为本地降级模式（局域网教学可接受；公网部署建议 Docker 容器沙箱）；
  - 详细文档：/opt/ai-teaching-platform/docs/信创_DEPLOY.md

【授权】
  代码：Non-Commercial（教师学生免费；商用须经权利人 YINJUN 书面授权，
        联系 188878477@qq.com）
  文档：CC BY-NC 4.0（署名-非商业性使用，署名 YINJUN）
  Copyright (c) 2026 YINJUN
