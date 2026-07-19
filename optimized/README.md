# VoHive V2.2 Rekey 优化版

## 优化内容

此版本修复 T-Mobile ePDG 下每约 30 分钟发生一次的 Child SA Rekey 失败：

- 修复前：`CREATE_CHILD_SA` 返回 `NO_PROPOSAL_CHOSEN`，短间隔重试后重建隧道。
- 根因：`REKEY_SA` 和旧 Child SA Delete 错用了出站 SPI。
- 修复后：两处通知均使用本端接收 ESP 流量的入站 SPI，符合 RFC 7296。

修复的可审查源码提交位于
[`dy0422/swu-go@5ee5cf3`](https://github.com/dy0422/swu-go/commit/5ee5cf389ba1a1ef645b69fb7c67973ea6e8ab6e)，
本仓库同时保存了可直接应用的邮件格式补丁：
[`patches/0001-fix-swu-use-inbound-SPI-for-Child-SA-rekey.patch`](patches/0001-fix-swu-use-inbound-SPI-for-Child-SA-rekey.patch)。

## 实网验证

- 环境：Debian、Quectel EC25 身份、T-Mobile US、VoWiFi/ePDG。
- 2026-07-19 17:51:33 CST 首次定时 Child SA Rekey 成功。
- ePDG 返回 256 字节响应，解密得到 4 个有效载荷。
- Rekey 后 VoHive API、IMS 注册和短信轮询持续正常。
- 未再出现 `NO_PROPOSAL_CHOSEN` 或隧道重建。

## 仓库内容

- 根目录：完整 VoHive 上游源码。
- `optimized/patches`：底层 SWU 修复补丁。
- `optimized/release`：二进制升级、自动备份和回滚工具。
- `optimized/telegram-bot`：中文 Telegram Bot V2.2 完整脱敏源码。
- GitHub Releases：线上验证过的 `linux/amd64` 完整二进制包和校验文件。

## 安装与回滚

从 [Releases](https://github.com/dy0422/vohive/releases/tag/v2.2-rekey.1)
下载 `vohive-v2.2-rekey.1-linux-amd64.tar.gz` 和 `SHA256SUMS`，先验证：

```bash
sha256sum -c SHA256SUMS
```

再解压并运行包内的 `install.sh`。安装器仅升级已有 VoHive，不覆盖配置、
数据库或 Telegram Bot，并会为当前程序创建带时间戳的私有备份。详细步骤见
[`release/README.md`](release/README.md)。

## Telegram Bot V2.2

Bot 支持中文菜单、短信收发与一键回复、来电与语音留言、北京时间显示、
设备健康检查、受限自动重连、联系人、定时短信、摘要、审计与本地备份。

进入 `optimized/telegram-bot` 后运行 `install.sh`，再从
`config.env.example` 创建本机 `config.env`。真实 Token、用户/群组 ID、
VoHive 密码和设备 ID 必须只保存在目标主机，禁止提交到 Git。

## 构建说明

本仓库保留完整公开 VoHive 源码和底层修复补丁。发布二进制来自正在运行的
VoHive V2.2 `linux/amd64` 构建，经精确指令级修复并通过实网 Rekey 验证。
该生产构建引用了标记为 `(devel)` 的私有 VoWiFi/QMI 模块，因此公开源码
目前不能生成字节完全一致的二进制；Release 提供的是已验证的精确程序，
而补丁提供完整、可审查和可移植的源码修改。

## 隐私与许可

仓库和发布包不包含用户配置、数据库、短信/通话记录、SIM 身份、设备序列号、
电话号码、Telegram Token、Chat ID 或密码。VoHive 主体继续遵守根目录的
PolyForm Noncommercial License 1.0.0；底层补丁遵守对应项目许可证。
