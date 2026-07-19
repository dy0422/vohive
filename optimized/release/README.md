# VoHive V2.2 Rekey 优化版安装包

本目录中的脚本用于升级现有 Debian VoHive 安装。发布压缩包还包含经过
T-Mobile 实网验证的 `linux/amd64` 完整 VoHive 可执行文件。

## 升级

```bash
tar -xzf vohive-v2.2-rekey.1-linux-amd64.tar.gz
cd vohive-v2.2-rekey.1-linux-amd64
sudo ./install.sh
```

安装器会先备份当前程序、配置和 systemd 单元，再校验新程序 SHA-256、
原子替换并重启服务。启动失败时会自动恢复原程序。

## 回滚

安装成功后终端会打印本次备份目录。需要恢复时执行：

```bash
sudo /opt/vohive/backups/rekey-optimized-YYYYMMDD-HHMMSS/rollback.sh \
  /opt/vohive/backups/rekey-optimized-YYYYMMDD-HHMMSS
```

本发布包不包含 `config.yaml`、数据库、短信/通话记录、SIM 身份、Telegram
Token 或任何用户密码。
