import { useState } from 'react'
import { Alert, Button, Card, Descriptions, Empty, Space, Statistic, Tabs, Tag } from 'antd'
import { Link } from 'react-router-dom'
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
  money,
  platform,
  pretty,
  Status,
  useData,
} from './shared'

function Workers({ workers }) {
  const labels = { documents: '文档摄取', publisher: '报告发布', knowledge: '知识库维护' }
  return (
    <Descriptions
      bordered
      size="small"
      column={{ xs: 1, sm: 2, lg: 3 }}
      items={Object.entries(workers || {}).map(([key, value]) => ({
        key,
        label: labels[key] || key,
        children: (
          <Tag color={value.ready ? 'green' : 'default'}>
            {value.ready ? '就绪' : value.enabled ? '等待就绪' : '未启用'}
          </Tag>
        ),
      }))}
    />
  )
}
export function Overview() {
  const query = useData(platform + '/overview')
  return (
    <Load query={query}>
      {(data) => (
        <>
          <div className="metrics">
            {[
              ['研究运行', data.run_count],
              ['累计结算', money(data.cost_micro_usd)],
              ['在途预留', money(data.reserved_micro_usd)],
              ['待应用版本', data.pending_releases],
            ].map(([title, value]) => (
              <Card key={title}>
                <Statistic title={title} value={value} />
              </Card>
            ))}
          </div>
          <Card title="平台配置" extra={<Link to="/admin/configurations">配置中心</Link>}>
            {data.configuration.active_revision ? (
              <Link to={'/admin/configurations/' + data.configuration.active_revision}>
                查看第 {data.configuration.generation} 次生效的配置
              </Link>
            ) : (
              <Alert showIcon type="info" title="等待首次配置发布" />
            )}
            {data.runtime_error && <Alert type="warning" title={String(data.runtime_error)} />}
          </Card>
          <Card title="Worker 状态">
            <Workers workers={data.workers} />
          </Card>
        </>
      )}
    </Load>
  )
}
export function Tools() {
  const state = useData(platform + '/status')
  const id = state.data?.active_revision
  const config = useData(id ? platform + '/configurations/' + enc(id) : null)
  return (
    <Load query={state}>
      {() =>
        id ? (
          <Load query={config}>
            {(row) => (
              <>
                <Bar>
                  <Link to={'/admin/configurations/' + row.id}>查看生效版本与编辑草稿</Link>
                </Bar>
                {Object.entries({
                  搜索来源: row.document.runtime.search_providers ?? row.document.runtime.search_api,
                  'MCP 工具': row.document.runtime.mcp_config,
                  浏览器工具: row.document.runtime.browser_mcp_config,
                  沙箱与出网策略: row.document.sandbox,
                }).map(([name, value]) => (
                  <Card title={name} key={name}>
                    <pre className="json">{value == null ? '未配置' : pretty(value)}</pre>
                  </Card>
                ))}
              </>
            )}
          </Load>
        ) : (
          <Empty description="尚无生效配置">
            <Link to="/admin/configurations">打开配置中心</Link>
          </Empty>
        )
      }
    </Load>
  )
}
export function Operations({ has }) {
  const query = useData(platform + '/operations')
  const [selected, setSelected] = useState(null)
  const sections = [
    ['runs', '研究运行'],
    ['documents', '文档任务'],
    ['knowledge_jobs', '知识库任务'],
    ['publications', '报告发布'],
  ]
  function actions(key, row) {
    const options = []
    if (key === 'runs' && !['completed', 'cancelled', 'failed'].includes(row.status))
      options.push(['cancel_run', '取消研究'])
    if (key === 'documents') {
      options.push(['reindex_document', '重建索引'])
      if (row.status === 'failed') options.push(['retry_document', '重试文档'])
    }
    if (key === 'knowledge_jobs' && row.status === 'failed')
      options.push(['knowledge_maintenance', '重试维护'])
    if (key === 'publications' && row.status === 'failed' && row.retryable)
      options.push(['retry_publication', '重试发布'])
    return (
      <Space>
        {options.map(([action, label]) => (
          <Button
            key={action}
            size="small"
            onClick={() =>
              setSelected({
                action,
                label,
                id: key === 'publications' ? row.run_id + '/' + row.id : row.id,
              })
            }
          >
            {label}
          </Button>
        ))}
      </Space>
    )
  }
  return (
    <Load query={query}>
      {(data) => (
        <>
          <Card title="Worker 状态" extra={<Button onClick={query.refresh}>刷新</Button>}>
            <Workers workers={data.workers} />
          </Card>
          <Card>
            <Tabs
              items={sections.map(([key, label]) => ({
                key,
                label,
                children: (
                  <Grid
                    rows={data[key]}
                    columns={[
                      column('任务编号', 'id'),
                      column('所属用户', 'owner_id'),
                      column('状态', 'status', (value) => <Status value={value} />),
                      column('错误分类', 'error_code'),
                      ...(has('platform.operations.write')
                        ? [column('操作', 'action', (_, row) => actions(key, row))]
                        : []),
                    ]}
                  />
                ),
              }))}
            />
          </Card>
          {selected && (
            <Editor
              title={selected.label}
              okText="确认执行"
              fields={[{ name: 'reason', label: '维护原因', required: true, kind: 'text' }]}
              close={() => setSelected(null)}
              submit={async (body) => {
                await api(platform + '/operations', 'POST', {
                  ...body,
                  action: selected.action,
                  resource_id: selected.id,
                })
                query.refresh()
              }}
            />
          )}
        </>
      )}
    </Load>
  )
}
const limits = {
  monthly_cost_micro_usd: '月度费用上限（微美元）',
  max_run_cost_micro_usd: '单次费用上限（微美元）',
  max_concurrent_runs_per_user: '并发研究数',
  api_run_create_per_minute: '每分钟新建研究数',
  max_documents_per_user: '文档数量上限',
  max_bytes_per_user: '文档字节上限',
}
export function Usage({ has }) {
  const read = has('platform.usage.read'),
    write = has('platform.quotas.write')
  const fees = useData(read ? platform + '/usage' : null)
  const [userSearch, setUserSearch] = useState('')
  const users = useData(has('iam.users.read') ? iam + '/users?search=' + enc(userSearch) : null)
  const [owner, setOwner] = useState(null),
    [selecting, setSelecting] = useState(false)
  const quota = useData(owner ? platform + '/quotas/' + enc(owner) : null)
  return (
    <>
      <Bar>
        {write && (
          <>
            <Button type="primary" onClick={() => setSelecting(true)}>
              设置用户配额
            </Button>
            <ActionButton
              action={async () => {
                await api(platform + '/usage/reconcile', 'POST')
                fees.refresh()
              }}
            >
              核对账单
            </ActionButton>
          </>
        )}
      </Bar>
      {read && (
        <Load query={fees}>
          {(data) => (
            <Card title="月度费用">
              {data.unknown_operations > 0 && (
                <Alert type="warning" title={data.unknown_operations + ' 笔调用待核对，费用继续预留'} />
              )}
              <Grid
                rowKey={(r) => r.owner_id + r.period}
                rows={data.items}
                columns={[
                  column('用户', 'owner_id', (v) => users.data?.find((u) => u.id === v)?.email || v),
                  column('月份', 'period'),
                  column('已结算', 'settled', money),
                  column('在途', 'in_flight', money),
                  column('待核对预留', 'unknown_reserved', money),
                  ...(write
                    ? [
                        column('操作', 'action', (_, row) => (
                          <Button size="small" onClick={() => setOwner(row.owner_id)}>
                            调整配额
                          </Button>
                        )),
                      ]
                    : []),
                ]}
              />
            </Card>
          )}
        </Load>
      )}
      {selecting && (
        <Editor
          title="选择用户"
          okText="查看配额"
          close={() => setSelecting(false)}
          fields={[
            {
              name: 'id',
              label: '用户',
              required: true,
              options: has('iam.users.read')
                ? (users.data || []).map((u) => ({ value: u.id, label: u.email }))
                : undefined,
              search: setUserSearch,
            },
          ]}
          submit={async (v) => setOwner(v.id)}
        />
      )}
      {owner && (
        <Load query={quota}>
          {(v) => (
            <Editor
              title="编辑用户配额"
              close={() => setOwner(null)}
              values={{
                ...v.override?.limits,
                monthly_cost_unlimited: !!v.override?.limits?.monthly_cost_unlimited,
              }}
              fields={[
                {
                  name: 'monthly_cost_unlimited',
                  label: '月度费用',
                  options: [
                    { label: '应用上限', value: false },
                    { label: '不限额', value: true },
                  ],
                },
                ...Object.entries(limits).map(([name, label]) => ({ name, label, kind: 'number' })),
              ]}
              submit={async (body) => {
                await api(platform + '/quotas/' + enc(owner), 'PUT', body)
                fees.refresh()
              }}
            />
          )}
        </Load>
      )}
    </>
  )
}
function Events({ path, identity }) {
  const events = useData(path)
  return (
    <Load query={events}>
      {(data) => (
        <Grid
          rows={identity ? data : data.items}
          columns={[
            column('时间', 'create_time'),
            column('操作者', 'actor_id', (v, r) => r.actor_email || v),
            column('操作', 'action'),
            column('对象', identity ? 'target_user_id' : 'subject_id'),
            column('详情', 'detail', (value) => (
              <details>
                <summary>查看</summary>
                <pre className="json">{pretty(value)}</pre>
              </details>
            )),
          ]}
        />
      )}
    </Load>
  )
}
export function Audit({ has }) {
  return (
    <Card>
      <Tabs
        items={[
          ...(has('platform.audit.read')
            ? [{ key: 'platform', label: '平台业务', children: <Events path={platform + '/audit'} /> }]
            : []),
          ...(has('iam.audit.read')
            ? [
                {
                  key: 'iam',
                  label: '身份与权限',
                  children: <Events path={iam + '/audit-events?limit=100'} identity />,
                },
                { key: 'oidc', label: '登录与授权', children: <ProtocolAudit /> },
              ]
            : []),
        ]}
      />
    </Card>
  )
}
function ProtocolAudit() {
  const query = useData(iam + '/identity-events')
  return (
    <Load query={query}>
      {(rows) => (
        <Grid
          rows={rows}
          columns={[
            column('时间', 'create_time'),
            column('事件', 'event_type'),
            column('账号', 'subject_id'),
            column('结果', 'result'),
            column('客户端', 'client_id'),
          ]}
        />
      )}
    </Load>
  )
}
