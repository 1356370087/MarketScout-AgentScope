import { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  App,
  Button,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Spin,
  Table,
  Tag,
} from 'antd'

export const platform = '/api/platform'
export const iam = '/api/iam/admin'
export const enc = encodeURIComponent
export const money = (value) =>
  new Intl.NumberFormat('zh-CN', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 4,
    maximumFractionDigits: 6,
  }).format(Number(value ?? 0) / 1_000_000)
export const pretty = (value) => JSON.stringify(value ?? {}, null, 2)

export async function api(path, method = 'GET', body) {
  const headers = {}
  if (method !== 'GET') {
    const token = document.cookie
      .split('; ')
      .find((item) => item.startsWith('odr.csrf='))
      ?.slice(9)
    if (token) headers['X-CSRF-Token'] = decodeURIComponent(token)
  }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const response = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: 'same-origin',
    cache: 'no-store',
  })
  if (response.status === 204) return null
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    const detail = data.detail || data.msg || response.statusText
    const error = new Error(typeof detail === 'string' ? detail : JSON.stringify(detail))
    error.status = response.status
    throw error
  }
  return data
}

export function useData(path) {
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState({})
  const refresh = useCallback(() => setVersion((v) => v + 1), [])
  useEffect(() => {
    let active = true
    if (!path) {
      setResult(previous => previous.path ? {} : previous)
    } else {
      api(path).then(
        (data) => active && setResult({ path, data }),
        (error) => active && setResult({ path, error }),
      )
    }
    return () => {
      active = false
    }
  }, [path, version])
  return { ...(path && result.path === path ? result : {}), refresh }
}

export function Load({ query, children }) {
  if (query.error)
    return (
      <Alert
        type="error"
        showIcon
        title={query.error.message}
        action={
          <Button size="small" onClick={query.refresh}>
            重试
          </Button>
        }
      />
    )
  if (query.data === undefined) return <Spin aria-label="正在加载" />
  return children(query.data)
}

const statuses = {
  draft: ['草稿', 'default'],
  active: ['已生效', 'green'],
  applied: ['已应用', 'green'],
  pending: ['待应用', 'orange'],
  failed: ['失败', 'red'],
  running: ['运行中', 'blue'],
  completed: ['已完成', 'green'],
  cancelled: ['已取消', 'default'],
  disabled: ['已停用', 'red'],
  pending_email: ['待验证邮箱', 'orange'],
  pending_approval: ['待审批', 'gold'],
  password_reset_required: ['须重设密码', 'orange'],
  queued: ['排队中', 'blue'],
}
export function Status({ value }) {
  const [label, color] = statuses[value] || [value || '未知', 'default']
  return <Tag color={color}>{label}</Tag>
}
export const column = (title, dataIndex, render) => ({ title, dataIndex, key: dataIndex, render })
export function Grid({ rows = [], columns, rowKey = 'id' }) {
  return (
    <Table
      size="middle"
      rowKey={rowKey}
      dataSource={rows}
      columns={columns}
      scroll={{ x: 'max-content' }}
      pagination={{ hideOnSinglePage: true, pageSize: 15 }}
      locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无记录" /> }}
    />
  )
}
export function useAction(refresh) {
  const { message } = App.useApp()
  const [busy, setBusy] = useState(false)
  return {
    busy,
    async run(action) {
      if (busy) return
      setBusy(true)
      try {
        const result = await action()
        refresh?.()
        message.success('操作成功')
        return result
      } catch (e) {
        message.error(e.message)
        throw e
      } finally {
        setBusy(false)
      }
    },
  }
}
export function ActionButton({ action, children, ...props }) {
  const { busy, run } = useAction()
  return (
    <Button {...props} loading={busy} onClick={() => run(action).catch(() => {})}>
      {children}
    </Button>
  )
}

export function Editor({ title, fields, values, submit, close, okText = '保存', children }) {
  const [form] = Form.useForm()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function save(data) {
    setBusy(true)
    setError('')
    try {
      await submit(data)
      close()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <Modal
      open
      title={title}
      onCancel={() => !busy && close()}
      onOk={() => form.submit()}
      okText={okText}
      cancelText="取消"
      confirmLoading={busy}
    >
      <Form form={form} layout="vertical" initialValues={values} onFinish={save}>
        {fields.map(({ name, label, required, options, kind, multiple, min, search }) => (
          <Form.Item
            name={name}
            label={label}
            key={name}
            rules={required ? [{ required: true, message: '请填写' + label }] : []}
          >
            {options ? (
              <Select
                allowClear={!required}
                showSearch={
                  search ? { filterOption: false, onSearch: search } : { optionFilterProp: 'label' }
                }
                mode={multiple ? 'multiple' : undefined}
                options={options.map((o) => (typeof o === 'string' ? { label: o, value: o } : o))}
              />
            ) : kind === 'number' ? (
              <InputNumber min={min ?? 0} precision={0} style={{ width: '100%' }} />
            ) : kind === 'password' ? (
              <Input.Password autoComplete="new-password" />
            ) : kind === 'text' ? (
              <Input.TextArea autoSize={{ minRows: 3, maxRows: 12 }} />
            ) : (
              <Input />
            )}
          </Form.Item>
        ))}
        {children}
        {error && <Alert type="error" title={error} showIcon />}
      </Form>
    </Modal>
  )
}
export function Bar({ children }) {
  return (
    <Space wrap className="toolbar">
      {children}
    </Space>
  )
}
export const scopeName = (s) => (s === 'global' ? '平台' : '个人')
export const scopeOptions = (allowGlobal) => [
  ...(allowGlobal ? [{ value: 'global', label: '平台' }] : []),
  { value: 'personal', label: '个人' },
]
