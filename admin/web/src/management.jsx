import { useState } from 'react'
import { Button, Card, Input, Space, Tabs, Tag } from 'antd'
import { useNavigate } from 'react-router-dom'
import {
  ActionButton,
  api,
  Bar,
  column,
  Editor,
  enc,
  Grid,
  iam,
  Load,
  platform,
  scopeName,
  scopeOptions,
  Status,
  useData,
} from './shared'

export function Models({ has }) {
  const models = useData(platform + '/models'),
    keys = useData(platform + '/credentials')
  const [dialog, setDialog] = useState(null)
  const navigate = useNavigate(),
    global = has('platform.credentials.manage')
  const scope = { name: 'scope', label: '范围', required: true, options: scopeOptions(global) }
  const keyFields = [
    { name: 'name', label: '凭据名称', required: true },
    { name: 'provider', label: '提供商', required: true },
    scope,
    { name: 'secret', label: '密钥', required: true, kind: 'password' },
  ]
  const modelFields = [
    { name: 'name', label: '配置名称', required: true },
    scope,
    { name: 'alias', label: '模型别名', required: true },
    { name: 'model', label: '提供商模型名', required: true },
    { name: 'endpoint', label: 'API 地址' },
    {
      name: 'credential',
      label: '调用凭据',
      required: true,
      options:
        keys.data?.items.filter((x) => !x.disabled).map((x) => ({ label: x.name, value: x.id })) || [],
    },
    { name: 'info', label: '能力、价格与 Token 上限（JSON）', kind: 'text', required: true },
  ]
  return (
    <>
      <Bar>
        <Button type="primary" onClick={() => setDialog({ type: 'model' })}>
          新增模型
        </Button>
        <Button onClick={() => setDialog({ type: 'key' })}>新增凭据</Button>
      </Bar>
      <Card title="生效模型">
        <Load query={models}>
          {(data) => (
            <Grid
              rowKey={(r) => r.revision_id + r.name}
              rows={data.items}
              columns={[
                column('模型别名', 'name'),
                column('提供商模型', 'provider_model'),
                column('范围', 'scope', scopeName),
                column('部署', 'deployment'),
                column('操作', 'action', (_, r) => (
                  <ActionButton
                    size="small"
                    action={() =>
                      api(platform + '/models/test', 'POST', {
                        revision_id: r.revision_id,
                        model_name: r.name,
                      })
                    }
                  >
                    测试连接
                  </ActionButton>
                )),
              ]}
            />
          )}
        </Load>
      </Card>
      <Card title="凭据">
        <Load query={keys}>
          {(data) => (
            <Grid
              rows={data.items}
              columns={[
                column('名称', 'name'),
                column('提供商', 'provider'),
                column('版本', 'version'),
                column('状态', 'disabled', (v) => (
                  <Tag color={v ? 'red' : 'green'}>{v ? '已停用' : '可用'}</Tag>
                )),
                column('操作', 'action', (_, row) => (
                  <Space>
                    <Button size="small" onClick={() => setDialog({ type: 'rotate', row })}>
                      轮换
                    </Button>
                    {!row.disabled && (
                      <Button size="small" danger onClick={() => setDialog({ type: 'disable', row })}>
                        停用
                      </Button>
                    )}
                  </Space>
                )),
              ]}
            />
          )}
        </Load>
      </Card>
      {dialog && (
        <Editor
          title={
            { model: '新增模型草稿', key: '新增凭据', rotate: '轮换凭据', disable: '确认停用凭据' }[
              dialog.type
            ]
          }
          values={{ scope: global ? 'global' : 'personal', info: '{}' }}
          fields={
            dialog.type === 'model'
              ? modelFields
              : dialog.type === 'key'
                ? keyFields
                : dialog.type === 'rotate'
                  ? [keyFields[3]]
                  : []
          }
          close={() => setDialog(null)}
          submit={async (v) => {
            if (dialog.type === 'model') {
              const r = await api(platform + '/models', 'POST', {
                scope: v.scope,
                name: v.name,
                model: {
                  model_name: v.alias,
                  litellm_params: {
                    model: v.model,
                    api_key: 'credential:' + v.credential,
                    ...(v.endpoint && { api_base: v.endpoint }),
                  },
                  model_info: JSON.parse(v.info),
                },
              })
              navigate('/admin/configurations/' + r.id)
            } else if (dialog.type === 'key') await api(platform + '/credentials', 'POST', v)
            else if (dialog.type === 'rotate')
              await api(platform + '/credentials/' + enc(dialog.row.id), 'PUT', {
                expected_version: dialog.row.version,
                secret: v.secret,
              })
            else await api(platform + '/credentials/' + enc(dialog.row.id) + '/disable', 'POST')
            keys.refresh()
          }}
        />
      )}
    </>
  )
}
export function Members({ has }) {
  const [filter, setFilter] = useState('')
  const [offset, setOffset] = useState(0)
  const users = useData(
    has('iam.users.read')
      ? iam + '/users?' + new URLSearchParams({ search: filter, offset, limit: 16 })
      : null,
  )
  const roles = useData(has('iam.roles.read') ? iam + '/roles' : null)
  const perms = useData(has('iam.permissions.read') ? iam + '/permissions' : null)
  const [dialog, setDialog] = useState(null)
  const canWrite = has('iam.users.read') && has('iam.users.write'),
    editRoles = has('iam.roles.read') && has('iam.roles.write')
  const roleOptions = roles.data?.map((r) => ({ value: r.code, label: r.name })) || []
  const permissionOptions =
    perms.data?.map((p) => ({ value: p.code, label: p.name + ' · ' + p.code })) || []
  const permissionField = {
    name: 'permission_codes',
    label: '权限',
    options: permissionOptions,
    multiple: true,
  }
  const actionNames = {
    approve: '审批通过',
    roles: '分配角色',
    disable: '停用账号',
    enable: '启用账号',
    'password-reset': '发送重置邮件',
    new: '创建自定义角色',
    permissions: '编辑角色权限',
    copy: '复制角色',
    delete: '删除角色',
    edit: '编辑角色资料',
    profile: '编辑成员资料',
  }
  const roleFields = [
    { name: 'code', label: '稳定代码', required: true },
    { name: 'name', label: '角色名称', required: true },
    { name: 'description', label: '说明' },
  ]
  const fields = {
    approve: [
      { name: 'role_codes', label: '角色', multiple: true, options: roleOptions, required: true },
    ],
    roles: [{ name: 'role_codes', label: '角色', multiple: true, options: roleOptions, required: true }],
    new: [...roleFields, permissionField],
    permissions: [permissionField],
    copy: [
      { name: 'new_code', label: '新角色代码', required: true },
      { name: 'new_name', label: '新角色名称' },
    ],
    edit: roleFields.slice(1),
    profile: [{ name: 'display_name', label: '显示名称', required: true }],
  }
  function button(type, row) {
    return (
      <Button
        size="small"
        key={type}
        danger={['disable', 'delete'].includes(type)}
        onClick={() => setDialog({ type, row })}
      >
        {actionNames[type]}
      </Button>
    )
  }
  const tabs = []
  if (has('iam.users.read'))
    tabs.push({
      key: 'users',
      label: '成员',
      children: (
        <Load query={users}>
          {(data) => (
            <>
              <Bar>
                <Input.Search
                  aria-label="搜索成员"
                  placeholder="搜索邮箱或名称"
                  allowClear
                  defaultValue={filter}
                  onSearch={(value) => {
                    setOffset(0)
                    setFilter(value)
                  }}
                />
                <Button disabled={!offset} onClick={() => setOffset(offset - 15)}>
                  上一页
                </Button>
                <Button disabled={data.length <= 15} onClick={() => setOffset(offset + 15)}>
                  下一页
                </Button>
              </Bar>
              <Grid
                rows={data.slice(0, 15)}
                columns={[
                  column('邮箱', 'email'),
                  column('显示名称', 'display_name'),
                  column('状态', 'status', (v) => <Status value={v} />),
                  column('角色', 'role_codes', (list) =>
                    list.map((code) => <Tag key={code}>{code}</Tag>),
                  ),
                  ...(canWrite
                    ? [
                        column('操作', 'action', (_, row) => (
                          <Space wrap>
                            {row.status === 'pending_approval' && button('approve', row)}
                            {button('profile', row)}
                            {button('roles', row)}
                            {button(row.status === 'disabled' ? 'enable' : 'disable', row)}
                            {button('password-reset', row)}
                          </Space>
                        )),
                      ]
                    : []),
                ]}
              />
            </>
          )}
        </Load>
      ),
    })
  if (has('iam.roles.read'))
    tabs.push({
      key: 'roles',
      label: '角色与权限',
      children: (
        <Load query={roles}>
          {(data) => (
            <>
              {editRoles && (
                <Bar>
                  <Button type="primary" onClick={() => setDialog({ type: 'new' })}>
                    创建角色
                  </Button>
                </Bar>
              )}
              <Grid
                rows={data}
                columns={[
                  column('名称', 'name'),
                  column('代码', 'code'),
                  column('说明', 'description'),
                  column('权限', 'permission_codes', (v) => (
                    <details>
                      <summary>{v.length} 项</summary>
                      {v.map((code) => (
                        <div key={code}>{code}</div>
                      ))}
                    </details>
                  )),
                  ...(editRoles
                    ? [
                        column('操作', 'action', (_, row) => (
                          <Space>
                            {button('copy', row)}
                            {!row.is_system &&
                              ['edit', 'permissions', 'delete'].map((type) => button(type, row))}
                          </Space>
                        )),
                      ]
                    : []),
                ]}
              />
            </>
          )}
        </Load>
      ),
    })
  return (
    <Card>
      <Tabs items={tabs} />
      {dialog && (
        <Editor
          title={actionNames[dialog.type]}
          fields={fields[dialog.type] || []}
          values={dialog.type === 'approve' ? { role_codes: ['researcher'] } : dialog.row}
          close={() => setDialog(null)}
          submit={async (v) => {
            const { row, type } = dialog
            if (type === 'new') await api(iam + '/roles', 'POST', v)
            else if (['edit', 'delete', 'copy', 'permissions'].includes(type)) {
              const url = iam + '/roles/' + enc(row.id)
              if (type === 'delete') await api(url, 'DELETE')
              else if (type === 'edit') await api(url, 'PATCH', v)
              else await api(url + '/' + type, type === 'copy' ? 'POST' : 'PUT', v)
            } else {
              const url = iam + '/users/' + enc(row.id)
              if (type === 'profile') await api(url, 'PATCH', v)
              else
                await api(
                  url + '/' + (type === 'password-reset' ? 'send-password-reset' : type),
                  type === 'roles' ? 'PUT' : 'POST',
                  fields[type] ? v : undefined,
                )
            }
            roles.refresh()
            users.refresh()
          }}
        />
      )}
    </Card>
  )
}
