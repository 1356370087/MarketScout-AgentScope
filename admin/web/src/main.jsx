import React, { lazy, Suspense, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Alert,
  App,
  Avatar,
  Breadcrumb,
  Button,
  Card,
  ConfigProvider,
  Layout,
  Menu,
  Result,
  Space,
  Spin,
  Typography,
} from 'antd'
import zhCN from 'antd/locale/zh_CN'
import {
  ApiOutlined,
  AuditOutlined,
  BarChartOutlined,
  ControlOutlined,
  DashboardOutlined,
  DeploymentUnitOutlined,
  ExperimentOutlined,
  SafetyCertificateOutlined,
  TeamOutlined,
} from '@ant-design/icons'
import { BrowserRouter, Link, Route, Routes, useLocation } from 'react-router-dom'
import { api, useData, Load } from './shared'
import { Overview, Tools, Operations, Usage, Audit } from './operations'
import { Configurations, Configuration } from './configurations'
import { Models, Members } from './management'
import './style.css'

const authPages = {
  login: lazy(() => import('./auth-center/login')),
  consent: lazy(() => import('./auth-center/consent')),
  'change-password': lazy(() => import('./auth-center/changePassword')),
  error: lazy(() => import('./auth-center/error')),
}
const modules = {
  '/admin': [Overview, DashboardOutlined],
  '/admin/configurations': [Configurations, ControlOutlined],
  '/admin/models': [Models, ApiOutlined],
  '/admin/tools': [Tools, SafetyCertificateOutlined],
  '/admin/operations': [Operations, DeploymentUnitOutlined],
  '/admin/usage': [Usage, BarChartOutlined],
  '/admin/members': [Members, TeamOutlined],
  '/admin/audit': [Audit, AuditOutlined],
}
function Console() {
  const identity = useData('/api/iam/auth/me')
  const menus = useData(identity.data?.status === 'active' ? '/api/iam/admin/menus' : null)
  const { pathname } = useLocation()
  const [collapsed, setCollapsed] = useState(() => window.matchMedia('(max-width: 991px)').matches)
  const { message } = App.useApp()
  if (identity.error?.status === 401) {
    return (
      <Result
        title="请登录 MarketScout"
        extra={
          <Button
            type="primary"
            href={'/api/auth/oidc/start?returnTo=' + encodeURIComponent(pathname + location.search)}
          >
            使用邮箱登录
          </Button>
        }
      />
    )
  }
  if (!identity.data) return <Load query={identity}>{() => null}</Load>
  if (identity.data.status !== 'active')
    return <Result status="403" title="账号尚未开通" extra={<a href="/pending">查看审批状态</a>} />
  return (
    <Load query={menus}>
      {(items) => {
        const menu = items.filter((item) => modules[item.path])
        const path = pathname.replace(/\/$/, '')
        const selected = menu.find(
          (item) =>
            item.path === path ||
            (item.path === '/admin/configurations' && path.startsWith(item.path + '/')),
        )
        const own = identity.data
        const props = { user: own, has: (code) => own.permissions.includes(code) }
        const Page =
          selected &&
          (path.startsWith('/admin/configurations/') ? Configuration : modules[selected.path][0])
        const saved = sessionStorage.getItem('odr.workspace-return.' + own.id)
        const back =
          saved &&
          /^\/(research|knowledge|documents|settings|intelligence|usage|account)(\/|\?|$)/.test(saved) &&
          !saved.includes('\\')
            ? saved
            : '/research/new'
        return (
          <Layout className="console">
            <Layout.Sider
              className="console-sider"
              width={226}
              breakpoint="lg"
              collapsedWidth={0}
              collapsible
              collapsed={collapsed}
              onCollapse={setCollapsed}
            >
              <div className="brand">
                <ExperimentOutlined />
                <strong>MarketScout</strong>
                <button
                  className="close-menu"
                  aria-label="关闭管理导航"
                  onClick={() => setCollapsed(true)}
                >
                  ×
                </button>
              </div>
              <Menu
                onClick={() => {
                  if (window.matchMedia('(max-width: 991px)').matches) setCollapsed(true)
                }}
                theme="dark"
                mode="inline"
                selectedKeys={[selected?.path]}
                items={menu.map((item) => {
                  const Icon = modules[item.path][1]
                  return {
                    key: item.path,
                    icon: <Icon />,
                    label: <Link to={item.path}>{item.label}</Link>,
                  }
                })}
              />
            </Layout.Sider>
            <Layout>
              <Layout.Header className="console-header">
                <Space>
                  <Button
                    className="mobile-menu"
                    aria-label="切换管理导航"
                    aria-expanded={!collapsed}
                    onClick={() => setCollapsed(!collapsed)}
                  >
                    菜单
                  </Button>
                  <Breadcrumb
                    items={[{ title: '平台管理' }, { title: selected?.label || '工作空间' }]}
                  />
                </Space>
                <Space>
                  <a href={back}>研究工作台</a>
                  <Avatar size="small">{(own.display_name || own.email)[0]}</Avatar>
                  <span>{own.display_name || own.email}</span>
                  <Button
                    type="text"
                    onClick={async () => {
                      try {
                        await api('/api/auth/logout', 'POST')
                        location.assign('/login')
                      } catch (e) {
                        message.error(e.message)
                      }
                    }}
                  >
                    退出
                  </Button>
                </Space>
              </Layout.Header>
              <Layout.Content className="console-main">
                <Typography.Title level={2}>{selected?.label || '管理工作空间'}</Typography.Title>
                {Page ? (
                  <Page key={path} {...props} id={path.split('/')[3]} />
                ) : path === '/admin' && menu.length ? (
                  <div className="shortcuts">
                    {menu.map((item) => (
                      <Card key={item.path}>
                        <Link to={item.path}>{item.label}</Link>
                      </Card>
                    ))}
                  </div>
                ) : (
                  <Alert type="warning" showIcon title="当前账号没有此页面的访问权限" />
                )}
              </Layout.Content>
            </Layout>
          </Layout>
        )
      }}
    </Load>
  )
}
createRoot(document.getElementById('root')).render(
  <ConfigProvider
    locale={zhCN}
    theme={{
      token: {
        colorPrimary: '#21675f',
        colorBgLayout: '#f4f6f7',
        borderRadius: 7,
        fontFamily: 'Inter, "Microsoft YaHei", sans-serif',
      },
      components: {
        Layout: { siderBg: '#162b35', triggerBg: '#162b35' },
        Menu: { darkItemBg: '#162b35', darkItemSelectedBg: '#23574f' },
      },
    }}
  >
    <App>
      <BrowserRouter>
        <Suspense fallback={<Spin />}>
          <Routes>
            {Object.entries(authPages).map(([path, Page]) => (
              <Route key={path} path={'/auth-center/' + path} element={<Page />} />
            ))}
            <Route
              path="/auth-center/cli"
              element={
                <Result
                  status="info"
                  title="将本次授权交给命令行"
                  subTitle="复制回调地址，粘贴到刚刚发起登录的 MarketScout 命令行窗口。"
                  extra={
                    <Button type="primary" onClick={() => navigator.clipboard.writeText(location.href)}>
                      复制回调地址
                    </Button>
                  }
                />
              }
            />
            <Route path="/admin/*" element={<Console />} />
          </Routes>
        </Suspense>
      </BrowserRouter>
    </App>
  </ConfigProvider>,
)
