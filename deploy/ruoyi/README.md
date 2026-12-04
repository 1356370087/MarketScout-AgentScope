# 若依统一身份与管理后台

管理端基于 RuoYi-FastAPI v2.0.0 的 React 认证页面和 Ant Design 6。独立的 Python 服务加载该版本的 OIDC 协议控制器，构建时校验固定提交的源包 SHA-256。MarketScout 的账号管理适配器使用若依的用户、身份主体、角色和菜单表。运行、知识权限、配置发布与账本操作由业务 API 执行。

## 环境

使用根目录未跟踪的环境文件提供远程 PostgreSQL 和 Redis 配置。生产使用同一个 HTTPS 公开根地址作为浏览器入口、OIDC Issuer 和回调来源。反向代理需要保留请求 Host。若依使用专用 Redis 逻辑库；部署前从应用网络检查连通性。签名密钥加密材料、令牌摘要 Pepper、两个 OAuth 客户端凭据及现有邮件摘要密钥分别保存。变量格式见根目录 `.env.example`。

## 迁移与切换

1. 先在独立命名的远程验收库运行以下步骤。向命令进程注入该库的 `IAM_DATABASE_URL` 与相应的本地配置。在每个环境中，若依表建在该环境业务数据库的 `ruoyi` schema 内。使用异步 Agent Teams 时，专用 Worker 环境文件也须设置 `IAM_IDENTITY_PROVIDER=ruoyi`。
2. 创建 `0026_ruoyi_identity` 的结构，预演用户、角色、用户角色、角色权限和一次性邮件令牌的迁移。预演在同一事务内比较双向差集，然后回滚。账号的 OIDC 主体使用现有业务 UUID。源表及历史审计保留。

   ```powershell
   $env:PYTHONPATH = 'src;.'
   uv run alembic upgrade head
   uv run python -m security.ruoyi.migration
   ```

3. 在维护窗口暂停新研究准入、账号和权限写入，排空在途运行。复核预演结果，再执行 `uv run python -m security.ruoyi.migration --apply`。正式导入在一笔事务中登记切换完成标记；重复执行会读取已有标记。此前有效的旧会话只用于核对待恢复研究的原始授权，用户须重新登录。
4. 先启动身份阶段。它提供若依认证中心，同时让现有页面使用新的会话。新装空库在导入内置角色后，可从 `/setup` 初始化管理员，再发布第一份平台配置。邮箱注册开关和 SMTP 参数取自生效配置。默认拒绝未配置的公开注册，生产邮件使用 SMTP。

   ```powershell
   docker compose -f docker-compose.yaml -f deploy/compose.ruoyi.yaml up -d --build
   ```

5. 检查公开根地址的 `/.well-known/openid-configuration`、公开密钥和身份服务的内部 `/readyz`。用原账号核对原研究、权限和配额。验收成功后增加管理页面覆盖。

   ```powershell
   docker compose -f docker-compose.yaml -f deploy/compose.ruoyi.yaml -f deploy/compose.ruoyi-admin.yaml up -d
   ```

页面回退时去掉最后一个覆盖文件并重建代理，工作台与旧后台继续使用已迁入的身份。开放写入前可在原应用配置下恢复旧 IAM；新账号和授权写入后应在若依侧修复，避免使用旧快照覆盖新记录。生产切换须独立安排维护窗口、备份和数据核对。

## 本地开发

业务 API 在 2024 端口运行。用 `python deploy/ruoyi/prepare.py .runs/ruoyi/upstream` 准备已校验的独立若依源树。为其创建 Python 3.13 环境，在源树内安装 `requirements-pg.txt`、`pwdlib[argon2]`、`aiosmtplib`、`email-validator` 与 `httpx`。将项目的 `src` 和该源树加入该进程的 `PYTHONPATH`，将工作目录设为 `.runs/ruoyi`，向该进程注入身份和 Redis 配置。执行 `python -m security.ruoyi.provision` 登记客户端、资源和首把签名密钥，然后运行 `uvicorn security.ruoyi.server:create_app --factory --port 9099 --no-access-log`。

在 `admin/web` 执行 `corepack pnpm install --frozen-lockfile`、`corepack pnpm build`、`corepack pnpm exec vite preview --port 3001`。在工作台的 `frontend/.env.local` 设置 `frontend/.env.example` 所列联调变量后启动 Next.js。浏览器访问同一公开根地址的 `/admin` 和 `/research/new`。联调使用 `localhost` 作为浏览器主机名，与登记的回调完全匹配。

## 脚本身份

直接调用研究 API 的脚本使用用户授权码和 PKCE。以下命令通过系统浏览器取得本人的授权，把短期访问令牌和轮换用的刷新令牌保存到指定的新文件。该文件属于本地运行数据。

```powershell
uv run python -m security.ruoyi.client --issuer https://替换为公开主机名 --output .runs/ruoyi-user.json
```

研究验收脚本的 `--credentials-file` 可以读取此文件并轮换令牌。测试 Web 会话时使用浏览器登录。管理员变更授权或停用账号后，使用已有访问令牌、刷新令牌和打开的事件流复核撤销效果。

## 回归验证

`uv run pytest admin/tests` 验证资源令牌、数据迁移、事件流撤权和暂停研究恢复。PostgreSQL 用例使用两个显式连接变量。将 `RUOYI_TEST_DATABASE_URL` 指向完成身份导入的独立验收库，将 `RUOYI_EMPTY_TEST_DATABASE_URL` 指向已执行结构迁移、尚未导入身份的空验收库。空库用例的用户、资料和授权行随事务回滚。浏览器验收使用现有的 `frontend/e2e/iam.spec.ts`，在测试进程设置 `PLAYWRIGHT_BASE_URL`、`E2E_ADMIN_EMAIL` 和 `E2E_ADMIN_PASSWORD`。
