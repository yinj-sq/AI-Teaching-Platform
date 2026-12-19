Name:           ai-teaching-platform
Version:        @VERSION@
Release:        1
Summary:        AI Teaching Platform - 校园 AI 机房教学平台
License:        Non-Commercial (code); CC BY-NC 4.0 (docs)
URL:            https://github.com/yinj-sq/AI-Teaching-Platform
Packager:       YINJUN <188878477@qq.com>
BuildArch:      @ARCH@

Requires:       mesa-libGL
Requires:       glib2
Recommends:     nginx

%description
浏览器即可用的 AI 机房教学平台：作业布置/批改/学情分析、AI 对话、
Python 编程练习、Notebook、图片视频生成。
适用于麒麟 V10 / openEuler 等 RHEL 系信创系统。
代码 Non-Commercial 授权（师生免费，商用联系权利人）；
文档 CC BY-NC 4.0。

%pre
# 升级前停止旧服务（全新安装 $1==1 跳过）
if [ "$1" -ge 2 ] && command -v systemctl >/dev/null 2>&1 \
   && [ -f /etc/systemd/system/ai-teaching-backend.service ]; then
    systemctl stop ai-teaching-backend 2>/dev/null || true
fi
exit 0

%post
# 复用与通用离线包完全一致的安装流程（幂等：已装过自动走升级）
if [ -x /usr/lib/ai-teaching-platform/install.sh ]; then
    bash /usr/lib/ai-teaching-platform/install.sh --install-dir /opt/ai-teaching-platform
else
    echo "!! 安装器缺失：/usr/lib/ai-teaching-platform/install.sh" >&2
    exit 1
fi

%preun
# 最终卸载（rpm -e）前停止服务；升级（$1==1）由 %pre 已停
if [ "$1" -eq 0 ] && command -v systemctl >/dev/null 2>&1 \
   && [ -f /etc/systemd/system/ai-teaching-backend.service ]; then
    systemctl stop ai-teaching-backend 2>/dev/null || true
fi
exit 0

%postun
# 最终卸载（rpm -e，$1==0）时执行完整卸载（保留 data/ 与备份）；
# 升级（$1==1）不动数据
if [ "$1" -eq 0 ] && [ -x /opt/ai-teaching-platform/deploy/linux/install.sh ]; then
    bash /opt/ai-teaching-platform/deploy/linux/install.sh --uninstall --yes || true
fi
exit 0

%files
/usr/lib/ai-teaching-platform

%changelog
* Sat Dec 19 2026 YINJUN <188878477@qq.com> - @VERSION@-1
- 信创 Linux 安装包首发：通用离线包 tar.gz + 原生 deb/rpm，共用同一安装逻辑
