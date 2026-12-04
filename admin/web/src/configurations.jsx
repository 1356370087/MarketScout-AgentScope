import { useEffect, useState } from 'react'
import { Alert, Button, Card, Input, InputNumber, Select, Space, Switch, Tabs, Tag } from 'antd'
import { Link, useNavigate } from 'react-router-dom'
import {
  ActionButton,
  api,
  Bar,
  column,
  Editor,
  enc,
  Grid,
  Load,
  platform,
  pretty,
  scopeName,
  scopeOptions,
  Status,
  useData,
} from './shared'

export function Configurations({ has }) {
  const list = useData(platform + '/configurations'),
    navigate = useNavigate()
  const [dialog, setDialog] = useState(null)
  const [preview, setPreview] = useState(null)
  const global = has('platform.config.write'),
    editable = global || has('platform.config.personal')
  const scope = global ? 'global' : 'personal'
  const fields = [
    { name: 'name', label: '配置名称', required: true },
    { name: 'scope', label: '范围', required: true, options: scopeOptions(global) },
  ]
  return (
    <>
      <Bar>
        {editable && (
          <>
            <Button type="primary" onClick={() => setDialog('new')}>
              新建草稿
            </Button>
            <Button onClick={() => setDialog('import')}>导入配置</Button>
          </>
        )}
      </Bar>
      <Card>
        <Load query={list}>
          {(data) => (
            <Grid
              rows={data.items}
              columns={[
                column('配置名称', 'name', (v, r) => (
                  <Link to={'/admin/configurations/' + r.id}>{v}</Link>
                )),
                column('范围', 'scope', scopeName),
                column('版本', 'number'),
                column('状态', 'status', (v) => <Status value={v} />),
                column('创建时间', 'create_time'),
              ]}
            />
          )}
        </Load>
      </Card>
      {dialog && (
        <Editor
          title={dialog === 'new' ? '新建草稿' : '导入预览'}
          values={{ scope, format: 'json' }}
          fields={
            dialog === 'new'
              ? fields
              : [
                  ...fields,
                  {
                    name: 'format',
                    label: '格式',
                    required: true,
                    options: [...(global ? ['server'] : []), 'env', 'yaml', 'toml', 'json'],
                  },
                  { name: 'content', label: '配置内容', kind: 'text' },
                ]
          }
          close={() => setDialog(null)}
          okText={dialog === 'new' ? '创建' : '预览'}
          submit={async (data) => {
            if (dialog === 'new') {
              const r = await api(platform + '/configurations', 'POST', data)
              navigate('/admin/configurations/' + r.id)
            } else {
              const body = { ...data, content: data.content || '' }
              const r = await api(platform + '/import-preview', 'POST', body)
              setPreview({ body, report: r.report })
            }
          }}
        />
      )}
      {preview && (
        <Editor
          title="确认导入"
          fields={[]}
          okText="保存为草稿"
          close={() => setPreview(null)}
          submit={async () => {
            const r = await api(platform + '/import', 'POST', preview.body)
            navigate('/admin/configurations/' + r.id)
          }}
        >
          <pre className="json">{pretty(preview.report)}</pre>
        </Editor>
      )}
    </>
  )
}
const sections = {
  runtime: '研究参数',
  services: '服务配置',
  policy: '字段权限',
  quotas: '配额',
  litellm: 'LiteLLM 路由',
  sandbox: '沙箱策略',
  credential_refs: '凭据引用',
  memory: '记忆配置',
  allowed_providers: '允许的提供商',
  allowed_model_endpoints: '允许的模型端点',
}

function RuntimeFields({ catalog, value, editable, scope, update }) {
  const [filter, setFilter] = useState('')
  let current
  try {
    current = JSON.parse(value)
  } catch {
    return <Alert type="warning" title="请先修正下方 JSON 格式" />
  }
  if (!catalog || !current || Array.isArray(current) || typeof current !== 'object') return null
  const fields = Object.values(catalog.runtime).filter(
    (field) =>
      !field.secret &&
      !field.bootstrap &&
      !field.derived &&
      (scope === 'global' || catalog.policy?.[field.name]?.editable) &&
      [field.name, field.label, field.group_label, field.description]
        .join(' ')
        .toLowerCase()
        .includes(filter.toLowerCase()),
  )
  function change(name, next) {
    const values = { ...current }
    if (next === undefined) delete values[name]
    else values[name] = next
    update(JSON.stringify(values, null, 2))
  }
  const control = (_, field) => {
    const v = current[field.name] ?? catalog.defaults[field.name]
    const schema = field.schema || {}
    const options = schema.enum || schema.anyOf?.find((item) => item.enum)?.enum
    const props = { disabled: !editable, 'aria-label': field.label }
    let input
    if (options)
      input = (
        <Select
          {...props}
          value={v}
          options={options.map((item) => ({ value: item, label: String(item) }))}
          onChange={(next) => change(field.name, next)}
        />
      )
    else if (typeof v === 'boolean')
      input = <Switch {...props} checked={v} onChange={(next) => change(field.name, next)} />
    else if (typeof v === 'number' || ['integer', 'number'].includes(schema.type))
      input = (
        <InputNumber
          {...props}
          value={v}
          min={schema.minimum}
          max={schema.maximum}
          onChange={(next) => change(field.name, next ?? undefined)}
        />
      )
    else if (typeof v === 'string' || schema.type === 'string')
      input = <Input {...props} value={v ?? ''} onChange={(e) => change(field.name, e.target.value)} />
    else input = <code>{JSON.stringify(v)}</code>
    return (
      <Space>
        {input}
        {editable && Object.hasOwn(current, field.name) && (
          <Button size="small" type="link" onClick={() => change(field.name, undefined)}>
            恢复默认
          </Button>
        )}
      </Space>
    )
  }
  return (
    <>
      <Input.Search
        placeholder="搜索参数名称或用途"
        aria-label="搜索研究参数"
        allowClear
        onChange={(e) => setFilter(e.target.value)}
      />
      <Grid
        rowKey="name"
        rows={fields}
        columns={[
          column('参数', 'label', (text, r) => (
            <>
              <strong>{text}</strong>
              <br />
              <small>{r.name}</small>
            </>
          )),
          column('当前值', 'value', control),
          column('单位', 'unit'),
          column('用途', 'description'),
        ]}
      />
    </>
  )
}

function Revision({ row, refresh, has, catalog }) {
  const navigate = useNavigate()
  const base = platform + '/configurations/' + enc(row.id)
  const [draft, setDraft] = useState(() =>
    Object.fromEntries(
      Object.keys(sections).map((k) => [k, JSON.stringify(row.document[k] ?? null, null, 2)]),
    ),
  )
  const [dirty, setDirty] = useState(false),
    [confirmation, setConfirmation] = useState(null)
  const editable =
    row.status === 'draft' &&
    has(row.scope === 'global' ? 'platform.config.write' : 'platform.config.personal')
  const publish = has(row.scope === 'global' ? 'platform.config.publish' : 'platform.config.personal')
  const receipts = useData(row.status === 'draft' ? null : base + '/applications')
  function documentValue() {
    return {
      ...row.document,
      ...Object.fromEntries(Object.entries(draft).map(([k, value]) => [k, JSON.parse(value)])),
    }
  }
  function updateSection(key, value) {
    setDirty(true)
    setDraft((old) => ({ ...old, [key]: value }))
  }
  async function save() {
    const r = await api(base, 'PUT', { expected_version: row.version, document: documentValue() })
    setDirty(false)
    refresh()
    return r
  }
  useEffect(() => {
    if (!dirty) return
    const unload = (e) => {
      e.preventDefault()
      e.returnValue = ''
    }
    const click = (e) => {
      if (e.target.closest?.('a[href]') && !window.confirm('草稿尚未保存。放弃本次修改并离开？')) {
        e.preventDefault()
        e.stopPropagation()
      }
    }
    window.addEventListener('beforeunload', unload)
    document.addEventListener('click', click, true)
    return () => {
      window.removeEventListener('beforeunload', unload)
      document.removeEventListener('click', click, true)
    }
  }, [dirty])
  return (
    <>
      <Card title={row.name} extra={<Status value={row.status} />}>
        <Bar>
          {editable && (
            <ActionButton type="primary" disabled={!dirty} action={save}>
              保存草稿
            </ActionButton>
          )}
          {editable && (
            <ActionButton disabled={dirty} action={() => api(base + '/validate', 'POST')}>
              校验
            </ActionButton>
          )}
          {editable && publish && (
            <ActionButton
              disabled={dirty}
              action={async () => setConfirmation({ kind: 'publish', diff: await api(base + '/diff') })}
            >
              比较并发布
            </ActionButton>
          )}
          {has(row.scope === 'personal' ? 'platform.config.personal' : 'platform.config.write') && (
            <ActionButton
              action={async () => {
                const r = await api(base + '/copy', 'POST')
                navigate('/admin/configurations/' + r.id)
              }}
            >
              复制为草稿
            </ActionButton>
          )}
          {row.scope === 'global' && row.status !== 'draft' && publish && (
            <ActionButton
              action={async () => setConfirmation({ kind: 'rollback', diff: await api(base + '/diff') })}
            >
              回滚到此版本
            </ActionButton>
          )}
          {row.status !== 'draft' && publish && (
            <ActionButton
              action={async () => {
                await api(base + '/check-application', 'POST')
                receipts.refresh()
                refresh()
              }}
            >
              重新检查生效状态
            </ActionButton>
          )}
          <ActionButton
            action={async () => {
              const data = await api(base + '/export')
              const url = URL.createObjectURL(new Blob([pretty(data)], { type: 'application/json' }))
              const a = document.createElement('a')
              a.download = 'marketscout-config-' + row.id + '.json'
              a.href = url
              a.click()
              setTimeout(() => URL.revokeObjectURL(url), 1000)
            }}
          >
            导出
          </ActionButton>
        </Bar>
        <div>
          <Tag>{scopeName(row.scope)}</Tag>版本 {row.number} · 修订 {row.version}
        </div>
      </Card>
      <Card>
        <Tabs
          items={Object.entries(sections).map(([key, label]) => ({
            key,
            label,
            children:
              key === 'runtime' ? (
                <>
                  <RuntimeFields
                    catalog={catalog}
                    value={draft[key]}
                    editable={editable}
                    scope={row.scope}
                    update={(v) => updateSection(key, v)}
                  />
                  <details>
                    <summary>编辑完整研究参数 JSON</summary>
                    <Input.TextArea
                      aria-label="研究参数 JSON"
                      className="json-input"
                      value={draft[key]}
                      readOnly={!editable}
                      autoSize={{ minRows: 6, maxRows: 24 }}
                      onChange={(e) => updateSection(key, e.target.value)}
                    />
                  </details>
                </>
              ) : (
                <Input.TextArea
                  aria-label={label}
                  className="json-input"
                  value={draft[key]}
                  readOnly={!editable}
                  autoSize={{ minRows: 6, maxRows: 24 }}
                  onChange={(e) => updateSection(key, e.target.value)}
                />
              ),
          }))}
        />
      </Card>
      {row.status !== 'draft' && (
        <Card title="组件应用回执">
          <Load query={receipts}>
            {(data) => (
              <Grid
                rowKey="component"
                rows={data.items}
                columns={[
                  column('组件', 'component'),
                  column('状态', 'status', (v) => <Status value={v} />),
                  column('说明', 'detail', (v) => v?.instruction || v?.error_code || '—'),
                ]}
              />
            )}
          </Load>
        </Card>
      )}
      {confirmation && (
        <Editor
          title={confirmation.kind === 'publish' ? '确认发布' : '确认回滚'}
          fields={[{ name: 'reason', label: '变更原因', required: true }]}
          okText="确认"
          close={() => setConfirmation(null)}
          submit={async (data) => {
            const r = await api(base + '/' + confirmation.kind, 'POST', {
              ...data,
              expected_version: row.version,
              expected_platform_revision: confirmation.diff.base_revision,
            })
            if (r.id !== row.id) navigate('/admin/configurations/' + r.id)
            else refresh()
          }}
        >
          <Grid
            rowKey="field"
            rows={confirmation.diff.changes}
            columns={[
              column('字段', 'field'),
              column('原值', 'before', (v) => JSON.stringify(v)),
              column('新值', 'after', (v) => JSON.stringify(v)),
            ]}
          />
        </Editor>
      )}
    </>
  )
}
export function Configuration({ id, has }) {
  const query = useData(platform + '/configurations/' + enc(id)),
    catalog = useData(platform + '/catalog')
  return (
    <Load query={query}>
      {(row) => (
        <Revision
          key={row.id + ':' + row.version + ':' + row.status}
          row={row}
          refresh={query.refresh}
          has={has}
          catalog={catalog.data}
        />
      )}
    </Load>
  )
}
