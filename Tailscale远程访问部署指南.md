# Tailscale 跨局域网远程访问部署指南（Linux Docker 版）

| 项目 | 内容 |
| --- | --- |
| 适用场景 | 自己及少数固定远程同事跨局域网访问 Linux 上的 RAG 服务 |
| 接入方式 | 方式 1：绑定 Tailscale 虚拟网卡直连（**零 Python 代码改动**、零公网端口暴露） |
| 依赖配置 | `compose.yaml`（已支持 `RAG_DOCKER_BIND_HOST` 与 `restart: unless-stopped`） |

---

## 1 方案原理与安全说明

- **为什么安全**：Docker 只把 `18000` 端口绑定到 Linux 的 Tailscale 虚拟网卡 IP（`100.x.y.z`），**物理网卡不监听、不开放任何公网端口**；`minio`、`milvus`、`etcd` 继续完全隔离在 Docker 内部网络中。
- **为什么不建议绑定 `0.0.0.0` 再靠 `ufw` 拦截**：在 Linux 上，Docker 默认会直接修改 `iptables` NAT 规则并**绕过 `ufw` 防火墙**。直接将 `RAG_DOCKER_BIND_HOST` 设为 Tailscale 虚拟 IP 是最彻底、无绕过风险的做法。
- **为什么零代码改动**：Tailscale 的 WireGuard 隧道本身已提供端到端加密；同事通过 `http://rag-server:18000` 访问时，浏览器 `Origin` 与服务端看到的协议/主机完全一致，现有登录、同源校验与上传检索全部开箱即用。

---

## 2 Linux 服务端部署步骤

### 步骤 1：安装并登录 Tailscale

在部署 RAG 服务的 Linux 服务器上执行：

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --hostname=rag-server
```

按终端提示打开链接登录你的 Tailscale 账号，完成后获取服务器的 Tailscale 虚拟 IPv4 地址（形如 `100.x.y.z`）：

```bash
tailscale ip -4
```

### 步骤 2：在 Tailscale 网页控制台完成两项关键设置

打开 [Tailscale Admin Console](https://login.tailscale.com/admin/machines)：
1. **开启 MagicDNS**（DNS 页面）：同事可直接用 `rag-server` 访问，无需记 IP。
2. **关闭服务器密钥过期（必做）**：在 Machines 列表中找到 `rag-server` → 点击右侧菜单 → **Disable key expiry**，避免 180 天后服务器自动离线失联。

### 步骤 3：配置 Docker 开机等待 Tailscale 就绪（防止重启绑定失败）

由于容器绑定了 Tailscale 虚拟 IP，为防止 Linux 重启时 Docker 早于 `tailscaled` 启动而报错，给 `docker.service` 加一条启动顺序依赖：

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo tee /etc/systemd/system/docker.service.d/wait-tailscale.conf >/dev/null <<'EOF'
[Unit]
After=tailscaled.service
Wants=tailscaled.service
EOF

sudo systemctl daemon-reload
```

### 步骤 4：配置绑定地址、密钥并启动 RAG 服务

进入 Linux 上的 RAG 项目目录：

1. **生成内部存储凭证**（首次部署执行）：
   ```bash
   python3 scripts/init_storage_env.py
   ```
2. **配置模型与 API 密钥（`.env.docker`）**：
   确保已填好嵌入/重排/视觉/对话模型配置；如需支持脚本或外部程序调用，配置一个强随机 `RAG_API_KEY`：
   ```dotenv
   RAG_REQUIRE_LOGIN=true
   RAG_API_KEY=请替换为32位以上随机密钥
   ```
3. **配置 Compose 绑定到 Tailscale IP（项目根目录 `.env`）**：
   将下面 `100.x.y.z` 替换为步骤 1 中 `tailscale ip -4` 的输出：
   ```bash
   cat >> .env <<'EOF'
   RAG_DOCKER_BIND_HOST=100.x.y.z
   RAG_DOCKER_PORT=18000
   EOF
   ```
4. **启动整套服务并验证监听范围**：
   ```bash
   docker compose up -d --build --wait
   docker compose ps
   # 确认只监听在 100.x.y.z:18000，而不在 0.0.0.0
   ss -tlnp | grep 18000
   ```
   验证健康检查：
   ```bash
   curl -s http://100.x.y.z:18000/health
   ```

---

## 3 同事接入与最小权限隔离（ACL）

### 3.1 拉同事接入（二选一）

- **小团队（2–5 人固定成员）**：邀请加入同一个 Tailnet（免费版即可满足小团队日常使用）。
- **外部合作同事**：在 Machines 列表对 `rag-server` 点 **Share**，只共享这一台节点，对方看不到你网络内的其他设备。

### 3.2 配置 Tailscale ACL（限制同事仅能访问 RAG，不能连 SSH）

在 Tailscale 控制台 → **Access Controls** 中参考如下最小权限策略（替换邮箱后保存）：

```json
{
  "groups": {
    "group:rag-users": [
      "colleague1@example.com",
      "colleague2@example.com"
    ]
  },
  "tagOwners": {
    "tag:rag-server": ["you@example.com"]
  },
  "acls": [
    {
      "action": "accept",
      "src": ["you@example.com"],
      "dst": ["tag:rag-server:*"]
    },
    {
      "action": "accept",
      "src": ["group:rag-users"],
      "dst": ["tag:rag-server:18000"]
    }
  ]
}
```

> 给服务器打上标签后生效：`sudo tailscale up --hostname=rag-server --advertise-tags=tag:rag-server`。

---

## 4 同事端怎么使用

同事在自己的电脑（Windows / macOS / Linux）上安装并登录 Tailscale 后，即可像在局域网一样直接访问：

1. **网页工作台（上传文档、查看进度、检索与看原图）**：
   - 打开 `http://rag-server:18000/docs`（若未启用 MagicDNS 则用 `http://100.x.y.z:18000/docs`）。
   - 每位同事注册自己的独立账号，服务端按账号隔离各自的“最近检索”对话记录。
2. **在线接口调试页（Swagger）**：
   - 打开 `http://rag-server:18000/api-docs`，点 `Authorize` 填入 `RAG_API_KEY`。
3. **程序 / 命令行调入库与检索接口**：
   - 入库索引：`POST http://rag-server:18000/v1/documents`（请求头带 `X-API-Key`）
   - 查询进度：`GET http://rag-server:18000/v1/documents/{document_id}?task_id={task_id}`
   - 知识检索：`POST http://rag-server:18000/v1/search`（请求头带 `X-API-Key`）

---

## 5 运维检查与常见排查

1. **检查是否为 P2P 高速直连**：
   在同事电脑终端运行：
   ```bash
   tailscale ping rag-server
   ```
   - 显示 `via <对端公网IP:端口>`：说明已打通 P2P 高速直连；
   - 长期显示 `via DERP(...)` 且延迟 > 200ms（常见于严格公司 NAT 防火墙）：上传大 PDF 会偏慢，后续可在国内轻量云服务器部署私有 DERP 中继节点加速。
2. **防误删与每日热备**：
   当前版本所有登录账号默认均可删除文档/知识库，小团队请约定由指定管理员维护删除操作，并建议在 Linux 上通过 `cron` 每日备份 SQLite：
   ```bash
   # 示例：安全热备 SQLite 到宿主机备份目录
   mkdir -p /var/backups/rag
   docker compose exec -T rag python -c "
   import sqlite3, datetime
   dst = f'/tmp/rag-{datetime.date.today()}.sqlite3'
   src_conn = sqlite3.connect('/data/rag.sqlite3')
   dst_conn = sqlite3.connect(dst)
   src_conn.backup(dst_conn)
   dst_conn.close(); src_conn.close()
   "
   docker compose cp rag:/tmp/rag-$(date +%F).sqlite3 /var/backups/rag/
   docker compose exec -T rag rm -f /tmp/rag-$(date +%F).sqlite3
   ```
3. **本机访问提醒**：
   将 `RAG_DOCKER_BIND_HOST` 设为 `100.x.y.z` 后，在 Linux 本机访问服务时请使用 `http://100.x.y.z:18000`（不再监听 `127.0.0.1:18000`）；容器内部健康检查仍访问容器内 `127.0.0.1:8000`，不受影响。
